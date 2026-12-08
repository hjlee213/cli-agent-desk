<p align="right"><a href="README.md">English</a> | <b>한국어</b></p>

# cli-agent-desk

에이전트 CLI를 위한 의존성 없는 Python 3 TUI 데스크입니다. 왼쪽에는 대화 목록, 가운데에는 실행 중인 에이전트 세션, 오른쪽에는 컨텍스트 모니터가 있습니다. 프로바이더는 두 가지가 기본으로 들어 있으며, 각각 다음 명령으로 실행합니다.

- `desk-claude`: **Claude Code(`claude`)**
- `desk-agy`: **Google Antigravity CLI(`agy`)** ([desk-agy 사용하기](#desk-agy-사용하기) 참고)

`cli-agent-desk --provider claude|agy`는 두 명령이 감싸는 프로바이더 중립 진입점입니다. 주로 내부 및 문서용입니다.

터미널은 물론 태블릿/데스크톱, 그리고 X11 / XFCE를 쓰는 Termux에서도 동작합니다.

## 기능

- **3분할 `tmux` 워크스페이스(기본)**: 전용 서버(`tmux -L cli-agent-desk-claude`, 세션 `claude-desk`)에서 실행됩니다. `~/.tmux.conf`는 수정하지 않습니다.
  - **왼쪽**: 대화 목록, 워크스페이스 필터(`w`), 검색(`/`), `+ New Conversation`. 각 대화에는 제목, 상태 표시, 그리고 회색으로 마지막 수정 시각과 워크스페이스 이름이 나옵니다. 가운데에 열려 있는 대화의 제목은 포커스 위치와 상관없이 강조색 굵은 글씨로 표시됩니다. 목록 순서가 바뀌어도 포커스는 해당 대화를 따라갑니다. 현재 대화에 있던 포커스는 그 대화에, 다른 대화에 있던 포커스는 그 대화에 그대로 남고, `+ New Conversation`에 있던 포커스는 새 세션이 목록에 나타나면 그쪽으로 옮겨 갑니다.
  - **가운데**: 실행 중인 세션. 새 대화는 `claude --session-id <uuid>`, 기존 대화는 `claude --resume <id>`로 실행됩니다. Claude 자체 입력창을 쓰므로 별도의 프롬프트 패널은 없습니다.
  - **오른쪽**: 컨텍스트 모니터(모델, 실행 상태, 컨텍스트 막대, 토큰, 스텝, 마지막 턴, 사용량 한도). `--interval`초마다(기본 60초), 그리고 활성 대화가 바뀔 때 갱신됩니다. 또한 살아 있는 세션의 실행 상태 표식이 바뀌면(작업 중, 응답 대기, 유휴, 세션 열림·닫힘) 대화 목록도 곧바로 갱신합니다(최대 1초에 한 번). 그래서 `--interval`은 보조 주기입니다.
  - 표시: 초록 `●` 작업 중, 금색 `◆` 사용자 응답 대기(질문 또는 권한 승인이며 오른쪽 패널에 어느 쪽인지 나옵니다), 회색 `●` 유휴이지만 프로세스는 열려 있음, 흐린 `○` 닫힘.
  - 전환하면 이전 세션은 숨겨진 창에서 계속 실행됩니다. 숨겨진 유휴 세션은 **5분**이 지나면 닫히고(`--idle-ttl`), 유휴 세션은 최대 **4개**까지만 남습니다(`--idle-cap`). 넘으면 숨겨진 지 가장 오래된 것부터 닫습니다. 작업 중이거나, 사용자 응답을 기다리거나, 자식 프로세스(백그라운드 작업 또는 stdio MCP 서버)가 있는 세션은 닫지 않으며 상한에도 세지 않습니다. 닫아도 잃는 것은 프로세스 안에만 있던 것(백그라운드 작업, 세션 한정 권한, 쓰다 만 입력)뿐이고, 대화는 `--resume`으로 이어집니다.
- **단독 모드(`--standalone`)**: 대화 기록 미리보기가 있는 단일 프로세스입니다. `Enter`는 `claude`를 같은 터미널에서 실행하고, `o`는 분리된 `xfce4-terminal`에서 엽니다. tmux가 없거나, 터미널 폭이 70열 미만이거나, stdin이 터미널이 아닐 때 사용됩니다.
- **접기, 젠 모드, 폭 조절**: `F2` / `F3`은 왼쪽 / 오른쪽 패널을, `F4`는 둘 다 숨깁니다(숨긴 tmux 패널은 계속 실행됩니다). `[` / `]`로 크기를 조절하고 `=`로 초기화합니다(tmux 기본값 26% / 48% / 26%). 폭은 `layout.json`에 원자적으로 저장됩니다.
- **워크스페이스**: 경로를 직접 입력해 폴더를 추가하고(`Tab`으로 자동 완성), 추가한 폴더를 잊고, 아무 워크스페이스나 숨길 수 있습니다. `workspaces.json`에 원자적으로 저장되며 모든 패널이 공유합니다.
- **마우스와 선택**: `m`으로 SGR 마우스 보고를 켜고 끕니다. 클릭하면 포커스하거나 선택하고, 더블클릭하면 전환하며, `[▼]`를 클릭하면 워크스페이스 메뉴가 열리고, 휠로 스크롤합니다(목록 위에서는 보기 영역만 움직이고 포커스는 그대로입니다). tmux에서는 드래그를 마치면 선택 영역이 복사됩니다(`xclip`, `xsel`, `wl-copy`, `pbcopy`, `termux-clipboard-set` 중 있는 것을 사용). `F6` / `Alt+3`은 한 손가락 드래그를 선택과 스크롤 사이에서 전환합니다. 자동으로 숨는 스크롤바는 tmux 3.6 이상이 필요합니다.
- **`--gtk` 터치 호스트**: 관성 세로 스크롤, 패널 경계를 옮기는 가로 드래그, 탭으로 클릭을 지원하는 `Vte.Terminal` 창입니다. 마우스 드래그로 선택하는 기능도 그대로 동작합니다.
- **CJK 정렬 대응**: 상자 폭 계산에 `unicodedata.east_asian_width`를 사용합니다.
- **프로바이더별 외관**: 프로바이더마다 고유한 강조색(claude 주황, agy 파랑)이 있고, 공간이 충분하면 오른쪽 패널에 작은 블록 마스코트가 나옵니다.

## 요구 사항

- **Python** 3.10 이상, 표준 라이브러리만 사용합니다(3.14에서 테스트).
- `PATH`에 **`claude`**.
- **`tmux`**(선택, 3.8에서 테스트). 없으면 `desk-claude`는 단독 모드로 실행됩니다. tmux 3.2 이전에는 `copy-command`가 없어 tmux가 자체 클립보드 처리를 유지합니다.
- **`--gtk` 전용**: Gtk 3.0, Gdk 3.0, Vte 2.91을 갖춘 PyGObject, 그리고 X11 또는 Wayland 디스플레이.
- **선택**: 클립보드용 `xclip` / `xsel` / `wl-copy`, `o` 키용 `$DISPLAY`가 설정된 `xfce4-terminal`.

## 설치

```bash
git clone <repo-url> cli-agent-desk
cd cli-agent-desk
chmod +x bin/desk-claude
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/desk-claude" ~/.local/bin/desk-claude
```

`~/.local/bin`을 `PATH`에 추가한 뒤 `desk-claude`를 실행하세요. 래퍼는 체크아웃을 직접 실행하며 `--provider claude`를 넘깁니다. 첫 줄은 `#!/usr/bin/env python3`이며, 체크아웃 안에서 `python3 -m cli_agent_desk --provider claude`로 실행해도 됩니다.

**Termux.** Android에는 `/usr/bin/env`가 없고, Termux는 termux-exec가 로드된 동안에만 이 경로를 풀어 줍니다. 일반 Termux 셸에서는 로드돼 있지만 X11 데스크톱 세션이나 거기서 띄운 런처에서는 아닐 수 있습니다. 그런 환경에서는 심볼릭 링크 대신 작은 래퍼를 설치하세요.

```bash
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-claude" > ~/.local/bin/desk-claude
chmod +x ~/.local/bin/desk-claude
```

데스크톱 항목 예시(`~/.local/share/applications/desk-claude.desktop`):

```ini
[Desktop Entry]
Type=Application
Name=Claude Desk
Exec=/home/you/.local/bin/desk-claude --gtk --title "Claude Desk" --wm-class desk-claude
Icon=/path/to/cli-agent-desk/assets/desk-claude.svg
```

`assets/desk-claude.svg`는 런처 아이콘입니다. GTK 창의 기본 아이콘 이름은 `desk-claude`입니다. `mkdir -p ~/.local/share/icons && cp assets/desk-claude.svg ~/.local/share/icons/`로 설치하면 `--gtk` 창과 독이 이름으로 아이콘을 찾습니다.

## desk-agy 사용하기

같은 코드로 **Google Antigravity CLI(`agy`)** 도 구동합니다. `bin/desk-agy`는 agy용 래퍼(`--provider agy`, 기본값)이므로 `desk-claude` 옆에 설치하세요.

```bash
ln -sfn "$(pwd)/bin/desk-agy" ~/.local/bin/desk-agy   # Termux: 위의 래퍼를 bin/desk-agy 로
cp assets/desk-agy.svg ~/.local/share/icons/   # --gtk 창과 독에서 쓰는 아이콘
```

- **별도 워크스페이스**: `desk-agy`는 자체 tmux 소켓 `cli-agent-desk-agy`, 세션 `agy-desk`, 캐시/설정 디렉터리를 쓰므로 `desk-claude`와 함께 실행할 수 있습니다. `desk-agy --kill`은 agy 워크스페이스만 중지합니다. 오른쪽 패널에는 agy의 파란 강조색과 아치 마스코트가 나옵니다.
- **읽는 데이터**: `~/.gemini/antigravity-cli` 아래 agy 자체 파일(대화 요약과 `brain/`), 그리고 사용량 파일 `~/.cache/ai-usage/agy.json`(이 파일을 쓰는 훅은 [사용량 한도](#사용량-한도) 참고). `desk-claude`와 마찬가지로 읽기만 합니다.
- **실행 상태**: `agy`는 응답 대기(`WAITING`) 상태를 디스크에 기록하지 않으므로, `desk-agy`에서는 작업 중(초록 `●`), 열려 있는 유휴(회색 `●`), 닫힘(흐린 `○`) 3가지만 구분합니다. 금색 `◆` 대기 표시는 나타나지 않습니다.
- **프롬프트 상자는 하단 고정**: 가운데 패널은 `agy`를 직접 실행하며 별도 작성창이 없습니다. 기본적으로 `agy`는 인라인으로 그려지므로 패널을 스크롤하면 프롬프트도 함께 밀려납니다. `agy`에서 `/config`를 열어 **Rendering Mode**를 `full screen (altscreen)`으로 설정하세요. 프롬프트 바가 고정되고 휠이 대화를 스크롤하며, Claude Code와 같아집니다.
- **플래그, 키, 경로**: [사용법과 CLI 플래그](#사용법과-cli-플래그), [조작](#조작), [상태 및 설정 경로](#상태-및-설정-경로)의 내용이 모두 적용됩니다. `desk-claude`는 `desk-agy`로, `claude`는 `agy`로 바꿔 읽으세요. `--gtk`의 창 제목, WM class, 아이콘 이름은 `Antigravity Desk`, `desk-agy`, `desk-agy`입니다.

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

`--restart`는 대화형 터미널이 필요하며 워크스페이스 안에서 실행하면 안 됩니다. `--pane`, `--center-runner`, `--toggle-pane`은 패널과 tmux 키 바인딩이 내부적으로 사용합니다.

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
| 왼쪽 / 오른쪽 접기 / 젠 | `F2` `Alt+1` / `F3` `Alt+2` / `F4` `Alt+0` | `[«]` `[»]`, 또는 tmux 상태 표시줄 |
| 터치 선택 / 스크롤 전환 (tmux) | `F6` / `Alt+3` | — |
| 기록 스크롤 (단독 모드) | `K` / `J` | 휠 |
| 마우스 켜기 / 끄기 | `m` | — |
| 종료 | `Ctrl+C` | — |

`Ctrl+B` 다음 `d`를 누르면 세션을 실행 상태로 둔 채 셸로 분리됩니다. 모두 중지하려면 `desk-claude --kill`을 쓰세요.

tmux 가운데 패널의 복사 모드에서는 `Enter` 또는 `y`로 복사하고 종료, `Esc`로 종료, `Ctrl+C`로 선택 영역을 복사하거나 종료합니다. 복사 모드 밖에서는 Claude가 마우스 보고나 대체 화면을 켜 둔 경우 휠이 Claude로 전달되고(tmux 기본 `WheelUpPane` 바인딩), 그렇지 않으면 복사 모드로 들어갑니다.

워크스페이스 메뉴(`w`): `↑`/`↓`로 이동하고 `Enter`로 적용합니다. `a`는 폴더를 추가합니다(경로 입력, `Tab`으로 자동 완성, `Enter`로 저장하고 선택하며, 이어서 `n`을 누르면 그곳에서 세션이 시작됩니다). `d` / `x`는 추가한 폴더를 잊습니다. 대화나 `~/Project`가 여전히 그 폴더를 제공한다면 `h`로 숨기세요. `h`는 강조된 워크스페이스를 숨깁니다(`ALL`은 숨길 수 없음). `H`는 숨긴 항목을 보여 줍니다. `Enter` 또는 `h`로 숨김을 해제하고, `d`로 추가한 항목을 삭제합니다. `Esc`는 뒤로 가고, `Esc` 또는 `w`는 메뉴를 닫습니다.

## 데이터를 읽는 방식

Claude의 파일은 읽기만 합니다. desk-claude는 자체 캐시와 설정 파일에만 씁니다. 네트워크 호출을 하지 않고 자격 증명도 읽지 않습니다.

- **루트**: `$CLAUDE_CONFIG_DIR`, 없으면 `~/.claude`.
- **대화**: `projects/<dir>/<uuid>.jsonl`, 최상위만 읽습니다(서브에이전트 로그는 무시). 실제 사용자 프롬프트가 없는 세션은 숨깁니다. 제목은 사용자 지정 제목, AI 제목, 첫 프롬프트(120자) 순서입니다. 워크스페이스는 가장 자주 나온 `cwd`입니다. 스텝은 서로 다른 어시스턴트 메시지 ID의 수입니다.
- **실행 중**: 프로세스가 살아 있고 `status`가 `busy`인 `sessions/<pid>.json` 마커.
- **컨텍스트**: `usage`가 있는 마지막 어시스턴트 메시지(`<synthetic>` 모델은 무시). 사용 토큰 = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`. 윈도우 크기는 `cache/model-catalog/*.json`에서 정확히 일치하는 모델 ID의 `runtime.max_input_tokens`입니다. 알 수 없는 모델은 **1,000,000**을 쓰고 "est."로 표시합니다.
- **속도**: 모니터는 세션 로그의 마지막 256 KB를 읽습니다(그 구간에 usage 줄이 없으면 파일 전체). 목록은 mtime과 크기를 기준으로 파일별로 캐시됩니다. 형식이 잘못된 로그 줄은 건너뜁니다.

## 사용량 한도

오른쪽 패널은 갱신할 때마다 작은 캐시 파일을 읽습니다. desk-claude는 `~/.cache/ai-usage/claude.json`, desk-agy는 `~/.cache/ai-usage/agy.json`입니다(`$XDG_CACHE_HOME` 기준). CLI는 기본적으로 이 파일을 쓰지 않으므로, `statusLine` 훅이 수치를 복사해 두어야 합니다. 파일이 생기기 전까지 이 블록은 제목 아래에 `not set up (see README)`를 표시합니다.

**훅 설정.** `bin/statusline-usage`가 두 CLI 공용 훅입니다(Python 표준 라이브러리만 사용, `jq` 불필요). 추가할 항목을 출력합니다.

```bash
desk-claude --install-statusline     # ~/.claude/settings.json (또는 $CLAUDE_CONFIG_DIR)용
desk-agy --install-statusline        # ~/.gemini/antigravity-cli/settings.json용
```

`{"statusLine": {"type": "command", "command": "python3 /path/to/cli-agent-desk/bin/statusline-usage claude"}}` 같은 `statusLine` 항목을 출력하므로, 설정 파일에 직접 합치세요. 설정 파일은 이 명령이 수정하지 않습니다. 이미 `statusLine`이 있으면 그 항목을 보여 주고, 건드리지 않은 채 그 안에서 실행할 명령을 알려 줍니다. 그다음 CLI를 다시 시작해 응답이 한 번 끝나게 하세요.

훅은 상태 줄로 모델 이름을 출력하고 캐시를 원자적으로 다시 씁니다. 사용량 수치가 없으면 마지막 캐시를 그대로 둡니다. Claude Code는 statusLine에 `rate_limits`를 claude.ai Pro, Max, Ultra 구독자에게만, 그리고 첫 API 응답 이후에만 전달합니다. API 키로 로그인하면 이 파일은 만들어지지 않습니다.

**캐시 형식.** 훅과 오른쪽 패널 사이의 약속입니다. `updated_at`(Unix 초)과 `model`은 생략할 수 있습니다.

`claude.json`: `used_pct`는 사용한 비율(%)이고, 블록에는 `100 - used_pct`를 남은 비율로 0~100 범위에 맞춰 표시합니다. `resets_at`(Unix 초)이 이미 지난 구간은 100% 남은 것으로 칩니다. 쓸 수 있는 `used_pct`가 없는 구간은 빼며, 두 구간 모두 값이 없으면 블록을 숨깁니다.

```json
{
  "updated_at": 1800000000,
  "model": "Sonnet 5.5",
  "five_hour": {"used_pct": 8, "resets_at": 1800010000},
  "seven_day": {"used_pct": 26, "resets_at": 1800500000}
}
```

`agy.json`: `gemini-5h`와 `gemini-weekly` 구간의 `remaining_fraction`(0~1)을 표시합니다.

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

**다른 도구.** 같은 형식으로 같은 캐시 파일을 쓰는 도구라면 여기서 아무것도 바꾸지 않아도 동작합니다. 이미 그런 statusLine 훅을 쓰고 있다면 CLI마다 훅은 하나만 두세요.

테스트는 샘플 statusLine JSON을 `bin/statusline-usage`에 파이프로 넘기고(`XDG_CACHE_HOME`은 임시 디렉터리로 지정) 결과를 프로바이더로 읽어 확인했습니다. 실제 Claude Code나 agy 세션 안에서는 아직 실행해 보지 않았습니다.

## 상태 및 설정 경로

| 항목 | 기본값 | 재정의 |
|---|---|---|
| Claude 데이터 (읽기 전용) | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| 사용량 한도 (읽기 전용) | `~/.cache/ai-usage/claude.json` | `XDG_CACHE_HOME` |
| 세션 인덱스 | `~/.cache/cli-agent-desk/claude/index.json` | `XDG_CACHE_HOME` (다른 루트: `index-<hash>.json`) |
| 활성 대화 | `~/.cache/cli-agent-desk/claude/active.json` | `--state-file` |
| 패널 폭 | `~/.cache/cli-agent-desk/claude/layout.json` | `--layout-file` |
| 추가 / 숨긴 워크스페이스 | `~/.config/cli-agent-desk/claude/workspaces.json` | `--workspaces-file`, `XDG_CONFIG_HOME` |
| tmux 소켓 / 세션 | `cli-agent-desk-claude` / `claude-desk` | `--tmux-socket` (소켓만) |

`desk-agy`와 `desk-claude`는 함께 실행할 수 있습니다. 소켓, 세션(`agy-desk`), 환경 변수 표식(`CLI_AGENT_DESK_AGY_IN_TMUX` / `CLI_AGENT_DESK_CLAUDE_IN_TMUX`), 디렉터리가 서로 분리되어 있습니다. `desk-claude --kill`은 claude 워크스페이스만 중지합니다.

## 프로바이더 구조

에이전트별 코드는 `cli_agent_desk/providers/`에 있습니다. `base.py`(`Provider` 프로토콜), `claude.py`, `agy.py`, 그리고 `--provider` 레지스트리인 `__init__.py`(기본값 `agy`)로 이루어져 있습니다. 다른 에이전트 CLI를 추가하려면 [Adding a provider](docs/adding-a-provider.md)(영문)를 참고하세요.

## 개발

```bash
python3 -m unittest discover -s tests -q
```

마지막 실행: 테스트 765개 모두 통과(Python 3.14, tmux 3.8). tmux 통합 테스트는 `TMUX_TMPDIR`을 임시 디렉터리로 지정한 일회용 소켓을 사용합니다.

## 제한 사항

- 업그레이드 후에도 기존 워크스페이스는 예전 패널 코드를 계속 실행합니다. 실행 중인 세션을 재사용하므로 `desk-claude --restart`를 실행하세요.
- cli-agent-desk 로 개명하면서 명령 이름이 바뀌었습니다(`claude-tui` → `desk-claude`, `agy-tui` → `desk-agy`). `~/.local/bin` 링크, 런처, 데스크톱 항목을 새 이름으로 바꾸세요. tmux 소켓 이름도 바뀌었습니다(`claude-tui` → `cli-agent-desk-claude`, `agy-tui` → `cli-agent-desk-agy`). 개명 전에 시작한 워크스페이스는 옛 소켓에서 돌고, 새 코드는 그 서버를 찾지도 멈추지도 못합니다. `tmux -L claude-tui kill-server`(또는 `agy-tui`)로 끝내거나 패널을 닫은 뒤 다시 시작하세요. 첫 실행 때 `~/.cache/claude-tui`, `~/.config/claude-tui` 를 `~/.cache/cli-agent-desk/claude`, `~/.config/cli-agent-desk/claude` 로 옮기고(agy 도 같은 방식) 옛 경로는 심볼릭 링크로 남기므로, 옛 워크스페이스도 다시 시작하기 전까지 레이아웃과 활성 대화를 그대로 씁니다.
- 워크스페이스의 tmux 서버는 `~/.tmux.conf`를 적용한 채 시작됩니다. desk-claude는 `-f`를 넘기지 않습니다.
- statusLine 훅이 없으면 사용량 한도 블록은 `not set up (see README)`만 표시하고, `rate_limits`가 없으면 비어 있습니다. Python 3.10이 명시된 최소 버전이지만, 테스트는 3.14에서만 했습니다.

## 라이선스

MIT. [LICENSE](LICENSE)를 참고하세요.
