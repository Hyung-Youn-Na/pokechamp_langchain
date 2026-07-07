# AgenticSTS 전체 구조 및 동작 원리 분석

## 1. 문서 목적과 분석 기준

이 문서는 AgenticSTS를 다른 프로젝트와 비교하거나 이식 가능성을 평가하지 않고,
AgenticSTS 자체가 어떤 문제를 어떤 구조로 해결하는지 설명한다. 분석 범위는 다음 세
구성 요소와 그 사이의 실행·데이터 경계다.

- `AgenticSTS/`: Python 에이전트, 프롬프트, 메모리, 스킬, 진화, 실험 도구
- `AgenticSTS-Mod/`: Slay the Spire 2 내부 상태와 액션을 노출하는 C# 모드
- `AgenticSTS-Data/`: 실행 이력, L4/L5 저장소, 진화 산출물, 논문 재현 데이터

분석 기준 저장소는 `/tmp/AgenticSTS`, 커밋
`e93a7b166b0c4b8721bd802d1e9d6731eecbffcf`이다. 문서 설명뿐 아니라 실제 코드,
설정 기본값, 데이터 스키마, 테스트와 재현 스크립트를 대조했다.

## 2. 핵심 요약

AgenticSTS는 Slay the Spire 2를 장시간 플레이하는 LLM 에이전트이자, 장기 에이전트의
메모리 구성을 통제 실험하기 위한 테스트베드다. 핵심 아이디어는 대화 기록을 계속
누적하는 대신 매 결정마다 현재 상태와 관련 지식만 새로 조립하는 **bounded typed
memory contract**다.

한 번의 결정에 전달되는 사용자 컨텍스트는 개념적으로 다음과 같다.

```text
u_d = π(L1, L2(s_d), L3(s_d), L4(s_d), L5(s_d))
```

- L1: 역할과 출력 프로토콜
- L2: 상태 유형별 의사결정 형식
- L3: 정적 게임 지식
- L4: 과거 실행에서 추출한 범주형 에피소드와 가이드
- L5: 조건이 맞을 때 활성화되는 절차적 스킬

이 구조의 중요한 성질은 다음과 같다.

1. 게임 플레이 LLM은 이전 결정의 원문 대화를 받지 않는다.
2. 장기 학습은 모델 가중치 학습이 아니라 L4/L5와 동적 도구의 갱신이다.
3. L4 검색은 일반적인 벡터 기반 로그 RAG가 아니라 적·캐릭터·막·결정 유형 등으로
   제한하는 범주형 검색이다.
4. 전투에서는 LLM 한 번이 여러 카드 행동의 계획을 만들고, 실행기가 계획을 순서대로
   수행하다 상태가 달라지면 재계획한다.
5. 실행 후 파이프라인은 에피소드 추출, 가이드 통합, 실패 기반 스킬 발견, 쓰기 게이트,
   선택적 코드 도구 생성을 수행한다.
6. 프롬프트 계층과 실험 조건이 명명되어 있어 개별 계층을 끄고 효과를 비교할 수 있다.

구현은 연구 기능이 풍부하지만 제품 수준의 단순한 프레임워크는 아니다. 특히
`src/agent/loop.py`가 약 10,793줄이고, 실행·UI 예외 처리·메모리 기록·스킬 추적·후처리가
한 클래스에 집중되어 있다. 구조의 연구적 아이디어는 명확하지만 구현 결합도와 운영
복잡도는 높다.

## 3. 시스템 경계

### 3.1 전체 배치

```text
┌──────────────── Slay the Spire 2 프로세스 ────────────────┐
│ Godot 4.5 + 게임 DLL                                     │
│   └─ AgenticSTS-Mod (.NET 9 / Harmony)                   │
│      ├─ 현재 상태 추출                                   │
│      ├─ 가능한 액션 계산                                 │
│      └─ HTTP REST + SSE : localhost:8128                 │
└──────────────────────────┬────────────────────────────────┘
                           │ GET /state, POST /action,
                           │ GET /events/stream
┌──────────────────────────▼────────────────────────────────┐
│ AgenticSTS Python 프로세스                               │
│ McpClient → GameState → AgentLoop → V2Engine → LLM       │
│                 │                    │                    │
│                 ├─ L1/L2/L3         ├─ 결정 검증         │
│                 ├─ L4 HCM           └─ 액션 계획         │
│                 └─ L5 Skills                             │
│                           │                               │
│                       action 실행                         │
└───────────────┬───────────┴───────────────────────────────┘
                │ JSON/JSONL, Python tool files, Git sync
┌───────────────▼───────────────────────────────────────────┐
│ AgenticSTS-Data                                          │
│ runs / memory / skills / evolution / experiments         │
└───────────────────────────────────────────────────────────┘

선택적 관측 경로:
AgentLoop/SessionLogger → EventBus → FastAPI/WebSocket → React monitor
```

Python 패키지의 `mcp_client`라는 이름과 프로젝트 패키지명에는 MCP가 남아 있지만,
현재 에이전트와 모드 사이의 실제 런타임 프로토콜은 직접 HTTP REST/SSE다. 별도의 MCP
서버나 LLM에 노출되는 MCP 도구 서버가 실행 경로에 있지 않다.

### 3.2 구성 요소별 책임

