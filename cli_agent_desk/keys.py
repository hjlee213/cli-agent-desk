"""Terminal input decoding: key names, arrows and SGR (1006) mouse reports."""

from __future__ import annotations

import re
from dataclasses import dataclass

MOUSE_ON = "\x1b[?1000h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1000l"

WHEEL_UP = 64
WHEEL_DOWN = 65
DOUBLE_CLICK_SECONDS = 0.45
VIEW_DELAY_SECONDS = 0.2  # a viewer desk waits this long for a second click before showing a transcript

ESC_SEQUENCES = {
    "\x1b[A": "up",
    "\x1b[B": "down",
    "\x1b[C": "right",
    "\x1b[D": "left",
    "\x1bOA": "up",
    "\x1bOB": "down",
    "\x1bOC": "right",
    "\x1bOD": "left",
    "\x1bOP": "f1",
    "\x1bOQ": "f2",
    "\x1bOR": "f3",
    "\x1bOS": "f4",
}
# Function keys sent as CSI "~" sequences are longer than three characters.
LONG_SEQUENCES = {
    "\x1b[11~": "f1",
    "\x1b[12~": "f2",
    "\x1b[13~": "f3",
    "\x1b[14~": "f4",
}
# Alt+digit arrives as ESC followed by the digit.
ALT_KEYS = {"0": "alt_0", "1": "alt_1", "2": "alt_2"}

_SGR_MOUSE_RE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_SGR_MOUSE_PARTIAL_RE = re.compile(r"\x1b\[<[\d;]*")
_CSI_PARTIAL_RE = re.compile(r"\x1b\[[\d;]*|\x1bO")
_MODIFIER_BITS = 4 | 8 | 16 | 32  # shift, meta, ctrl, motion


@dataclass(frozen=True)
class MouseEvent:
    """One SGR mouse report. ``col`` and ``row`` are 1-based, as sent by the terminal."""

    button: int
    col: int
    row: int
    pressed: bool  # True for "M" (press / wheel), False for "m" (release)

    @property
    def core(self) -> int:
        return self.button & ~_MODIFIER_BITS

    @property
    def is_wheel_up(self) -> bool:
        return self.core == WHEEL_UP

    @property
    def is_wheel_down(self) -> bool:
        return self.core == WHEEL_DOWN

    @property
    def is_left_press(self) -> bool:
        return self.pressed and self.core == 0 and not self.button & 32


def tokenize_keys(text: str) -> list[str | MouseEvent]:
    """Split decoded terminal input into key names, single characters and mouse events."""
    keys: list[str | MouseEvent] = []
    i = 0
    while i < len(text):
        if text[i] != "\x1b":
            keys.append(text[i])
            i += 1
            continue
        mouse = _SGR_MOUSE_RE.match(text, i)
        if mouse:
            keys.append(MouseEvent(int(mouse[1]), int(mouse[2]), int(mouse[3]), mouse[4] == "M"))
            i = mouse.end()
            continue
        long_match = next(((seq, name) for seq, name in LONG_SEQUENCES.items() if text.startswith(seq, i)), None)
        if long_match is not None:
            keys.append(long_match[1])
            i += len(long_match[0])
            continue
        sequence = text[i:i + 3]
        if sequence in ESC_SEQUENCES:
            keys.append(ESC_SEQUENCES[sequence])
            i += 3
        elif text[i + 1:i + 2] in ALT_KEYS:
            keys.append(ALT_KEYS[text[i + 1]])
            i += 2
        elif text[i + 1:i + 2] in ("[", "O") and i + 2 < len(text):
            # Unknown CSI/SS3 sequence: swallow it through its final byte.
            j = i + 2
            while j < len(text) and not ("@" <= text[j] <= "~"):
                j += 1
            i = j + 1
        else:
            keys.append("esc")
            i += 1
    return keys


def incomplete_tail(text: str) -> int:
    """Index where a half-received escape sequence starts (``len(text)`` when there is none).

    Only mouse reports and CSI/SS3 introducers are held back: a lone ESC is a
    real Escape key press and must not wait for more input.
    """
    start = text.rfind("\x1b")
    if start < 0:
        return len(text)
    tail = text[start:]
    if _CSI_PARTIAL_RE.fullmatch(tail) or _SGR_MOUSE_PARTIAL_RE.fullmatch(tail):
        return start
    return len(text)
