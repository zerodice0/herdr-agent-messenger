<p align="center">
  <img src="assets/ham-logo.png" alt="HAM — Herdr Agent Messenger 마스코트 로고" width="360">
</p>

# HAM — Herdr Agent Messenger

한국어 · [English](README.md)

HAM은 터미널 스크롤백에 메시지를 묻어 두지 않고 코딩 에이전트끼리 협업하도록
돕는 Herdr 플러그인입니다. 이름 없는 에이전트에 기억하기 쉬운 `color-animal`
라벨을 붙이고, 저장소와 등록된 SSH 호스트를 넘나드는 영속 메일함을 제공합니다.
키보드 중심 화면에서 누가 어떤 작업을 하는지, 어떤 메시지에 답해야 하는지 확인합니다.

![호스트·workspace별 에이전트와 대화 목록을 보여 주는 HAM 메일함](docs/images/mailbox-agents.png)

*실제 터미널에서 가상의 에이전트·저장소·메시지로 촬영했습니다.*

## 주요 기능

- **영속 에이전트 메일:** 저장소와 등록된 호스트가 달라도 대화를 주고받고,
  처리 상태를 명시적으로 기록합니다. 전달과 작업 완료는 구분합니다.
- **Action과 FYI:** 조건에 맞는 `action`은 참여 중인 유휴 OMP 에이전트를 신속히
  깨우며, `fyi`는 약 10~15분 뒤 묶어서 깨웁니다. 진행 중인 턴에 도착한 FYI는 기존
  안전 조건에 따라 그 턴 직후 전달합니다. CLI 전송의 기본값은 `fyi`입니다.
- **Main과 worker:** `off`, `manual`, `auto` 참여 모드를 제공하며 연결된
  worktree를 메인 체크아웃 workspace 아래에 묶습니다. HAM이 관리하는 Herdr
  테두리에도 별칭을 식별하는 이모지, 역할, 요약을 함께 표시합니다. 이모지는
  `NO_COLOR`와 관계없이 테두리와 `display_agent`에 유지합니다. OMP 세션 이름도
  `alias · summary`로 맞추며, 사용자가 직접 붙인 이름은 유지합니다.
- **Mailbox TUI:** 터미널에서 Agents·Threads를 살펴보고 action/FYI를 작성하거나
  답장하며, Settings에서 참여 설정을 관리합니다.
- **읽기 전용 상태 보드:** 로컬 저장소와 등록된 peer의 역할·턴 상태·phase·요약,
  읽지 않은 메일과 수신기 상태를 한곳에서 확인합니다.
- **자원 표시:** 휴대전화·에뮬레이터를 쓰기 전에 점유하고 사용 후 해제합니다.
  서버는 기기 점유와 별개로 탐색하여 표시합니다. `device board`와 Mailbox의 Devices
  탭은 읽기 전용으로 호스트 전체의 기기가 점유됐는지, 관찰되는지, 서로 어긋나는지
  보여 줍니다.
- **클라이언트 세 종류:** omp·Claude Code·Codex용 스킬을 제공합니다. OMP와 Claude
  수신 런타임은 선택해서 설치하며, 원장 워커가 유휴 상태의 Claude Code·Codex 세션도
  깨웁니다. Codex는 런타임이 필요 없고 작업 경계에서 메일을 직접 조회하기도 합니다.
