# AgenticSTS 재사용 분석 — PokéChamp bounded memory 도입안

> 분석 기준일: 2026-07-07
> PokéChamp commit: `dad97d589ece9468a124d66bc8a08ebb66658388`
> AgenticSTS commit: `e93a7b166b0c4b8721bd802d1e9d6731eecbffcf`

## 0. 결론

AgenticSTS 전체를 PokéChamp에 포팅하는 방식은 권장하지 않는다. 두 프로젝트는 게임
상태, 행동 프로토콜, 실행 수명주기와 Python 기준 버전이 다르고, AgenticSTS의 핵심
경로는 STS2 도메인에 강하게 결합되어 있다. 대신 다음 설계 원칙을 PokéChamp에 맞게
재구현하는 것이 적절하다.

1. 매 의사결정의 입력을 명시적인 L1~L5 슬롯으로 조립한다.
2. 과거 원문 로그를 누적하거나 유사도 검색하지 않고, 타입이 있는 요약과 trigger 기반
   전략만 제한된 예산 안에서 주입한다.
3. 학습과 평가는 저장소를 분리하고, 평가 시에는 frozen read-only snapshot만 사용한다.
4. 자동 생성된 기억이나 스킬은 즉시 활성화하지 않고 중복 검사와 오프라인 replay
   검증을 통과시킨다.
5. AgenticSTS의 다중 행동 `CombatPlan`은 그대로 옮기지 않는다. Pokémon에서는 다음 수를
   미리 실행하는 대신 현재 행동 하나와 조건부 장기 의도를 분리한다.
6. postrun 진화는 gameplay 프로세스 밖에서 candidate만 만드는 작업으로 제한하고,
   승격은 frozen replay와 paired battle 검증으로 결정한다.

PokéChamp는 이미 각 `choose_move()`에서 새 `BattleAgentState`를 만들고, LangGraph에
checkpointer를 연결하지 않으므로 AgenticSTS의 "결정 간 transcript 비누적" 원칙을
대체로 만족한다. 이미 L1/L2 프롬프트와 L3 정적 게임 데이터도 존재한다. 가장 큰 공백은
L4 에피소드 기억, L5 trigger 기반 전략, 그리고 두 계층의 검색·버전·검증 계약이다.

따라서 첫 PoC는 `LangChainPlayer`에만 **읽기 전용 L4/L5 컨텍스트**를 추가해야 한다.
legacy `LLMPlayer`는 대조군으로 유지하고, 자동 쓰기·self-evolution·동적 Python 도구
생성은 초기 범위에서 제외한다.

## 1. 분석 범위와 증거 수준

### 포함

- AgenticSTS의 decision flow, L1~L5 계층, retrieval, postrun pipeline
- 전투 conversation 제한, skill trigger, write gate, replay A/B 보호 장치
- PokéChamp `LLMPlayer`/`LangChainPlayer`/ReAct/실험 로그와의 대응 관계
- 라이선스·Python 버전·의존성·동시성 위험
- 게임과 외부 LLM 없이 실행 가능한 선별 테스트와 재현 스크립트
- PokéChamp용 단계적 PoC 경계, 후보 인터페이스, 평가 기준

### 제외

- Slay the Spire 2, C# 모드, 외부 LLM을 사용하는 live run
- AgenticSTS 논문 결과의 독립 재실험
- 현재 PokéChamp 코드에 memory 기능 구현
- AgenticSTS-Mod, frontend, monitor dashboard 이식

논문 수치는 제공된 frozen data와 스크립트가 내부 snapshot을 재현하는지만 확인했다.
실제 게임 결과의 진위나 다른 게임인 Pokémon으로의 일반화는 검증하지 않았다.
AgenticSTS 자체 동작의 상세 근거는
[`agenticsts-architecture-and-principles.md`](agenticsts-architecture-and-principles.md)의
5장(결정 생명주기), 7장(전투 계획), 9장(postrun 진화)을 기준으로 삼았다.

## 2. AgenticSTS가 실제로 구현한 계약

### 2.1 전체 흐름

```text
GET state
   │
   ▼
frozen GameState ── state type 분류
   │
   ├─ L1: 역할·프로토콜 프롬프트       (immutable)
   ├─ L2: 상태별 스키마·합법 행동       (immutable)
   ├─ L3: 정적 게임 지식                (patch-refreshed)
   ├─ L4: 타입이 있는 에피소드·가이드   (postrun writable)
   └─ L5: trigger + policy 스킬         (gated writable)
   │
   ▼
bounded user context → tiered LLM → JSON 검증/수리 → POST action
   │
   ▼
run 종료 → L4 추출·통합 → L5 후보 생성 → gate/replay → 선택적 저장
```

README의 계약은 `u_d = π(L1, L2(s_d), L3(s_d), L4(s_d), L5(s_d))`이며 각
계층은 top-k와 토큰 예산을 가진다 (`/tmp/AgenticSTS/AgenticSTS/README.md:14`).
실제 구현에서도 `_build_decision_context()`가 knowledge, working memory, skill을
서로 다른 필드로 조립한다
(`/tmp/AgenticSTS/AgenticSTS/src/agent/loop.py:5982`).

