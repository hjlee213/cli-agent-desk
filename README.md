<p align="right"><b>English</b> | <a href="README.ko.md">한국어</a></p>

<div align="center">

# cli-agent-desk

**A zero-dependency Python 3 three-pane TUI desk for AI agent CLIs.**<br>
Conversations on the left, your live CLI session in the centre, and a context & quota monitor on the right.<br>
Built for headless servers, SSH, Linux desktops, and Termux.

`Python 3.10+` · `Zero dependencies` · `tmux / standalone / GTK3` · `MIT`

[Features](#features) · [Screenshots & Demo](#screenshots--demo) · [Installation](#installation) · [Using desk-agy](#using-desk-agy) · [Controls](#controls) · [Quota](#quota)

</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-claude-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-claude-light.png">
    <img alt="desk-claude three-pane workspace" src="docs/screenshots/desk-claude-dark.png" width="100%">
  </picture>
  <br>
  <sub><code>desk-claude</code> — three-pane workspace for Claude Code (automatically adapts to your GitHub light/dark theme)</sub>
</p>

Two providers ship out of the box, each launched with its own command:

- **`desk-claude`** — **Claude Code (`claude`)**
- **`desk-agy`** — **Google Antigravity CLI (`agy`)** ([details](#using-desk-agy))

`cli-agent-desk --provider claude|agy` is the provider-neutral entry point that both wrappers invoke. Both workspaces can run side by side on separate tmux sockets, sessions, and caches.

---

## Screenshots & Demo

### Interactive workflow (workspace filter, collapse & Zen mode)

Click `[▼]` or press `w` to filter by workspace, collapse either side pane with `[«]` / `[»]` (`F2` / `F3`), enter full-width Zen mode (`F4`), and restore panes independently without interrupting the running agent.

<p align="center">
  <img alt="desk-claude interactive demo" src="docs/screenshots/desk-claude-demo-dark.gif" width="100%">
</p>

<details>
<summary><b>See <code>desk-agy</code> interactive demo (GIF)</b></summary>
<p align="center">
  <img alt="desk-agy interactive demo" src="docs/screenshots/desk-agy-demo-dark.gif" width="100%">
</p>
</details>

### Google Antigravity CLI (`desk-agy`)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-agy-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-agy-light.png">
    <img alt="desk-agy three-pane workspace" src="docs/screenshots/desk-agy-dark.png" width="100%">
  </picture>
</p>

### Workspace selector (`w` / click `[▼]`)

<table>
  <tr>
    <td align="center" width="50%">
      <img alt="desk-claude workspace selector" src="docs/screenshots/desk-claude-workspace-dark.png" width="100%">
      <br><sub><code>desk-claude</code> workspace menu</sub>
    </td>
    <td align="center" width="50%">
      <img alt="desk-agy workspace selector" src="docs/screenshots/desk-agy-workspace-dark.png" width="100%">
      <br><sub><code>desk-agy</code> workspace menu</sub>
    </td>
  </tr>
</table>

---

## Features

### Three-pane `tmux` workspace (default)
Runs on a dedicated private tmux server (`tmux -L cli-agent-desk-claude`, session `claude-desk`) without modifying `~/.tmux.conf`.

- **Left pane (Conversations)**: lists sessions with workspace filter (`w`), incremental search (`/`), and `+ New Conversation`. Each entry shows its status marker, title, and muted age + workspace name. The conversation currently open in the centre is highlighted in bold provider accent regardless of cursor focus. When the list reorders, the cursor follows its conversation (and moves from `+ New Conversation` to the new session once it appears).
- **Centre pane (Live CLI)**: runs the real CLI directly — `claude --session-id <uuid>` for new sessions and `claude --resume <id>` for existing ones — using the agent's own native composer.
- **Right pane (Context Monitor)**: displays model, run status, context usage bar, token breakdown, step count, last turn time, and 5h/weekly quota. Refreshes automatically on `--interval` (default 60s), on active conversation switch, and immediately (up to once per second) whenever a live session's run state changes.

#### Live session status markers

| Marker | State | Meaning |
|---|---|---|
| Green `●` | **Running** | Agent is actively working |
| Amber `◆` | **Waiting** | Waiting on user input or permission approval (Claude only; detail shown in Right pane) |
| Gray `●` | **Idle** | Process is parked alive in a hidden tmux window |
| Dim `○` | **Closed** | Historical conversation; reopens seamlessly via `--resume` |

- **Smart idle session reclaim**: switching conversations keeps the previous session running in a hidden window. Parked idle sessions close after **5 minutes** (`--idle-ttl`), with at most **4** idle sessions parked (`--idle-cap`, oldest first). Sessions that are busy, waiting on you, or own a child process (background jobs, stdio MCP servers) are never closed and do not count toward the cap.

### Ergonomics & Portability
- **Collapse, Zen mode & custom widths**: toggle the left pane (`F2` / `[«]`), right pane (`F3` / `[»]`), or both (`F4`) while hidden panes keep running. Resize with `[` / `]` and reset with `=` (default 26% / 48% / 26%); widths persist atomically in `layout.json`.
- **Workspace management**: add arbitrary folders by path (`Tab` completion), forget added folders, or hide noisy workspaces; saved atomically in `workspaces.json` and shared across panes.
- **Mouse, touch & clipboard**: `m` toggles SGR mouse reporting. Click to focus/select, double-click to switch, click `[▼]` for workspaces, wheel to scroll. Dragging in tmux copies on release (`xclip`, `xsel`, `wl-copy`, `pbcopy`, or `termux-clipboard-set`). `F6` / `Alt+3` toggles one-finger drag between Select and Scroll (auto-hide scrollbar requires tmux 3.6+).
- **Standalone fallback (`--standalone`)**: single-process TUI with transcript preview when tmux is unavailable, terminal width is under 70 columns, or stdin is not a TTY. `Enter` launches inline; `o` opens a detached `xfce4-terminal`.
- **Optional `--gtk` touch host**: `Vte.Terminal` window with inertial vertical scrolling, horizontal pane-border dragging, tap-to-click, and mouse drag-to-select.
- **CJK-safe & theme-safe**: column widths use `unicodedata.east_asian_width`, and chrome colours use standard 16-colour SGR + legible 256-colour accents so both light and dark terminal themes stay readable.
- **Per-provider identity**: each provider ships its own accent colour (Claude orange, Antigravity blue) and block mascot in the Right pane.

---

## Requirements

- **Python** 3.10+ (standard library only; tested on 3.14)
- **`claude`** and/or **`agy`** in `PATH`
- **`tmux`** (recommended; tested with 3.8). Without tmux, falls back to `--standalone`. Before tmux 3.2, tmux keeps its own clipboard handling because `copy-command` is unavailable.
- **`--gtk` only**: PyGObject (`Gtk 3.0`, `Gdk 3.0`, `Vte 2.91`) on an X11 or Wayland display
- **Optional**: `xclip` / `xsel` / `wl-copy` / `pbcopy` / `termux-clipboard-set` for clipboard copy; `xfce4-terminal` with `$DISPLAY` for `o`

---

## Installation

```bash
git clone https://github.com/hjlee213/cli-agent-desk.git
cd cli-agent-desk
chmod +x bin/desk-claude bin/desk-agy
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/desk-claude" ~/.local/bin/desk-claude
ln -sfn "$(pwd)/bin/desk-agy"    ~/.local/bin/desk-agy
```

Ensure `~/.local/bin` is in your `PATH`, then run `desk-claude` or `desk-agy`. You can also invoke `python3 -m cli_agent_desk --provider claude|agy` directly from the checkout.

### Termux (Android)

Android has no `/usr/bin/env`; Termux resolves it only while `termux-exec` is loaded (which may not be active inside an X11 desktop launcher). Install thin wrappers instead of symlinks:

```bash
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-claude" > ~/.local/bin/desk-claude
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-agy"    > ~/.local/bin/desk-agy
chmod +x ~/.local/bin/desk-claude ~/.local/bin/desk-agy
```

### Desktop entry & launcher icons (Linux / Termux X11)

Install the SVG icons so `--gtk` windows and docks pick them up by icon name:

```bash
mkdir -p ~/.local/share/icons
cp assets/desk-claude.svg assets/desk-agy.svg ~/.local/share/icons/
```

Example `~/.local/share/applications/desk-claude.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=Claude Desk
Exec=/home/you/.local/bin/desk-claude --gtk --title "Claude Desk" --wm-class desk-claude
Icon=desk-claude
```

---

## Using desk-agy

`bin/desk-agy` wraps the same codebase with `--provider agy` for **Google Antigravity CLI (`agy`)**.

- **Isolated workspace**: uses its own tmux socket (`cli-agent-desk-agy`), session (`agy-desk`), cache, and config directories so it runs cleanly alongside `desk-claude`. `desk-agy --kill` stops only the agy workspace.
- **Read-only data**: reads `~/.gemini/antigravity-cli` (conversation summaries and `brain/`) and `~/.cache/ai-usage/agy.json` (see [Quota](#quota)).
- **Run states**: because `agy` does not write a waiting state to disk, `desk-agy` displays three states — running (green `●`), open idle (gray `●`), and closed (dim `○`). The amber `◆` marker is Claude-only.
- **Keep the prompt pinned at the bottom**: by default `agy` renders inline, so scrolling the pane scrolls the prompt away. Inside `agy`, run `/config` and set **Rendering Mode** to `full screen (altscreen)` so the prompt stays fixed at the bottom and wheel scrolling moves the conversation.
- **Flags, controls & paths**: all sections below apply equally to `desk-agy` (substitute `desk-agy` / `agy` for `desk-claude` / `claude`). For `--gtk`, default window title, WM class, and icon name are `Antigravity Desk`, `desk-agy`, and `desk-agy`.

---

## Usage and CLI flags

```text
desk-claude                          Attach to, or create, the 3-pane tmux workspace
desk-claude --standalone             Single-process TUI without tmux
desk-claude --gtk                    Run the workspace in a touch-native GTK3+VTE window
desk-claude --kill                   Stop the workspace server and all its panes
desk-claude --restart                Stop the running workspace, then start a fresh one
desk-claude --once                   Print one frame to stdout and exit (size: --cols / --rows)
desk-claude --interval 60            Auto-refresh interval in seconds, minimum 1 (default 60)
desk-claude --idle-ttl 5             Minutes a parked idle session stays open, 0 = never close by age (default 5)
desk-claude --idle-cap 4             Parked idle sessions kept open at most (default 4)
desk-claude --provider claude        Agent CLI (bin/desk-claude sets claude; agy also accepted)
desk-claude --tmux-socket NAME       tmux socket to use (default: cli-agent-desk-claude)
desk-claude --state-file PATH        Active-conversation JSON (default: ~/.cache/cli-agent-desk/claude/active.json)
desk-claude --layout-file PATH       Saved pane widths (default: ~/.cache/cli-agent-desk/claude/layout.json)
desk-claude --workspaces-file PATH   Added/hidden workspaces (default: ~/.config/cli-agent-desk/claude/workspaces.json)
desk-claude --title/--font/--bg/--fg/--icon/--wm-class   Window options, used with --gtk
desk-claude --version
```

`--restart` requires an interactive terminal and must not be run inside the workspace. `--pane`, `--center-runner`, and `--toggle-pane` are internal options used by tmux bindings.

---

## Controls

| Action | Keyboard | Mouse |
|---|---|---|
| Move selection | `↑` `↓` / `k` `j` | Click (wheel scrolls the list view only) |
| Switch / launch | `Enter` | Double-click (tmux sidebar: single-click `+ New Conversation`) |
| New conversation / new window | `n` / `o` | Click `+ New Conversation` |
| Workspace menu | `w`; `←` `→` / `p` cycle | Click `Workspace: ... [▼]` |
| Search | `/` (`Enter` keeps, `Esc` clears) | — |
| Cycle focus / click pane | `Tab` | Click pane |
| Refresh | `r` | Click `[r]` |
| Resize / reset widths | `[` `]` / `=` | Drag tmux pane border |
| Collapse left / right / Zen | `F2` `Alt+1` / `F3` `Alt+2` / `F4` `Alt+0` | `[«]` `[»]`, or tmux status bar |
| Touch Select / Scroll (tmux) | `F6` / `Alt+3` | — |
| Scroll transcript (standalone) | `K` / `J` | Wheel |
| Toggle mouse reporting | `m` | — |
| Detach / Quit | `Ctrl+B` then `d` / `Ctrl+C` | — |

`Ctrl+B` then `d` detaches back to the shell while leaving sessions alive; `desk-claude --kill` stops the entire workspace server.

In the tmux centre pane, copy mode uses `Enter` or `y` to copy and exit, `Esc` to exit, and `Ctrl+C` to copy a selection or exit. Outside copy mode, the wheel goes to the CLI when mouse reporting or altscreen is active; otherwise it enters copy mode.

**Workspace menu (`w`)**: `↑`/`↓` move, `Enter` applies, `a` adds a folder (`Tab` path completion, `Enter` saves and selects), `d`/`x` forgets an added folder, `h` hides the highlighted workspace (`ALL` cannot be hidden), `H` shows hidden entries (`Enter`/`h` unhides, `d` deletes an added entry), `Esc` goes back or closes.

---

## How it reads data

Agent files are **strictly read-only**. `cli-agent-desk` writes only to its own cache and config directories, makes no network calls, and never reads credentials.

- **Root**: `$CLAUDE_CONFIG_DIR` or `~/.claude` (`~/.gemini/antigravity-cli` for `desk-agy`).
- **Conversations**: top-level `projects/<dir>/<uuid>.jsonl` (subagent logs ignored; sessions with no user prompt hidden). Title priority: custom title → AI title → first prompt (120 chars). Workspace: most frequent `cwd`. Steps: distinct assistant message IDs.
- **Running state**: alive `sessions/<pid>.json` marker with `status: "busy"`.
- **Context usage**: last assistant message containing `usage` (`<synthetic>` ignored). Used tokens = `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`. Context window comes from `cache/model-catalog/*.json` (`runtime.max_input_tokens`), falling back to **1,000,000** (`est.`).
- **Performance**: reads the last 256 KB tail of each session log (full file only if no usage line is in the tail), caches conversation metadata by `(mtime, size)`, and skips malformed JSONL lines.

---

## Quota

The Right pane reads a lightweight cache file on each refresh: `~/.cache/ai-usage/claude.json` for `desk-claude` and `~/.cache/ai-usage/agy.json` for `desk-agy` (honouring `$XDG_CACHE_HOME`). Until a hook writes this file, the block shows `not set up (see README)`.

### Set up the built-in `statusLine` hook

`bin/statusline-usage` works for both CLIs (Python stdlib only, no `jq`). Print the snippet to merge into your CLI settings:

```bash
desk-claude --install-statusline     # for ~/.claude/settings.json (or $CLAUDE_CONFIG_DIR)
desk-agy --install-statusline        # for ~/.gemini/antigravity-cli/settings.json
```

The command never edits your settings file directly; it prints the `statusLine` entry to merge (or shows how to chain it if you already configure a `statusLine`). Restart the CLI and complete one response for the cache file to populate.

> **Note**: Claude Code sends `rate_limits` to `statusLine` hooks only for claude.ai Pro / Max / Ultra subscriptions after the first API response (not for raw API keys).

<details>
<summary><b>Cache JSON contract (for custom hooks / other writers)</b></summary>

Any tool that writes the same JSON shape works seamlessly (`updated_at` and `model` are optional).

**`claude.json`** (`used_pct` is displayed as clamped `100 - used_pct` remaining; expired `resets_at` counts as 100%):

```json
{
  "updated_at": 1800000000,
  "model": "Opus 5.5",
  "five_hour": {"used_pct": 8, "resets_at": 1800010000},
  "seven_day": {"used_pct": 26, "resets_at": 1800500000}
}
```

**`agy.json`** (`remaining_fraction` in `0..1` for `gemini-5h` and `gemini-weekly`):

```json
{
  "updated_at": 1800000000,
  "model": "Gemini 4 Neon (High)",
  "quota": {
    "gemini-5h": {"remaining_fraction": 0.946, "reset_time": "2027-01-15T08:42:40Z"},
    "gemini-weekly": {"remaining_fraction": 0.689, "reset_time": "2027-01-17T07:02:07Z"}
  }
}
```

</details>

---

## State and config paths

| Item | Default (`desk-claude`) | Override |
|---|---|---|
| Agent data (read-only) | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Quota cache (read-only) | `~/.cache/ai-usage/claude.json` | `XDG_CACHE_HOME` |
| Session index | `~/.cache/cli-agent-desk/claude/index.json` | `XDG_CACHE_HOME` (`index-<hash>.json` for other roots) |
| Active conversation | `~/.cache/cli-agent-desk/claude/active.json` | `--state-file` |
| Pane widths | `~/.cache/cli-agent-desk/claude/layout.json` | `--layout-file` |
| Added / hidden workspaces | `~/.config/cli-agent-desk/claude/workspaces.json` | `--workspaces-file`, `XDG_CONFIG_HOME` |
| tmux socket / session | `cli-agent-desk-claude` / `claude-desk` | `--tmux-socket` (socket only) |

`desk-agy` uses parallel paths under `agy` (`cli-agent-desk-agy` / `agy-desk`, env markers `CLI_AGENT_DESK_AGY_IN_TMUX` / `CLI_AGENT_DESK_CLAUDE_IN_TMUX`).

---

## Provider architecture & Development

Agent-specific logic lives in `cli_agent_desk/providers/`: `base.py` (`Provider` protocol), `claude.py`, `agy.py`, and `__init__.py` (`--provider` registry). See [Adding a provider](docs/adding-a-provider.md) to integrate another agent CLI.

Run the test suite (765 tests, using isolated throwaway tmux sockets):

```bash
python3 -m unittest discover -s tests -q
```

---

## Limitations & Notes

- **After upgrading**: an existing running workspace keeps the old pane code until restarted (`desk-claude --restart` / `desk-agy --restart`).
- **`~/.tmux.conf`**: the workspace tmux server starts with your `~/.tmux.conf` loaded (it does not pass `-f /dev/null`).
- **Python version**: Python 3.10 is the minimum requirement; tested primarily on Python 3.14 and tmux 3.8.

<details>
<summary>Upgrading from the earlier <code>claude-tui</code> / <code>agy-tui</code> command names</summary>

Renaming to `cli-agent-desk` renamed the commands (`claude-tui` → `desk-claude`, `agy-tui` → `desk-agy`) and tmux sockets (`claude-tui` → `cli-agent-desk-claude`, `agy-tui` → `cli-agent-desk-agy`). Point your `~/.local/bin` links and `.desktop` entries to the new names, and stop any pre-rename server with `tmux -L claude-tui kill-server` (or `agy-tui`). On first run, `~/.cache/claude-tui` and `~/.config/claude-tui` are migrated to `~/.cache/cli-agent-desk/claude` and `~/.config/cli-agent-desk/claude` (and likewise for `agy`) with symlinks left behind.

</details>

## License

MIT — see [LICENSE](LICENSE).