| 구성 요소 | 책임 | 주요 기술 | 라이선스 |
|---|---|---|---|
| Python agent | 관찰, 컨텍스트 조립, LLM 호출, 계획 검증, 실행, 후처리 | Python 3.12+, httpx, Pydantic | Apache-2.0 |
| Game mod | 게임 내부 모델 접근, 상태 직렬화, UI/게임 액션 실행 | .NET 9, Godot 4.5, Harmony | AGPL-3.0 |
| Data snapshot | 실행 이력, L4/L5, 진화 로그, 실험 데이터 | JSON/JSONL/Python | CC-BY-4.0 |
| Monitor | 실시간 이벤트 조회 | FastAPI, WebSocket, React 19 | Python agent와 동일 |
| Leaderboard | 정적 제출 데이터 시각화 | React, Zod, Recharts | Python agent와 동일 |

각 하위 디렉터리는 별도 라이선스 경계를 갖는다. 특히 C# 모드를 수정·배포하는 경우
Python 코드의 Apache-2.0이 아니라 AGPL-3.0 조건을 검토해야 한다.

## 4. Python 코드 구조

### 4.1 규모

현재 체크아웃 기준 대략적인 규모는 다음과 같다.

| 영역 | 파일 수 | 코드 줄 수 |
|---|---:|---:|
| `src/**/*.py` | 179 | 62,165 |
| `scripts/**/*.py` | 103 | 28,632 |
| `tests/**/*.py` | 212 | 46,035 |
| C# mod | - | 15,739 |
| Monitor TypeScript | - | 3,043 |
| Leaderboard TypeScript | - | 1,213 |

가장 큰 Python 모듈은 `agent/loop.py`, `brain/v2_backend.py`,
`brain/conversation.py`, `brain/v2_engine.py`, `memory/models_v2.py` 순이다.

### 4.2 모듈 지도

| 경로 | 역할 |
|---|---|
| `scripts/run_agent.py` | 설정 선처리, 게임/모니터 실행, 다중 run 관리, 이력 저장, 데이터 sync |
| `src/agent/loop.py` | 핵심 observe-decide-act 루프와 대부분의 게임 상태별 제어 |
| `src/agent/state_machine.py` | 전투 시작·종료, 층·막 변경, run 종료 감지 |
| `src/state/` | 모드 payload를 불변 `GameState`와 run 누적 모델로 변환 |
| `src/mcp_client/` | REST/SSE 클라이언트와 액션 빌더 |
| `src/brain/` | 모델 라우팅, LLM backend, 결정 파싱, 전투 대화, 계획·도구 처리 |
| `src/brain/prompts/` | L1 시스템 프롬프트와 L2 상태별 프롬프트 |
| `src/knowledge/` | L3 카드·적·유물·이벤트·키워드 조회와 프롬프트 주입 |
| `src/memory/` | L4 모델, run 작업 메모리, 저장소, 추출기, 검색기, 가이드 |
| `src/skills/` | L5 스킬 모델, 검색, 라이프사이클, 발견, A/B, 병합, Mode B |
| `src/postrun/` | 후처리 LLM에 전달할 압축 실행 컨텍스트 생성 |
| `src/storage/` | 데이터 경로, postrun lock, merge queue |
| `src/runs/` | append-only run 이력과 ascension 통계 |
| `src/patch/` | 게임 버전 변경 시 snapshot/purge/rewrite 파이프라인 |
| `src/log/`, `src/monitor/` | JSONL 추적과 실시간 이벤트 스트림 |

## 5. 한 run의 생명주기

### 5.1 시작

`scripts/run_agent.py`는 일반 import보다 먼저 CLI 일부를 환경 변수로 승격한다. 이유는
`config.py`가 import 시점에 모델과 feature gate를 계산하기 때문이다. 이후 순서는
다음과 같다.

1. 모델 family, postrun, evolution, API 포트 관련 CLI를 환경 변수로 반영한다.
2. 선택적으로 monitor 서버와 게임 프로세스를 실행한다.
3. 동적 데이터 저장소를 remote에서 pull한다.
4. `RunHistoryStore`, ascension 통계, `MemoryManager`를 로드한다.
5. `McpClient`로 모드에 연결한다.
6. 저장된 게임을 이어갈지 버리고 새 게임을 시작할지 판단한다.
7. `AgentLoop.reset_for_new_run()` 후 `AgentLoop.run()`을 실행한다.

### 5.2 observe-decide-act

`AgentLoop.run()`의 반복 한 회는 다음 형태다.

```text
GET /state
  → Pydantic payload parse
  → GameState 생성
  → JSONL state 기록
  → phase transition 계산
  → 단기 메모리와 캐시 갱신
  → 현재 상태에 맞는 decision path 선택
  → L1~L5 컨텍스트 조립
  → LLM 또는 자동/기계적 경로 실행
  → 결정 스키마와 현재 합법 액션 검증
  → POST /action
  → 안정 상태 대기 또는 SSE wake-up
  → 결과와 state delta 기록
```

모드가 제공하는 `available_actions`가 우선적인 dispatch 근거이며, 구형 모드 호환을
위해 `state_type` 기반 fallback도 남아 있다. 동일 상태가 15회 반복되면 stuck recovery가
작동한다.

### 5.3 종료와 postrun

게임 종료 직후 run 결과를 먼저 `runs/history.jsonl`에 기록하고 한 번 push한다. 이후
postrun을 수행하고 다시 push한다. 이 순서는 postrun LLM이 멈추거나 프로세스가 종료돼도
게임 결과 자체는 보존하기 위한 것이다.