### 2.2 계층별 구현과 PokéChamp 관련성

| 계층 | AgenticSTS 구현 | 판단 |
|---|---|---|
| L1 | 역할·protocol system prompt, postrun 수정 금지 | 원칙 재사용. PokéChamp 기존 system prompt 유지 |
| L2 | state type별 legal action과 출력 schema | 현재 구조 활용. switch/move/tera 상태 타입을 명시적으로 정리 |
| L3 | 카드·적·아이템 등 정적 knowledge lookup | Agentic 코드는 사용하지 않음. PokéChamp `data_cache`, `LocalSim`, battle tools 재사용 |
| L4 | `CombatEpisode`, guide, route/deck/event memory와 typed retriever | Pokémon 모델로 재구현 |
| L5 | `SkillTrigger`, `SkillLibrary`, 우선순위·활성 상태·provenance | 핵심 아이디어를 Pokémon trigger로 재구현 |

`WorkingContext`는 combat guide, enemy pattern, situation, short-term, route/deck/event
기억을 별도 tuple로 보관하고 예상 토큰을 계산한다
(`/tmp/AgenticSTS/AgenticSTS/src/memory/models_v2.py:1346`). 검색기는 먼저 decision
type을 분류한 뒤 정해진 예산으로 결과를 자른다. 현재 기본값은 combat/deck 300,
event 450, 전체 ceiling 600 tokens이다
(`/tmp/AgenticSTS/AgenticSTS/config.py:487`).

중요한 점은 "모든 과거를 넣고 길이만 자르는 방식"이 아니다. combat은 적과 캐릭터,
deck은 archetype과 현재 제시 카드, event는 event ID처럼 의사결정 타입에 맞는 store를
조회한다 (`src/memory/retriever.py:444`). 긴 힌트도 단어 중간에서 절단하지 않고 줄이나
문장 경계에서 자른다.

### 2.3 L5 skill

`SkillLibrary.query()`는 active 상태와 category를 먼저 필터링한 뒤 `SkillTrigger`의
state type, enemy, act, HP, hand, context tag, situation 조건으로 후보를 선택한다
(`/tmp/AgenticSTS/AgenticSTS/src/skills/library.py:108`). 반환 결과는 relevance와
effective priority를 결합해 정렬되며 prompt별 개수가 제한된다. gameplay에 실제
주입된 skill ID는 combat tracker와 trigger log에 기록되어 사후 attribution에 쓰인다
(`/tmp/AgenticSTS/AgenticSTS/src/agent/loop.py:5695`).

이 구조의 재사용 가치가 단순 자연어 메모리보다 높다. 무엇이 어떤 상태에서 주입됐는지
추적할 수 있고, 특정 skill을 끈 ablation을 구성할 수 있기 때문이다.

### 2.4 postrun과 write gate

AgenticSTS는 run 종료 후 다음 작업을 순차 실행한다.

1. episode 추출과 guide consolidation
2. 실패 비율이 baseline보다 큰 combat의 mistake discovery
3. L5 후보 생성
4. exact → embedding cosine → trigger Jaccard → LLM judge 중복 판단
5. pre-write replay A/B 검증
6. 선택적 merge, activate, persist

자동 쓰기가 gameplay 경로와 분리되고 postrun lock으로 직렬화되는 점은 유효하다.
반면 현재 구현은 `loop.py` 10,793줄, `models_v2.py` 1,408줄,
`write_gate.py` 1,242줄, `evolution_engine.py` 970줄이다. STS2의 floor, act, deck,
relic, event와 결합되어 있어 소스 단위 포팅은 변경 범위와 회귀 위험이 지나치게 크다.

### 2.5 결과를 해석할 때의 한계

제공된 Table 2 집계는 L5가 없는 prompt-only 4/10에서 L5가 있는 조건 6/10으로
증가한다. 하지만 조건별 N=10이며 README도 Fisher exact `p≈0.37`, 신뢰구간 중첩으로
통계적으로 유의하지 않다고 명시한다 (`/tmp/AgenticSTS/README.md:84`). 따라서 L5의
효과는 유망한 가설이지 Pokémon에서 재현된 사실이 아니다.

Figure 3의 transcript counterfactual도 실제 누적-context agent 측정값이 아니라
고정 5,000 tokens/call과 `c(c+1)/8`을 사용한 계산 모델이다
(`scripts/reproduce/reproduce_fig_3.py`). "prompt가 구조적으로 bounded"라는 주장은
코드로 확인되지만, 비용 절감 배율은 해당 가정에 의존한다.

## 3. 현재 PokéChamp와의 대응 관계

### 3.1 이미 갖춘 부분

- `build_battle_state()`는 매 호출마다 현재 battle에서 새 상태를 만들고 `messages=[]`로
  초기화한다 (`pokechamp/agents/common.py:20`).
- ReAct graph는 한 decision 안에서만 `agent ⇄ tool_execution`을 반복하고 parse 후
  종료하며 checkpointer가 없다 (`pokechamp/agents/react_agent.py:469`).