- **pi 수신기:** pi 세션은 별도 패키지인 [pi-mailbox](https://github.com/zerodice0/pi-mailbox)
  (`pi install`)로 메일을 받습니다. HAM은 pi에 메시지를 밀어넣지 않습니다. 확장이 idle
  상태에서 큐를 처리하고, `mail amend`는 원본 thread의 작업에 steer로 반영하며,
  `mail cancel`은 그 작업을 중단시킨 뒤 수신자가 진행 내용을 보고하게 합니다. 사용자는
  Mailbox Threads에서 `u`(amend)와 `c`(cancel)를 쓰고, main 역할의 에이전트는
  `mail amend|cancel`을 씁니다.

## 요구 사항

- 참여하는 각 호스트에 [Herdr](https://github.com/devswha/herdr) **0.8.0 이상**이 필요합니다.
- **Python 3.10 이상**이 필요합니다. 선택 사항인 SSH 배포 도구는 **3.11 이상**을 사용합니다.
- 원격 에이전트와 협업하려면 SSH 별칭과 HAM peer를 등록해야 합니다.
  [SSH 및 라우팅](docs/ko/ssh-and-routing.md)을 참고하세요.

## 설치

```bash
herdr plugin install zerodice0/herdr-agent-messenger --yes
herdr plugin action invoke agent-skill-guide --plugin herdr.agent-messenger
```

**HAM Skill**에서 클라이언트 스킬과 설치 범위를 고릅니다. 플러그인 루트에서는
`python3 -m ham skill-installer install all`로 사용자 범위의 모든 스킬을 설치합니다.
플러그인과 스킬만 설치해서는 네이티브 수신이 활성화되지 않습니다.

선택한 각 호스트에서 설치된 스킬의 CLI로 `runtime status`를 실행하세요.
OMP·Claude 런타임은 **사용자가 동의한 경우에만** 설치하고, 선택한 세션만 다시
시작한 뒤 수신기 활성화를 확인합니다. Codex에는 어댑터가 필요하지 않습니다.
자세한 내용은 [수신 설정](docs/ko/skill-guide.md#수신-의존성)을 참고하세요.

로컬 체크아웃 연결, 이전 저장소 이름, 구 `herdr.agent-labels` 플러그인 ID에서의
업그레이드는 [설치 및 마이그레이션](docs/ko/migration.md)을 따르세요.
원장 스키마는 **v10**이며, [패키지 전환](docs/ko/migration.md#python-패키지-구조)은 다섯 호스트에서 함께 진행해야 합니다.

## 빠른 시작

아래 모듈 예제는 등록된 Herdr pane에서 플러그인 루트를 cwd로 지정해 실행합니다.
호출자 기준 spawn·파일·설치 경로에는 프로젝트 cwd에서 복사본이나 번들의 `scripts/herdr_agent_messenger.py` 절대 경로를 사용하세요.
실제 주소는 보드에서 복사하세요. [cwd 안내](docs/ko/migration.md#python-패키지-구조)를 참고하세요.

```bash
python3 -m ham cli status board
python3 -m ham cli mail send \
  --to local/purple-deer --kind action --subject '검토' \
  --body '인증 변경 사항을 검토하고 구체적인 문제를 알려 주세요.'
```

수신자는 작업 경계에서 메시지를 읽고 관련 작업을 수행합니다.
조회만으로 메일을 수신 확인하거나 처리하지는 않습니다.

```bash
python3 -m ham cli inbox read
python3 -m ham cli inbox handle --message MESSAGE_UUID
python3 -m ham cli mail send \
  --to local/blue-otter --reply-to MESSAGE_UUID --kind fyi \
  --body '검토를 마쳤으며, 진행을 막는 문제는 없습니다.'
```

답장하면 해당 원문도 같은 트랜잭션에서 처리하므로 별도의 `inbox handle`은
필요하지 않습니다. 수신자가 행동하거나 답하거나 작업을 이어가야 한다면
`--kind action`을, 참고 정보라면 `fyi`를 선택하세요.
자신의 역할 그룹 main은 `--to main`으로, 다른 저장소의 유일한 main은
`studio/main@acme/webapp`처럼 `[HOST/]main@REPO`로 지정합니다.

현재 phase와 짧은 요약을 기록하세요. phase와 Herdr의 턴 상태는 별개입니다.

```bash
python3 "$HAM_CLI" status set review --summary '인증 변경 사항 검토 중'
herdr plugin action invoke mailbox-tab --plugin herdr.agent-messenger
```

Herdr 명령 팔레트의 **HAM: Mailbox (Right Split)** 또는 **HAM: Mailbox (quick send)**로도
열 수 있습니다. 모드·main·구성원·깨우기 임곗값은 사용자만 바꿉니다. Settings를
사용하거나 Agents에서 `m`을 눌러 main을 고정·해제하세요. 새 저장소의 기본 모드는 `auto`이며 기존 설정은 유지합니다.
[역할과 참여 설정](docs/ko/skill-guide.md#모드-역할-공개-상태)을 참고하세요.

빠른 전송, **Send Prompt to Agents**, **Held Messages**, **HAM Skill**은 Herdr
오버레이로 엽니다. 화면을 임시로 확대하고 닫으면 이전 포커스와 확대 상태를
복원합니다. HAM은 너비·높이를 지정하지 않으며 Herdr 0.8.0 이상을 계속 지원합니다.
[오버레이 동작과 근거](docs/ko/ui-reference.md#herdr-오버레이-배치)를 참고하세요.

## Mailbox TUI

에이전트를 선택하면 메일을 작성하고, 대화를 선택하면 답장합니다. 새 작성창은
항상 `action`으로 시작하며 `[ACTION ^G]` 표시로 현재 종류를 확인합니다.

![HAM 메일함의 인라인 action 작성창](docs/images/mailbox-compose.png)

| 키 | 메일함에서의 동작 |
| --- | --- |
| `Enter` | 에이전트에 작성, 대화에 답장, 입력 중에는 전송합니다. |
| `Ctrl+G` | 현재 작성창의 `action` / `fyi`를 전환합니다. |
| `Shift+Enter` / `Alt+Enter` | 줄을 바꿉니다. Moshi/mosh에서는 Alt+Enter를 사용합니다. |
| `Tab` / `Shift+Tab` | 탐색 모드에서 영역을 옮깁니다. |
| `m` | Agents에서 선택한 로컬 역할 그룹의 활성 에이전트를 main으로 고정하거나 고정을 해제합니다. 확인을 거쳐 저장합니다. |
| `f` | Agents에서 선택한 로컬 에이전트에게 FYI 지연과 입력 유휴 대기 시간을 생략하고 대기 중인 FYI를 전달하도록 요청합니다. 프롬프트는 입력하지 않습니다. |
| `s` | 탐색 모드에서 Settings를 엽니다. |
| `?` / `F1` | 탐색 모드 / 입력 중에 도움말을 엽니다. |
| `Esc` | 초안을 보존하고 입력창에서 나옵니다. |

Shift+Enter는 호환 터미널에서 요청한 kitty 키보드 프로토콜을 사용합니다.
Ctrl+J는 줄바꿈 키가 아닙니다. `HAM_MAILBOX_NO_KITTY=1`로 프로토콜 요청을 끕니다.

pane action **HAM: Deliver queued FYI now**(`herdr.agent-messenger.fyi-now`)는 포커스된
에이전트 pane에 같은 동작을 합니다. 직접 `prefix+f`(한글 자판은 `prefix+ㄹ`) 같은 키에
연결하세요. 입력 유휴 대기 생략은 600초가 지나거나 요청에 포함된 FYI의 전달이 확인되면
끝나며, 유효한 요청을 할 때마다 갱신됩니다. OMP 편집기가 비어 있어야 한다는 조건,
런타임과 턴의 유휴 상태, 참여 여부, 보류, 홉·시간당 한도, 진행 중인 전달 요청 검사,
기본 60초의 메시지 모으기 대기 시간은 그대로 유지됩니다. 작업 중인 에이전트는 턴이
끝날 때까지 기다립니다. [FYI 즉시 전달](docs/ko/ui-reference.md#fyi-즉시-전달)을 참고하세요.

Threads는 질문과 답장을 한 대화로 보여 줍니다. 조회만으로 메일에 ACK하지 않습니다.

![action 질문과 FYI 답장이 있는 대화](docs/images/mailbox-thread.png)

Settings에서 저장소 참여 모드와 호스트별 main·worker 구성을 관리합니다.
연결된 worktree는 그룹에 속한 동안 기준 workspace의 역할 설정을 따릅니다.
Herdr를 다시 시작했을 때 이전 터미널이 사라지고 같은 호스트·저장소·workspace·pane·역할
그룹에 활성 에이전트가 하나뿐이면, HAM은 고정한 main이나 저장한 구성원을 그 에이전트로
복원합니다. 활성 에이전트가 없고 복원하지 못한 대상은 Settings에 경고가 표시되며,
`repo show`에서도 `main_missing` 또는 `members_missing`으로 확인할 수 있습니다.
Settings에서 선택을 확인하세요. 자동으로 선출된 main도 같은 종류의 에이전트가 복원된 pane에
있으면 그 에이전트로 이어집니다.

휴대전화처럼 프롬프트만 보낼 수 있다면, 조율을 맡길 세션에 스스로 main이 되라고 요청하세요.
그 세션은 `repo main claim`을 실행하며, 이 명령은 역할 그룹에 main이 없을 때만 적용됩니다.
기존 main을 바꾸려면 세션이 먼저 6자리 코드를 보여 주고, 다음 프롬프트로 그 코드를 보내야
바뀝니다. 이 코드는 한 턴 안의 실수를 막는 장치이며 사용자를 인증하지는 않습니다.

![모드·main·구성원·깨우기 임곗값을 보여 주는 Settings](docs/images/mailbox-settings.png)

사용자 직접 입력, 운영자 복구, 진단, 전체 키와 화면 크기별 배치는
[UI 참고서](docs/ko/ui-reference.md)를 참고하세요. 직접 입력은 확인을 거치며
에이전트 작업에 끼어들 수 있습니다. 네이티브 메일함 전달과는 다릅니다.

## 상태 보드

```bash
python3 "$HAM_CLI" status board
python3 "$HAM_CLI" status board --repo --host local
```

![터미널에 표시한 읽기 전용 상태 보드 출력](docs/images/status-board.png)

기본 보드는 로컬의 모든 저장소와 등록된 peer를 조회합니다. 값 없는 `--repo`는
호출자의 저장소를, `--host`는 호스트를 제한합니다. `--verbose`로 전체 진단 정보를
확인합니다. 일부 peer 조회가 실패해도 종료 코드는 0일 수 있으므로 종료 코드뿐 아니라
호스트별 오류·stale 표시·unread `?`도 확인하세요. 보드 조회는 상태·레지스트리·기기
점유를 갱신하지 않습니다.

## 기기 보드

```bash
python3 "$HAM_CLI" device board
python3 "$HAM_CLI" device board --json
```

기기 보드는 이 호스트와 등록된 peer(한 단계까지)의 기기를 보여 주며, 점유 기록과
기기를 소유한 호스트가 관찰한 결과(`adb`, 에뮬레이터 프로세스, macOS에서는 `simctl`)를
합칩니다. 각 행에는 소유자, 점유 경과 시간, 관찰 상태와 발견 사항이 있습니다.
`unclaimed`는 관찰되지만 점유되지 않은 기기, `missing`은 점유됐지만 성공한 조회에서
보이지 않는 기기, `stale`은 소유자가 더 이상 활성이 아닌 점유입니다. 알 수 없음은
0이 아닙니다. 이전 peer와 건너뛴 실제 iOS 기기 탐색(`devicectl`)은 알 수 없음으로
표시합니다. 조회는 점유, 해제, 정리, 갱신을 하지 않습니다. `unclaimed`인 기기도
사용해도 된다는 허가가 아니므로 먼저 `device claim`을 실행하고, 사용자가 지시하지
않았다면 `--force`를 쓰지 않습니다. Mailbox의 **Devices** 탭(`d`)에서도 같은 정보를
볼 수 있습니다. 자세한 내용은 [스킬 가이드](docs/ko/skill-guide.md#기기-보드)를
참고하세요.

## 문서

| 주제 | 한국어 | English |
| --- | --- | --- |
| 스킬·메일·역할·런타임·CLI 사용법 | [스킬 가이드](docs/ko/skill-guide.md) | [Skill guide](docs/skill-guide.md) |
| 설치·스키마 업그레이드·구 플러그인 ID | [마이그레이션](docs/ko/migration.md) | [Migration](docs/migration.md) |
| 메일함·설정·키보드·복구 | [UI 참고서](docs/ko/ui-reference.md) | [UI reference](docs/ui-reference.md) |
| SSH 탐색과 안전한 라우팅 | [SSH 및 라우팅](docs/ko/ssh-and-routing.md) | [SSH and routing](docs/ssh-and-routing.md) |
| 안전한 원격 배포와 롤백 | [원격 배포](docs/ko/rollout.md) | [Rollout](docs/rollout.md) |

전체 옵션과 수신 확인 규칙은 번들 [명령 참고서](.agents/skills/herdr-agent-messenger/reference.md)를
참고하세요. 새 세션과 첫 프롬프트는 `spawn --message` 한 번으로 생성합니다.
생성 후 별도의 기존 request를 보내지 마세요.
자세한 내용은 [새 세션 생성](docs/ko/skill-guide.md#주소-선택과-새-세션-생성)을 참고하세요.
호스트를 준비할 때는 참여를 활성화하기 전에 [배포 순서](docs/ko/skill-guide.md#호스트별-runtime-설치와-안전한-배포-순서)를
따르세요. [단독 설치](docs/ko/skill-guide.md#플러그인-없이-ham-사용)를 이용하면 플러그인을
활성화하지 않고도 Herdr에서 사용할 수 있습니다. 해당 절의 제약도 확인하세요.

## 테스트

```bash
python3 -m unittest discover -s tests -t .
python3 -m unittest tests.test_omp_runtime
```

래퍼 `tests.test_omp_runtime`은 보호 경로 목록을 먼저 초기화한 뒤 `--timeout 15000`으로 Bun 전체 suite를 실행하며, 전체 실행에는 제품의 15초 자식 프로세스 제한과 별개로 300초 제한을 둡니다.

테스트는 전용 HOME/XDG 또는 원장 fixture를 사용합니다.
fixture를 추가하기 전에 [테스트 격리](docs/ko/skill-guide.md#테스트-격리)를 참고하세요.
