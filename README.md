# agy-tui

A zero-dependency Python 3 TUI launcher and live context monitor for **Google Antigravity CLI (`agy`)**, modeled after Antigravity Desktop's three-pane layout.

Designed for terminal and tablet/desktop environments (including Termux + X11 / XFCE), `agy-tui` gives you a single-window workspace with a conversation & workspace browser on the left, a live `agy` session in the center, and an auto-refreshing 15-second context usage monitor on the right.

## Features

- **Three-Pane `tmux` Workspace (Default)**
  - **Left Pane**: Workspace/project dropdown filter, `+ New Conversation` action, search (`/`), and saved conversations read safely (read-only) from `~/.gemini/antigravity-cli/conversation_summaries.db`.
  - **Center Pane**: Live `agy` / `agy -r <conversation-id>` session. Selecting a conversation on the left respawns the center pane cleanly and moves focus straight to `agy`.
  - **Right Pane**: Context Monitor polling `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl` every **15 seconds** (and immediately on session switch) to display model name, run status, context usage bar (`input_tokens + cache_read_tokens` vs. estimated context window), token breakdown, step count, and optional quota info from `~/.cache/ai-usage/agy.json`.
  - **Isolated Socket**: Runs on a dedicated tmux socket (`tmux -L agy-tui`, session `agy-desktop`) without modifying `~/.tmux.conf` or interfering with other tmux sessions.
- **Standalone Fallback (`--standalone`)**
  - Runs as a single-process 3-column TUI when `tmux` is unavailable, the terminal is narrower than 70 columns, or `--standalone` is passed.
  - Shows a scrollable transcript preview in the center pane, launching `agy` inline (`Enter`) or in a detached `xfce4-terminal` window (`o`).
- **Mouse & Tablet-Friendly Controls**
  - SGR mouse tracking (`m` to toggle on/off): click panes to focus, click `Workspace: ... [▼]` for the dropdown, single-click to select, double-click (or `Enter`) to switch/launch, mouse wheel to scroll, and click `[Refresh]` or `[«]` / `[»]` collapse buttons.
- **Collapsible Side Panes & Zen Mode**
  - Collapse/expand the Left (`F2` / `Alt+1` / `[«]`), Right (`F3` / `Alt+2` / `[»]`), or both sidebars (`F4` / `Alt+0`) to give the center `agy` pane full width.
  - In `tmux` mode, collapsed panes stay alive in the background (`break-pane` / `join-pane`) and a clickable bottom status bar (`◀ Sidebar` / `Context ▶`) appears only while a side pane is hidden.
- **Persistent Pane Widths**
  - Resize side panes by dragging tmux pane borders with the mouse or pressing `[` / `]` (`=` resets to default `26% / 48% / 26%`).
  - Widths are saved atomically to `~/.cache/agy-tui/layout.json` and restored on the next launch.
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
agy-tui --standalone            Run the single-process 3-column TUI
agy-tui --once                  Render one static frame to stdout and exit
agy-tui --interval 15           Auto-refresh interval in seconds (default: 15)
agy-tui --layout-file PATH      Custom path for saved pane widths
agy-tui --state-file PATH       Custom path for active-conversation sync JSON
agy-tui --version               Print version and exit
```

### Controls

| Action | Keyboard | Mouse |
|---|---|---|
| Select conversation | `↑` / `↓`, `j` / `k` | Click item / Wheel scroll |
| Launch / switch session | `Enter` | Double-click item (single-click `+ New Conversation`) |
| Start new conversation | `n` | Click `+ New Conversation` |
| Workspace dropdown | `w` (or `←` / `→`, `p` to cycle) | Click `Workspace: ... [▼]` |
| Search conversations | `/` (`Esc` to clear) | — |
| Refresh now | `r` | Click `[r]` / header |
| Resize pane widths | `[` / `]` (`=` to reset) | Drag `tmux` pane border |
| Collapse / expand Left | `F2` / `Alt+1` | Click `[«]` / `◀ Sidebar` |
| Collapse / expand Right | `F3` / `Alt+2` | Click `[»]` / `Context ▶` |
| Zen mode (both sides) | `F4` / `Alt+0` | — |
| Toggle SGR mouse | `m` | — |
| Quit pane / TUI | `q` | — |

## Testing

Run the full `unittest` suite (including real isolated-socket `tmux` integration tests when `tmux` is installed):

```bash
python3 -m unittest discover -s tests -v
```