- `LLMPlayer.choose_move()`와 `LangChainPlayer` 모두 `LocalSim.state_translate()`에서
  system/state/legal-action prompt를 만든다.
- `GameDataCache`, `LocalSim`, Bayesian predictor, battle tools가 정적·계산 지식인 L3를
  제공한다.
- `LLMLoggingCallback`은 battle tag, turn, decision index, prompt, response, tool call,
  token usage를 JSONL로 보존한다 (`pokechamp/agents/llm_logging.py:58`).
- 실험 runner는 고정 팀 manifest, seed, 토큰, 시간, parse failure, dirty patch와 commit을
  기록한다 (`scripts/battles/local_1v1_langchain.py:508`).

즉, PokéChamp에는 bounded-memory 실험을 위한 decision boundary와 관측 인프라가 이미
있다. LangGraph를 AgenticSTS 방식으로 교체할 필요가 없다.

### 3.2 빠진 부분

| 공백 | 현재 영향 |
|---|---|
| decision-time 정보 snapshot | 사후 로그가 당시 공개 정보와 oracle 정보를 엄격히 구분하지 못할 수 있음 |
| BattleEpisode | 승패와 prompt 로그를 타입이 있는 학습 단위로 변환할 계약이 없음 |
| L4 retriever | 과거 대전 지식을 현재 matchup에 제한적으로 주입할 경로가 없음 |
| L5 skill/trigger | 전략의 적용 조건, provenance, 활성 상태와 성과를 추적할 모델이 없음 |
| frozen learned-store | 학습 데이터와 평가 데이터가 오염되지 않았음을 보장하기 어려움 |
| retrieval telemetry | 어떤 기억이 왜 선택됐고 몇 token을 썼는지 실험 결과에 없음 |
| write/replay gate | 잘못 생성된 전략의 자기강화 방지 장치가 없음 |

### 3.3 게임 구조 차이

STS2는 한 run 안에서 수백 번의 결정을 내리고 deck·relic·route가 장기 상태를 형성한다.
Pokémon Showdown의 한 battle은 더 짧지만 부분 관측, 상대 set 불확실성, switch와 팀 조합이
핵심이다. 따라서 STS2의 `(character, ascension, act, enemy)` key를 그대로 쓸 수 없다.

Pokémon용 retrieval은 다음 정보 경계를 사용해야 한다.

- 필수 partition: generation/format, ruleset version, prompt algorithm, model profile
- decision type: normal move, forced switch, pivot 후 재선택, lead selection
- 공개 상태: active matchup, 공개된 팀 species·move·item·ability·tera, HP/status,
  weather/terrain/hazard, turn bucket, legal actions
- 전략 범위: 단일 matchup, team archetype, field-control, endgame win condition
- 금지 정보: oracle로만 획득한 hidden set, 아직 공개되지 않은 상대 move/item/tera,
  평가 battle의 미래 turn이나 결과

## 4. 재사용 판정

| 구성요소 | 판정 | 근거 |
|---|---|---|
| bounded L1~L5 계약 | **재구현** | 가장 높은 가치, 도메인 비의존 원칙 |
| fresh per-decision prompt | **현행 유지** | 현재 LangGraph가 이미 transcript를 decision 간 보존하지 않음 |
| L1/L2 불변 원칙 | **수정 적용** | 자동 학습은 L4/L5에만 허용 |
| L3 knowledge | **현행 활용** | PokéChamp 데이터·simulator가 더 정확한 도메인 소스 |
| `WorkingContext` 예산/경계 절단 | **수정 이식 후보** | 범용성이 있으나 Python 3.10에 맞춘 독립 구현 필요 |
| STS2 L4 models/stores | **재구현** | floor/deck/relic/event 결합도가 높음 |
| `SkillTrigger`/`SkillLibrary` | **설계 수정 재구현** | 상태·lifecycle 패턴은 유용, trigger 필드는 전면 교체 필요 |
| exact/Jaccard write gate | **후속 재구현** | 로컬 deterministic gate부터 도입 가능 |
| embedding/LLM judge gate | **보류** | 비용·외부 의존성·판정 불안정성, 패키징 누락 확인 |
| pre-write replay A/B | **후속 적용** | 로그 replay 가능성이 확보된 뒤 효과적 |
| model tier router | **보류** | memory 효과와 독립된 변수이며 기존 backend 구조 변경이 큼 |
| observe → validate → act 결정 루프 | **현행 확장** | `choose_move()`와 action parser가 이미 같은 경계를 제공 |
| STS2 다중 행동 `CombatPlan` | **직접 이식 불가** | Pokémon은 상대와 동시에 한 턴 행동을 제출해 미래 action sequence가 즉시 낡음 |
| 조건부 battle plan | **별도 PoC 후보** | 현재 행동과 장기 의도·분기·무효화 조건을 나누면 재사용 가능 |
| `PlanVerifier` 원칙 | **정적 검증으로 수정 적용** | 현재 legal action과 `LocalSim` 검사에 한정; 생성 Python은 사용하지 않음 |
| postrun L4/L5 진화 흐름 | **오프라인 재구현** | 종료 로그→candidate→gate→frozen 승격 경계는 유용 |
| Mode B scaffold fill | **보류** | 일반 write gate를 우회하고 품질 검사가 warn-only라 초기 자동화에 부적합 |
| dynamic Python tool evolution | **제외** | gameplay 안정성·보안·검증 비용이 현재 목표보다 큼 |
| C# mod/MCP/frontend | **제외** | Showdown protocol과 현재 실험 도구로 대체됨 |
| AgenticSTS-Data | **미사용** | STS2 전용이고 CC-BY-4.0 별도 관리가 필요 |

