# agy-tui

A zero-dependency Python 3 TUI launcher and live context monitor for **Google Antigravity CLI (`agy`)**, modeled after Antigravity Desktop's three-pane layout.

Designed for terminal and tablet/desktop environments (including Termux + X11 / XFCE), `agy-tui` gives you a single-window workspace with a conversation & workspace browser on the left, a live `agy` session in the center, and an auto-refreshing 15-second context usage monitor on the right.

## Features

- **Three-Pane `tmux` Workspace (Default)**
  - **Left Pane**: Workspace/project dropdown filter, `+ New Conversation` action, search (`/`), and saved conversations read safely (read-only) from `~/.gemini/antigravity-cli/conversation_summaries.db`.
  - **Center Pane**: Live `agy` / `agy -r <conversation-id>` session. Selecting a conversation on the left moves its session into the center pane and moves focus straight to `agy`.
  - **Pinned Composer (`F5` / `Alt+4`)**: a 5-row multiline prompt box stays at the bottom of the center column, so it is still there when you scroll the `agy` conversation up. Type a prompt and press `Enter` to paste it into the live center session (`Alt+Enter` or `Ctrl+J` adds a line, `↑`/`↓` recall earlier prompts, `Ctrl+G` jumps to `agy`). The prompt goes through its own tmux paste buffer (`agy-composer`), so your own tmux buffers are never touched. Text is kept if a send fails. `F5` hides it and shows it again; while hidden it keeps running.
  - **Switching keeps sessions alive**: the conversation you leave keeps running `agy` in a hidden background window, and up to **8** other conversations stay alive this way. Switching back resumes that same live pane with its scrollback, rather than starting `agy` again. When more than 8 are parked, the least recently used are closed, and conversations `agy` is not running are closed first.
  - **Right Pane**: Context Monitor polling `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl` every **15 seconds** (and immediately on session switch) to display model name, run status, context usage bar (`input_tokens + cache_read_tokens` vs. estimated context window), token breakdown, step count, and optional quota info from `~/.cache/ai-usage/agy.json`.
  - **Isolated Socket**: Runs on a dedicated tmux socket (`tmux -L agy-tui`, session `agy-desktop`) without modifying `~/.tmux.conf` or interfering with other tmux sessions.
- **Standalone Fallback (`--standalone`)**
  - Runs as a single-process 3-column TUI when `tmux` is unavailable, the terminal is narrower than 70 columns, or `--standalone` is passed.
  - Shows a scrollable transcript preview in the center pane, launching `agy` inline (`Enter`) or in a detached `xfce4-terminal` window (`o`).
  - Default side widths are **`28% / 44% / 28%`** (left / centre / right). The `tmux` workspace uses **`26% / 48% / 26%`** instead.
- **Mouse & Tablet-Friendly Controls**
  - SGR mouse tracking (`m` to toggle on/off): click panes to focus, click `Workspace: ... [▼]` for the dropdown, single-click to select, double-click (or `Enter`) to switch/launch, mouse wheel to scroll, and click `[Refresh]` or `[«]` / `[»]` collapse buttons.
  - **Center Pane Selection, Clipboard & Touch Scroll (`tmux` 3.6+)**: Dragging in the center pane keeps the block selection highlighted on release and copies straight to the system clipboard (`xclip` / `xsel` / `wl-copy` / `pbcopy` / `termux-clipboard-set`). An overlay auto-hide scrollbar (`width=2`) appears on the center pane's right edge for touch dragging, `F6` / `Alt+3` toggles single-finger drag between **Select** and **Scroll** modes, and Termux:X11 2-finger vertical slides scroll 3 lines per wheel step.
  - **Touch-Native GTK3+VTE Host (`--gtk`)**: When `PyGObject` (`Gtk 3.0` + `Vte 2.91`) is available, `agy-tui --gtk` (used automatically by the desktop launcher) hosts `Vte.Terminal` without `GtkScrolledWindow` so single-finger vertical slides scroll smoothly with kinetic inertia anywhere in the workspace, horizontal slides drag pane borders, and taps click—while physical mouse drag-to-select & copy works simultaneously without switching modes.
- **Collapsible Side Panes & Zen Mode**
  - Collapse/expand the Left (`F2` / `Alt+1` / `[«]`), Right (`F3` / `Alt+2` / `[»]`), or both sidebars (`F4` / `Alt+0`) to give the center `agy` pane full width.
  - In `tmux` mode, collapsed panes stay alive in the background (`break-pane` / `join-pane`) and a clickable bottom status bar (`◀ Sidebar` / `Context ▶`) appears only while a side pane is hidden.
- **Persistent Pane Widths**
  - Resize side panes by dragging tmux pane borders with the mouse or pressing `[` / `]` (`=` resets to the defaults: `26% / 48% / 26%` in tmux, `28% / 44% / 28%` standalone).
  - Widths are saved atomically to `~/.cache/agy-tui/layout.json` and restored on the next launch.
- **Workspace Management**
  - Add any folder as a workspace from the dropdown (type a path with `Tab` completion), remove folders you added, and hide workspaces you do not need. Hidden workspaces stay out of the list and the `←` / `→` cycle until you unhide them.
  - Added and hidden workspaces are saved atomically to `~/.config/agy-tui/workspaces.json` (or `$XDG_CONFIG_HOME/agy-tui/workspaces.json`) and shared by every pane.
