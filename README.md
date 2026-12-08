<p align="right"><b>English</b> | <a href="README.ko.md">한국어</a></p>

# cli-agent-desk

A zero-dependency Python 3 TUI desk for agent CLIs: conversations on the left, a live agent session in the centre, a context monitor on the right. Two providers ship with it, each run by its own command:

- `desk-claude`: **Claude Code (`claude`)**
- `desk-agy`: **Google Antigravity CLI (`agy`)**, see [Using desk-agy](#using-desk-agy)

`cli-agent-desk --provider claude|agy` is the provider-neutral entry point that both commands wrap. It is mainly for internal and docs use.

Works in terminals and on tablets/desktops, including Termux with X11 / XFCE.

## Features

- **Three-pane `tmux` workspace (default)** on a private server (`tmux -L cli-agent-desk-claude`, session `claude-desk`). `~/.tmux.conf` is not modified.
  - **Left**: conversations, workspace filter (`w`), search (`/`), `+ New Conversation`. Each conversation shows its title, a status marker, and its last-modified time and workspace name in gray. The title of the conversation open in the centre is bold in the accent colour, wherever the focus is. The focus follows its conversation when the list reorders: a focus on the current conversation stays on it, a focus on another one stays there, and a focus on `+ New Conversation` moves to the new session once it is listed.
  - **Centre**: the live session. A new conversation runs `claude --session-id <uuid>`; an older one runs `claude --resume <id>`. Claude's own input box is used, so there is no separate prompt pane.
  - **Right**: Context Monitor (model, run status, context bar, tokens, steps, last turn, quota), refreshed every `--interval` seconds (default 60) and when the active conversation changes. The conversation list also refreshes at once (at most once a second) when a live session's run marker changes (busy, waiting, idle, or a session opening or closing), so `--interval` is only a fallback.
  - Markers: green `●` working, amber `◆` waiting for you (a question or a permission prompt; the Right pane says which), gray `●` idle with its process still open, dim `○` closed.
  - Switching leaves the old session running in a hidden window. A parked idle session is closed after **5 minutes** (`--idle-ttl`), and at most **4** idle ones stay parked (`--idle-cap`); beyond that the one parked longest closes first. Sessions that are working, waiting for you, or have a child process (a background job, or a stdio MCP server) are never closed and do not count towards the cap. Closing loses only what lives in the process (background jobs, session-only permissions, an unsent draft); the conversation comes back with `--resume`.
- **Standalone (`--standalone`)**: one process with a transcript preview. `Enter` runs `claude` inline; `o` opens it in a detached `xfce4-terminal`. Used when tmux is missing, the terminal is under 70 columns, or stdin is not a terminal.
- **Collapse, zen and widths**: `F2` / `F3` hide the left / right pane, `F4` both (hidden tmux panes keep running). `[` / `]` resize, `=` resets (tmux defaults 26% / 48% / 26%). Widths are saved atomically to `layout.json`.
- **Workspaces**: add a folder by typed path (`Tab` completes), forget added folders, hide any workspace. Saved atomically to `workspaces.json`, shared by all panes.
- **Mouse and selection**: `m` toggles SGR mouse reporting. Click to focus or select, double-click to switch, click `[▼]` for the workspace menu, wheel to scroll (over the list it moves the view only; the focus stays where it is). In tmux, a drag copies the selection on release (`xclip`, `xsel`, `wl-copy`, `pbcopy` or `termux-clipboard-set`, whichever exists). `F6` / `Alt+3` toggles one-finger drag between Select and Scroll; the auto-hide scrollbar needs tmux 3.6+.
- **`--gtk` touch host**: a `Vte.Terminal` window with inertial vertical scrolling, horizontal drag for pane borders and tap-to-click; mouse drag-to-select still works.
- **CJK-safe alignment**: box widths use `unicodedata.east_asian_width`.
- **Per-provider look**: each provider has its own accent colour (claude orange, agy blue) and a small block mascot in the Right pane when there is room.

## Requirements

- **Python** 3.10 or later, standard library only (tested on 3.14).
- **`claude`** in `PATH`.
- **`tmux`** (optional; tested with 3.8). Without it, `desk-claude` runs standalone. Before tmux 3.2 there is no `copy-command`, so tmux keeps its own clipboard handling.
- **`--gtk` only**: PyGObject with Gtk 3.0, Gdk 3.0 and Vte 2.91, and an X11 or Wayland display.
- **Optional**: `xclip` / `xsel` / `wl-copy` for the clipboard; `xfce4-terminal` with `$DISPLAY` for `o`.

## Installation

```bash
git clone <repo-url> cli-agent-desk
cd cli-agent-desk
chmod +x bin/desk-claude
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/desk-claude" ~/.local/bin/desk-claude
```

Put `~/.local/bin` in `PATH`, then run `desk-claude`. The wrapper runs the checkout directly and passes `--provider claude`. It starts with `#!/usr/bin/env python3`; you can also run `python3 -m cli_agent_desk --provider claude` from the checkout.

**Termux.** Android has no `/usr/bin/env`; Termux only resolves it while termux-exec is loaded, which is true in a normal Termux shell but not always in an X11 desktop session or a launcher it starts. To be safe there, install a small wrapper instead of the symlink:

```bash
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-claude" > ~/.local/bin/desk-claude
chmod +x ~/.local/bin/desk-claude
```

Desktop entry, for example `~/.local/share/applications/desk-claude.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=Claude Desk
Exec=/home/you/.local/bin/desk-claude --gtk --title "Claude Desk" --wm-class desk-claude
Icon=/path/to/cli-agent-desk/assets/desk-claude.svg
```

`assets/desk-claude.svg` is the launcher icon. The GTK window's default icon name is `desk-claude`: install it with `mkdir -p ~/.local/share/icons && cp assets/desk-claude.svg ~/.local/share/icons/` so `--gtk` windows and the dock find it by name.

## Using desk-agy

The same code drives the **Google Antigravity CLI (`agy`)**. `bin/desk-agy` is the agy wrapper (`--provider agy`, the default), so install it next to `desk-claude`:

```bash
ln -sfn "$(pwd)/bin/desk-agy" ~/.local/bin/desk-agy   # Termux: the wrapper above, with bin/desk-agy
cp assets/desk-agy.svg ~/.local/share/icons/   # icon for --gtk windows and the dock
```

- **Separate workspace**: `desk-agy` uses its own tmux socket `cli-agent-desk-agy`, session `agy-desk`, cache and config directories, so it runs alongside `desk-claude`. `desk-agy --kill` stops only the agy workspace. The Right pane shows agy's blue accent and its arch mascot.
- **Data it reads**: agy's own files under `~/.gemini/antigravity-cli` (conversation summaries and `brain/`), and the quota file `~/.cache/ai-usage/agy.json` (see [Quota](#quota) for the hook that writes it). Like `desk-claude`, it only reads them.
- **Run states**: `agy` does not record its waiting state (`WAITING`) on disk, so `desk-agy` tells apart only three markers: working (green `●`), open but idle (gray `●`) and closed (dim `○`). The amber `◆` waiting marker never appears.
- **Prompt box stays at the bottom**: the centre pane runs `agy` itself and there is no separate composer. By default `agy` draws inline, so scrolling the pane also scrolls its prompt away. In `agy`, open `/config` and set **Rendering Mode** to `full screen (altscreen)`: the prompt bar stays pinned and the wheel scrolls the conversation, as in Claude Code.
- **Flags, keys and paths**: everything under [Usage and CLI flags](#usage-and-cli-flags), [Controls](#controls) and [State and config paths](#state-and-config-paths) applies; read `desk-agy` for `desk-claude` and `agy` for `claude`. For `--gtk`, the window title, WM class and icon name are `Antigravity Desk`, `desk-agy` and `desk-agy`.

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

`--restart` needs an interactive terminal and must not run inside the workspace. `--pane`, `--center-runner` and `--toggle-pane` are used by the panes and tmux key bindings.

## Controls

| Action | Keyboard | Mouse |
|---|---|---|
| Move selection | `↑` `↓` / `k` `j` | Click (the wheel scrolls the list view only) |
| Switch / launch | `Enter` | Double-click (tmux sidebar: single-click `+ New Conversation`) |
| New conversation / new window | `n` / `o` | Click `+ New Conversation` |
| Workspace menu | `w`; `←` `→` / `p` cycle | Click `Workspace: ... [▼]` |
| Search | `/` (`Enter` keeps, `Esc` clears) | — |
| Cycle focus / click pane | `Tab` | Click pane |
| Refresh | `r` | Click `[r]` |
| Resize / reset widths | `[` `]` / `=` | Drag tmux pane border |
| Collapse left / right / zen | `F2` `Alt+1` / `F3` `Alt+2` / `F4` `Alt+0` | `[«]` `[»]`, or tmux status bar |
| Touch Select / Scroll (tmux) | `F6` / `Alt+3` | — |
| Scroll transcript (standalone) | `K` / `J` | Wheel |
| Mouse on / off | `m` | — |
| Quit | `Ctrl+C` | — |

`Ctrl+B` then `d` detaches back to the shell and leaves the sessions running; `desk-claude --kill` stops everything.

In the tmux centre pane, copy mode uses `Enter` or `y` to copy and exit, `Esc` to exit, and `Ctrl+C` to copy a selection or exit. Outside copy mode, the wheel goes to Claude when Claude has mouse reporting or its alternate screen on (tmux's default `WheelUpPane` binding); otherwise it enters copy mode.

Workspace menu (`w`): `↑`/`↓` move, `Enter` applies. `a` adds a folder (type a path, `Tab` completes, `Enter` saves and selects it; `n` then starts a session there). `d` / `x` forgets an added folder; if conversations or `~/Project` still provide it, press `h` to hide it. `h` hides the highlighted workspace (`ALL` cannot be hidden). `H` shows hidden ones: `Enter` or `h` unhides, `d` removes an added one. `Esc` goes back; `Esc` or `w` closes the menu.

## How it reads data

Claude's files are only read. desk-claude writes only its own cache and config files. It makes no network calls and does not read credentials.

- **Root**: `$CLAUDE_CONFIG_DIR`, or `~/.claude`.
- **Conversations**: `projects/<dir>/<uuid>.jsonl`, top level only (subagent logs are ignored). A session with no real user prompt is hidden. Title: custom title, then AI title, then the first prompt (120 characters). Workspace: the most frequent `cwd`. Steps: distinct assistant message IDs.
- **Running**: a `sessions/<pid>.json` marker whose process is alive and whose `status` is `busy`.
- **Context**: the last assistant message with `usage` (the `<synthetic>` model is ignored). Used tokens = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`. Window = `runtime.max_input_tokens` for the exact model ID in `cache/model-catalog/*.json`; unknown models use **1,000,000** and show "est.".
- **Speed**: the monitor reads the last 256 KB of a session log (the whole file if that tail has no usage line). The list is cached per file by mtime and size. Malformed log lines are skipped.

## Quota

The Right pane reads a small cache file on each refresh: `~/.cache/ai-usage/claude.json` for desk-claude, `~/.cache/ai-usage/agy.json` for desk-agy (under `$XDG_CACHE_HOME`). Nothing in the CLIs writes it by default: a `statusLine` hook has to copy the figures there. Until the file exists, the block shows `not set up (see README)` under its title.

**Set up the hook.** `bin/statusline-usage` is the hook for both CLIs (Python standard library only, no `jq`). Print the entry to add:

```bash
desk-claude --install-statusline     # for ~/.claude/settings.json (or $CLAUDE_CONFIG_DIR)
desk-agy --install-statusline        # for ~/.gemini/antigravity-cli/settings.json
```

It prints a `statusLine` entry such as `{"statusLine": {"type": "command", "command": "python3 /path/to/cli-agent-desk/bin/statusline-usage claude"}}` for you to merge into the settings. It never edits the settings itself. If the file already has a `statusLine`, it shows that entry, leaves it untouched and prints the command to run from it. Then restart the CLI and let it finish one response.

The hook prints the model name as the status line and rewrites the cache atomically. Without quota figures it leaves the last cache in place. Claude Code gives statusLine `rate_limits` only to claude.ai Pro, Max and Ultra subscribers, and only after the first API response; with an API key the file is never written.

**Cache format.** This is the contract between a hook and the Right pane. `updated_at` (Unix seconds) and `model` are optional.

`claude.json`: `used_pct` is percent used; the block shows `100 - used_pct` as remaining, clamped. A window whose `resets_at` (Unix seconds) has passed counts as 100% remaining. A window without a usable `used_pct` is left out, and the block is hidden when neither window has a value.

```json
{
  "updated_at": 1800000000,
  "model": "Sonnet 5.5",
  "five_hour": {"used_pct": 8, "resets_at": 1800010000},
  "seven_day": {"used_pct": 26, "resets_at": 1800500000}
}
```

`agy.json`: the block shows `remaining_fraction` (0 to 1) of the `gemini-5h` and `gemini-weekly` windows.

```json
{
  "updated_at": 1800000000,
  "model": "Gemini 4 Hydrogen (High)",
  "quota": {
    "gemini-5h": {"remaining_fraction": 0.25, "reset_time": "2027-01-15T08:42:40Z"},
    "gemini-weekly": {"remaining_fraction": 0.5, "reset_time": "2027-01-17T07:02:07Z"}
  }
}
```

**Other writers.** Any tool that writes the same cache file in this shape works without any change here. If you already run such a statusLine hook, keep only one hook per CLI.

Tested by piping sample statusLine JSON into `bin/statusline-usage` (with `XDG_CACHE_HOME` in a temporary directory) and loading the result with the providers. Not yet run inside a live Claude Code or agy session.

## State and config paths

| Item | Default | Override |
|---|---|---|
| Claude data (read only) | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Quota (read only) | `~/.cache/ai-usage/claude.json` | `XDG_CACHE_HOME` |
| Session index | `~/.cache/cli-agent-desk/claude/index.json` | `XDG_CACHE_HOME` (other roots: `index-<hash>.json`) |
| Active conversation | `~/.cache/cli-agent-desk/claude/active.json` | `--state-file` |
| Pane widths | `~/.cache/cli-agent-desk/claude/layout.json` | `--layout-file` |
| Added / hidden workspaces | `~/.config/cli-agent-desk/claude/workspaces.json` | `--workspaces-file`, `XDG_CONFIG_HOME` |
| tmux socket / session | `cli-agent-desk-claude` / `claude-desk` | `--tmux-socket` (socket only) |

`desk-agy` and `desk-claude` can run together: they use separate sockets, sessions (`agy-desk`), env markers (`CLI_AGENT_DESK_AGY_IN_TMUX` / `CLI_AGENT_DESK_CLAUDE_IN_TMUX`) and directories. `desk-claude --kill` stops only the claude workspace.

## Provider architecture

Agent-specific code lives in `cli_agent_desk/providers/`: `base.py` (the `Provider` protocol), `claude.py`, `agy.py`, and `__init__.py`, the `--provider` registry (default `agy`). To add another agent CLI, see [Adding a provider](docs/adding-a-provider.md).

## Development

```bash
python3 -m unittest discover -s tests -q
```

Last run: 765 tests, all passing (Python 3.14, tmux 3.8). The tmux integration tests use throwaway sockets with `TMUX_TMPDIR` in a temporary directory.

## Limitations

- After an upgrade, an existing workspace keeps running the old pane code. Run `desk-claude --restart`, because a running session is reused.
- The rename to cli-agent-desk renamed the commands (`claude-tui` to `desk-claude`, `agy-tui` to `desk-agy`): point the `~/.local/bin` links, launchers and desktop entries at the new names. It also changed the tmux socket names (`claude-tui` to `cli-agent-desk-claude`, `agy-tui` to `cli-agent-desk-agy`). A workspace started before the rename runs on the old socket, which the new code neither finds nor stops: end it with `tmux -L claude-tui kill-server` (or `agy-tui`), or quit its panes, then start again. The first launch moves `~/.cache/claude-tui` and `~/.config/claude-tui` to `~/.cache/cli-agent-desk/claude` and `~/.config/cli-agent-desk/claude` (agy likewise) and leaves the old paths as symlinks, so the old workspace keeps its layout and active conversation until it is restarted.
- The workspace's tmux server starts with your `~/.tmux.conf` applied; desk-claude does not pass `-f`.
- Without the statusLine hook, the quota block only shows `not set up (see README)`; without `rate_limits` it stays empty. Python 3.10 is the stated minimum; only 3.14 was tested.

## License

MIT, see [LICENSE](LICENSE).
