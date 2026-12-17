<p align="right"><a href="README.md">English</a> | <b>한국어</b></p>

<div align="center">

# cli-agent-desk

**AI 에이전트 CLI를 위한 의존성 없는 Python 3 3단 패널 TUI 데스크**<br>
왼쪽에는 대화 목록, 가운데에는 실행 중인 CLI 세션, 오른쪽에는 컨텍스트·사용량 모니터를 띄워 줍니다.<br>
헤드리스 서버, SSH, 리눅스 데스크톱, 그리고 Termux 환경에 맞춰 설계했습니다.

`Python 3.10+` · `외부 의존성 없음` · `tmux / standalone / GTK3` · `MIT`

[기능](#기능) · [스크린샷 & 데모](#스크린샷--데모) · [설치](#설치) · [desk-agy 사용하기](#desk-agy-사용하기) · [조작](#조작) · [사용량 한도](#사용량-한도)

</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-claude-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-claude-light.png">
    <img alt="desk-claude 3단 워크스페이스" src="docs/screenshots/desk-claude-dark.png" width="100%">
  </picture>
  <br>
  <sub><code>desk-claude</code> — Claude Code용 3단 워크스페이스 (GitHub 다크/라이트 테마에 맞춰 자동 전환됩니다)</sub>
</p>

두 가지 프로바이더가 기본 포함되며, 각 명령으로 실행합니다:

- **`desk-claude`** — **Claude Code (`claude`)**
- **`desk-agy`** — **Google Antigravity CLI (`agy`)** ([자세히 보기](#desk-agy-사용하기))

`cli-agent-desk --provider claude|agy`는 두 래퍼가 감싸는 프로바이더 중립 진입점입니다. 두 워크스페이스는 tmux 소켓·세션·캐시가 완전히 분리되어 동시에 실행할 수 있습니다.

---

## 스크린샷 & 데모

### 동작 데모 (워크스페이스 필터, 패널 접기 & Zen 모드)

`[▼]` 클릭 또는 `w` 키로 워크스페이스를 필터링하고, `[«]` / `[»]`(`F2` / `F3`)로 좌우 패널을 접거나 `F4`로 전체 폭 Zen 모드로 전환할 수 있습니다. 패널을 숨겨도 실행 중인 세션은 끊기지 않습니다.

<p align="center">
  <img alt="desk-claude 인터랙션 데모" src="docs/screenshots/desk-claude-demo-dark.gif" width="100%">
</p>

<details>
<summary><b><code>desk-agy</code> 인터랙션 데모 보기 (GIF)</b></summary>
<p align="center">
  <img alt="desk-agy 인터랙션 데모" src="docs/screenshots/desk-agy-demo-dark.gif" width="100%">
</p>
</details>

### Google Antigravity CLI (`desk-agy`)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-agy-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-agy-light.png">
    <img alt="desk-agy 3단 워크스페이스" src="docs/screenshots/desk-agy-dark.png" width="100%">
  </picture>
</p>

### 워크스페이스 선택기 (`w` / `[▼]` 클릭)

<table>
  <tr>
    <td align="center" width="50%">
      <img alt="desk-claude 워크스페이스 선택기" src="docs/screenshots/desk-claude-workspace-dark.png" width="100%">
      <br><sub><code>desk-claude</code> 워크스페이스 메뉴</sub>
    </td>
    <td align="center" width="50%">
      <img alt="desk-agy 워크스페이스 선택기" src="docs/screenshots/desk-agy-workspace-dark.png" width="100%">
      <br><sub><code>desk-agy</code> 워크스페이스 메뉴</sub>
    </td>
  </tr>
</table>

---

## 기능

### 3분할 `tmux` 워크스페이스 (기본)
전용 tmux 서버(`tmux -L cli-agent-desk-claude`, 세션 `claude-desk`)에서 실행되며 `~/.tmux.conf`를 수정하지 않습니다.

- **왼쪽 패널 (대화 목록)**: 워크스페이스 필터(`w`), 실시간 검색(`/`), `+ New Conversation`을 제공합니다. 각 대화는 상태 표시, 제목, 회색 메타 줄(수정 시각 · 워크스페이스)로 표시되며, 가운데에 열려 있는 대화는 포커스 위치와 무관하게 프로바이더 강조색 굵은 글씨로 강조됩니다. 목록 순서가 바뀌어도 포커스는 해당 대화를 따라가며, `+ New Conversation`에서 새 세션이 생성되면 자동으로 새 항목으로 이동합니다.
- **가운데 패널 (실행 중인 CLI)**: 새 대화는 `claude --session-id <uuid>`, 기존 대화는 `claude --resume <id>`로 CLI 자체를 직접 실행해 네이티브 입력창을 그대로 사용합니다.
- **오른쪽 패널 (컨텍스트 모니터)**: 모델, 실행 상태, 컨텍스트 사용량 막대, 토큰 내역, 스텝 수, 마지막 턴 시각, 5시간/주간 사용량 한도를 표시합니다. `--interval`(기본 60초)과 대화 전환 시 갱신되며, 살아 있는 세션의 상태 표식이 바뀌면 즉시(최대 1초에 한 번) 대화 목록까지 함께 갱신합니다.

#### 실시간 세션 상태 표시

| 표시 | 상태 | 의미 |
|---|---|---|
| 초록 `●` | **작업 중** | 에이전트가 응답 생성 또는 도구 실행 중 |
| 금색 `◆` | **응답 대기** | 사용자 답변 또는 권한 승인 대기 (Claude 전용, 오른쪽 패널에 상세 표시) |
| 회색 `●` | **유휴 (열림)** | 숨겨진 tmux 창에 프로세스가 살아 있는 상태 |
| 흐린 `○` | **닫힘** | 종료된 기존 대화; 선택하면 `--resume`으로 이어서 실행 |

- **스마트 유휴 세션 정리**: 다른 대화로 전환해도 이전 세션은 숨겨진 창에서 계속 살아 있습니다. 숨겨진 유휴 세션은 **5분**이 지나면 닫히며(`--idle-ttl`), 최대 **4개**까지만 유지됩니다(`--idle-cap`, 가장 오래 숨겨진 순으로 정리). 작업 중이거나, 응답 대기 중이거나, 자식 프로세스(백그라운드 작업·stdio MCP 서버)가 있는 세션은 닫지 않으며 상한에도 포함하지 않습니다.

### 편의성 및 이식성
- **접기, Zen 모드 & 폭 저장**: `F2`(`[«]`) / `F3`(`[»]`)로 좌우 패널을, `F4`로 둘 다 숨길 수 있습니다(숨긴 패널도 백그라운드에서 계속 동작). `[` / `]`로 폭을 조절하고 `=`로 초기화하며(기본 26% / 48% / 26%), 설정은 `layout.json`에 원자적으로 저장됩니다.
- **워크스페이스 관리**: 경로를 직접 입력해 폴더를 추가(`Tab` 자동 완성)하거나, 추가한 폴더를 제거하고, 불필요한 워크스페이스를 숨길 수 있습니다(`workspaces.json`에 저장되어 모든 패널이 공유).
- **마우스, 터치 & 클립보드**: `m`으로 SGR 마우스 보고를 켜고 끕니다. 클릭으로 포커스/선택, 더블클릭으로 전환, `[▼]` 클릭으로 워크스페이스 메뉴 열기, 휠 스크롤을 지원합니다. tmux에서 드래그하면 선택 영역이 자동 복사됩니다(`xclip`, `xsel`, `wl-copy`, `pbcopy`, `termux-clipboard-set`). `F6` / `Alt+3`은 한 손가락 드래그를 선택/스크롤 사이에서 전환합니다(자동 숨김 스크롤바는 tmux 3.6+ 필요).
- **단독 모드 (`--standalone`)**: tmux가 없거나, 터미널 폭이 70열 미만이거나, stdin이 TTY가 아닐 때 단일 프로세스로 실행됩니다. `Enter`는 같은 터미널에서 실행하고 `o`는 분리된 `xfce4-terminal`로 엽니다.
- **선택적 `--gtk` 터치 호스트**: 관성 세로 스크롤, 패널 경계 가로 드래그, 탭 클릭, 마우스 드래그 선택을 지원하는 `Vte.Terminal` 창입니다.
- **CJK 정렬 & 라이트/다크 호환**: `unicodedata.east_asian_width`로 한글·CJK 폭을 정확히 계산하며, 표준 16색 SGR과 가독성 높은 256색 강조 코드를 사용해 라이트/다크 터미널 모두에서 잘 보입니다.
- **프로바이더별 아이덴티티**: 프로바이더마다 고유한 강조색(Claude 주황, Antigravity 파랑)과 오른쪽 패널 블록 마스코트를 제공합니다.

---

## 요구 사항

- **Python** 3.10 이상 (표준 라이브러리만 사용, 3.14에서 테스트)
- `PATH`에 **`claude`** 및/또는 **`agy`**
- **`tmux`** (권장, 3.8에서 테스트). 없으면 `--standalone` 모드로 동작합니다. tmux 3.2 이전 버전은 `copy-command`가 없어 tmux 자체 클립보드 처리를 사용합니다.
- **`--gtk` 전용**: PyGObject (`Gtk 3.0`, `Gdk 3.0`, `Vte 2.91`) 및 X11/Wayland 디스플레이
- **선택**: 클립보드용 `xclip` / `xsel` / `wl-copy` / `pbcopy` / `termux-clipboard-set`, `o` 키용 `$DISPLAY`가 설정된 `xfce4-terminal`

---

## 설치

```bash
git clone https://github.com/hjlee213/cli-agent-desk.git
cd cli-agent-desk
chmod +x bin/desk-claude bin/desk-agy
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/desk-claude" ~/.local/bin/desk-claude
ln -sfn "$(pwd)/bin/desk-agy"    ~/.local/bin/desk-agy
```

`~/.local/bin`을 `PATH`에 추가한 뒤 `desk-claude` 또는 `desk-agy`를 실행하세요. 체크아웃 폴더 안에서 `python3 -m cli_agent_desk --provider claude|agy`로 직접 실행할 수도 있습니다.

### Termux (Android)

Android에는 `/usr/bin/env`가 없어 `termux-exec`가 로드되지 않은 X11 런처 등에서는 심볼릭 링크가 실패할 수 있습니다. 안전하게 작은 래퍼 스크립트를 설치하세요:

```bash
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-claude" > ~/.local/bin/desk-claude
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-agy"    > ~/.local/bin/desk-agy
chmod +x ~/.local/bin/desk-claude ~/.local/bin/desk-agy
```

### 데스크톱 항목 & 런처 아이콘 (Linux / Termux X11)

`--gtk` 창과 독에서 아이콘 이름으로 찾을 수 있도록 SVG 아이콘을 설치합니다:

```bash
mkdir -p ~/.local/share/icons
cp assets/desk-claude.svg assets/desk-agy.svg ~/.local/share/icons/
```

`~/.local/share/applications/desk-claude.desktop` 예시:

```ini
[Desktop Entry]
Type=Application
Name=Claude Desk
Exec=/home/you/.local/bin/desk-claude --gtk --title "Claude Desk" --wm-class desk-claude
Icon=desk-claude
```

---

## desk-agy 사용하기

`bin/desk-agy`는 같은 코드베이스를 `--provider agy`로 실행하는 **Google Antigravity CLI (`agy`)** 용 래퍼입니다.

- **독립 워크스페이스**: 전용 tmux 소켓(`cli-agent-desk-agy`), 세션(`agy-desk`), 캐시/설정 경로를 사용하므로 `desk-claude`와 동시에 실행할 수 있습니다. `desk-agy --kill`은 agy 워크스페이스만 중지합니다.
- **읽기 전용 데이터**: `~/.gemini/antigravity-cli`(대화 요약과 `brain/`)와 `~/.cache/ai-usage/agy.json`([사용량 한도](#사용량-한도) 참고)을 읽기만 합니다.
- **실행 상태**: `agy`는 대기 상태(`WAITING`)를 디스크에 기록하지 않으므로 작업 중(초록 `●`), 유휴(회색 `●`), 닫힘(흐린 `○`) 3가지만 표시합니다. 금색 `◆`는 Claude 전용입니다.
- **프롬프트 상자 하단 고정**: `agy` 기본 모드는 인라인 렌더링이라 스크롤하면 입력창도 함께 올라갑니다. `agy` 안에서 `/config` → **Rendering Mode**를 `full screen (altscreen)`으로 바꾸면 Claude Code처럼 입력창이 하단에 고정되고 휠로 대화를 스크롤할 수 있습니다.
- **플래그, 조작 및 경로**: 아래의 모든 설명이 `desk-agy`에도 동일하게 적용됩니다(`desk-claude` → `desk-agy`, `claude` → `agy`). `--gtk` 기본 창 제목·WM class·아이콘 이름은 각각 `Antigravity Desk`, `desk-agy`, `desk-agy`입니다.

---

## 사용법과 CLI 플래그

```text
desk-claude                          3분할 tmux 워크스페이스에 붙거나 새로 만듭니다
desk-claude --standalone             tmux 없이 단일 프로세스 TUI
desk-claude --gtk                    터치용 GTK3+VTE 창에서 워크스페이스 실행
desk-claude --kill                   워크스페이스 서버와 모든 패널 중지
desk-claude --restart                실행 중인 워크스페이스를 중지하고 새로 시작
desk-claude --once                   한 프레임을 표준 출력으로 내보내고 종료 (크기: --cols / --rows)
desk-claude --interval 60            자동 갱신 간격(초), 최소 1 (기본 60)
desk-claude --idle-ttl 5             숨겨진 유휴 세션을 열어 두는 시간(분), 0 = 시간으로는 닫지 않음 (기본 5)
desk-claude --idle-cap 4             숨겨진 유휴 세션을 열어 두는 최대 개수 (기본 4)
desk-claude --provider claude        에이전트 CLI (bin/desk-claude는 claude로 지정, agy도 허용)
desk-claude --tmux-socket NAME       사용할 tmux 소켓 (기본: cli-agent-desk-claude)
desk-claude --state-file PATH        활성 대화 JSON (기본: ~/.cache/cli-agent-desk/claude/active.json)
desk-claude --layout-file PATH       저장된 패널 폭 (기본: ~/.cache/cli-agent-desk/claude/layout.json)
desk-claude --workspaces-file PATH   추가/숨긴 워크스페이스 (기본: ~/.config/cli-agent-desk/claude/workspaces.json)
desk-claude --title/--font/--bg/--fg/--icon/--wm-class   창 옵션, --gtk와 함께 사용
desk-claude --version
```

`--restart`는 대화형 터미널이 필요하며 워크스페이스 안에서 실행하면 안 됩니다. `--pane`, `--center-runner`, `--toggle-pane`은 tmux 바인딩이 내부적으로 사용합니다.

---

## 조작

| 동작 | 키보드 | 마우스 |
|---|---|---|
| 선택 이동 | `↑` `↓` / `k` `j` | 클릭 (휠은 목록 보기 영역만 스크롤) |
| 전환 / 실행 | `Enter` | 더블클릭 (tmux 사이드바: `+ New Conversation`은 한 번 클릭) |
| 새 대화 / 새 창 | `n` / `o` | `+ New Conversation` 클릭 |
| 워크스페이스 메뉴 | `w`; `←` `→` / `p`로 순환 | `Workspace: ... [▼]` 클릭 |
| 검색 | `/` (`Enter`로 유지, `Esc`로 해제) | — |
| 포커스 순환 / 패널 클릭 | `Tab` | 패널 클릭 |
| 새로고침 | `r` | `[r]` 클릭 |
| 폭 조절 / 초기화 | `[` `]` / `=` | tmux 패널 경계 드래그 |
| 왼쪽 / 오른쪽 접기 / Zen | `F2` `Alt+1` / `F3` `Alt+2` / `F4` `Alt+0` | `[«]` `[»]`, 또는 tmux 상태 표시줄 |
| 터치 선택 / 스크롤 전환 (tmux) | `F6` / `Alt+3` | — |
| 기록 스크롤 (단독 모드) | `K` / `J` | 휠 |
| 마우스 보고 켜기 / 끄기 | `m` | — |
| 분리 / 종료 | `Ctrl+B` 다음 `d` / `Ctrl+C` | — |

`Ctrl+B` 다음 `d`를 누르면 세션을 살려 둔 채 셸로 빠져나옵니다. 전체 서버를 멈추려면 `desk-claude --kill`을 실행하세요.

tmux 가운데 패널 복사 모드에서는 `Enter` 또는 `y`로 복사 후 종료, `Esc`로 종료, `Ctrl+C`로 선택 영역 복사 또는 종료합니다. 복사 모드 밖에서는 CLI가 마우스 보고나 대체 화면을 켠 경우 휠이 CLI로 전달되며, 아니면 복사 모드로 들어갑니다.

**워크스페이스 메뉴 (`w`)**: `↑`/`↓` 이동, `Enter` 적용, `a` 폴더 추가(`Tab` 경로 자동 완성, `Enter` 저장 및 선택), `d`/`x` 추가한 폴더 제거, `h` 강조된 워크스페이스 숨기기(`ALL` 제외), `H` 숨긴 항목 보기(`Enter`/`h` 해제, `d` 삭제), `Esc` 뒤로 가기 또는 닫기.

---

## 데이터를 읽는 방식

에이전트의 파일은 **엄격히 읽기 전용**으로만 접근합니다. `cli-agent-desk`는 자체 캐시·설정 경로 외에는 쓰지 않으며, 네트워크 호출이나 자격 증명 읽기를 하지 않습니다.

- **루트**: `$CLAUDE_CONFIG_DIR` 또는 `~/.claude` (`desk-agy`는 `~/.gemini/antigravity-cli`).
- **대화**: 최상위 `projects/<dir>/<uuid>.jsonl`만 읽습니다(서브에이전트 로그 제외, 사용자 프롬프트 없는 세션 숨김). 제목 우선순위: 사용자 지정 제목 → AI 제목 → 첫 프롬프트(120자). 워크스페이스: 최빈 `cwd`. 스텝: 고유 어시스턴트 메시지 ID 수.
- **실행 상태**: 프로세스가 살아 있고 `status: "busy"`인 `sessions/<pid>.json` 마커.
- **컨텍스트 사용량**: `usage`가 있는 마지막 어시스턴트 메시지(`<synthetic>` 제외). 사용 토큰 = `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`. 컨텍스트 윈도우는 `cache/model-catalog/*.json`(`runtime.max_input_tokens`)을 읽으며, 미등록 모델은 **1,000,000** (`est.`)을 사용합니다.
- **성능**: 세션 로그 끝 256 KB만 읽고(usage 줄이 없을 때만 전체 읽기), `(mtime, size)` 기준으로 파일별 캐시하며, 손상된 JSONL 줄은 안전하게 건너뜁니다.

---

## 사용량 한도

오른쪽 패널은 갱신할 때마다 캐시 파일을 읽습니다(`desk-claude`: `~/.cache/ai-usage/claude.json`, `desk-agy`: `~/.cache/ai-usage/agy.json`, `$XDG_CACHE_HOME` 반영). 훅이 파일을 생성하기 전까지는 제목 아래에 `not set up (see README)`이 표시됩니다.

### 내장 `statusLine` 훅 설정

`bin/statusline-usage`는 두 CLI 공용 훅입니다(Python 표준 라이브러리만 사용, `jq` 불필요). 설정에 추가할 JSON 스니펫을 출력합니다:

```bash
desk-claude --install-statusline     # ~/.claude/settings.json (또는 $CLAUDE_CONFIG_DIR)용
desk-agy --install-statusline        # ~/.gemini/antigravity-cli/settings.json용
```

설정 파일을 직접 건드리지 않고 병합할 `statusLine` 항목(이미 있다면 연동 방법)을 출력합니다. 적용 후 CLI를 재시작해 응답을 한 번 완료하면 사용량 캐시가 기록됩니다.

> **참고**: Claude Code는 `rate_limits`를 claude.ai Pro / Max / Ultra 구독자의 첫 API 응답 이후에만 `statusLine`으로 전달합니다(API 키 로그인 시에는 기록되지 않음).

<details>
<summary><b>캐시 JSON 형식 (커스텀 훅 / 외부 도구 연동용)</b></summary>

같은 JSON 형식으로 캐시 파일을 쓰는 어떤 도구와도 그대로 연동됩니다(`updated_at`, `model`은 선택).

**`claude.json`** (`used_pct`를 `100 - used_pct` 남은 비율로 표시, `resets_at`이 지난 구간은 100%로 계산):

```json
{
  "updated_at": 1800000000,
  "model": "Opus 5.5",
  "five_hour": {"used_pct": 8, "resets_at": 1800010000},
  "seven_day": {"used_pct": 26, "resets_at": 1800500000}
}
```

**`agy.json`** (`gemini-5h` 및 `gemini-weekly`의 `remaining_fraction` `0..1`):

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

## 상태 및 설정 경로

| 항목 | 기본값 (`desk-claude`) | 재정의 |
|---|---|---|
| 에이전트 데이터 (읽기 전용) | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| 사용량 한도 캐시 (읽기 전용) | `~/.cache/ai-usage/claude.json` | `XDG_CACHE_HOME` |
| 세션 인덱스 | `~/.cache/cli-agent-desk/claude/index.json` | `XDG_CACHE_HOME` (다른 루트: `index-<hash>.json`) |
| 활성 대화 | `~/.cache/cli-agent-desk/claude/active.json` | `--state-file` |
| 패널 폭 | `~/.cache/cli-agent-desk/claude/layout.json` | `--layout-file` |
| 추가 / 숨긴 워크스페이스 | `~/.config/cli-agent-desk/claude/workspaces.json` | `--workspaces-file`, `XDG_CONFIG_HOME` |
| tmux 소켓 / 세션 | `cli-agent-desk-claude` / `claude-desk` | `--tmux-socket` (소켓만) |

`desk-agy`는 `agy` 하위 경로와 별도 소켓/세션(`cli-agent-desk-agy` / `agy-desk`, 환경 변수 `CLI_AGENT_DESK_AGY_IN_TMUX` / `CLI_AGENT_DESK_CLAUDE_IN_TMUX`)을 사용합니다.

---

## 프로바이더 구조 및 개발

에이전트별 코드는 `cli_agent_desk/providers/`에 모여 있습니다(`base.py` `Provider` 프로토콜, `claude.py`, `agy.py`, `__init__.py` 레지스트리). 새 에이전트 CLI를 추가하려면 [Adding a provider](docs/adding-a-provider.md)(영문)를 참고하세요.

테스트 실행 (765개 테스트, 임시 디렉터리의 일회용 tmux 소켓 사용):

```bash
python3 -m unittest discover -s tests -q
```

---

## 제한 사항 및 참고

- **업그레이드 후**: 이미 실행 중인 워크스페이스는 이전 패널 코드를 유지하므로 `desk-claude --restart` / `desk-agy --restart`로 재시작하세요.
- **`~/.tmux.conf`**: 워크스페이스 tmux 서버는 사용자의 `~/.tmux.conf`를 적용한 채 시작합니다(`-f /dev/null`을 넘기지 않음).
- **Python 버전**: 최소 요구 버전은 Python 3.10이며, 주로 Python 3.14와 tmux 3.8 환경에서 검증했습니다.

<details>
<summary>이전 <code>claude-tui</code> / <code>agy-tui</code> 명령 이름에서 업그레이드하는 경우</summary>

`cli-agent-desk`로 개명하면서 명령 이름(`claude-tui` → `desk-claude`, `agy-tui` → `desk-agy`)과 tmux 소켓 이름(`claude-tui` → `cli-agent-desk-claude`, `agy-tui` → `cli-agent-desk-agy`)이 바뀌었습니다. `~/.local/bin` 링크와 `.desktop` 항목을 새 이름으로 갱신하고, 개명 전 서버가 남아 있다면 `tmux -L claude-tui kill-server`(또는 `agy-tui`)로 종료하세요. 첫 실행 시 `~/.cache/claude-tui`와 `~/.config/claude-tui`는 `~/.cache/cli-agent-desk/claude`와 `~/.config/cli-agent-desk/claude`로 자동 이전되며(agy 동일) 기존 경로에는 심볼릭 링크가 유지됩니다.

</details>

## 라이선스

MIT — [LICENSE](LICENSE)를 참고하세요.