postrun은 기본적으로 활성화되지만, `STS2_POSTRUN_ENABLED=false`이거나 선택한 model
family에 analysis tier가 없으면 전체를 건너뛴다. 후처리 단계는 서로 best-effort로
격리되어 한 단계 실패가 run 결과를 무효화하지 않는다.

## 6. 게임 브리지: AgenticSTS-Mod

### 6.1 HTTP API

C# 모드는 기본적으로 `127.0.0.1`과 `localhost`의 8128 포트에만 바인딩한다.

| endpoint | 기능 |
|---|---|
| `GET /health` | 모드·프로토콜·게임 버전과 readiness |
| `GET /state` | 현재 게임 상태 전체 |
| `GET /actions/available` | 현재 가능한 액션 목록 |
| `POST /action` | 액션 검증 및 실행 |
| `GET /events/stream` | 상태 변경 알림 SSE |
| `GET /debug/nodes` | Godot 노드 진단 |

API 응답은 `{ok, request_id, data}` 또는 `{ok:false, error}` envelope를 사용한다.
`POST /action`은 `stable` 상태를 함께 반환하며, Python 측은 불안정 상태라면 추가 poll을
수행한다.

### 6.2 게임 thread 경계

HTTP listener는 별도 task에서 요청을 받지만, 게임 모델과 UI 노드 접근은
`GameThread.InvokeAsync`를 통해 Godot 메인 thread로 전달한다. 이 경계가 필요한 이유는
게임 UI와 모델이 일반 worker thread에서 안전하지 않기 때문이다.

`GameStateService`는 전투, 덱, 지도, 상점, 보상, 이벤트, 선택 화면, 유물, 포션,
가능 액션을 하나의 구조화 payload로 만든다. `GameActionService`는 화면과 상태를 다시
검증한 뒤 카드 사용, 턴 종료, 구매, 선택, 진행 등의 실제 UI/game action을 실행한다.

### 6.3 SSE의 의미

SSE 이벤트는 전체 상태 payload가 아니라 `screen_changed`,
`available_actions_changed` 같은 경량 알림이다. Python 클라이언트는 이를 새 상태 그
자체로 사용하지 않고, 다시 `GET /state`할 시점을 알려주는 wake-up signal로 사용한다.
SSE 연결이 실패하면 150ms 간격 polling으로 fallback한다.

## 7. 결정 엔진

### 7.1 모델 tier

설정은 모델을 네 역할로 나눈다.

| tier | 역할 |
|---|---|
| fast | 단순 전투 손패, 단일 선택, 값싼 판단 |
| strategic | 일반 전투 계획, 상점, 이벤트, 보상, 경로 |
| analysis | 메모리 추출 보강, 가이드 통합, postrun 분석 |
| evolution | 스킬·도구·가이드 쓰기 loop; 기본적으로 analysis 모델 재사용 |

`gemini`, `gpt`, `qwen`, `claude`, `deepseek` family registry가 있으며 tier별 model,
provider, thinking effort를 계산한다. Qwen과 DeepSeek의 analysis tier는 기본적으로
Gemini를 빌린다. backend는 Anthropic API와 OpenAI-compatible API를 지원한다.

health-aware router와 fallback chain이 구현되어 있지만 기본 설정은
`STS2_LLM_DISABLE_FALLBACK=true`, `STS2_LLM_RETRY_FOREVER=true`다. 즉 기본 운영에서는
다른 family로 전환하기보다 동일 모델을 계속 재시도한다.

### 7.2 비전투 결정

`V2Engine.decide_noncombat()`은 매 호출마다 다음 순서로 새 사용자 메시지를 만든다.

```text
L5 skill context
→ L4 working context
→ L3 knowledge
→ dynamic tool computed insights
→ L2 current-state prompt
→ 허용 action과 필수 field를 나타내는 schema hint
```

메시지 배열은 처음에 사용자 메시지 한 개뿐이다. 모델 출력에서 `<decision>` JSON을
추출하고 상태별 decision schema로 검증한다. 파싱이 실패하면 같은 결정 안에서 한 번의
repair turn을 사용할 수 있지만 다음 게임 결정으로 이 대화는 넘어가지 않는다.

### 7.3 전투: plan-then-execute

전투는 카드 한 장마다 LLM을 호출하지 않는다. LLM은 `CombatPlan`을 반환한다.

1. 현재 손패, 에너지, 적, intent, potion, 관련 지식으로 round prompt를 만든다.
2. 플레이할 카드와 대상, potion, turn 종료 여부를 순서 있는 plan으로 받는다.
3. 실행 전에 카드 존재 여부, 비용, target, 합법 액션을 검증한다.
4. 유효한 prefix가 있으면 잘못된 suffix를 버리고 prefix만 실행할 수 있다.
5. 실행 중 draw, 적 사망·index 변경, phase 전환으로 plan이 무효화되면 현재 상태로
   재계획한다.
6. 일반 모델 호출이 두 번 실패하면 analysis tier를 강한 fallback으로 시도한다.

플레이 가능한 카드가 2장 이하이면 fast tier를 사용한다. 한 strategic call이 여러 실제
action을 구동하므로 LLM 호출 수와 게임 action 수가 분리된다.

### 7.4 전투 대화가 실제로는 누적되지 않는 방식