### 4.1 결정 흐름: 대부분 현행 구조로 충족

AgenticSTS의 결정 흐름은 `observe → context assembly → model decision → schema/legal
validation → act → state delta logging`이다. PokéChamp의 LangChain 경로도 매
`choose_move()`에서 `LocalSim`과 `BattleAgentState`를 새로 만들고, graph 결과의
`chosen_action`을 현재 battle의 합법 move/switch에 다시 대응시킨 뒤 `BattleOrder` 하나를
반환한다. 따라서 별도 agent loop를 이식할 필요는 없다.

추가할 부분은 다음 세 경계다.

1. context 조립 전에 공개 정보만 담은 immutable `BattleMemorySnapshot`을 만든다.
2. 결정 결과에 `snapshot_id`, 선택된 memory/skill ID, action 검증 결과와 fallback 여부를
   함께 기록한다.
3. state 또는 legal-action fingerprint가 달라졌으면 이전 결정이나 계획을 실행하지 않고
   새 `choose_move()` 결과만 사용한다.

AgenticSTS의 model tier 전환은 이 흐름의 필수 요소가 아니다. PokéChamp에서는 먼저 같은
모델·같은 prompt algorithm을 고정해야 memory나 계획의 순효과를 측정할 수 있다.

### 4.2 전투 계획: action sequence가 아니라 조건부 전략으로 변환

AgenticSTS의 `CombatPlan`은 한 round 안에서 카드 여러 장을 순서대로 실행한다. 카드
사용 뒤에도 같은 플레이어가 다음 카드를 고를 수 있기 때문에 유효한 prefix를 실행하고
나머지를 버리거나 재계획할 수 있다. Pokémon singles는 양쪽이 행동을 동시에 제출하고
그 결과가 난수, speed, 상대 switch/move와 새 공개 정보에 의해 결정된다. 따라서
`[move A, switch B, move C]` 같은 미래 action queue는 현재 구조에서 안전하게 실행할 수
없다.

재사용 가능한 부분은 계획과 실행의 **분리**다. PokéChamp용 계획은 다음처럼 현재 행동
하나와 짧은 조건부 전략을 함께 만들되, 실행기는 `action`만 제출해야 한다.

```text
BattlePlan
  plan_id / snapshot_id / turn / decision_index
  objective: 이번 battle의 win condition
  action: 지금 제출할 move | switch | gimmick
  branches: 상대 switch, KO, reveal 등에 대한 1~3개 조건부 의도
  preserve: 보존해야 할 Pokémon·tera·resource
  invalidate_on: active 변경, faint, 새 move/item/ability/tera 공개,
                 weather/terrain/hazard 변경, legal-action set 변경
```

다음 결정에는 과거 reasoning이나 전체 plan transcript를 넣지 않고, 아직 유효한
`objective`, `preserve`, 조건이 맞는 branch만 bounded strategic thread로 다시 렌더링한다.
`turn`뿐 아니라 같은 턴의 `decision_index`도 key에 포함해야 한다. 현재 코드도 Volt Switch
같은 효과 뒤 같은 턴에 `choose_move()`가 다시 호출되는 경우를 별도 index로 기록한다.

검증은 두 단계로 제한한다.

- **필수 정적 검증:** action이 현재 move/switch/tera 선택지에 있는지, 계획의
  `snapshot_id`가 최신인지 확인한다.
- **선택적 의미 검증:** 기존 `LocalSim`, damage calculator, minimax 또는 battle tool로
  명백한 self-KO, immunity, 즉시 패배 위험을 표시한다. 검증기가 action을 임의로 바꾸지
  않고 재결정 또는 기존 max-damage fallback을 요청하게 한다.

이 설계는 전략 일관성을 높일 가능성이 있지만 LLM 출력과 token을 늘린다. 그래서 L4/L5
도입과 묶지 말고 `action-only` 대 `contingent-plan`의 독립 ablation으로 평가해야 한다.
첫 범위는 현재 LangChain gen9 singles로 제한한다. doubles의 두 슬롯 행동은 미래
sequence가 아니라 한 턴의 atomic joint action이므로 별도 schema와 검증기가 필요하다.

### 4.3 postrun 진화: offline candidate pipeline으로만 사용

AgenticSTS에서 재사용 가치가 높은 것은 범용 `EvolutionEngine` 자체가 아니라, gameplay
결과를 먼저 보존하고 후처리 실패를 격리한 다음 검증된 L4/L5만 승격하는 흐름이다.
PokéChamp에서는 다음 pipeline이 적합하다.

