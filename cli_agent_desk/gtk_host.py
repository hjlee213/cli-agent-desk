"""Optional GTK3 + VTE 2.91 terminal host with native 1-finger touch scrolling.

``xfce4-terminal`` wraps ``VteTerminal`` inside a ``GtkScrolledWindow`` whose
capture-phase kinetic scrolling swallows ``GDK_TOUCH_*`` events even when tmux
switches the terminal to the alternate screen (0-row scrollback). Hosting
``Vte.Terminal`` directly in a ``Gtk.Window`` lets us convert vertical finger
slides into SGR mouse wheel reports at the touched cell while leaving physical
mouse clicks, drags and clipboard selection untouched.

``gi`` (PyGObject) is imported lazily inside :func:`launch_gtk_host`, so the
rest of ``cli_agent_desk`` remains zero-dependency pure Python.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from .providers import Provider, get_provider
from .tmux_launcher import self_command

_DEFAULT_PROVIDER = get_provider()
DEFAULT_TITLE = _DEFAULT_PROVIDER.window_title
DEFAULT_BG = "#ffffff"
DEFAULT_FG = "#000000"
DEFAULT_ICON = _DEFAULT_PROVIDER.icon_name
DEFAULT_WM_CLASS = _DEFAULT_PROVIDER.wm_class
DEFAULT_FONT = "monospace 12"
TERMINALRC_PATH = Path.home() / ".config" / "xfce4" / "terminal" / "terminalrc"

_INERTIA_TICK_MS = 16
_STALE_RELEASE_SECONDS = 0.12
_STALE_TOUCH_SECONDS = 1.5
_MAX_VELOCITY_PX_S = 4000.0
_MIN_THRESHOLD_PX = 8.0
_MIN_STEP_PX = 12.0
_C_PTR_RE = re.compile(r"\([^)]*\bat\s+(0x[0-9a-fA-F]+)\)")


def touch_sequence_key(seq: object) -> object:
    """Return a stable hashable key for a GDK ``EventSequence``.

    PyGObject wraps each ``GdkEventSequence*`` in a fresh Python wrapper per
    event, so ``str(seq)`` changes on every ``TOUCH_UPDATE``/``TOUCH_END``.
    Extracting the C pointer address keeps the sequence identity consistent.
    """
    if seq is None:
        return 0
    if isinstance(seq, (int, str)):
        return seq
    match = _C_PTR_RE.search(repr(seq))
    if match:
        return match.group(1)
    return 0


def read_terminalrc_font(path: Path | None = None) -> str | None:
    """Return ``FontName=...`` from xfce4-terminal's ``terminalrc``, or None."""
    target = TERMINALRC_PATH if path is None else path
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if line.startswith("FontName="):
            value = line.split("=", 1)[1].strip()
            return value or None
    return None