`CombatConversation`은 전투 중 내부적으로 과거 round 메시지를 보관하지만, LLM에
전달되는 `llm_messages`는 항상 다음 세 항목으로 재구성된다.

```text
[combat_start, assistant "ok", latest_user_state]
```

이전 plan, 검증 오류, 실행 결과 원문은 outbound context에서 제거된다. 첫 항목과 `ok`는
정적 cache anchor 역할을 하고, 최신 사용자 메시지는 필요한 전략 thread, 규칙, 적 패턴,
포션 정보를 다시 포함한다. 따라서 이름은 conversation이지만 장기 transcript memory로
사용되지는 않는다.

## 8. 5계층 메모리 계약

### 8.1 L1: operator/system prompt

전투, 보스 전투, 덱 구성, 전략 결정의 역할·출력 규칙을 정의한다. 현재 postrun은 L1을
수정하지 않는다. 과거 prompt evolution이 제안한 33개 변경이 모두 A/B gate를 통과하지
못한 뒤 이 경로를 폐기했다. L1 변경은 사람의 코드 변경 또는 게임 patch pipeline의
통제된 rewrite만 허용한다.

### 8.2 L2: 상태 유형별 prompt

`reward`, `shop`, `map`, `event`, `rest`, `card_select`, `hand_select`, `potion` 등 각
화면의 정보 표현과 합법 action schema를 담당한다. L2도 postrun 불변이다. 이 계층 덕분에
상점 판단과 전투 판단이 같은 자유 형식 인터페이스를 공유하지 않는다.

### 8.3 L3: 정적 게임 지식

카드, 적, potion, event, relic, encounter, act, enchantment, keyword lookup으로 구성된다.
현재 손패나 제시 카드처럼 결정에 직접 관련된 엔티티만 문자열 예산 안에서 주입한다.

중요한 배포 특성이 있다. 공개 저장소는 게임 DLL과 upstream AGPL 데이터에서 생성되는
대부분의 L3 파일을 의도적으로 포함하지 않는다. 실제 설치에서 다음 스크립트로 사용자가
보유한 게임에서 다시 생성해야 한다.

- `scripts.sync_upstream_data`
- `scripts.extract_mechanics_from_dll`
- `scripts.extract_pck_localization`
- `scripts/generate_cards_from_dll`
- `scripts/generate_items_from_dll`

따라서 코드만 clone한 상태의 `data/knowledge/`는 완전한 런타임 지식 DB가 아니다.

### 8.4 L4: Hierarchical Categorical Memory

L4는 원시 로그 유사도 검색이 아니라 도메인별 불변 모델과 범주형 key를 사용한다.

| 저장소 | 주요 key | 내용 |
|---|---|---|
| `combat_episodes.jsonl` | enemy × character × combat type | round, HP 변화, 카드, intent, 결과 |
| `route_memories.jsonl` | act × character | 경로 node와 HP·보스 결과 |
| `card_builds.jsonl` | character × archetype | 덱 계획, 엔진, 약점, 결과 |
| `event_memories.jsonl` | event ID × character | 선택과 보상, 최종 run 결과 |
| `card_memories.json` | character × base card name | 카드별 누적 사용·성능·note |
| `guides.json` | enemy/act/archetype/event | 여러 episode를 LLM이 통합한 가이드 |

`Strike`, `Strike+`, `Strike++`는 같은 base-card slot에 합쳐진다. 원시 combat trace는
postrun 증거로 사용되지만 prompt-time nearest-neighbor RAG 대상으로 직접 쓰이지 않는다.

`retriever.py`는 현재 결정을 combat, route, deck, event, rest로 분류한 후 관련 store만
조회한다. 기본 L4 예산은 combat 300, route 250, deck 300, event 450, rest 150 추정
token이며 모든 유형의 절대 상한은 600이다. token 추정은 `len(text)//4` 근사다.

### 8.5 run 내부 작업 메모리와 Strategic Thread

`ShortTermMemory`는 현재 run에만 존재하며 다음 정보를 추적한다.

- 진행 중 전투와 완료 전투
- 경로 node
- 카드 추가·제거·강화·변환
- 카드 사용 횟수
- 완료 이벤트
- deck identity
- 전략 note

전략 note는 `turn`, `combat`, `run` scope와 적용 context trigger를 가진다. 새 결정에서는
관련 note 최대 5개를 다시 렌더링한다. 이는 transcript가 아니라 구조화된 요약 상태다.
새 run을 시작하면 short-term memory는 초기화된다.

### 8.6 L5: triggered skill library

스킬은 자연어 절차와 trigger를 가진 불변 dataclass다. trigger 조건은 AND로 결합되며
다음을 표현할 수 있다.

- state type과 category
- 특정 적
- act 범위
- HP 범위
- deck 크기
- 필요한 카드
- character
- relic
- 손패 capability
- 적 power

검색 점수는 trigger 구체성 × confidence/usage 기반 priority로 계산된다. 미사용 스킬에는
탐색 bonus가 있다. 일반 결정은 최대 7개, 덱 구성 결정은 archetype hopping을 줄이기 위해
최대 3개를 가져온다. seed와 non-seed가 한쪽을 완전히 밀어내지 않도록 slot quota가 있다.

동점 해소에 전역 `random.uniform()` jitter를 사용하지만 agent 실행에서 명시적으로
`random.seed()`를 설정하지 않는다. 점수가 거의 같은 스킬의 선택 순서는 완전히
결정적이지 않을 수 있다.