```text
battle 종료
  → 결과 + decision snapshot/action/telemetry append-only 저장
  → deterministic BattleEpisode 정규화
  → 오류 후보 turn 선별
  → analysis LLM이 L4 요약 또는 L5 trigger+policy candidate 제안
  → schema / 공개정보 / exact / trigger-Jaccard gate
  → frozen shadow replay에서 기존 결정 A와 candidate 주입 결정 B 비교
  → quarantine candidate store
  → 사람 승인 또는 paired live battle promotion gate
  → versioned active snapshot 발행
```

여기서 `postrun`은 battle 종료 callback 안에서 LLM을 호출한다는 뜻이 아니다. 현재
`Player._battle_finished_callback()`은 비어 있고 동기 `graph.invoke()`가 event loop를
막을 수 있다는 runner의 방어 코드도 있다. gameplay 종료와 결과 저장의 신뢰성을
우선하려면 runner가 battle 종료를 확인한 뒤 별도 worker/command가 로그를 소비해야 한다.
후처리 실패, timeout 또는 API 장애는 이미 저장된 battle 결과와 active store를 바꾸지
않아야 한다.

Pokémon용 오류 후보는 패배 전체나 단일 HP 손실만으로 고르면 안 된다. 다음처럼 관측
가능하고 비교 가능한 신호를 조합해야 한다.

- illegal/parse/fallback, 명백한 immunity 선택, 피할 수 있었던 즉시 KO
- 당시 공개 정보와 `LocalSim`으로 계산한 대안 대비 one-step regret
- hazard, speed control, tera, win-condition 보존 실패 같은 규칙 기반 label
- 같은 matchup/상태 bucket의 반복 실패와 승리 episode의 대조

shadow replay는 저장된 state에서 A/B가 어떤 행동을 선택하는지 비교할 수 있지만, 상대의
미래 선택과 battle 결과까지 정확히 재현한다는 보장은 없다. 따라서 action legality,
정적 위험과 one-step simulation은 **pre-write gate**, 실제 승률은 frozen snapshot을 쓴
paired live battles의 **promotion gate**로 나눈다. outcome만 보고 candidate를 자동
활성화하거나 LLM judge의 선호만으로 승격해서는 안 된다.

승격 가능한 자동 변경은 L4 episode/guide와 L5 trigger+policy에 한정한다. L1/L2,
`LocalSim`, parser, Python tool과 실행 코드는 불변으로 둔다. AgenticSTS Mode B의 scaffold
fill은 일반 write gate를 우회하고 품질 검사가 warn-only이므로 초기 PokéChamp 진화
경로에는 포함하지 않는다. active skill은 `candidate → probation → active →
retired/superseded` 상태와 source battle/turn, 생성 모델, gate 결과, snapshot version을
감사 로그에 남긴다.

## 5. 권장 PokéChamp PoC

### 5.1 컴포넌트 경계

후속 구현 시 새 기능은 `pokechamp/memory/` 아래에 격리하고 `LangChainPlayer`가 하나의
facade만 호출하도록 한다. legacy `LLMPlayer`와 `poke_env`는 변경하지 않는다.

```text
AbstractBattle + LocalSim
          │
          ▼
  BattleMemorySnapshot  ─────────────┐
          │                          │
          ▼                          │
  BattleMemoryService.retrieve()     │
          │                          │
          ▼                          │
  BattleMemoryContext (≤600 tokens)  │
          │                          │
          ▼                          │
  BattleAgentState → LangGraph       │
          │                          │
          └─ decision telemetry ─────┘
                         │
                         ▼ battle end
                    BattleEpisode
                         │
                    offline extractor
                         │
                candidate memory/skill
                         │
                 deterministic gate
```

후보 인터페이스는 다음 책임만 노출한다.

```python
class BattleMemoryService(Protocol):
    def retrieve(
        self, snapshot: BattleMemorySnapshot, *, token_budget: int
    ) -> BattleMemoryContext: ...

    def record_decision(
        self, snapshot: BattleMemorySnapshot, context: BattleMemoryContext,
        action: dict, telemetry: DecisionTelemetry,
    ) -> None: ...

    def finalize_battle(self, result: BattleResult) -> BattleEpisode: ...
```

`BattleMemoryContext`는 immutable이며 `episodic_hints`, `skills`, 각 항목의 ID·score,
`estimated_tokens`, `snapshot_id`를 가진다. `BattleAgentState`에는 렌더링된 문자열 하나와
telemetry metadata만 추가한다. graph node가 store에 직접 접근하게 만들지 않는다.

### 5.2 저장 계약

- raw decision records와 episode는 append-only JSONL로 저장한다.
- 활성 skill library와 frozen snapshot manifest는 JSON으로 저장하고 atomic rename한다.
- 각 레코드는 `schema_version`, format, model, prompt algo, git commit, experiment ID,
  source battle tag와 공개 정보 mask를 가진다.
