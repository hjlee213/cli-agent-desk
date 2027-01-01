<p align="right"><b>English</b> | <a href="README.ko.md">한국어</a></p>

# cli-agent-desk

A Python 3 three-pane TUI desk for agent CLIs (Python standard library only, no `pip` packages; requires `tmux` for the live 3-pane workspace): conversations on the left, a live agent session in the centre, and a context monitor on the right. Works in terminals, over SSH, and on tablets/desktops (including Termux with X11 / Wayland).

Two providers ship with it, each run by its own command:

- `desk-claude`: **Claude Code (`claude`)**
- `desk-agy`: **Google Antigravity CLI (`agy`)**, see [Using desk-agy](#using-desk-agy)

`cli-agent-desk --provider claude|agy` is the provider-neutral entry point that both wrappers invoke. Both workspaces use separate tmux sockets, sessions, and caches, so they can run side by side.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-claude-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-claude-light.png">
    <img alt="desk-claude three-pane workspace" src="docs/screenshots/desk-claude-dark.png" width="100%">
  </picture>
  <br>
  <sub><code>desk-claude</code> — three-pane workspace for Claude Code (GitHub shows the light or dark screenshot to match your theme)</sub>
</p>

## Quick start

```bash
git clone https://github.com/hjlee213/cli-agent-desk.git
cd cli-agent-desk
./bin/desk-claude   # or ./bin/desk-agy
```

Needs Python 3.10+, `tmux` and `claude` or `agy` in `PATH`. For commands on your `PATH`, or Termux without `termux-exec`, see [Installation](#installation).

## Screenshots & Demo

Click `[▼]` or press `w` to filter by workspace, collapse either side pane with `[«]` / `[»]` (`F2` / `F3`), or collapse both (`F4`). Hidden panes keep running.

<p align="center">
  <img alt="desk-claude demo" src="docs/screenshots/desk-claude-demo-dark.gif" width="100%">
</p>

<details>
<summary>Show <code>desk-agy</code> demo (GIF)</summary>
<p align="center">
  <img alt="desk-agy demo" src="docs/screenshots/desk-agy-demo-dark.gif" width="100%">
</p>
</details>

**`desk-agy`** (Google Antigravity CLI):

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-agy-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-agy-light.png">
    <img alt="desk-agy three-pane workspace" src="docs/screenshots/desk-agy-dark.png" width="100%">
  </picture>
</p>

**Workspace menu** (`w` or click `[▼]`):

<table>
  <tr>
    <td align="center" width="50%">
      <img alt="desk-claude workspace menu" src="docs/screenshots/desk-claude-workspace-dark.png" width="100%">
      <br><sub><code>desk-claude</code></sub>
    </td>
    <td align="center" width="50%">
      <img alt="desk-agy workspace menu" src="docs/screenshots/desk-agy-workspace-dark.png" width="100%">
      <br><sub><code>desk-agy</code></sub>
    </td>
  </tr>
</table>

## Features

- **Three-pane `tmux` workspace (default: a bottom context strip; `--layout columns` puts it on the right)** on a private server (`tmux -L cli-agent-desk-claude`, session `claude-desk`). `~/.tmux.conf` is not modified.
  - **Left**: conversations, workspace filter (`w`), search (`/`), `+ New Conversation`. Each entry shows a status marker, its title, and its last-modified time and workspace name in gray. The title of the conversation open in the centre is bold in the accent colour, wherever the focus is. When the list reorders, the focus follows its conversation (and moves from `+ New Conversation` to the new session once it appears).
  - **Centre**: the live session. A new conversation runs `claude --session-id <uuid>`; an older one runs `claude --resume <id>`. Claude's own input box is used, so there is no separate prompt pane.
  - **Right**: Context Monitor (model, run status, context bar, tokens, steps, last turn, quota), refreshed every `--interval` seconds (default 60) and when the active conversation changes. The conversation list also refreshes at once (at most once a second) when a live session's run marker changes (busy, waiting, idle, or a session opening or closing), so `--interval` is only a fallback.
  - **Idle session cleanup**: switching leaves the old session running in a hidden window. A parked idle session is closed after **5 minutes** (`--idle-ttl`), and at most **4** idle ones stay parked (`--idle-cap`); beyond that the one parked longest closes first. Sessions that are working, waiting for you, running a background shell, pinned, or have a child process (a background job or a stdio MCP server) are never closed and do not count toward the cap. Closing loses only process state (background jobs, session-only permissions, an unsent draft); the conversation comes back with `--resume`.

| Marker | State | Meaning |
|---|---|---|
| Green `◉` | Working | Agent is actively running |
| Amber `◆` | Waiting | Waiting for user input or permission approval (Claude only; in `desk-agy` waiting shows as green `◉`) |
| Gray `●` | Idle | Process is still open in a hidden tmux window |
| Green `◐` | Background | Idle, but a background shell is still running (Claude only) |
| Red `◉` / `◆` / `◐` / `●` | Pinned | Pinned, in any desk; the shape shows running, waiting, background or idle |
| Dim `○` | Closed | Past conversation; opens with `--resume` |

- **Standalone (`--standalone`)**: one process with a transcript preview. `Enter` runs `claude` inline; `o` opens it in a detached `xfce4-terminal`. Used when tmux is missing, the terminal is under 70 columns, or stdin is not a terminal.
- **Collapse, zen and widths**: `F2` / `F3` hide the left / right pane, `F4` hides both (hidden tmux panes keep running). Resize with `[` / `]` or by dragging the tmux pane border, and reset with `=` (tmux defaults 26% / 48% / 26%). Widths are saved atomically to `layout.json`.
- **Workspaces**: workspaces found from conversations or `~/Project` appear automatically without a marker; folders you add manually (`a`, with `Tab` path completion) are marked with `*`. Added folders can be forgotten (`d` / `x`) and any workspace can be hidden (`h`). Saved atomically to `workspaces.json`, shared by all panes.
- **Mouse and selection**: `m` toggles SGR mouse reporting. Click to focus or select, double-click to switch, click `[▼]` for the workspace menu, wheel to scroll (over the list it moves the view only; the focus stays where it is). In tmux, a drag copies the selection on release (`xclip`, `xsel`, `wl-copy`, `pbcopy` or `termux-clipboard-set`, whichever exists). `F6` / `Alt+3` toggles one-finger drag between Select and Scroll; pane scrollbars need tmux 3.6+, and auto-hiding them needs 3.8+.
  - For the terminal's own selection, collapse the side panes (`F4`), `Shift`+drag, then press the terminal's copy key (usually `Ctrl+Shift+C`).
  - VTE terminals (GNOME Terminal, Ptyxis, Xfce Terminal) ignore OSC 52, so over SSH a drag-copy does not reach your local clipboard. Use the `Shift`+drag method, or a terminal that supports OSC 52.
- **`--gtk` touch host**: a `Vte.Terminal` window with inertial vertical scrolling, horizontal drag for pane borders and tap-to-click; mouse drag-to-select still works.
- **CJK alignment and terminal themes**: box widths use `unicodedata.east_asian_width`, and chrome colours use standard 16-colour SGR codes plus fixed 256-colour accents rather than hardcoded black or white.
- **Per-provider look**: each provider has its own accent colour (Claude orange, Antigravity blue), and the Right pane also shows a small block mascot in the bottom-right corner when there is room. It was added simply because telling `desk-claude` and `desk-agy` apart by accent colour alone was easy to mix up.

## Requirements

- **Python** 3.10 or later, standard library only (tested on 3.14; no `pip` packages needed).
- **`tmux`** (**required for the live 3-pane workspace**; tested with 3.8). Install via `sudo apt install tmux` (Debian/Ubuntu), `brew install tmux` (macOS), or `pkg install tmux` (Termux). Without `tmux`, `desk-claude` / `desk-agy` falls back to `--standalone` transcript-preview mode with a notice. Before tmux 3.2 there is no `copy-command`, so tmux keeps its own clipboard handling.
- **`claude`** and/or **`agy`** in `PATH`.
- **`--gtk` only**: PyGObject with Gtk 3.0, Gdk 3.0 and Vte 2.91, and an X11 or Wayland display.
- **Optional**: `xclip` / `xsel` / `wl-copy` / `pbcopy` / `termux-clipboard-set` for the clipboard; `xfce4-terminal` with `$DISPLAY` for `o`.

## Installation

```bash
git clone https://github.com/hjlee213/cli-agent-desk.git
cd cli-agent-desk
chmod +x bin/desk-claude bin/desk-agy
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/desk-claude" ~/.local/bin/desk-claude
ln -sfn "$(pwd)/bin/desk-agy"    ~/.local/bin/desk-agy
```

Put `~/.local/bin` in `PATH`, then run `desk-claude` or `desk-agy`. The wrappers run the checkout directly and pass `--provider claude` or `--provider agy`. They start with `#!/usr/bin/env python3`; you can also run `python3 -m cli_agent_desk --provider claude|agy` from the checkout.

**Termux.** The symlinks above work in a Termux shell, over SSH, and in Termux-launched X11/Wayland sessions where `termux-exec` is active. If a launcher runs without `termux-exec` (Android has no `/usr/bin/env`), install small wrappers instead:

```bash
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-claude" > ~/.local/bin/desk-claude
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-agy"    > ~/.local/bin/desk-agy
chmod +x ~/.local/bin/desk-claude ~/.local/bin/desk-agy
```

**Desktop entry & icons.** Install the SVG icons so `--gtk` windows and docks find them by name (`desk-claude` / `desk-agy`):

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

## Using desk-agy

The same code drives the **Google Antigravity CLI (`agy`)** via `bin/desk-agy` (`--provider agy`, the default).

- **Separate workspace**: `desk-agy` uses its own tmux socket `cli-agent-desk-agy`, session `agy-desk`, cache and config directories, so it runs alongside `desk-claude`. `desk-agy --kill` stops only the agy workspace.
- **Data it reads**: agy's own files under `~/.gemini/antigravity-cli` (conversation summaries and `brain/`), and the quota file `~/.cache/ai-usage/agy.json` (see [Quota](#quota)). Like `desk-claude`, it only reads them. Because Antigravity's GUI app and `agy` CLI do not share this conversation store, `desk-agy` lists `agy` CLI conversations only (whereas `desk-claude` shows both CLI and GUI/IDE sessions stored under `~/.claude/projects/`).
- **Run states**: `agy` does not write a separate `WAITING` state to disk—while waiting for user input or approval, its conversation status stays `RUNNING` (or keeps an active step). `desk-agy` therefore classifies it as working (green `◉`) rather than idle, so waiting sessions are not reclaimed by idle cleanup; the amber `◆` marker is Claude-only, and `desk-agy` distinguishes working (green `◉`), open idle (gray `●`), and closed (dim `○`).
- **Prompt box stays at the bottom**: the centre pane runs `agy` itself and there is no separate composer. By default `agy` draws inline, so scrolling the pane also scrolls its prompt away. In `agy`, open `/config` and set **Rendering Mode** to `full screen (altscreen)`: the prompt bar stays pinned and the wheel scrolls the conversation, as in Claude Code.
- **Flags, keys and paths**: everything under [Usage and CLI flags](#usage-and-cli-flags), [Controls](#controls) and [State and config paths](#state-and-config-paths) applies; read `desk-agy` for `desk-claude` and `agy` for `claude`. For `--gtk`, the default window title, WM class and icon name are `Antigravity Desk`, `desk-agy` and `desk-agy`.

## Using desk-cli

`bin/desk-cli` shows the conversations of every installed agent CLI (claude and agy) in one list, newest first.

- **Installed CLIs only**: a provider whose command is not on `PATH` is left out. With none installed, `desk-cli` exits with an error.
- **Pinning**: click the marker at the start of a row (its first two columns), or press `P`, to pin or unpin the selected conversation. Any live conversation (idle, background, running or waiting) can be pinned, wherever its process runs, including in another desk; a closed one (`○`) cannot. Pins are one shared file, `cli-agent-desk/pins.json` under the user config directory (`$XDG_CONFIG_HOME` or `~/.config`), so they survive restarts. The settings screen's **Pin lifetime** sets how long a new pin lasts: `always` (the default) or `while running`. A `while running` pin ends when its desk's tmux server stops (`--kill`, a reboot), and a later start does not revive it. Changing the setting does not change pins already made. A pinned conversation is never reclaimed by idle cleanup in any desk (`desk-claude`, `desk-agy`, `desk-cli`).
- **Provider marks**: the second line of each row starts with the provider mark: `✻` (orange) for claude and `⋂` (blue) for agy. The `All / agy / claude` chips in the left header filter the list (click one, or press `f`); the filter combines with the workspace and search filters.
- **Viewing before resuming**: a single click on a conversation shows its transcript in the centre pane (recent messages, plain text; scroll with the wheel, `J`/`K` or ↑/↓). Showing does not start a CLI. A double click, Enter, or the `[ Resume ]` bar at the bottom of the centre pane resumes it: a live conversation of this desk swaps in at once, and one running outside the desk gets one warning first, so the next resume confirms it. When the CLI exits, the centre returns to the transcript. `n` starts a new conversation at once.
- **Own workspace**: its own tmux socket `cli-agent-desk-cli`, session `desk-cli`, and cache and config directories under `desk-cli`, so it runs alongside `desk-claude` and `desk-agy`.
- **New sessions**: the `+ New Conversation` row shows the provider it starts, as a selector such as `[✻ claude ▾]`. One click on the selector (or `N`) moves to the next installed CLI, and each move is saved as the default. Enter or a click on the rest of the row starts a session with the shown provider.
- **Default provider**: saved as `default_provider` in `~/.config/cli-agent-desk/desk-cli/config.json`. Without it, or when that CLI is not installed, the first installed CLI is used. `desk-cli --set-default NAME` saves it from the shell and exits.
- **`--provider NAME`**: shows that provider for this run only and does not change the saved default. The list still shows every provider. The default is read at startup, so a desk that is already running keeps its default until it restarts.
- **Not in this stage yet**: a bottom quota and context panel, and content search.

## Usage and CLI flags

```text
desk-claude                          Attach to, or create, the 3-pane tmux workspace
desk-claude --standalone             Single-process TUI without tmux
desk-claude --gtk                    Run the workspace in a touch-native GTK3+VTE window
desk-claude --kill                   Stop the workspace server and all its panes
desk-claude --restart                Rebuild the desk's own panes and layout; agent CLIs keep running (none running: stop, then start fresh)
desk-claude --once                   Print one frame to stdout and exit (size: --cols / --rows)
desk-claude --interval 60            Auto-refresh interval in seconds, minimum 1 (default 60)
desk-claude --idle-ttl 5             Minutes a parked idle session stays open, 0 = never close by age (default 5)
desk-claude --idle-cap 4             Parked idle sessions kept open at most (default 4)
desk-claude --layout bottom          Context pane under the sidebar and centre (default), or columns
desk-claude --settings               Settings screen (also the `,` key and the Set button in the workspace)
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
| Settings | `,` | Click `[Set]` |
| Resize / reset widths | `[` `]` / `=` | Drag tmux pane border |
| Collapse left / right / zen | `F2` `Alt+1` / `F3` `Alt+2` / `F4` `Alt+0` | `[«]` `[»]`, or tmux status bar |
| Shell panel in the conversation's folder (columns: in place of the context pane) | `F8` (again hides it) | `[>_]` button |
| Touch Select / Scroll (tmux) | `F6` / `Alt+3` | — |
| Scroll transcript (standalone) | `K` / `J` | Wheel |
| Mouse on / off | `m` | — |
| Quit (standalone) or detach (tmux pane) | `Ctrl+C` | — |

`Ctrl+B` then `d`, or `Ctrl+C` in the sidebar, context pane or viewer, detaches back to the shell and leaves the sessions running (in the centre, `Ctrl+C` still goes to the agent CLI); `desk-claude --kill` stops everything.

In the tmux centre pane, copy mode uses `Enter` or `y` to copy and exit, `Esc` to exit, and `Ctrl+C` to copy a selection or exit. Outside copy mode, the wheel goes to Claude when Claude has mouse reporting or its alternate screen on (tmux's default `WheelUpPane` binding); otherwise it enters copy mode.

Workspace menu (`w`): `↑`/`↓` move, `Enter` applies. Automatically discovered workspaces have no marker, while manually added folders are marked with `*`. `a` adds a folder (type a path, `Tab` completes, `Enter` saves and selects it; `n` then starts a session there). `d` / `x` forgets an added folder; if conversations or `~/Project` still provide it, press `h` to hide it. `h` hides the highlighted workspace (`ALL` cannot be hidden). `H` shows hidden ones: `Enter` or `h` unhides, `d` removes an added one. `Esc` goes back; `Esc` or `w` closes the menu.

## How it reads data

Agent files are only read. `cli-agent-desk` writes only its own cache and config files. It makes no network calls and does not read credentials.

- **Root**: `$CLAUDE_CONFIG_DIR`, or `~/.claude`.
- **Conversations**: `projects/<dir>/<uuid>.jsonl`, top level only (subagent logs are ignored). Sessions from both Claude Code CLI and Claude GUI/IDE Code sessions that write to `~/.claude/projects/` appear here. A session with no real user prompt is hidden. Title: custom title, then AI title, then the first prompt (120 characters). Workspace: the most frequent `cwd`. Steps: distinct assistant message IDs.
- **Running**: a `sessions/<pid>.json` marker whose process is alive and whose `status` is `busy`.
- **Context**: the last assistant message with `usage` (the `<synthetic>` model is ignored). Used tokens = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`. Window = `runtime.max_input_tokens` for the exact model ID in `cache/model-catalog/*.json`; unknown models use **1,000,000** and show "est.".
- **Speed**: the monitor reads the last 256 KB of a session log (the whole file if that tail has no usage line). The list is cached per file by mtime and size. Malformed log lines are skipped.

## Quota

The Right pane reads a small cache file on each refresh: `~/.cache/ai-usage/claude.json` for `desk-claude`, `~/.cache/ai-usage/agy.json` for `desk-agy` (under `$XDG_CACHE_HOME`). Nothing in the CLIs writes it by default: a `statusLine` hook has to copy the figures there. Until the file exists, the block shows `not set up (see README)` under its title.

**Set up the hook.** `bin/statusline-usage` is the hook for both CLIs (Python standard library only, no `jq`). Print the entry to add:

```bash
desk-claude --install-statusline     # for ~/.claude/settings.json (or $CLAUDE_CONFIG_DIR)
desk-agy --install-statusline        # for ~/.gemini/antigravity-cli/settings.json
```

It prints a `statusLine` entry such as `{"statusLine": {"type": "command", "command": "python3 /path/to/cli-agent-desk/bin/statusline-usage claude"}}` for you to merge into the settings. It never edits the settings itself. If the file already has a `statusLine`, it shows that entry, leaves it untouched and prints the command to run from it. Then restart the CLI and let it finish one response.

**Or turn it on in the settings screen.** The **Claude quota hook** and **agy quota hook** rows (`,` key; off by default) add or remove exactly this entry in the CLI's `settings.json` and keep every other key. Before a change the file is copied to `settings.json.bak` beside it; a symlinked file is written through. A `statusLine` that is not exactly this entry shows as `custom`, and a file that is not a JSON object as `unreadable`. The screen never writes to either and says why. Restart the CLI after a change.

The hook prints the model name as the status line and rewrites the cache atomically. Without quota figures it leaves the last cache in place. Claude Code gives `statusLine` `rate_limits` only to claude.ai Pro, Max and Ultra subscribers, and only after the first API response; with an API key the file is never written.

<details>
<summary>Cache JSON format (for custom hooks or other writers)</summary>

Any tool that writes the same cache file in this shape works without any change here. If you already run such a `statusLine` hook, keep only one hook per CLI. `updated_at` (Unix seconds) and `model` are optional.

`claude.json`: `used_pct` is percent used; the block shows `100 - used_pct` as remaining, clamped. A window whose `resets_at` (Unix seconds) has passed counts as 100% remaining. A window without a usable `used_pct` is left out, and the block is hidden when neither window has a value.

```json
{
  "updated_at": 1800000000,
  "model": "Opus 5.5",
  "five_hour": {"used_pct": 8, "resets_at": 1800010000},
  "seven_day": {"used_pct": 26, "resets_at": 1800500000}
}
```

`agy.json`: the block shows `remaining_fraction` (0 to 1) of the `gemini-5h` and `gemini-weekly` windows.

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

## State and config paths

| Item | Default | Override |
|---|---|---|
| Claude data (read only) | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Quota (read only) | `~/.cache/ai-usage/claude.json` | `XDG_CACHE_HOME` |
| Session index | `~/.cache/cli-agent-desk/claude/index.json` | `XDG_CACHE_HOME` (other roots: `index-<hash>.json`) |
| Active conversation | `~/.cache/cli-agent-desk/claude/active.json` | `--state-file` |
| Pane widths | `~/.cache/cli-agent-desk/claude/layout.json` | `--layout-file` |
| Added / hidden workspaces | `~/.config/cli-agent-desk/claude/workspaces.json` | `--workspaces-file`, `XDG_CONFIG_HOME` |
| desk-cli default provider | `~/.config/cli-agent-desk/desk-cli/config.json` (`default_provider`) | `desk-cli --set-default`, the New row selector, `XDG_CONFIG_HOME` |
| Desk settings (layout, refresh, accent, idle) | `~/.config/cli-agent-desk/claude/config.json` (`agy/` for `desk-agy`) | `--settings`, `XDG_CONFIG_HOME` |
| tmux socket / session | `cli-agent-desk-claude` / `claude-desk` | `--tmux-socket` (socket only) |

`desk-agy` and `desk-claude` can run together: they use separate sockets, sessions (`agy-desk`), env markers (`CLI_AGENT_DESK_AGY_IN_TMUX` / `CLI_AGENT_DESK_CLAUDE_IN_TMUX`) and directories. `desk-claude --kill` stops only the claude workspace.

## Provider architecture

Agent-specific code lives in `cli_agent_desk/providers/`: `base.py` (the `Provider` protocol), `claude.py`, `agy.py`, and `__init__.py`, the `--provider` registry (default `agy`). To add another agent CLI, see [Adding a provider](docs/adding-a-provider.md).

## Development

```bash
python3 -m unittest discover -s tests -q
```

Last run: 776 tests, all passing (Python 3.14, tmux 3.6a). The tmux integration tests use throwaway sockets with `TMUX_TMPDIR` in a temporary directory.

## Limitations

- After an upgrade, an existing workspace keeps running the old pane code. Run `desk-claude --restart`, because a running session is reused.
- The workspace's tmux server starts with your `~/.tmux.conf` applied; `desk-claude` does not pass `-f`.
- Without the `statusLine` hook, the quota block only shows `not set up (see README)`; without `rate_limits` it stays empty. Python 3.10 is the stated minimum; only 3.14 was tested.

<details>
<summary>Upgrading from the earlier <code>claude-tui</code> / <code>agy-tui</code> names</summary>

The rename to `cli-agent-desk` renamed the commands (`claude-tui` to `desk-claude`, `agy-tui` to `desk-agy`): point the `~/.local/bin` links, launchers and desktop entries at the new names. It also changed the tmux socket names (`claude-tui` to `cli-agent-desk-claude`, `agy-tui` to `cli-agent-desk-agy`). A workspace started before the rename runs on the old socket, which the new code neither finds nor stops: end it with `tmux -L claude-tui kill-server` (or `agy-tui`), or quit its panes, then start again. The first launch moves `~/.cache/claude-tui` and `~/.config/claude-tui` to `~/.cache/cli-agent-desk/claude` and `~/.config/cli-agent-desk/claude` (agy likewise) and leaves the old paths as symlinks, so the old workspace keeps its layout and active conversation until it is restarted.

</details>

## License

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). Versions released earlier under the MIT License remain available under it.