설정에는 `SKILLS_MAX_INJECTION_TOKENS=900`이 선언되어 있지만 현재 코드에서 이 값을
사용하는 곳은 없다. 스킬 개수는 bounded이지만 개별 스킬 길이까지 prompt 조립기에서
강제하는 완전한 token bound는 아니다. mistake-discovered skill은 80단어 검증과 evolution
skill의 400자 압축이 있지만, Mode B stub은 길이 검사가 warn-only다.

## 9. postrun 학습과 자기 진화

### 9.1 학습의 의미

AgenticSTS의 자기 진화는 gradient update나 fine-tuning이 아니다. run 결과를 파일 기반
지식으로 변환하고 다음 run의 retrieval 대상에 추가하는 외부 메모리 학습이다.

```text
trajectory/log
  ├─ deterministic extractors ─→ L4 episodes/statistics
  ├─ analysis LLM ─────────────→ consolidated guides/card notes
  ├─ mistake critic + A/B ─────→ L5 candidate skills
  ├─ Mode B filler ────────────→ scaffold skill content
  └─ evolution tool loop ──────→ skills/guides/card notes/dynamic tools
```

### 9.2 L4 추출

run 중 기록한 `ShortTermMemory`와 JSONL state/action log에서 combat, route, build, event,
card memory를 추출한다. 카드 통계 같은 일부는 deterministic이며, build 분석과 guide
통합은 analysis LLM을 사용한다. 기본 consolidation cadence는 매 run이고 가이드 생성에는
최소 2개 episode가 필요하다.

중단 run도 최종 floor가 10 이상이면 일부 build/card 학습에 사용할 수 있다. 모든
persisted record는 game/mod/schema version을 포함하도록 설계되어 있다.

### 9.3 실패 기반 스킬 발견

현재 주된 신규 combat skill 생성 경로는 `mistake_discovery.py`다.

1. 전투 HP loss ratio를 같은 적의 character별 median과 act/combat-type 평균에 비교한다.
2. 두 기준보다 나쁜 episode를 mistake 후보로 고른다.
3. critic LLM이 round trace를 보고 새 절차가 필요한지 판단한다.
4. 후보 형식, trigger, 80단어 이하 content를 검증한다.
5. 원래 mistake round의 prompt에 후보를 넣어 B 결정을 3회 재샘플링한다.
6. LLM judge가 A와 B를 비교한다.
7. 전체 비교의 2/3 이상 개선이고 harmful 판정이 0일 때 다음 gate로 보낸다.

통과한 신규 스킬은 probation과 낮은 초기 confidence로 시작하고 실제 사용 결과에 따라
confidence, success/failure, retirement 상태가 바뀐다. seed skill은 confidence 하한 0.40과
retirement 예외를 갖는다.

### 9.4 쓰기 게이트의 실제 동작

쓰기 게이트는 embedding을 retrieval에 쓰는 것이 아니라 새 지식의 중복·충돌을 판단하는
데 사용한다. 현재 주요 threshold는 다음과 같다.

- L1/L2/L3 cosine 0.70 이상: reject
- 기존 L4/L5 cosine 0.85 이상: auto duplicate reject
- cosine 0.70~0.85: trigger Jaccard 0.60 이상이면 merge, 아니면 context variant accept
- cosine 0.55 이상인 모호한 구간: batch LLM judge로 defer

문서의 일부 요약과 달리 실제 `WriteGate.check()`에서 동일 layer의 정확한 ID/name은
`reject`가 아니라 `update`를 반환한다. embedding client가 아예 설정되지 않은 경우에는
`embedder_unavailable_fallback`으로 accept한다. embedding 호출 중 오류가 발생하면 lexical
top-5와 fast LLM으로 중복 판단하고, 그것도 실패하면 judge로 보류한다.

batch judge는 `ADD`, `UPDATE`, `MERGE`, `REJECT`를 반환한다. 다만 실제 verdict 적용은
기본값 `STS2_WRITE_GATE_REAP_ENABLED=false`로 꺼져 있어 기본 운영은 상당 부분 관측
모드다. `MERGE` 적용 시 양쪽 원본 anchor에 대해 다시 strict 2/3, zero-harmful A/B를
통과해야 한다.

### 9.5 Mode B: 내용 없는 scaffold에서 스킬 채우기

Mode B는 전문가 seed 내용 대신 다섯 topic scaffold만 제공한다.

- combat
- boss
- deckbuilding
- map
- intermission

시작 시 `pending_fill` 스킬은 retrieval에서 제외된다. postrun이 현재 run, 최근 승리,
최근 패배의 evidence를 모아 각 stub을 병렬로 채우고 `stub_filled` active 스킬로 바꾼다.
이후 run에서는 같은 ID의 내용을 갱신한다.

stub namespace는 일반 스킬 발견과 분리되어 있고 일반 write gate를 우회한다. 7개 품질
검사는 경고만 남기며 쓰기를 차단하지 않는다. 따라서 Mode B는 자율적인 topic 발명보다
주어진 interface 안에서 내용 작성 능력을 평가하는 조건이다.

### 9.6 EvolutionEngine과 동적 도구