- 개발 저장소는 `.temp/experiments/<EXP>/memory/`에 격리한다.
- 평가 runner는 실행 시작 시 snapshot hash를 고정하고 **read-only**로 연다.
- 병렬 battle에서는 worker가 episode만 append하고, skill library 변경은 별도 단일 writer가
  file lock 아래 처리한다.

### 5.3 검색 계약

PoC는 embedding 없이 deterministic typed retrieval만 사용한다.

1. generation/format과 decision type이 다르면 제외한다.
2. 아직 공개되지 않은 상대 정보를 요구하는 항목은 제외한다.
3. active species pair, 공개 team overlap, field state, turn/HP bucket 순으로 점수를 준다.
4. 동일 출처의 중복 힌트를 제거한다.
5. L4 최대 3개, L5 최대 3개, 합계 600 estimated tokens를 넘기지 않는다.
6. 정책 문장 또는 bullet 경계에서만 절단한다.
7. 선택된 ID, 필터 이유, score, token 수를 decision log에 기록한다.

원문 prompt/response 전체에 대한 vector search는 사용하지 않는다. Pokémon에서는 유사한
HP와 active matchup이라도 공개 move, speed relation, hazard, win condition에 따라 최선의
행동이 반대가 될 수 있어 raw-log similarity가 잘못된 확신을 만들기 쉽다.

### 5.4 단계별 도입

#### 단계 A — read-only seed + L4 retrieval

- 사람이 검토한 소수의 seed skill과 기존 battle log에서 추출한 episode만 사용한다.
- `memory_mode=off|read_only` 두 모드를 제공하고 기본값은 `off`로 둔다.
- ReAct에만 주입해 동일 `io`/legacy baseline을 보존한다.
- hidden-information 필터와 600-token ceiling을 unit test로 먼저 고정한다.

완료 조건:

- `off`의 prompt·action 경로가 기존과 동일하다.
- 모든 memory 항목은 source battle과 공개 정보 provenance를 가진다.
- decision마다 context가 ceiling을 넘지 않고 retrieval telemetry가 남는다.
- store가 없거나 손상돼도 현재 max-damage fallback보다 앞에서 battle을 중단하지 않는다.

#### 단계 B — offline L4 추출

- 종료된 battle의 decision log를 `BattleEpisode`로 정규화한다.
- 결과, turn 수, 선택 행동, 당시 legal actions와 공개 상태를 보존한다.
- 추출기는 gameplay process 밖에서 실행하고 결과를 검토 가능한 candidate store에 쓴다.
- 같은 평가 manifest의 battle은 학습 corpus에서 제외한다.

완료 조건:

- fixture replay가 동일 episode hash를 만든다.
- oracle 전용 값이 candidate에 들어가면 validation이 실패한다.
- schema/model/format이 다른 snapshot이 자동으로 섞이지 않는다.

#### 단계 C — L5 후보와 deterministic gate

- 패배 전체가 아니라 명백한 decision error가 표시된 turn만 후보 생성 대상으로 삼는다.
- 후보는 trigger, policy, evidence battle/turn, 작성 모델을 필수로 가진다.
- exact text, normalized policy, trigger Jaccard로 duplicate/merge/reject를 판정한다.
- candidate는 기본 비활성이고 사람이 승인하거나 replay gate를 통과해야 활성화한다.

완료 조건:

- 후보 생성 실패가 gameplay나 기존 library를 변경하지 않는다.
- 동일 입력 replay에서 후보의 harmful action 증가가 없어야 한다.
- 활성화·비활성화·supersede 이력이 append-only audit log에 남는다.

#### 단계 D — 제한적 자동 쓰기

단계 A~C가 paired evaluation에서 이점을 보인 뒤에만 검토한다. 이 단계에서도 L1/L2와
Python 도구는 자동 수정 대상에서 제외하고, L4/L5 candidate만 gate를 통과해 쓸 수 있다.

구현 순서는 `result-first append → offline worker → candidate quarantine → shadow replay
→ paired live promotion → versioned snapshot publish`로 고정한다. postrun worker가
실패하면 active snapshot은 그대로 유지하고 재시도 가능한 job 상태만 남긴다. gameplay
worker가 skill library를 직접 갱신하는 경로는 두지 않는다.

#### 독립 트랙 P — 조건부 전투 계획 실험

이 트랙은 단계 A~D의 memory 진화 순서와 독립적으로 실험한다.

- L4/L5 기능 flag와 별도로 `plan_mode=action_only|contingent`를 둔다.
- singles에서 현재 action 하나, objective, preserve, 최대 3개 branch와 invalidation
  fingerprint만 생성한다.
- plan은 action을 queue하지 않으며 매 `choose_move()`에서 최신 snapshot으로 다시
  검증한다.
- 기존 parser/`LocalSim` 기반의 정적 verifier만 사용하고 생성 Python verifier는 금지한다.

완료 조건:

- stale `snapshot_id` 또는 legal-action fingerprint의 plan은 실행되지 않는다.
- 같은 턴 재결정, 강제 switch, faint/reveal/field 변화 fixture에서 올바르게 무효화된다.
- action-only 대비 illegal/parse/fallback이 늘지 않고 token·latency 증가량이 기록된다.
- doubles는 atomic joint-action schema가 생기기 전까지 명시적으로 비활성이다.