- **CJK / Korean Alignment & Light/Dark Theme Safe**
  - Uses `unicodedata.east_asian_width` for box alignment with Korean/CJK titles and standard 16-color ANSI codes + reverse-video highlights.

## Requirements

- **Python** `>= 3.10` (pure standard library; zero `pip` packages required)
- **`agy`** CLI available in `PATH`
- **`tmux`** (optional, recommended for single-window 3-pane mode; falls back to `--standalone` if omitted)

## Installation

```bash
git clone https://github.com/hjlee213/agy-tui.git
cd agy-tui
chmod +x bin/agy-tui
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/agy-tui" ~/.local/bin/agy-tui
```

Make sure `~/.local/bin` is in your `PATH`, then run:

```bash
agy-tui
```

*(Note: `bin/agy-tui` uses Termux's `#!/data/data/com.termux/files/usr/bin/python3` shebang by default. On standard Linux/macOS, either run `python3 -m agy_tui` from the repo or change line 1 of `bin/agy-tui` to `#!/usr/bin/env python3`.)*

An SVG icon is also included at `assets/agy-tui.svg` if you want to create a desktop shortcut or dock launcher.

## Usage & CLI Flags

```text
agy-tui                         Launch or re-attach to the 3-pane tmux workspace
agy-tui --gtk                   Launch inside a touch-native GTK3+VTE window (requires PyGObject)
agy-tui --kill                  Shut down the running tmux workspace and all its panes
agy-tui --restart               Shut down any running tmux workspace and launch a fresh one
agy-tui --standalone            Run the single-process 3-column TUI
agy-tui --once                  Render one static frame to stdout and exit
agy-tui --interval 15           Auto-refresh interval in seconds (default: 15)
agy-tui --layout-file PATH      Custom path for saved pane widths
agy-tui --state-file PATH       Custom path for active-conversation sync JSON
agy-tui --workspaces-file PATH  Custom path for saved added/hidden workspaces JSON
                                (default: ~/.config/agy-tui/workspaces.json)
agy-tui --version               Print version and exit
```

### Workspace Management

Open the dropdown with `w` (or click `Workspace: ... [▼]`). Inside it:

| Key | What it does |
|---|---|
| `a`, or `+ Add workspace…` | Type a folder path and press `Enter` to add it. `Tab` completes directory names (several matches show their names; `Esc` goes back). Adding switches to that workspace, and `n` starts a session there. |
| `d` / `x` | Forget a folder you added. If conversations or `~/Project` still provide it, it stays listed, so press `h` to hide it. |
| `h` | Hide the highlighted workspace. `ALL` cannot be hidden. If the active workspace is hidden, the view falls back to `ALL`. |
| `H`, or `Hidden (N)…` | Show the hidden workspaces. `Enter` or `h` unhides one; `d` removes a hidden folder you added; `Esc` goes back. |

The path box keeps your text when a path is missing or not a directory, so you can fix it and press `Enter` again.

### Controls

| Action | Keyboard | Mouse |
|---|---|---|
| Select conversation | `↑` / `↓`, `j` / `k` | Click item / Wheel scroll |
| Launch / switch session | `Enter` | Double-click item (single-click `+ New Conversation`) |
| Start new conversation | `n` | Click `+ New Conversation` |
| Workspace dropdown | `w` (or `←` / `→`, `p` to cycle) | Click `Workspace: ... [▼]` |
| Add / remove / hide workspace | `w`, then `a` / `d` / `h` (see [Workspace Management](#workspace-management)) | Click `+ Add workspace…` / click a row |
| Show hidden workspaces | `w`, then `H` | Click `Hidden (N)…` |
| Search conversations | `/` (`Esc` to clear) | — |
| Refresh now | `r` | Click `[r]` / header |
| Resize pane widths | `[` / `]` (`=` to reset) | Drag `tmux` pane border |
| Collapse / expand Left | `F2` / `Alt+1` | Click `[«]` / `◀ Sidebar` |
| Collapse / expand Right | `F3` / `Alt+2` | Click `[»]` / `Context ▶` |
| Zen mode (both sides) | `F4` / `Alt+0` | — |
| Show / hide the pinned Composer | `F5` / `Alt+4` | — |
| Send prompt from Composer to `agy` | `Enter` (in the Composer) | — |
| New line in Composer | `Alt+Enter` / `Ctrl+J` (`Shift+Enter` where the terminal sends it) | Wheel moves the cursor |
| Recall earlier prompts in Composer | `↑` / `↓` | — |
| Clear Composer text | `Ctrl+C` (or `Ctrl+U`) | — |
| Jump from Composer to `agy` | `Ctrl+G` | — |
| Toggle touch drag mode (Select / Scroll) | `F6` / `Alt+3` | — |
| Center scroll & copy | `Enter` / `y` / `Esc` (in copy-mode) | Drag / Wheel / Right-edge scrollbar slider |
| Toggle SGR mouse | `m` | — |
| Quit pane / TUI | `q` | — |

## Testing

Run the full `unittest` suite (including real isolated-socket `tmux` integration tests when `tmux` is installed):

```bash
python3 -m unittest discover -s tests -v
```
