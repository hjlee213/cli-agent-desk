# Adding a provider

A provider is the adapter for one agent CLI. It says where the CLI keeps its conversations and quota figures, how to list, read, start and resume conversations, and which names the tmux workspace uses. The rest of the app reaches the CLI only through the `Provider` protocol.

The running example is a **hypothetical** `codex` provider. The repository has no codex support, and the paths and names below are placeholders. A real provider also needs the CLI's own file formats, which this guide does not cover.

Read the shipped providers alongside this guide: `cli_agent_desk/providers/claude.py` and `cli_agent_desk/providers/agy.py`.

## Files involved

| File | For a new provider |
|---|---|
| `cli_agent_desk/providers/codex.py` | New: the `Provider` class, `TmuxNames`, `UiLabels`. |
| `cli_agent_desk/providers/__init__.py` | Register the class in `_FACTORIES`. |
| `cli_agent_desk/statusline.py` | Quota builder in `_BUILDERS`, settings path in `settings_path()`. |
| `bin/desk-codex` | New: shim copied from `bin/desk-claude`. |
| `tests/test_provider_codex.py` | New tests, plus small additions to existing test modules. |

The app and tmux layers take the provider as a parameter, so they need no change. `providers/base.py` holds the shared shapes, and `_storage.py` holds `APP_DIR` and the directory helpers.

## Skeleton

Hypothetical `cli_agent_desk/providers/codex.py`. Method bodies are omitted:

```python
from collections.abc import Mapping

from .._storage import APP_DIR, cache_dir, config_dir as user_config_dir
from ..models import ContextStats, ConversationSummary, QuotaInfo, TranscriptMessage
from .base import LiveSession, TmuxNames, UiLabels

CODEX_TMUX = TmuxNames(
    socket="cli-agent-desk-codex",
    session="codex-desk",
    in_tmux_env="CLI_AGENT_DESK_CODEX_IN_TMUX",
    new_title="new codex session",
    option_prefix="codex",
    bin_name="desk-codex",
)
CODEX_LABELS = UiLabels(
    provider="codex",
    quota_title="Quota (codex.json)",
    run_status="Run status",
    cache_read="Cache read",
    accent_sgr="38;5;35",  # placeholder: a colour neither claude nor agy uses
    accent_tmux="colour35",
)


class CodexProvider:
    name = "codex"
    command = "codex"
    bin_name = CODEX_TMUX.bin_name
    tmux = CODEX_TMUX
    labels = CODEX_LABELS
    window_title = "Codex TUI"
    wm_class = "desk-codex"
    icon_name = "desk-codex"
    state_dir = cache_dir() / APP_DIR / "codex"
    config_dir = user_config_dir() / APP_DIR / "codex"
    quota_path = cache_dir() / "ai-usage" / "codex.json"
    needs_discovery = False  # True if the CLI reveals the conversation id only after launch
    reports_status_since = True  # True if live_states() sets status_since

    def list_conversations(self, limit: int = 200) -> list[ConversationSummary]: ...
    def live_states(self) -> dict[str, LiveSession]: ...
    def live_stamp(self) -> object | None: ...
    def load_transcript(self, conv_id: str, *, stats_only: bool = False) -> tuple[list[TranscriptMessage], ContextStats]: ...
    def transcript_stamp(self, conv_id: str) -> tuple[int, int] | None: ...
    def load_quota(self) -> QuotaInfo | None: ...
    def new_argv(self, session_id: str | None = None) -> list[str]: ...
    def resume_argv(self, conv_id: str) -> list[str]: ...
    def child_env(self, base: Mapping[str, str] | None = None) -> dict[str, str]: ...
    def clean_user_text(self, raw: str) -> str: ...
```

## The Provider protocol

Defined in `cli_agent_desk/providers/base.py`. `isinstance(obj, Provider)` checks only that each member exists, not their types.

**Identity and launch**