def pixel_to_cell(
    x: float,
    y: float,
    char_w: float,
    char_h: float,
    cols: int,
    rows: int,
    pad_left: float = 0.0,
    pad_top: float = 0.0,
) -> tuple[int, int]:
    """Convert widget pixel coordinates to 1-based terminal ``(col, row)``."""
    max_col = max(1, cols)
    max_row = max(1, rows)
    cw = char_w if char_w > 0 else 1.0
    ch = char_h if char_h > 0 else 1.0
    col = int((x - pad_left) // cw) + 1
    row = int((y - pad_top) // ch) + 1
    return min(max(1, col), max_col), min(max(1, row), max_row)


def sgr_wheel(up: bool, col: int, row: int) -> bytes:
    """Encode an SGR 1006 wheel-up (64) or wheel-down (65) report."""
    button = 64 if up else 65
    return f"\x1b[<{button};{col};{row}M".encode("ascii")


def sgr_click(col: int, row: int) -> bytes:
    """Encode an SGR 1006 left-button press + release tap."""
    return f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m".encode("ascii")


def sgr_drag_start(col: int, row: int) -> bytes:
    """Encode an SGR 1006 left-button press to start a drag."""
    return f"\x1b[<0;{col};{row}M".encode("ascii")


def sgr_drag_move(col: int, row: int) -> bytes:
    """Encode an SGR 1006 button-1 motion report."""
    return f"\x1b[<32;{col};{row}M".encode("ascii")


def sgr_drag_end(col: int, row: int) -> bytes:
    """Encode an SGR 1006 left-button release to end a drag."""
    return f"\x1b[<0;{col};{row}m".encode("ascii")


class TouchScrollController:
    """State machine converting single-finger touch gestures into SGR mouse reports.

    - Vertical slide -> natural wheel events (finger down scrolls up into history)
      with optional kinetic inertia on flick release.
    - Horizontal slide -> SGR left-button drag (for tmux pane border resizing).
    - Short tap -> SGR left-button click (for sidebar/status-bar/pane focus).
    """

    def __init__(
        self,
        drag_threshold_ratio: float = 0.55,
        scroll_step_ratio: float = 1.8,
        inertia_min_velocity: float = 180.0,
        inertia_damping: float = 0.86,
        inertia_stop_velocity: float = 40.0,
    ) -> None:
        self.drag_threshold_ratio = drag_threshold_ratio
        self.scroll_step_ratio = scroll_step_ratio
        self.inertia_min_velocity = inertia_min_velocity
        self.inertia_damping = inertia_damping
        self.inertia_stop_velocity = inertia_stop_velocity

        self.active_seq: object | None = None
        self.mode: str | None = None  # None | "pending" | "scroll" | "drag"
        self.start_x = 0.0
        self.start_y = 0.0
        self.last_x = 0.0
        self.last_y = 0.0
        self.last_t = 0.0
        self.accum_y = 0.0
        self.velocity_y = 0.0
        self.scroll_col = 1
        self.scroll_row = 1
        self.drag_col = 1
        self.drag_row = 1

    def _emit_scroll_steps(self, char_h: float) -> list[bytes]:
        step_px = max(_MIN_STEP_PX, char_h * self.scroll_step_ratio)
        out: list[bytes] = []
        while self.accum_y >= step_px:
            self.accum_y -= step_px
            out.append(sgr_wheel(True, self.scroll_col, self.scroll_row))
        while self.accum_y <= -step_px:
            self.accum_y += step_px
            out.append(sgr_wheel(False, self.scroll_col, self.scroll_row))
        return out

    def on_begin(self, seq_key: object, x: float, y: float, now: float) -> list[bytes]:
        """Start tracking a touch sequence; stops any active kinetic inertia."""
        self.velocity_y = 0.0
        if self.active_seq is not None and (now - self.last_t) > _STALE_TOUCH_SECONDS:
            self.active_seq = None
            self.mode = None
        if self.active_seq is not None:
            return []
        self.active_seq = seq_key
        self.mode = "pending"
        self.start_x = self.last_x = x
        self.start_y = self.last_y = y
        self.last_t = now
        self.accum_y = 0.0
        return []

    def on_update(
        self,
        seq_key: object,
        x: float,
        y: float,
        now: float,
        char_w: float,
        char_h: float,
        cols: int,
        rows: int,
        pad_left: float = 0.0,
        pad_top: float = 0.0,
    ) -> list[bytes]:
        """Process touch motion and return SGR byte chunks to feed to the terminal."""
        if seq_key != self.active_seq:
            return []
        out: list[bytes] = []
        threshold = max(_MIN_THRESHOLD_PX, char_h * self.drag_threshold_ratio)

        if self.mode == "pending":
            total_dx = x - self.start_x
            total_dy = y - self.start_y
            if abs(total_dy) < threshold and abs(total_dx) < threshold:
                return []
            if abs(total_dy) >= abs(total_dx):
                self.mode = "scroll"
                self.scroll_col, self.scroll_row = pixel_to_cell(
                    self.start_x, self.start_y, char_w, char_h, cols, rows, pad_left, pad_top,
                )
                self.accum_y = total_dy
                dt = max(now - self.last_t, 0.004)
                inst_v = max(-_MAX_VELOCITY_PX_S, min(_MAX_VELOCITY_PX_S, total_dy / dt))
                self.velocity_y = inst_v
                out.extend(self._emit_scroll_steps(char_h))
            else:
                self.mode = "drag"
                start_col, start_row = pixel_to_cell(
                    self.start_x, self.start_y, char_w, char_h, cols, rows, pad_left, pad_top,
                )
                col, row = pixel_to_cell(x, y, char_w, char_h, cols, rows, pad_left, pad_top)
                out.append(sgr_drag_start(start_col, start_row))
                if (col, row) != (start_col, start_row):
                    out.append(sgr_drag_move(col, row))
                self.drag_col, self.drag_row = col, row
        elif self.mode == "scroll":
            dy = y - self.last_y
            self.accum_y += dy
            dt = max(now - self.last_t, 0.004)
            inst_v = max(-_MAX_VELOCITY_PX_S, min(_MAX_VELOCITY_PX_S, dy / dt))
            self.velocity_y = 0.55 * inst_v + 0.45 * self.velocity_y
            out.extend(self._emit_scroll_steps(char_h))
        elif self.mode == "drag":
            col, row = pixel_to_cell(x, y, char_w, char_h, cols, rows, pad_left, pad_top)
            if (col, row) != (self.drag_col, self.drag_row):
                self.drag_col, self.drag_row = col, row
                out.append(sgr_drag_move(col, row))

        self.last_x = x
        self.last_y = y
        self.last_t = now
        return out

    def on_end(
        self,
        seq_key: object,
        x: float,
        y: float,
        now: float,
        char_w: float,
        char_h: float,
        cols: int,
        rows: int,
        pad_left: float = 0.0,
        pad_top: float = 0.0,
    ) -> tuple[list[bytes], bool]:
        """Finish a touch sequence; returns ``(bytes_to_send, start_inertia)``."""
        if seq_key != self.active_seq:
            return [], False
        mode = self.mode
        self.active_seq = None
        self.mode = None

        if mode == "pending":
            col, row = pixel_to_cell(x, y, char_w, char_h, cols, rows, pad_left, pad_top)
            self.velocity_y = 0.0
            return [sgr_click(col, row)], False
        if mode == "drag":
            col, row = pixel_to_cell(x, y, char_w, char_h, cols, rows, pad_left, pad_top)
            self.velocity_y = 0.0
            return [sgr_drag_end(col, row)], False
        if mode == "scroll":
            stale = (now - self.last_t) > _STALE_RELEASE_SECONDS
            start_inertia = (not stale) and abs(self.velocity_y) >= self.inertia_min_velocity
            if not start_inertia:
                self.velocity_y = 0.0
            return [], start_inertia
        self.velocity_y = 0.0
        return [], False

    def on_cancel(
        self,
        seq_key: object,
        char_w: float = 1.0,
        char_h: float = 1.0,
        cols: int = 1,
        rows: int = 1,
        pad_left: float = 0.0,
        pad_top: float = 0.0,
    ) -> list[bytes]:
        """Abort an active touch sequence cleanly."""
        if seq_key != self.active_seq:
            return []
        mode = self.mode
        self.active_seq = None
        self.mode = None
        self.velocity_y = 0.0
        if mode == "drag":
            return [sgr_drag_end(self.drag_col, self.drag_row)]
        return []

    def tick_inertia(self, dt: float, char_h: float) -> tuple[list[bytes], bool]:
        """Advance kinetic scroll inertia by ``dt`` seconds; returns ``(bytes, keep_going)``."""
        if self.active_seq is not None or abs(self.velocity_y) < self.inertia_stop_velocity:
            self.velocity_y = 0.0
            return [], False
        self.accum_y += self.velocity_y * max(0.0, dt)
        out = self._emit_scroll_steps(char_h)
        self.velocity_y *= self.inertia_damping ** (max(0.0, dt) / 0.016)
        keep_going = abs(self.velocity_y) >= self.inertia_stop_velocity
        if not keep_going:
            self.velocity_y = 0.0
        return out, keep_going


def build_child_argv(app_args: Sequence[str] = (), provider: Provider | None = None) -> list[str]:
    """Command executed inside the VTE PTY, loading interactive shell PATH when available."""
    cmd = shlex.join([*self_command(provider), *app_args])
    shell = os.environ.get("SHELL") or shutil.which("zsh") or shutil.which("bash")
    if shell:
        name = Path(shell).name
        if name == "zsh":
            script = f"{cmd} || {{ echo; read -r '?Exited with error. Press Enter...'; }}"
        else:
            script = f"{cmd} || {{ echo; printf 'Exited with error. Press Enter...'; read -r _; }}"
        return [shell, "-i", "-c", script]
    return [*self_command(provider), *app_args]


def _child_env(bg: str, provider: Provider | None = None) -> list[str]:
    env = dict(os.environ)
    env.pop("TMUX", None)
    env.pop((get_provider() if provider is None else provider).tmux.in_tmux_env, None)
    env["TERM"] = "xterm-256color"
    env.setdefault("COLORTERM", "truecolor")
    if Path("/data/data/com.termux").exists():
        env.setdefault("TERMUX_VERSION", "1")
    if bg.lower() in ("#fff", "#ffffff", "white"):
        env.setdefault("COLORFGBG", "0;15")
    return [f"{k}={v}" for k, v in env.items()]


def launch_gtk_host(
    app_args: Sequence[str] = (),
    title: str | None = None,
    font: str | None = None,
    bg: str | None = None,
    fg: str | None = None,
    icon: str | None = None,
    wm_class: str | None = None,
    provider: Provider | None = None,
) -> int:
    """Open a GTK3 + VTE 2.91 window running ``desk-agy`` with native touch scrolling."""
    provider = get_provider() if provider is None else provider
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("Vte", "2.91")
        from gi.repository import Gdk, GLib, Gtk, Pango, Vte
    except (ImportError, ValueError) as exc:
        raise RuntimeError(f"GTK3/VTE host requires PyGObject (Gtk 3.0 + Vte 2.91): {exc}") from exc

    ok, _ = Gtk.init_check([])
    if not ok:
        raise RuntimeError("cannot open X11/Wayland display for GTK host")

    resolved_title = title or provider.window_title
    resolved_bg = bg or DEFAULT_BG
    resolved_fg = fg or DEFAULT_FG
    resolved_icon = icon or provider.icon_name
    resolved_wm = wm_class or provider.wm_class
    resolved_font = font or read_terminalrc_font() or DEFAULT_FONT

    window = Gtk.Window(title=resolved_title)
    window.set_default_size(1280, 760)
    window.set_icon_name(resolved_icon)
    try:
        window.set_wmclass(resolved_wm, resolved_wm)
    except Exception:
        pass

    terminal = Vte.Terminal()
    terminal.set_scrollback_lines(0)
    terminal.set_audible_bell(False)
    terminal.set_font(Pango.FontDescription.from_string(resolved_font))

    fg_rgba = Gdk.RGBA()
    bg_rgba = Gdk.RGBA()
    if fg_rgba.parse(resolved_fg) and bg_rgba.parse(resolved_bg):
        terminal.set_colors(fg_rgba, bg_rgba, None)

    window.add(terminal)
    window.add_events(Gdk.EventMask.TOUCH_MASK)
    terminal.add_events(Gdk.EventMask.TOUCH_MASK)

    controller = TouchScrollController()
    inertia_id: list[int | None] = [None]
    last_inertia_t = [0.0]
    is_fullscreen = [False]

    def stop_inertia() -> None:
        if inertia_id[0] is not None:
            GLib.source_remove(inertia_id[0])
            inertia_id[0] = None

    debug_touch = os.environ.get("CLI_AGENT_DESK_DEBUG_TOUCH") == "1"
    debug_log_path = provider.state_dir / "touch.log"

    def log_touch(msg: str) -> None:
        if not debug_touch:
            return
        try:
            debug_log_path.parent.mkdir(parents=True, exist_ok=True)
            with debug_log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.monotonic():.3f} {msg}\n")
        except OSError:
            pass

    def feed_chunks(chunks: list[bytes]) -> None:
        for chunk in chunks:
            terminal.feed_child(chunk)

    def on_inertia_tick() -> bool:
        now = time.monotonic()
        dt = now - last_inertia_t[0]
        last_inertia_t[0] = now
        chunks, keep_going = controller.tick_inertia(dt, float(terminal.get_char_height()))
        feed_chunks(chunks)
        if not keep_going:
            inertia_id[0] = None
        return keep_going

    def start_inertia_if_needed(start: bool, now: float) -> None:
        if not start:
            return
        stop_inertia()
        last_inertia_t[0] = now
        inertia_id[0] = GLib.timeout_add(_INERTIA_TICK_MS, on_inertia_tick)

    def term_metrics() -> tuple[float, float, int, int, float, float]:
        pad = terminal.get_style_context().get_padding(Gtk.StateFlags.NORMAL)
        return (
            float(terminal.get_char_width()),
            float(terminal.get_char_height()),
            int(terminal.get_column_count()),
            int(terminal.get_row_count()),
            float(pad.left),
            float(pad.top),
        )

    def is_touchscreen_event(event: object) -> bool:
        dev = event.get_source_device() if hasattr(event, "get_source_device") else None  # type: ignore[attr-defined]
        return dev is not None and dev.get_source() == Gdk.InputSource.TOUCHSCREEN

    def on_touch(_widget: object, event: object) -> bool:
        etype = event.type  # type: ignore[attr-defined]
        seq = event.get_event_sequence() if hasattr(event, "get_event_sequence") else None  # type: ignore[attr-defined]
        seq_key = touch_sequence_key(seq)
        now = time.monotonic()
        x = float(event.x)  # type: ignore[attr-defined]
        y = float(event.y)  # type: ignore[attr-defined]

        if etype == Gdk.EventType.TOUCH_BEGIN:
            stop_inertia()
            chunks = controller.on_begin(seq_key, x, y, now)
            log_touch(f"TOUCH_BEGIN seq={seq_key} ({x:.1f},{y:.1f}) -> {chunks!r}")
            feed_chunks(chunks)
            return True
        if etype == Gdk.EventType.TOUCH_UPDATE:
            cw, ch, cols, rows, pl, pt = term_metrics()
            chunks = controller.on_update(seq_key, x, y, now, cw, ch, cols, rows, pl, pt)
            if chunks:
                log_touch(f"TOUCH_UPDATE seq={seq_key} ({x:.1f},{y:.1f}) -> {chunks!r}")
            feed_chunks(chunks)
            return True
        if etype == Gdk.EventType.TOUCH_END:
            cw, ch, cols, rows, pl, pt = term_metrics()
            chunks, start_inertia = controller.on_end(seq_key, x, y, now, cw, ch, cols, rows, pl, pt)
            log_touch(f"TOUCH_END seq={seq_key} ({x:.1f},{y:.1f}) inertia={start_inertia} -> {chunks!r}")
            feed_chunks(chunks)
            start_inertia_if_needed(start_inertia, now)
            return True
        if etype == Gdk.EventType.TOUCH_CANCEL:
            cw, ch, cols, rows, pl, pt = term_metrics()
            chunks = controller.on_cancel(seq_key, cw, ch, cols, rows, pl, pt)
            log_touch(f"TOUCH_CANCEL seq={seq_key} -> {chunks!r}")
            feed_chunks(chunks)
            return True
        return False

    def on_button_press(_widget: object, event: object) -> bool:
        if getattr(event, "button", None) != 1 or not is_touchscreen_event(event):
            return False
        now = time.monotonic()
        stop_inertia()
        chunks = controller.on_begin("touch-ptr", float(event.x), float(event.y), now)  # type: ignore[attr-defined]
        log_touch(f"TS_PRESS ({event.x:.1f},{event.y:.1f}) -> {chunks!r}")  # type: ignore[attr-defined]
        feed_chunks(chunks)
        return True

    def on_motion_notify(_widget: object, event: object) -> bool:
        if controller.active_seq != "touch-ptr" or not is_touchscreen_event(event):
            return False
        now = time.monotonic()
        cw, ch, cols, rows, pl, pt = term_metrics()
        chunks = controller.on_update(
            "touch-ptr", float(event.x), float(event.y), now, cw, ch, cols, rows, pl, pt,  # type: ignore[attr-defined]
        )
        if chunks:
            log_touch(f"TS_MOTION ({event.x:.1f},{event.y:.1f}) -> {chunks!r}")  # type: ignore[attr-defined]
        feed_chunks(chunks)
        return True

    def on_button_release(_widget: object, event: object) -> bool:
        if getattr(event, "button", None) != 1 or controller.active_seq != "touch-ptr":
            return False
        if not is_touchscreen_event(event):
            return False
        now = time.monotonic()
        cw, ch, cols, rows, pl, pt = term_metrics()
        chunks, start_inertia = controller.on_end(
            "touch-ptr", float(event.x), float(event.y), now, cw, ch, cols, rows, pl, pt,  # type: ignore[attr-defined]
        )
        log_touch(f"TS_RELEASE ({event.x:.1f},{event.y:.1f}) inertia={start_inertia} -> {chunks!r}")  # type: ignore[attr-defined]
        feed_chunks(chunks)
        start_inertia_if_needed(start_inertia, now)
        return True

    def on_key_press(_widget: object, event: object) -> bool:
        state = event.state  # type: ignore[attr-defined]
        keyval = event.keyval  # type: ignore[attr-defined]
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)

        if ctrl and shift and keyval in (Gdk.KEY_C, Gdk.KEY_c):
            terminal.copy_clipboard_format(Vte.Format.TEXT)
            return True
        if ctrl and shift and keyval in (Gdk.KEY_V, Gdk.KEY_v):
            terminal.paste_clipboard()
            return True
        if ctrl and keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            terminal.set_font_scale(min(3.0, terminal.get_font_scale() + 0.1))
            return True
        if ctrl and keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            terminal.set_font_scale(max(0.5, terminal.get_font_scale() - 0.1))
            return True
        if ctrl and keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
            terminal.set_font_scale(1.0)
            return True
        if keyval == Gdk.KEY_F11:
            if is_fullscreen[0]:
                window.unfullscreen()
            else:
                window.fullscreen()
            is_fullscreen[0] = not is_fullscreen[0]
            return True
        return False

    exit_code = [0]

    def on_child_exited(_term: object, status: int) -> None:
        exit_code[0] = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status
        stop_inertia()
        window.destroy()

    def on_destroy(*_args: object) -> None:
        stop_inertia()
        Gtk.main_quit()

    def on_spawned(_term: object, pid: int, error: object, *_user: object) -> None:
        if error is not None or pid < 0:
            if error is not None:
                print(f"{provider.bin_name}: failed to spawn terminal child: {error}", file=sys.stderr)
            exit_code[0] = 1
            window.destroy()

    terminal.connect("touch-event", on_touch)
    terminal.connect("button-press-event", on_button_press)
    terminal.connect("motion-notify-event", on_motion_notify)
    terminal.connect("button-release-event", on_button_release)
    terminal.connect("key-press-event", on_key_press)
    terminal.connect("child-exited", on_child_exited)
    window.connect("destroy", on_destroy)

    _spawn_terminal(
        terminal,
        os.getcwd(),
        build_child_argv(app_args, provider),
        _child_env(resolved_bg, provider),
        on_spawned,
        Vte,
        GLib,
    )

    window.show_all()
    terminal.grab_focus()
    Gtk.main()
    return exit_code[0]


def _spawn_terminal(
    terminal: object,
    cwd: str,
    argv: list[str],
    envv: list[str] | None,
    callback: object,
    vte_mod: object,
    glib_mod: object,
) -> None:
    """Invoke ``Vte.Terminal.spawn_async`` across GI typelib variants (with or without ``child_setup_data``)."""
    try:
        terminal.spawn_async(  # type: ignore[attr-defined]
            vte_mod.PtyFlags.DEFAULT,  # type: ignore[attr-defined]
            cwd,
            argv,
            envv,
            glib_mod.SpawnFlags.SEARCH_PATH,  # type: ignore[attr-defined]
            None,   # child_setup
            None,   # child_setup_data
            -1,     # timeout
            None,   # cancellable
            callback,
            None,   # user_data
        )
    except TypeError:
        terminal.spawn_async(  # type: ignore[attr-defined]
            vte_mod.PtyFlags.DEFAULT,  # type: ignore[attr-defined]
            cwd,
            argv,
            envv,
            glib_mod.SpawnFlags.SEARCH_PATH,  # type: ignore[attr-defined]
            None,   # child_setup
            -1,     # timeout
            None,   # cancellable
            callback,
            None,   # user_data
        )