## 6. 평가 설계

1. 기존 fixed-team manifest와 동일한 matchup을 baseline과 memory 조건에 paired로 사용한다.
2. 학습 log의 team pair와 evaluation pair를 분리한다.
3. 최소 3개 seed에서 각 30 paired battles를 실행한다.
4. 첫 평가는 frozen seed/L4 snapshot만 사용하고 battle 간 쓰기를 금지한다.
5. primary metric은 paired win delta, secondary는 turn 수, parse failure, prompt/completion
   tokens, LLM calls, latency와 retrieval hit rate다.
6. skill별로 injected count, win/loss, action-change 여부를 기록한다.
7. 조건부 계획 실험에서는 plan reuse/invalidation, branch hit, verifier reject, stale-plan
   reject와 plan token/latency를 별도 기록한다.
8. 진화 실험에서는 candidate 생성률보다 quarantine→probation→active 승격률, harmful
   replay 수, snapshot rollback 수를 우선 지표로 사용한다.

engineering gate:

- hidden-information leakage 0건
- memory context ceiling 위반 0건
- `memory_mode=off` 회귀 0건
- parse failure와 battle crash 증가 없음
- stale plan 실행 0건
- postrun 실패가 battle 결과 또는 active snapshot을 변경한 사례 0건

promotion gate:

- paired win delta의 point estimate가 양수이고 비용·parse metric이 악화되지 않아야 한다.
- 95% interval이 0을 포함하면 기본 활성화하지 않고 experimental 상태를 유지한다.
- 총 memory 효과가 확인된 후 L4-only, L5-only, L4+L5 ablation으로 기여도를 분리한다.
- contingent plan은 memory와 교차하기 전에 action-only와 단독 비교하고, postrun 후보는
  동일 frozen snapshot의 shadow replay를 통과한 뒤에만 paired live 평가에 넣는다.

## 7. 실행 검증 결과

### 7.1 AgenticSTS 선별 테스트

```bash
uv run --frozen --extra dev pytest -q \
  tests/test_memory_reload.py \
  tests/test_skill_retrieval_capture.py \
  tests/test_skill_trigger_matching.py \
  tests/test_conversation_compression.py \
  tests/test_write_gate.py \
  tests/test_v2_engine_core.py
```

- 결과: **135 passed, 2 failed**
- 두 실패는 `openai.OpenAI`를 mock하는 write-gate cache 테스트에서 `openai` 패키지가 없어
  발생했다.
- `pyproject.toml`의 base/dev/eval dependency 어디에도 `openai`가 선언돼 있지 않다.
- `uv run --with openai pytest -q tests/test_write_gate.py` 재실행 결과:
  **51 passed**. 기능 실패가 아니라 선언 의존성 누락으로 판정한다.

### 7.2 제공 데이터 재현

- `reproduce_table_2`: 성공, snapshot 일치
  - baseline-strict 3/10
  - prompt-only 4/10
  - mode-a/mode-b/full-frozen 6/10
- `reproduce_fig_3`: `dev` extra만으로는 `matplotlib` 누락으로 실패
- `--extra eval`과 `/tmp` 출력 경로로 재실행: 성공, snapshot 일치

이는 제공된 데이터와 snapshot의 내부 일관성을 확인한 것이며 독립적인 live 재현은 아니다.

### 7.3 PokéChamp 기준선

```bash
uv run --frozen pytest -q \
  tests/test_bot_system.py \
  tests/test_experiment_infra.py \
  tests/test_react_oracle_dynamic_type.py
```

- 결과: **83 passed, 1 failed**
- 실패는 `test_custom_bot_discovery`의 built-in 목록에 `vgc`가 빠져 `vgc`를 custom bot으로
  오인한 기존 테스트 문제다.
- memory 도입과 직접 관련된 experiment/ReAct 두 파일만 재실행한 결과:
  **77 passed**.

## 8. 호환성·라이선스·운영 위험

### Python과 패키징

- PokéChamp: Python `>=3.10`, Black target 3.10 (`pyproject.toml:26`).
- AgenticSTS: Python `>=3.12`, Ruff target 3.12
  (`/tmp/AgenticSTS/AgenticSTS/pyproject.toml:5`).
- AgenticSTS의 lock은 상한이 없어 이번 실행에서 CPython 3.14.6을 선택했다.
- 직접 package dependency로 추가하지 말고 필요한 구조를 Python 3.10 호환 코드로
  재구현해야 한다.
- AgenticSTS의 `openai` 선언 누락처럼 optional runtime path와 manifest가 어긋난 사례가
  있으므로 포팅 시 import graph를 그대로 신뢰하면 안 된다.

### 라이선스

- AgenticSTS Python agent: Apache-2.0. 코드를 직접 복사·수정해 배포하면 Apache license,
  NOTICE, 기존 고지 보존과 수정 파일 표시 조건을 처리해야 한다.
