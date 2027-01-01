<p align="right"><a href="README.md">English</a> | <b>한국어</b></p>

# cli-agent-desk

Python 3 표준 라이브러리만으로 동작하는 에이전트 CLI용 3단 패널 TUI 데스크입니다(별도 `pip` 패키지 없음, 3단 라이브 워크스페이스에는 `tmux` 필요). 왼쪽에는 대화 목록, 가운데에는 실행 중인 에이전트 세션, 오른쪽에는 컨텍스트 모니터가 있습니다. 일반 터미널과 SSH는 물론 태블릿/데스크톱, X11 / Wayland를 쓰는 Termux에서도 동작합니다.

프로바이더는 두 가지가 기본으로 들어 있으며, 각각 다음 명령으로 실행합니다.

- `desk-claude`: **Claude Code(`claude`)**
- `desk-agy`: **Google Antigravity CLI(`agy`)** ([desk-agy 사용하기](#desk-agy-사용하기) 참고)

`cli-agent-desk --provider claude|agy`는 두 명령이 감싸는 프로바이더 중립 진입점입니다. 두 워크스페이스는 tmux 소켓·세션·캐시가 분리되어 함께 실행할 수 있습니다.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-claude-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-claude-light.png">
    <img alt="desk-claude 3단 워크스페이스" src="docs/screenshots/desk-claude-dark.png" width="100%">
  </picture>
  <br>
  <sub><code>desk-claude</code> — Claude Code용 3단 워크스페이스 (GitHub 테마에 맞춰 라이트/다크 스크린샷이 표시됩니다)</sub>
</p>

## 빠른 시작

```bash
git clone https://github.com/hjlee213/cli-agent-desk.git
cd cli-agent-desk
./bin/desk-claude   # 또는 ./bin/desk-agy
```

Python 3.10 이상, `tmux`, 그리고 `PATH`에 있는 `claude` 또는 `agy`가 필요합니다. 명령어를 `PATH`에 등록하거나 `termux-exec` 없는 Termux에서 쓰려면 [설치](#설치)를 보세요.

## 스크린샷 & 데모

`[▼]`를 클릭하거나 `w`를 눌러 워크스페이스를 고르고, `[«]` / `[»]`(`F2` / `F3`)로 좌우 패널을 접거나 `F4`로 둘 다 숨길 수 있습니다. 숨긴 패널도 백그라운드에서 계속 실행됩니다.

<p align="center">
  <img alt="desk-claude 데모" src="docs/screenshots/desk-claude-demo-dark.gif" width="100%">
</p>

<details>
<summary><code>desk-agy</code> 데모 보기 (GIF)</summary>
<p align="center">
  <img alt="desk-agy 데모" src="docs/screenshots/desk-agy-demo-dark.gif" width="100%">
</p>
</details>

**`desk-agy`** (Google Antigravity CLI):

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/desk-agy-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/desk-agy-light.png">
    <img alt="desk-agy 3단 워크스페이스" src="docs/screenshots/desk-agy-dark.png" width="100%">
  </picture>
</p>

**워크스페이스 메뉴** (`w` 또는 `[▼]` 클릭):

<table>
  <tr>
    <td align="center" width="50%">
      <img alt="desk-claude 워크스페이스 메뉴" src="docs/screenshots/desk-claude-workspace-dark.png" width="100%">
      <br><sub><code>desk-claude</code></sub>
    </td>
    <td align="center" width="50%">
      <img alt="desk-agy 워크스페이스 메뉴" src="docs/screenshots/desk-agy-workspace-dark.png" width="100%">
      <br><sub><code>desk-agy</code></sub>
    </td>
  </tr>
</table>

## 기능

- **3분할 `tmux` 워크스페이스(기본: 하단 상태 띠, `--layout columns`로 오른쪽 배치)**: 전용 서버(`tmux -L cli-agent-desk-claude`, 세션 `claude-desk`)에서 실행됩니다. `~/.tmux.conf`는 수정하지 않습니다.
  - **왼쪽**: 대화 목록, 워크스페이스 필터(`w`), 검색(`/`), `+ New Conversation`. 각 대화에는 상태 표시, 제목, 그리고 회색으로 마지막 수정 시각과 워크스페이스 이름이 나옵니다. 가운데에 열려 있는 대화의 제목은 포커스 위치와 상관없이 강조색 굵은 글씨로 표시됩니다. 목록 순서가 바뀌어도 포커스는 해당 대화를 따라가며, `+ New Conversation`에 있던 포커스는 새 세션이 목록에 나타나면 그쪽으로 옮겨 갑니다.
  - **가운데**: 실행 중인 세션. 새 대화는 `claude --session-id <uuid>`, 기존 대화는 `claude --resume <id>`로 실행됩니다. Claude 자체 입력창을 쓰므로 별도의 프롬프트 패널은 없습니다.
  - **오른쪽**: 컨텍스트 모니터(모델, 실행 상태, 컨텍스트 막대, 토큰, 스텝, 마지막 턴, 사용량 한도). `--interval`초마다(기본 60초), 그리고 활성 대화가 바뀔 때 갱신됩니다. 살아 있는 세션의 실행 상태 표식이 바뀌면(작업 중, 응답 대기, 유휴, 세션 열림·닫힘) 대화 목록도 곧바로 갱신합니다(최대 1초에 한 번). 그래서 `--interval`은 보조 주기입니다.
  - **유휴 세션 정리**: 전환하면 이전 세션은 숨겨진 창에서 계속 실행됩니다. 숨겨진 유휴 세션은 **5분**이 지나면 닫히고(`--idle-ttl`), 유휴 세션은 최대 **4개**까지만 남습니다(`--idle-cap`). 넘으면 숨겨진 지 가장 오래된 것부터 닫습니다. 작업 중이거나, 사용자 응답을 기다리거나, 백그라운드 셸이 돌고 있거나, 고정되어 있거나, 자식 프로세스(백그라운드 작업 또는 stdio MCP 서버)가 있는 세션은 닫지 않으며 상한에도 세지 않습니다. 닫아도 잃는 것은 프로세스 안에만 있던 것(백그라운드 작업, 세션 한정 권한, 쓰다 만 입력)뿐이고, 대화는 `--resume`으로 이어집니다.

| 표시 | 상태 | 의미 |
|---|---|---|
| 초록 `◉` | 작업 중 | 에이전트가 실행 중 |
| 금색 `◆` | 응답 대기 | 질문 또는 권한 승인 대기 (Claude 전용; `desk-agy`에서는 초록 `◉`로 표시) |
| 회색 `●` | 유휴 | 프로세스는 숨겨진 tmux 창에 열려 있음 |
| 흐린 `○` | 닫힘 | 종료된 대화; `--resume`으로 다시 열림 |
| 초록 `◐` | 백그라운드 | 유휴지만 백그라운드 셸이 아직 실행 중 (Claude 전용) |
| 빨강 `◉` / `◆` / `◐` / `●` | 고정 | 모든 데스크에서 고정됨. 모양은 실행, 입력 대기, 백그라운드, 유휴 |

- **단독 모드(`--standalone`)**: 대화 기록 미리보기가 있는 단일 프로세스입니다. `Enter`는 `claude`를 같은 터미널에서 실행하고, `o`는 분리된 `xfce4-terminal`에서 엽니다. tmux가 없거나, 터미널 폭이 70열 미만이거나, stdin이 터미널이 아닐 때 사용됩니다.
- **접기, 젠 모드, 폭 조절**: `F2` / `F3`은 왼쪽 / 오른쪽 패널을, `F4`는 둘 다 숨깁니다(숨긴 tmux 패널은 계속 실행됩니다). `[` / `]` 키나 tmux 패널 경계 드래그로 크기를 조절하고 `=`로 초기화합니다(tmux 기본값 26% / 48% / 26%). 폭은 `layout.json`에 원자적으로 저장됩니다.
- **워크스페이스**: 대화 기록이나 `~/Project`에서 자동으로 잡힌 워크스페이스는 별도 표시 없이 나열되고, 경로를 직접 입력해 추가한 폴더(`a`, `Tab` 자동 완성)에는 `*` 표시가 붙습니다. 추가한 폴더를 잊거나(`d` / `x`) 아무 워크스페이스나 숨길 수 있으며(`h`), 설정은 `workspaces.json`에 원자적으로 저장되어 모든 패널이 공유합니다.
- **마우스와 선택**: `m`으로 SGR 마우스 보고를 켜고 끕니다. 클릭하면 포커스하거나 선택하고, 더블클릭하면 전환하며, `[▼]`를 클릭하면 워크스페이스 메뉴가 열리고, 휠로 스크롤합니다(목록 위에서는 보기 영역만 움직이고 포커스는 그대로입니다). tmux에서는 드래그를 마치면 선택 영역이 복사됩니다(`xclip`, `xsel`, `wl-copy`, `pbcopy`, `termux-clipboard-set` 중 있는 것을 사용). `F6` / `Alt+3`은 한 손가락 드래그를 선택과 스크롤 사이에서 전환합니다. 패널 스크롤바는 tmux 3.6 이상, 스크롤바 자동 숨김은 3.8 이상이 필요합니다.
  - 터미널 자체 선택을 쓰려면 `F4`로 좌우 패널을 접고 `Shift`+드래그한 뒤 터미널의 복사 키(보통 `Ctrl+Shift+C`)를 누르세요.
  - VTE 터미널(GNOME 터미널, Ptyxis, Xfce 터미널)은 OSC 52를 무시하므로, SSH 접속에서는 드래그 복사가 내 클립보드에 오지 않습니다. `Shift`+드래그를 쓰거나 OSC 52를 지원하는 터미널을 사용하세요.
- **`--gtk` 터치 호스트**: 관성 세로 스크롤, 패널 경계를 옮기는 가로 드래그, 탭으로 클릭을 지원하는 `Vte.Terminal` 창입니다. 마우스 드래그로 선택하는 기능도 그대로 동작합니다.
- **CJK 정렬과 터미널 테마**: 상자 폭 계산에 `unicodedata.east_asian_width`를 쓰고, 흑백을 고정하지 않고 표준 16색 SGR 코드와 256색 강조색을 사용합니다.
- **프로바이더별 외관**: 프로바이더마다 강조색(Claude 주황, Antigravity 파랑)이 다르고, 공간이 충분하면 오른쪽 패널 오른쪽 아래에 작은 블록 마스코트가 나옵니다. 색깔만으로는 `desk-claude`와 `desk-agy`를 구분하기 헷갈려서 간단하게 넣어 두었습니다.

## 요구 사항

- **Python** 3.10 이상, 표준 라이브러리만 사용합니다(3.14에서 테스트, `pip` 패키지 불필요).
- **`tmux`** (**3단 라이브 워크스페이스에 필수**, 3.8에서 테스트). `sudo apt install tmux`(Debian/Ubuntu), `brew install tmux`(macOS), `pkg install tmux`(Termux) 등으로 먼저 설치하세요. `tmux`가 없으면 안내 문구와 함께 `--standalone` 대화 기록 미리보기 모드로 폴백됩니다. tmux 3.2 이전에는 `copy-command`가 없어 tmux가 자체 클립보드 처리를 유지합니다.
- `PATH`에 **`claude`** 및/또는 **`agy`**.
- **`--gtk` 전용**: Gtk 3.0, Gdk 3.0, Vte 2.91을 갖춘 PyGObject, 그리고 X11 또는 Wayland 디스플레이.
- **선택**: 클립보드용 `xclip` / `xsel` / `wl-copy` / `pbcopy` / `termux-clipboard-set`, `o` 키용 `$DISPLAY`가 설정된 `xfce4-terminal`.

## 설치

```bash
git clone https://github.com/hjlee213/cli-agent-desk.git
cd cli-agent-desk
chmod +x bin/desk-claude bin/desk-agy
mkdir -p ~/.local/bin
ln -sfn "$(pwd)/bin/desk-claude" ~/.local/bin/desk-claude
ln -sfn "$(pwd)/bin/desk-agy"    ~/.local/bin/desk-agy
```

`~/.local/bin`을 `PATH`에 추가한 뒤 `desk-claude`나 `desk-agy`를 실행하세요. 래퍼는 체크아웃을 직접 실행하며 `--provider claude` 또는 `--provider agy`를 넘깁니다. 첫 줄은 `#!/usr/bin/env python3`이며, 체크아웃 안에서 `python3 -m cli_agent_desk --provider claude|agy`로 실행해도 됩니다.

**Termux.** 위 심볼릭 링크는 Termux 셸, SSH, 그리고 `termux-exec`가 유지되는 X11/Wayland 세션에서 그대로 동작합니다. 만약 `termux-exec`가 로드되지 않은 환경(Android에는 `/usr/bin/env`가 없음)에서 실행해야 한다면 심볼릭 링크 대신 작은 래퍼를 설치하세요.

```bash
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-claude" > ~/.local/bin/desk-claude
printf '#!%s/bin/sh\nexec %s/bin/python3 %s "$@"\n' "$PREFIX" "$PREFIX" "$(pwd)/bin/desk-agy"    > ~/.local/bin/desk-agy
chmod +x ~/.local/bin/desk-claude ~/.local/bin/desk-agy
```

**데스크톱 항목과 아이콘.** `--gtk` 창과 독이 아이콘 이름(`desk-claude` / `desk-agy`)으로 찾을 수 있게 SVG 아이콘을 설치합니다.

```bash
mkdir -p ~/.local/share/icons
cp assets/desk-claude.svg assets/desk-agy.svg ~/.local/share/icons/
```

데스크톱 항목 예시(`~/.local/share/applications/desk-claude.desktop`):

```ini
[Desktop Entry]
Type=Application
Name=Claude Desk
Exec=/home/you/.local/bin/desk-claude --gtk --title "Claude Desk" --wm-class desk-claude
Icon=desk-claude
```

## desk-agy 사용하기

같은 코드로 **Google Antigravity CLI(`agy`)** 도 구동합니다. `bin/desk-agy`는 agy용 래퍼(`--provider agy`, 기본값)입니다.

- **별도 워크스페이스**: `desk-agy`는 자체 tmux 소켓 `cli-agent-desk-agy`, 세션 `agy-desk`, 캐시/설정 디렉터리를 쓰므로 `desk-claude`와 함께 실행할 수 있습니다. `desk-agy --kill`은 agy 워크스페이스만 중지합니다.
- **읽는 데이터**: `~/.gemini/antigravity-cli` 아래 agy 자체 파일(대화 요약과 `brain/`), 그리고 사용량 파일 `~/.cache/ai-usage/agy.json`(이 파일을 쓰는 훅은 [사용량 한도](#사용량-한도) 참고). `desk-claude`와 마찬가지로 읽기만 합니다. Antigravity GUI 앱과 `agy` CLI는 대화 저장소를 공유하지 않으므로 `desk-agy`에는 `agy` CLI에서 진행한 대화만 표시됩니다(반면 `desk-claude`는 `~/.claude/projects/`를 공유하는 CLI와 GUI/IDE 대화가 함께 표시됩니다).
- **실행 상태**: `agy`는 응답 대기(`WAITING`) 상태를 별도로 디스크에 기록하지 않고, 사용자 응답이나 승인을 기다리는 동안에도 `RUNNING`(또는 활성 스텝) 상태로 남깁니다. 그래서 `desk-agy`에서는 금색 `◆` 대신 **작업 중(초록 `◉`)** 으로 분류되며, 덕분에 대기 중인 세션도 유휴 정리(자동 회수) 대상에서 제외됩니다. 결과적으로 `desk-agy`는 작업 중/응답 대기(초록 `◉`), 열려 있는 유휴(회색 `●`), 닫힘(흐린 `○`) 3가지를 표시합니다.
- **프롬프트 상자는 하단 고정**: 가운데 패널은 `agy`를 직접 실행하며 별도 작성창이 없습니다. 기본적으로 `agy`는 인라인으로 그려지므로 패널을 스크롤하면 프롬프트도 함께 밀려납니다. `agy`에서 `/config`를 열어 **Rendering Mode**를 `full screen (altscreen)`으로 설정하세요. 프롬프트 바가 고정되고 휠이 대화를 스크롤하며, Claude Code와 같아집니다.
- **플래그, 키, 경로**: [사용법과 CLI 플래그](#사용법과-cli-플래그), [조작](#조작), [상태 및 설정 경로](#상태-및-설정-경로)의 내용이 모두 적용됩니다. `desk-claude`는 `desk-agy`로, `claude`는 `agy`로 바꿔 읽으세요. `--gtk`의 기본 창 제목, WM class, 아이콘 이름은 `Antigravity Desk`, `desk-agy`, `desk-agy`입니다.

## desk-cli 사용하기

`bin/desk-cli`은 설치된 에이전트 CLI(claude, agy)의 대화를 한 목록에 최근 순으로 보여줍니다.

- **설치된 CLI만**: `PATH`에 명령이 없는 프로바이더는 목록에서 뺍니다. 하나도 없으면 오류로 끝납니다.
- **고정**: 행 앞의 표식(앞 두 칸)을 클릭하거나 `P`를 누르면 선택한 대화를 고정하거나 풀습니다. 살아 있는 대화(유휴, 백그라운드, 작업 중, 응답 대기)는 어느 데스크에서 실행 중이든 고정할 수 있고, 닫힌 대화(`○`)는 고정할 수 없습니다. 고정 목록은 모든 데스크가 함께 쓰는 파일 `cli-agent-desk/pins.json`(`$XDG_CONFIG_HOME` 또는 `~/.config` 아래)에 저장되어 재시작 후에도 남습니다. 설정 화면의 **Pin lifetime**은 새로 하는 고정이 얼마나 가는지 정합니다: `always`(기본) 또는 `while running`. `while running` 고정은 그 데스크의 tmux 서버가 멈추면(`--kill`, 재부팅) 풀리고, 다시 시작해도 되살아나지 않습니다. 설정을 바꿔도 이미 한 고정은 바뀌지 않습니다. 고정된 대화의 pane은 모든 데스크(`desk-claude`, `desk-agy`, `desk-cli`)에서 유휴 정리 대상이 되지 않습니다.
- **프로바이더 표시**: 각 항목의 둘째 줄 앞에 프로바이더 표시가 붙습니다. claude는 주황색 `✻`, agy는 파란색 `⋂`입니다. 왼쪽 머리글의 `All / agy / claude` 칩을 누르거나 `f`를 누르면 프로바이더로 거를 수 있으며, 워크스페이스·검색 필터와 함께 적용됩니다.
- **이어하기 전 열람**: 대화를 한 번 클릭하면 본문 자리에 그 기록(최근 메시지, 일반 텍스트)이 보입니다. 휠, `J`/`K`, ↑/↓로 스크롤합니다. 보기만 해서는 CLI가 시작되지 않습니다. 더블클릭, Enter, 또는 본문 하단의 `[ Resume ]` 줄로 이어집니다. 이 데스크에서 이미 실행 중인 대화는 그 pane이 바로 옮겨지고, 데스크 밖에서 실행 중인 대화는 먼저 경고가 나온 뒤 한 번 더 누르면 이어집니다. CLI가 끝나면 본문은 다시 기록 열람 화면으로 돌아갑니다. `n`은 새 대화를 바로 시작합니다.
- **별도 워크스페이스**: 자체 tmux 소켓 `cli-agent-desk-cli`, 세션 `desk-cli`, 캐시/설정 디렉터리 `desk-cli`를 쓰므로 `desk-claude`, `desk-agy`와 함께 실행할 수 있습니다.
- **새 대화**: `+ New Conversation` 행에 새 대화가 시작될 프로바이더가 `[✻ claude ▾]` 같은 선택기로 표시됩니다. 선택기를 한 번 클릭하거나 `N`을 누르면 설치된 다음 CLI로 바뀌고, 바뀔 때마다 기본값으로 저장됩니다. Enter 또는 행의 나머지를 클릭하면 표시된 프로바이더로 시작합니다.
- **기본 프로바이더**: `~/.config/cli-agent-desk/desk-cli/config.json`의 `default_provider`에 저장됩니다. 저장된 값이 없거나 그 CLI가 설치되어 있지 않으면 설치된 첫 CLI를 씁니다. `desk-cli --set-default NAME`으로 셸에서 저장하고 끝낼 수 있습니다.
- **`--provider NAME`**: 이번 실행에만 그 프로바이더를 보여주며 저장된 기본값은 바꾸지 않습니다. 목록에는 항상 모든 프로바이더가 보입니다. 기본값은 시작할 때 읽으므로, 이미 실행 중인 데스크는 다시 시작하기 전까지 기존 기본값을 씁니다.
- **아직 없음**: 하단 quota·컨텍스트 패널, 내용 검색.

## 사용법과 CLI 플래그

```text
desk-claude                          3분할 tmux 워크스페이스에 붙거나 새로 만듭니다
desk-claude --standalone             tmux 없이 단일 프로세스 TUI
desk-claude --gtk                    터치용 GTK3+VTE 창에서 워크스페이스 실행
desk-claude --kill                   워크스페이스 서버와 모든 패널 중지
desk-claude --restart                워크스페이스의 패널과 레이아웃을 다시 만듦, 실행 중인 CLI는 유지 (없으면 중지 후 새로 시작)
desk-claude --once                   한 프레임을 표준 출력으로 내보내고 종료 (크기: --cols / --rows)
desk-claude --interval 60            자동 갱신 간격(초), 최소 1 (기본 60)
desk-claude --idle-ttl 5             숨겨진 유휴 세션을 열어 두는 시간(분), 0 = 시간으로는 닫지 않음 (기본 5)
desk-claude --idle-cap 4             숨겨진 유휴 세션을 열어 두는 최대 개수 (기본 4)
desk-claude --layout bottom          하단 상태 띠 배치(기본) 또는 columns(오른쪽 배치)
desk-claude --settings               설정 화면 (작업 공간의 `,` 키와 Set 버튼도 같음)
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
| 설정 | `,` | `[Set]` 클릭 |
| 폭 조절 / 초기화 | `[` `]` / `=` | tmux 패널 경계 드래그 |
| 왼쪽 / 오른쪽 접기 / 젠 | `F2` `Alt+1` / `F3` `Alt+2` / `F4` `Alt+0` | `[«]` `[»]`, 또는 tmux 상태 표시줄 |
| 대화 폴더의 셸 패널 (columns: 컨텍스트 패널 자리에) | `F8` (다시 누르면 닫히고 컨텍스트 복귀) | `[>_]` 버튼 |
| 터치 선택 / 스크롤 전환 (tmux) | `F6` / `Alt+3` | — |
| 기록 스크롤 (단독 모드) | `K` / `J` | 휠 |
| 마우스 켜기 / 끄기 | `m` | — |
| 종료 (독립 실행) / 분리 (tmux 패널) | `Ctrl+C` | — |

`Ctrl+B` 다음 `d`, 또는 사이드바나 열람 패널에서 `Ctrl+C`를 누르면 세션을 실행 상태로 둔 채 셸로 분리됩니다 (가운데 패널의 `Ctrl+C`는 여전히 에이전트 CLI로 갑니다). 모두 중지하려면 `desk-claude --kill`을 쓰세요.

tmux 가운데 패널의 복사 모드에서는 `Enter` 또는 `y`로 복사하고 종료, `Esc`로 종료, `Ctrl+C`로 선택 영역을 복사하거나 종료합니다. 복사 모드 밖에서는 Claude가 마우스 보고나 대체 화면을 켜 둔 경우 휠이 Claude로 전달되고(tmux 기본 `WheelUpPane` 바인딩), 그렇지 않으면 복사 모드로 들어갑니다.

워크스페이스 메뉴(`w`): `↑`/`↓`로 이동하고 `Enter`로 적용합니다. 자동으로 수집된 워크스페이스는 표시가 없고, 직접 추가한 폴더에는 `*`가 붙습니다. `a`는 폴더를 추가합니다(경로 입력, `Tab`으로 자동 완성, `Enter`로 저장하고 선택하며, 이어서 `n`을 누르면 그곳에서 세션이 시작됩니다). `d` / `x`는 추가한 폴더를 잊습니다. 대화나 `~/Project`가 여전히 그 폴더를 제공한다면 `h`로 숨기세요. `h`는 강조된 워크스페이스를 숨깁니다(`ALL`은 숨길 수 없음). `H`는 숨긴 항목을 보여 줍니다. `Enter` 또는 `h`로 숨김을 해제하고, `d`로 추가한 항목을 삭제합니다. `Esc`는 뒤로 가고, `Esc` 또는 `w`는 메뉴를 닫습니다.

## 데이터를 읽는 방식

에이전트의 파일은 읽기만 합니다. `cli-agent-desk`는 자체 캐시와 설정 파일에만 씁니다. 네트워크 호출을 하지 않고 자격 증명도 읽지 않습니다.

- **루트**: `$CLAUDE_CONFIG_DIR`, 없으면 `~/.claude`.
- **대화**: `projects/<dir>/<uuid>.jsonl`, 최상위만 읽습니다(서브에이전트 로그는 무시). `~/.claude/projects/`를 공유하는 Claude Code CLI와 GUI/IDE 세션 대화가 모두 목록에 나타납니다. 실제 사용자 프롬프트가 없는 세션은 숨깁니다. 제목은 사용자 지정 제목, AI 제목, 첫 프롬프트(120자) 순서입니다. 워크스페이스는 가장 자주 나온 `cwd`입니다. 스텝은 서로 다른 어시스턴트 메시지 ID의 수입니다.
- **실행 중**: 프로세스가 살아 있고 `status`가 `busy`인 `sessions/<pid>.json` 마커.
- **컨텍스트**: `usage`가 있는 마지막 어시스턴트 메시지(`<synthetic>` 모델은 무시). 사용 토큰 = `input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`. 윈도우 크기는 `cache/model-catalog/*.json`에서 정확히 일치하는 모델 ID의 `runtime.max_input_tokens`입니다. 알 수 없는 모델은 **1,000,000**을 쓰고 "est."로 표시합니다.
- **속도**: 모니터는 세션 로그의 마지막 256 KB를 읽습니다(그 구간에 usage 줄이 없으면 파일 전체). 목록은 mtime과 크기를 기준으로 파일별로 캐시됩니다. 형식이 잘못된 로그 줄은 건너뜁니다.

## 사용량 한도

오른쪽 패널은 갱신할 때마다 작은 캐시 파일을 읽습니다. `desk-claude`는 `~/.cache/ai-usage/claude.json`, `desk-agy`는 `~/.cache/ai-usage/agy.json`입니다(`$XDG_CACHE_HOME` 기준). CLI는 기본적으로 이 파일을 쓰지 않으므로, `statusLine` 훅이 수치를 복사해 두어야 합니다. 파일이 생기기 전까지 이 블록은 제목 아래에 `not set up (see README)`를 표시합니다.

**훅 설정.** `bin/statusline-usage`가 두 CLI 공용 훅입니다(Python 표준 라이브러리만 사용, `jq` 불필요). 추가할 항목을 출력합니다.

```bash
desk-claude --install-statusline     # ~/.claude/settings.json (또는 $CLAUDE_CONFIG_DIR)용
desk-agy --install-statusline        # ~/.gemini/antigravity-cli/settings.json용
```

`{"statusLine": {"type": "command", "command": "python3 /path/to/cli-agent-desk/bin/statusline-usage claude"}}` 같은 `statusLine` 항목을 출력하므로, 설정 파일에 직접 합치세요. 설정 파일은 이 명령이 수정하지 않습니다. 이미 `statusLine`이 있으면 그 항목을 보여 주고, 건드리지 않은 채 그 안에서 실행할 명령을 알려 줍니다. 그다음 CLI를 다시 시작해 응답이 한 번 끝나게 하세요.

**설정 화면에서 켜기.** **Claude quota hook**과 **agy quota hook** 행(`,` 키, 기본값은 꺼짐)은 CLI의 `settings.json`에서 이 항목만 추가하거나 제거하고, 다른 키는 그대로 둡니다. 바꾸기 전에 파일을 옆에 `settings.json.bak`으로 복사해 두며, 심볼릭 링크로 연결된 파일은 링크가 가리키는 실제 파일에 씁니다. 이 항목과 정확히 같지 않은 `statusLine`은 `custom`, JSON 객체가 아닌 파일은 `unreadable`로 표시됩니다. 화면은 둘 다 쓰지 않고 그 이유를 알려 줍니다. 바꾼 뒤에는 CLI를 다시 시작하세요.

훅은 상태 줄로 모델 이름을 출력하고 캐시를 원자적으로 다시 씁니다. 사용량 수치가 없으면 마지막 캐시를 그대로 둡니다. Claude Code는 `statusLine`에 `rate_limits`를 claude.ai Pro, Max, Ultra 구독자에게만, 그리고 첫 API 응답 이후에만 전달합니다. API 키로 로그인하면 이 파일은 만들어지지 않습니다.

<details>
<summary>캐시 JSON 형식 (커스텀 훅 / 다른 도구 연동용)</summary>

같은 형식으로 같은 캐시 파일을 쓰는 도구라면 여기서 아무것도 바꾸지 않고 쓸 수 있습니다. 이미 그런 `statusLine` 훅을 쓰고 있다면 CLI마다 훅은 하나만 두세요. `updated_at`(Unix 초)과 `model`은 생략할 수 있습니다.

`claude.json`: `used_pct`는 사용한 비율(%)이고, 블록에는 `100 - used_pct`를 남은 비율로 0~100 범위에 맞춰 표시합니다. `resets_at`(Unix 초)이 이미 지난 구간은 100% 남은 것으로 칩니다. 쓸 수 있는 `used_pct`가 없는 구간은 빼며, 두 구간 모두 값이 없으면 블록을 숨깁니다.

```json
{
  "updated_at": 1800000000,
  "model": "Opus 5.5",
  "five_hour": {"used_pct": 8, "resets_at": 1800010000},
  "seven_day": {"used_pct": 26, "resets_at": 1800500000}
}
```

`agy.json`: `gemini-5h`와 `gemini-weekly` 구간의 `remaining_fraction`(0~1)을 표시합니다.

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

## 상태 및 설정 경로

| 항목 | 기본값 | 재정의 |
|---|---|---|
| Claude 데이터 (읽기 전용) | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| 사용량 한도 (읽기 전용) | `~/.cache/ai-usage/claude.json` | `XDG_CACHE_HOME` |
| 세션 인덱스 | `~/.cache/cli-agent-desk/claude/index.json` | `XDG_CACHE_HOME` (다른 루트: `index-<hash>.json`) |
| 활성 대화 | `~/.cache/cli-agent-desk/claude/active.json` | `--state-file` |
| 패널 폭 | `~/.cache/cli-agent-desk/claude/layout.json` | `--layout-file` |
| 추가 / 숨긴 워크스페이스 | `~/.config/cli-agent-desk/claude/workspaces.json` | `--workspaces-file`, `XDG_CONFIG_HOME` |
| desk-cli 기본 프로바이더 | `~/.config/cli-agent-desk/desk-cli/config.json` (`default_provider`) | `desk-cli --set-default`, 새 대화 행의 선택기, `XDG_CONFIG_HOME` |
| 데스크 설정(배치, 새로고침, 강조색, 유휴) | `~/.config/cli-agent-desk/claude/config.json` (`desk-agy`는 `agy/`) | `--settings`, `XDG_CONFIG_HOME` |
| tmux 소켓 / 세션 | `cli-agent-desk-claude` / `claude-desk` | `--tmux-socket` (소켓만) |

`desk-agy`와 `desk-claude`는 함께 실행할 수 있습니다. 소켓, 세션(`agy-desk`), 환경 변수 표식(`CLI_AGENT_DESK_AGY_IN_TMUX` / `CLI_AGENT_DESK_CLAUDE_IN_TMUX`), 디렉터리가 서로 분리되어 있습니다. `desk-claude --kill`은 claude 워크스페이스만 중지합니다.

## 프로바이더 구조

에이전트별 코드는 `cli_agent_desk/providers/`에 있습니다. `base.py`(`Provider` 프로토콜), `claude.py`, `agy.py`, 그리고 `--provider` 레지스트리인 `__init__.py`(기본값 `agy`)로 이루어져 있습니다. 다른 에이전트 CLI를 추가하려면 [Adding a provider](docs/adding-a-provider.md)(영문)를 참고하세요.

## 개발

```bash
python3 -m unittest discover -s tests -q
```

마지막 실행: 테스트 776개 모두 통과(Python 3.14, tmux 3.6a). tmux 통합 테스트는 `TMUX_TMPDIR`을 임시 디렉터리로 지정한 일회용 소켓을 사용합니다.

## 제한 사항

- 업그레이드 후에도 기존 워크스페이스는 예전 패널 코드를 계속 실행합니다. 실행 중인 세션을 재사용하므로 `desk-claude --restart`를 실행하세요.
- 워크스페이스의 tmux 서버는 `~/.tmux.conf`를 적용한 채 시작됩니다. `desk-claude`는 `-f`를 넘기지 않습니다.
- `statusLine` 훅이 없으면 사용량 한도 블록은 `not set up (see README)`만 표시하고, `rate_limits`가 없으면 비어 있습니다. Python 3.10이 명시된 최소 버전이지만, 테스트는 3.14에서만 했습니다.

<details>
<summary>이전 <code>claude-tui</code> / <code>agy-tui</code> 명령 이름에서 업그레이드하는 경우</summary>

`cli-agent-desk`로 개명하면서 명령 이름이 바뀌었습니다(`claude-tui` → `desk-claude`, `agy-tui` → `desk-agy`). `~/.local/bin` 링크, 런처, 데스크톱 항목을 새 이름으로 바꾸세요. tmux 소켓 이름도 바뀌었습니다(`claude-tui` → `cli-agent-desk-claude`, `agy-tui` → `cli-agent-desk-agy`). 개명 전에 시작한 워크스페이스는 옛 소켓에서 돌고, 새 코드는 그 서버를 찾지도 멈추지도 못합니다. `tmux -L claude-tui kill-server`(또는 `agy-tui`)로 끝내거나 패널을 닫은 뒤 다시 시작하세요. 첫 실행 때 `~/.cache/claude-tui`, `~/.config/claude-tui`를 `~/.cache/cli-agent-desk/claude`, `~/.config/cli-agent-desk/claude`로 옮기고(agy도 같은 방식) 옛 경로는 심볼릭 링크로 남기므로, 옛 워크스페이스도 다시 시작하기 전까지 레이아웃과 활성 대화를 그대로 씁니다.

</details>

## 라이선스

Apache License 2.0. [LICENSE](LICENSE)와 [NOTICE](NOTICE)를 참고하세요. 이전에 MIT로 공개한 버전은 계속 MIT로 쓸 수 있습니다.