EvolutionEngine은 기본 4~5 round의 postrun tool-use loop다. 앞의 2 round는 read-only이고
이후 write tool을 사용할 수 있다. read tool로 memory를 조회하고 write tool로 skill,
guide, card note, Python 도구를 제안한다.

동적 Python 도구는 gameplay LLM에 직접 tool schema로 노출되지 않는다. 로컬에서 다음 두
방식으로 사용한다.

- `ToolPreprocessor`: LLM 호출 전 현재 state로 계산한 `Computed Insights` 주입
- `PlanVerifier`: plan 생성 후 검사 결과가 critical이면 재계획 요청

도구 loader는 AST 검사, 허용 module 4개, 제한 builtins, test case, schema 검증을 사용한다.
그러나 보안 격리 프로세스가 아니라 같은 Python 프로세스의 `exec()`다. 1초 제한도
실행 후 경과 시간을 확인할 뿐 선점형 timeout이 아니므로 무한 loop를 중단하지 못한다.
신뢰되지 않은 외부 코드 실행 sandbox로 간주하면 안 된다.

## 10. 데이터와 동시성

### 10.1 경로 분리

동적 데이터 경로는 `src/storage/paths.py` 한 곳에서 결정한다.

```text
STS2_DATA_REPO
  > STS2_DATA_DIR
  > <AgenticSTS parent>/AgenticSTS-Data
```

실험은 `STS2_DATA_REPO=experiments/<tag>/<condition>`으로 L4/L5를 격리하고,
`STS2_RUNS_HISTORY_REPO`로 공통 run history만 공유할 수 있다.

### 10.2 현재 공개 snapshot

현재 `AgenticSTS-Data`에는 다음 규모의 데이터가 있다.

| 항목 | 수량 |
|---|---:|
| run history | 385 rows |
| 완료 게임 | 298: 96 victory, 202 defeat |
| 비완료 audit row | 87: abort 66, max_steps 15, interrupt 6 |
| combat episodes | 3,214 |
| route memories | 397 |
| card builds | 556 |
| event memories | 1,553 |
| card memories | 329 |
| guides | combat 158, route 9, deck 5, event 138 |
| skill usage rows | 1,149 |
| current root `skills.json` | 5 stub entries |

논문용 frozen-store anchor는 데이터 README에 SHA `1888a62`로 기록되어 있다. 완전한
per-decision trajectory는 이 Git tree가 아니라 별도 데이터셋으로 배포하도록 설계됐다.

### 10.3 저장과 sync

run history와 episode는 append-only JSONL을 주로 사용하고, guide/card memory/skill은 전체
JSON rewrite를 사용한다. `data_sync.py`는 run 시작에 pull하고 gameplay 종료와 postrun
종료에 각각 commit/push한다.

JSONL은 key dedup merge를 하고, 통계형 JSON은 delta merge, guide/skill content 충돌은
merge queue에 격리한다. 동적 Python tool 파일 이름이 충돌하면 machine suffix로 rename한다.
파일 상단 설명에는 여러 merge driver가 TODO라고 남아 있지만 실제 하단 구현에는 해당
driver가 존재한다. 이 부분은 문서가 코드보다 오래된 사례다.

### 10.4 postrun lock

여러 agent가 integral JSON을 동시에 재작성하지 않도록 PID와 heartbeat 파일 기반 advisory
lock을 사용한다. heartbeat가 5분 이상 오래되거나 같은 host의 PID가 죽으면 takeover한다.
65분을 기다려도 획득하지 못하면 postrun을 포기하지 않고 lock 없이 진행한다.

따라서 이 lock은 데이터베이스 transaction이나 강한 분산 lock이 아니다. 네트워크 공유
경로, 긴 정지, timeout 후 무잠금 진행에서는 충돌 가능성이 남는다. merge queue와 Git
reconcile이 후속 안전망이다.

## 11. 실험과 재현 구조

### 11.1 5개 headline cell과 live 생성 조건

| cell | prompt | L5 | L4 | postrun 의미 |
|---|---|---|---|---|
| baseline-strict | 축소 | off | off | off |
| prompt-only | full | off | off | off |
| mode-a | full | expert seed | off | off |
| self-evolve | full | stub 기반 | on | live store 생성 |
| mode-b-frozen | full | 채워진 Mode B stub | off | 공개 고정 A0 평가 |
| full / full-frozen | full | expert seed | frozen store read | harness상 no-postrun |

코드 이름과 논문 이름이 다르다. 문서는 `self-evolve`의 공개 고정 snapshot을
`mode-b-frozen`, `full`의 공개 고정 snapshot을 `full-frozen`이라고 대응시킨다. 다만
현재 orchestrator의 `self-evolve`는 `memory=True`인 반면 공개
`mode-b-frozen` run record는 `memory_enabled=False`다. 즉 Mode B 내용을 **만드는 live
조건**과 만들어진 L5를 **고정 평가하는 headline 조건**은 실제 feature flag까지 완전히
같지 않다. 이름 대응만 보고 동일 runtime cell로 간주하면 안 된다.

`scripts/run_ablation.py`의 상단 docstring과 CLI help에는 아직 “4 conditions”라는 문구가
남아 있지만 실제 matrix는 `mode-a`를 포함한 5개다. 또한 reference 문서 일부는 `full`의
postrun을 on이라고 적지만 현재 `Condition` 기본값과 CLI 생성 결과는 `--no-postrun`이다.
실제 재실행 시에는 코드의 생성된 CLI/env를 기준으로 조건을 확인해야 한다.