- `name`: the registry key and `--provider` value (`codex`). It also names the directory under `APP_DIR`.
- `command`: the executable that runs the CLI (`codex`). It is the first item of the argv from `new_argv()` and `resume_argv()`.
- `bin_name`: the launcher name the user types (`desk-codex`). It appears in `--version`, help and messages, and it selects the shim that panes re-run (see [The shim](#the-shim)).
- `tmux`: a `TmuxNames` (see below).
- `labels`: a `UiLabels` (see below).
- `window_title`, `wm_class`, `icon_name`: defaults for the `--gtk` window.

**Storage**

- `state_dir`: cache directory for the launcher's own files: `active.json`, `layout.json`, and Claude's session index.
- `config_dir`: config directory for `workspaces.json`.
- `quota_path`: the quota file the Right pane reads (see [Quota](#quota)).

**Flags**

- `needs_discovery`: `True` when the CLI reveals a new conversation's id only after it starts (agy). The app then finds the conversation afterwards. `False` when the launcher can pass the id up front (`claude --session-id`). `new_session_id()` in `base.py` returns a uuid only when this is `False`.
- `reports_status_since`: `True` when `live_states()` fills `status_since`. `False` switches off the idle age limit, so `--idle-ttl` has no effect (`tmux_launcher.py`).

**Methods**

| Method | Returns | Purpose |
|---|---|---|
| `list_conversations(limit=200)` | `list[ConversationSummary]`, newest first | The left pane. |
| `live_states()` | `dict[str, LiveSession]` | Run state of conversations whose process is alive. Used by idle reclaim in `tmux_launcher.py`. |
| `live_stamp()` | any comparable value, or `None` | A cheap value that changes when a run state may have changed. The app refreshes the list when it changes. `None` means there is no such signal. |
| `load_transcript(conv_id, *, stats_only=False)` | `(list[TranscriptMessage], ContextStats)` | The last messages and the context stats. `stats_only` skips the messages. |
| `transcript_stamp(conv_id)` | `(mtime_ns, size)` or `None` | A change marker for a transcript. The app calls it to see whether to load the transcript again. |
| `load_quota()` | `QuotaInfo` or `None` | The quota block. |
| `new_argv(session_id)` | argv starting with `command` | Starts a session. `session_id` is `None` when `needs_discovery` is true. |
| `resume_argv(conv_id)` | argv starting with `command` | Resumes a conversation. |
| `child_env(base=None)` | `dict[str, str]` | Environment for the CLI process. Claude drops its parent-session markers; agy sets `TERMUX_VERSION` on Termux. |
| `clean_user_text(raw)` | `str` | Reduces a stored user message to what was typed, removing the CLI's injected wrappers. |

`LiveSession` has `status` (`RUN_BUSY`, `RUN_IDLE` or `RUN_WAITING` from `base.py`), plus optional `waiting_for`, `status_since` and `pid`. `live_stamp()` should stay cheap, since the app calls it often. Claude's version only stats the marker files.

## TmuxNames

Defined in `base.py`, and each provider sets one. Derive every value from the provider name, as the shipped providers do:

| Field | Convention | Codex (hypothetical) |
|---|---|---|
| `socket` | `cli-agent-desk-<name>` (`tmux -L`) | `cli-agent-desk-codex` |
| `session` | `<name>-desk` | `codex-desk` |
| `in_tmux_env` | `CLI_AGENT_DESK_<NAME>_IN_TMUX` | `CLI_AGENT_DESK_CODEX_IN_TMUX` |
| `new_title` | `new <name> session` | `new codex session` |
| `option_prefix` | `<name>` | `codex` |
| `bin_name` | `desk-<name>` | `desk-codex` |

- `socket` and `session` name the private tmux server and the workspace session on it.
- `in_tmux_env` is set on the panes the launcher starts. A process that has it set counts as already inside that workspace: `__main__.py` does not start a workspace from there, and `--restart` refuses. The GTK host removes it from the child environment.
- `option_prefix` names the session and pane options. `TmuxNames.opt("conv")` returns `@codex_conv`.
- `new_title` is the window title for a brand-new conversation.

Each provider's values must differ from every other provider's, because two workspaces run side by side only when every name differs (`base.py`). Nothing in the code checks this, so the provider's tests should assert the literal values, as `tests/test_provider_agy.py` does.

## UiLabels

Defined in `base.py`. `provider`, `quota_title`, `run_status` and `cache_read` are required. The rest have defaults.

- `provider`: the display name in the UI. It also builds `new_session_title` (`New codex session`) and `new_session_hint`.
- `quota_title`: the heading of the quota block. Name the cache file, as `Quota (claude.json)` does.
- `run_status`, `cache_read`: labels for the run-status line and the cache-read token row.
- `accent_sgr` (default `36`) and `accent_tmux` (default `cyan`): the accent colour of the chrome and of the active pane border. Claude uses `38;5;173` and `colour173`; agy uses `38;5;39` and `colour39`. Pick a colour that neither uses.
- `brand_name` and `brand_art`: a caption and a 3x3 mascot in the Right pane, shown when there is room. Each cell is the SGR code of one two-column block, or `""` for an empty cell. Leave `brand_art` empty for no mascot.

## State and config directories

`_storage.py` defines `APP_DIR = "cli-agent-desk"`. The shipped providers build their directories from it and from the XDG roots, as in the skeleton above:

- `state_dir` is `<cache>/cli-agent-desk/codex`, e.g. `~/.cache/cli-agent-desk/codex`. `cache_dir()` honours `XDG_CACHE_HOME`.
- `config_dir` is `<config>/cli-agent-desk/codex`, e.g. `~/.config/cli-agent-desk/codex`. `config_dir()` honours `XDG_CONFIG_HOME`. The skeleton imports it as `user_config_dir` to avoid clashing with the attribute name.

Claude sets these in `__init__` and agy as class attributes; either works.

A new provider needs no `LEGACY_NAMES` entry. `migrate.py` maps only the pre-rename `claude-tui` and `agy-tui` directories, and returns nothing for any other name. `tests/test_migrate.py` asserts that table exactly, so leave it unchanged.

## Quota

`quota_path` is `<cache>/ai-usage/codex.json`, for example `~/.cache/ai-usage/codex.json`. All providers keep their quota file in the `ai-usage` folder. cli-agent-desk only reads the file. Until it exists, the Right pane shows `not set up (see README)` (`app.py`, `quota_hint`).

The CLI's `statusLine` hook writes the file. `bin/statusline-usage <name>` is that hook for both shipped CLIs: the CLI pipes a JSON payload to it on each status refresh. In `cli_agent_desk/statusline.py`:

1. `main()` accepts only names in `_BUILDERS` (today `claude` and `agy`). Any other name prints a usage line and exits with status 2.
2. The builder for the name turns the payload into quota figures. Claude's reads `rate_limits.five_hour` and `rate_limits.seven_day`. agy's keeps the `quota` entries that have a `remaining_fraction`.
3. `run_hook()` merges the figures into the existing record one window at a time, sets `updated_at` and `model`, and writes it atomically to `get_provider(name).quota_path`. `_merged()` handles the merge; add a branch there if the new record nests its windows. A builder that returns no figures leaves the existing file alone.
4. The hook prints the model name as the status line.

`--install-statusline` prints the `statusLine` entry to add to the CLI's settings. It never edits the file. `settings_path()` knows two settings files: Claude's, and agy's for every other name. A new provider needs its own branch, or the printed instructions point at agy's `settings.json`.

For codex, that means adding:

- a builder, `_codex_cache(payload) -> dict`, returning the figures, plus its entry in `_BUILDERS`;
- a branch in `settings_path()` for codex's settings file;
- a `load_quota()` that reads the same shape the builder writes.

Write the builder against the payload that CLI actually sends. A CLI that sends no quota figures never writes the file, so the block keeps showing `not set up`.

## Registering

In `cli_agent_desk/providers/__init__.py`:

```python
from .codex import CodexProvider

_FACTORIES: dict[str, Callable[[], Provider]] = {
    "agy": AgyProvider,
    "claude": ClaudeProvider,
    "codex": CodexProvider,
}
```

`provider_names()` supplies the `--provider` choices, so `--provider codex` works once the class is registered. `DEFAULT_PROVIDER` stays `agy`. Changing it changes what a plain `cli-agent-desk` runs, and the tests assert its value.

## The shim

`bin/desk-codex` is a copy of `bin/desk-claude` with the provider changed:

```python
raise SystemExit(main(["--provider", "codex", *sys.argv[1:]]))
```

Make it executable with `chmod +x bin/desk-codex`. Its first line is `#!/usr/bin/env python3`, as in the other shims. The README explains what to do on Termux without `termux-exec`.

Panes re-run `bin/<bin_name>` (`tmux_launcher.self_command`). Without the shim they fall back to `bin/desk-agy`, with `--provider codex` still appended. The workspace then works, but its panes launch through agy's wrapper.

## Tests

- `tests/test_provider_codex.py`: follow `tests/test_provider_agy.py` for the literal tmux names and labels, `bin_name`, argv, and helpers that build lock or database files in a temporary directory. Follow `tests/test_provider_claude.py` for the `ProviderTestCase` pattern: build the provider on a temporary root and write synthetic session files with helpers such as `write_session` and `write_marker`. Nothing should read the real home directory.
- `tests/test_provider_names.py`: add the new provider to the accent and mascot checks, which currently compare claude and agy only. `LeakTests` runs a workspace lifecycle with an injected provider and checks the tmux calls for another provider's names; run it with the new provider too.
- `tests/test_statusline.py`: its `run_hook(name, payload, quota_path)` helper patches `get_provider`. Cover the new builder with figures (the cache is written), without figures (the cache is untouched), and with a payload that is not a JSON object.
- `tests/test_cli_provider.py`: add a `--version` check with `--provider codex`, like `test_version_names_the_selected_provider`.
- Test modules that call `main()` should set `setUpModule = skip_state_migration` from `tests/helpers.py`, as `test_cli_provider.py` does, so the real cache is not touched.

Run the suite with `python3 -m unittest discover -s tests -q`.

## Checklist

- [ ] `providers/codex.py`: `CodexProvider` with every protocol member, plus `CODEX_TMUX` and `CODEX_LABELS`.
- [ ] TmuxNames follow the convention; the accent differs from claude's and agy's.
- [ ] `state_dir` and `config_dir` under `APP_DIR`; `quota_path` at `ai-usage/codex.json`.
- [ ] Registered in `_FACTORIES`; `DEFAULT_PROVIDER` unchanged.
- [ ] `statusline.py`: a `_BUILDERS` entry and a `settings_path()` branch.
- [ ] `bin/desk-codex`: copied from `bin/desk-claude`, `--provider codex`, executable.
- [ ] No `LEGACY_NAMES` entry.
- [ ] Tests: `test_provider_codex.py`, the accent and mascot checks, the leak lifecycle, and statusline and `--version` cases.
- [ ] `python3 -m unittest discover -s tests -q` passes.
- [ ] README: the command is listed in the intro and in the state and config paths table.