- AgenticSTS-Data: CC-BY-4.0. 이번 설계에는 사용하지 않는다.
- AgenticSTS-Mod: AGPL-3.0. 이번 설계에는 사용하지 않는다.
- 현재 PokéChamp metadata는 MIT/OSI로 선언하지만 `LICENSE:26`에는 일본에서의 사용·배포를
  금지하는 추가 조항이 있다. 이는 표준 MIT/OSI 표기와 일치하지 않는다.

따라서 외부 배포나 AgenticSTS 코드 직접 이식 전에 현재 프로젝트 라이선스 표기를
정리하고 법률·컴플라이언스 확인을 받아야 한다. 본 문서는 법률 의견이 아니다. 설계
개념을 독립적으로 구현하더라도 AgenticSTS 논문과 프로젝트를 문서에서 명확히 인용하는
것이 적절하다.

### 주요 기술 위험과 대응

| 위험 | 대응 |
|---|---|
| hidden/oracle 정보 누출 | decision-time 공개 정보 snapshot과 field allowlist를 저장 경계에서 검증 |
| 잘못된 전략 자기강화 | read-only부터 시작, candidate 비활성, deterministic/replay gate |
| 평가 데이터 오염 | 학습/eval manifest 분리, frozen snapshot hash 기록 |
| prompt 비대화 | 600-token hard ceiling, top-k, 문장 경계 절단, telemetry |
| matchup 과적합 | active pair만이 아니라 format/team/field 조건을 함께 기록하고 disjoint 평가 |
| 병렬 writer 충돌 | gameplay worker는 append-only, library는 single writer + file lock |
| memory 장애가 battle 중단 | facade 전체를 fail-open으로 두고 empty context 반환 |
| 새 변수로 실험 해석 불가 | legacy/off 대조군 유지, L4/L5 ablation, 한 번에 한 기능 활성화 |

## 9. 최종 권고

다음 구현 작업은 **단계 A만** 범위로 잡는 것이 적절하다.

- `pokechamp/memory/` 내부 모델과 read-only facade
- decision-time 공개 정보 snapshot
- deterministic L4/L5 retrieval
- 합계 600-token context composer
- `LangChainPlayer` optional integration과 retrieval telemetry
- unit/fixture tests 및 fixed-pair experimental runner 연결

episode 자동 추출은 단계 A의 로그 계약이 안정된 뒤 진행하고, write gate와 self-evolution은
L4/L5 read-only ablation에서 실제 이점이 확인된 후 별도 변경으로 분리한다. 이 순서는
AgenticSTS의 가장 검증 가능한 장점인 bounded typed context를 먼저 얻으면서, 가장 위험한
부분인 자동 쓰기와 동적 진화를 격리한다.

전투 계획은 단계 A의 필수 구성요소가 아니다. 도입한다면 AgenticSTS의 다중 action
sequence가 아니라 현재 action 하나와 조건부 strategic thread만 갖는 독립 트랙 P로
분리한다.
postrun 진화 역시 `EvolutionEngine` 포팅이 아니라 offline candidate pipeline으로
구현하며, L4/L5 외의 prompt·simulator·parser·실행 코드는 자동 변경하지 않는다.

## 부록 A. 주요 근거 위치

- AgenticSTS 계층 계약: `/tmp/AgenticSTS/AgenticSTS/README.md:14`
- AgenticSTS decision/postrun flow: `/tmp/AgenticSTS/AgenticSTS/README.md:53`
- AgenticSTS combat plan generation/execution: `/tmp/AgenticSTS/AgenticSTS/src/agent/loop.py:7064`, `/tmp/AgenticSTS/AgenticSTS/src/agent/loop.py:7765`
- AgenticSTS combat plan schema: `/tmp/AgenticSTS/AgenticSTS/src/brain/planner.py:45`
- AgenticSTS postrun entry/evolution: `/tmp/AgenticSTS/AgenticSTS/src/agent/loop.py:2962`, `/tmp/AgenticSTS/AgenticSTS/src/brain/evolution_engine.py:240`
- context assembly: `/tmp/AgenticSTS/AgenticSTS/src/agent/loop.py:5982`
- typed retrieval: `/tmp/AgenticSTS/AgenticSTS/src/memory/retriever.py:444`
- working context: `/tmp/AgenticSTS/AgenticSTS/src/memory/models_v2.py:1346`
- skill retrieval: `/tmp/AgenticSTS/AgenticSTS/src/skills/library.py:108`
- write gate: `/tmp/AgenticSTS/AgenticSTS/src/memory/write_gate.py:593`
- PokéChamp battle state: `pokechamp/agents/common.py:20`
- PokéChamp LangGraph entry: `pokechamp/langchain_player.py:127`
- PokéChamp per-turn decision index/action validation: `pokechamp/langchain_player.py:228`, `pokechamp/agents/common.py:308`
- PokéChamp battle-finished callback: `poke_env/player/player.py:305`
- PokéChamp ReAct graph: `pokechamp/agents/react_agent.py:469`
- PokéChamp LLM telemetry: `pokechamp/agents/llm_logging.py:58`
- PokéChamp experiment result schema: `scripts/battles/local_1v1_langchain.py:508`