### 11.2 공개 결과의 해석

고정 A0 데이터의 point estimate는 다음과 같다.

| cell | 승리 | 평균 score |
|---|---:|---:|
| baseline-strict | 3/10 | 70.40 |
| prompt-only | 4/10 | 69.60 |
| mode-a | 6/10 | 85.50 |
| mode-b-frozen | 6/10 | 83.27 |
| full-frozen | 6/10 | 82.07 |

같은 full prompt 설정에서 L5를 켰을 때 관측 차이는 +2/10이다. 그러나 각 cell N=10이고
Wilson interval이 크게 겹친다. 저장소 README도 Fisher exact p≈0.37로 통계적 유의성을
주장하지 않는다. 이는 방향성 evidence이며, bounded contract 자체와 같은 코드베이스의
누적 transcript 조건을 직접 비교한 실험은 아직 없다.

Figure 3의 token 비교도 실측 전체 token ledger가 아니라 cell별 median 5,000 token/call과
호출 수를 이용한 계산 counterfactual이다. prompt가 run 길이에 따라 누적되지 않는 구조적
성질은 코드에서 확인되지만, 표시된 배율은 계산 가정에 의존한다.

## 12. 관측성과 운영

`SessionLogger`는 state, transition, LLM request 시작·첫 chunk·종료, decision, action,
delta, postrun artifact를 run별 JSONL로 기록한다. 이 원시 log는 다음 결정에 그대로
재주입되지 않고 postrun evidence로만 사용된다.

monitor path는 다음과 같다.

```text
AgentLoop/SessionLogger
→ thread-safe EventBus
→ FastAPI /api/status, /api/events/history, /ws/events
→ React dashboard
```

EventBus의 일반 이벤트는 10,000개 ring buffer이고 subscriber queue는 2,000개다. 느린
client는 오래된 이벤트를 버린다. `run_start`와 `run_end` lifecycle buffer는 재접속 시
run 목록을 보존하기 위해 eviction 없이 누적된다.

monitor 서버는 기본적으로 `0.0.0.0`에 bind하고 CORS `*`, 인증 없음으로 동작한다. 쓰기
API는 없지만 prompt, reasoning, 상태 정보가 LAN에 노출될 수 있으므로 공용 네트워크나
remote host에서는 bind 주소와 방화벽을 제한해야 한다.

## 13. 게임 버전 대응

patch pipeline은 다음 불변식을 목표로 한다.

1. 기존 데이터 snapshot
2. 변경 엔티티를 참조하는 memory만 선택 purge
3. 변경 내용을 언급하는 prompt/guide 검토와 rewrite
4. runtime version 갱신
5. L3 재생성
6. mod rebuild와 API coverage 검사
7. golden log regression과 live smoke

현재 `version_compatibility.json`은 게임 `v0.107.1`, 모드 `v0.5.5-xc`를 current로 표시한다.
반면 공개 frozen memory의 많은 record는 `v0.103.1`/`v0.5.4-xc`이고 저장소에 보이는
patch manifest도 `v0.103.1` 하나다. 연구 snapshot 재현과 최신 게임 live 실행은 같은
데이터 상태가 아니므로 혼동하면 안 된다.

## 14. 검증 결과

### 14.1 테스트

기본 lock 환경에서 전체 pytest collection은 `yaml` module 부재로 중단됐다.
`PyYAML`과 `openai`를 일시적으로 추가해 전체 suite를 실행한 결과는 다음과 같다.

```text
2,212 passed, 23 failed
```

23개 실패는 모두 공개 tree에서 의도적으로 빠진 L3 generated data와 연결됐다.
`encounters.json`, Silent 88-card class pool, card/relic 설명, keyword mechanics가 없어서
lookup·prompt enrichment 테스트가 실패했다. 핵심 memory/write-gate/engine 테스트는 이
환경에서 대체로 통과했다.

패키징 관점의 별도 문제도 있다.

- `src/patch/manifest.py`는 `yaml`을 import하지만 `pyproject.toml`에 PyYAML이 없다.
- embedding write-gate 경로와 일부 테스트는 `openai`를 사용하지만 dependency에 없다.
- L3가 배포에서 제외되지만 일부 테스트는 자동 skip이나 fixture 생성 없이 존재를
  전제한다.

즉 개발 환경을 완전히 재현하려면 `uv sync`만으로 충분하지 않다.

### 14.2 논문 snapshot 재현

다음 명령으로 Table 2, Table 3, Figure 3, Figure 4, Appendix 2를 재계산했다.

```bash
STS2_DATA_REPO=../AgenticSTS-Data \
  uv run --frozen --extra eval bash scripts/reproduce/recompute_all.sh
```

모든 계산 결과가 저장된 snapshot과 일치했다. 이는 공개 run archive에서 표와 그림을
다시 계산할 수 있다는 뜻이며, 실제 게임/LLM run을 독립 재수행해 성능을 재검증했다는
뜻은 아니다.

## 15. 설계의 강점

1. **메모리 경계가 명시적이다.** 어떤 종류의 정보가 다음 결정에 들어가는지 계층과
   상태 유형으로 추적할 수 있다.
2. **대화 누적과 지식 축적을 분리한다.** 원시 transcript 없이도 전략 thread, episode,
   guide, skill로 장기 정보를 전달한다.
3. **게임 도메인에 맞는 retrieval이다.** 겉보기 상태가 비슷해도 덱·경로·적 맥락이 다른
   문제에서 raw vector RAG를 피한다.
4. **LLM 호출과 action 실행을 분리한다.** plan batching으로 장기 run의 호출 수와 비용을
   줄인다.
5. **쓰기 경로에 evidence를 요구한다.** mistake detection, counterfactual A/B, 중복 gate,
   probation, retirement가 연결된다.
6. **실험 격리가 구조에 포함된다.** condition별 store, 공통 append-only history, frozen
   SHA, snapshot comparison을 제공한다.
7. **게임 patch와 데이터 provenance를 고려한다.** record 단위 version과 선택 purge를
   설계했다.
8. **관측성이 풍부하다.** gameplay와 postrun의 지연·token·결정·action을 모두 추적할 수
   있다.

## 16. 한계와 위험

### 16.1 연구 결론

- 고정 A0 cell당 N=10으로 효과 크기 추정이 불안정하다.
- bounded contract와 동일 구현의 accumulating transcript를 직접 비교하지 않았다.
- Mode B는 자유로운 skill taxonomy 발명보다 template content filling에 가깝다.
- Gemini에서 만든 store가 다른 backbone에 항상 이득을 주지 않는다.
- 공개 재현은 archive 재계산 중심이며 실제 게임과 유료 LLM을 포함한 end-to-end 재실행은
  별도 과제다.

### 16.2 구현

- `AgentLoop`가 지나치게 커서 상태별 변경이 다른 경로에 미치는 영향을 추적하기 어렵다.
- skill token 상한이 실제 조립에 적용되지 않는다.
- skill tie-break가 seed 없는 전역 난수라 exact replay가 흔들릴 수 있다.
- full retry-forever와 fallback-off 조합은 provider 장애 때 장시간 정지할 수 있다.
- postrun hard watchdog 기본값은 12시간으로 실패 감지가 매우 늦다.
- postrun lock과 Git merge는 best-effort이며 강한 transaction이 아니다.
- dynamic tool timeout은 선점형이 아니고 실행이 process-isolated되지 않는다.
- source reference 문서와 현재 코드 사이에 여러 drift가 있다.

### 16.3 배포와 보안

- 모드 API는 localhost 전용이지만 인증이 없다.
- monitor는 기본 0.0.0.0/CORS `*`이므로 네트워크 노출을 별도 통제해야 한다.
- 동적 도구는 LLM 생성 Python을 `exec()`하므로 신뢰 경계 안에서만 활성화해야 한다.
- 게임에서 생성한 L3 데이터, C# mod, 공개 data가 서로 다른 라이선스를 가진다.
- proprietary game data는 사용자가 소유한 게임에서 로컬 생성해야 한다.

## 17. 코드를 읽는 권장 순서

전체 원리를 빠르게 파악하려면 다음 순서가 효율적이다.

1. 루트 `README.md`: 연구 주장과 세 구성 요소
2. `AgenticSTS/README.md`: bounded contract와 실행 개요
3. `scripts/run_agent.py`: process/run 생명주기와 저장 순서
4. `src/agent/state_machine.py`: phase 전환
5. `src/agent/loop.py`의 `run`, `_decide_and_act`, `_generate_combat_plan`,
   `_safe_post_run`
6. `src/brain/v2_engine.py`, `conversation.py`, `decision_parser.py`
7. `src/memory/retriever.py`, `memory_manager.py`, `models_v2.py`
8. `src/skills/models.py`, `library.py`, `mistake_discovery.py`, `prewrite_ab.py`
9. `src/memory/write_gate*.py`, `src/brain/evolution_engine.py`,
   `dynamic_tools.py`
10. `AgenticSTS-Mod/Server/Router.cs`, `GameStateService.cs`,
    `GameActionService.cs`
11. `scripts/run_ablation.py`, `scripts/reproduce/`

## 18. 최종 해석

AgenticSTS의 본질은 “LLM이 모든 과거를 기억하게 하는 시스템”이 아니라 “각 미래 결정이
볼 수 있는 정보를 명시적으로 제한하고, 경험을 다시 사용할 수 있는 타입으로 변환하는
시스템”이다. 실행 중에는 최신 상태를 중심으로 작고 독립적인 결정을 만들고, 실행 후에는
긴 trajectory를 episode, guide, skill, 계산 도구로 압축한다.

따라서 핵심 연구 대상은 특정 프롬프트 문구나 특정 모델보다 다음 세 계약이다.

```text
읽기 계약: 현재 결정은 어떤 계층의 어떤 항목을 볼 수 있는가
쓰기 계약: 새 경험은 어떤 증거와 gate를 통과해야 저장되는가
평가 계약: 각 계층의 효과를 오염 없이 어떻게 끄고 다시 계산하는가
```

이 세 계약은 코드와 데이터 구조에 실제로 반영되어 있다. 반면 패키징 누락, 생성형 L3
의존성, 거대한 agent loop, 일부 미적용 budget, 문서 drift, 완화되지 않은 동적 코드 실행
위험 때문에 현재 저장소를 단순한 범용 agent framework로 보기는 어렵다. 연구용 장기
에이전트 artifact로는 구조가 명확하고 관측 가능하지만, 안정적인 범용 런타임으로
사용하려면 경계 모듈화와 운영 안전성 보강이 필요하다.
