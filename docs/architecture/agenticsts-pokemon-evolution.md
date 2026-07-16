# AgenticSTS 기반 Pokémon 자기진화 평가 실행서

이 문서는 감사된 부모 메모리 `P0`에서 세 독립 lineage를 진화시키고, 학습에
사용하지 않은 고정 팀 조합에서 `P0`와 각 `S30`을 비교하는 326-battle promotion
pilot의 구현 계약과 실행 절차를 설명한다. 구현의 진입점은
[`run_agenticsts_evolution.py`](../../scripts/exp/run_agenticsts_evolution.py)이며,
일반 배틀 러너의 기본 메모리 모드는 계속 `off`다.

> 현재 상태(2026-07-14): frozen split/P0에서 EXP-075 N=1 + continuous N=10
> reliability를 세 개의 immutable protocol root에서 수행했으며 세 실행 모두 Gate 0에서
> 중단되어 TRAIN은 시작하지 않았다. 첫 실행(N=1 1승/27턴, N=10 5승 5패)은
> `.temp/experiments/agenticsts-evolution/protocol-local-client`에 보존한다. 이 실행에서
> local-client metadata를 direct-API 계약으로 오판한 1,266건, 11개 row의 tool-set
> mismatch와 4개 row의 retry-call mismatch, 실제 parse/legal action fallback 7건을
> 분리하고 evaluator, retry usage accounting, canonical tool-call 결합을 교정했다.
>
> 교정 commit `c7410c0`의 fresh 실행은
> `.temp/experiments/agenticsts-evolution/protocol-local-client-c7410c0`에 보존한다.
> N=1은 1승/14턴, N=10은 5승 5패로 합계 6승 5패/214턴이었다. in-turn 1,179건과
> preview 11건 모두 `provider_model=glm-5.1`, `endpoint_mode=local_client`였고 transport,
> semantically-empty response, retry, timeout, graph, memory, store, team 오류는 0이었다.
> content가 비어 있어도 valid tool call을 가진 응답은 오류로 세지 않는다. 그러나 tool
> loop의 terminal 경계가 낸 31개 proposal을 실행하지도 canonical resolution으로 기록하지도
> 않은 결함으로 11개 row 모두 prompt telemetry gate를 실패했다. 또한 한
> 응답이 prompt 표시값 `calmmind [SETUP — ...]`을 그대로 복사해 action fallback 1건이
> 발생했다.
>
> 후속 commit `bff5b89`의 prospective 실행은
> `.temp/experiments/agenticsts-evolution/protocol-local-client-bff5b89`에 보존한다.
> N=1은 1패/22턴, N=10은 6승 4패로 합계 6승 5패/216턴이었다. in-turn 1,220건과
> preview 11건 모두 `glm-5.1`/`local_client`였고, 258개 decision의 parse/legal은 전부
> 통과해 action fallback은 0이었다. 하지만 이 commit은 `strategy_synthesis` 응답만
> terminal resolution 처리했다. 실제 누락은 budget이 이미 0인 마지막 `tool_agent`
> 응답을 router가 `tool_execution` 없이 strategy로 넘기는 경로였으므로 1,045 proposal 중
> 34개가 다시 누락되어 11개 중 10개 row가 prompt telemetry gate를 실패했다.
>
> 현재 구현은 budget 0의 `tool_agent`, `plan_reconcile`, `strategy_synthesis` 응답의 모든
> tool proposal을 실행하지 않고 `budget_exceeded` resolution으로 기록한다. 단일 trailing
> `[설명]`만 제거한 뒤 기존 legal-action exact match를 적용하는 action 정규화도 유지한다.
> 이 최종 수정은 regression test로 검증했지만 이 문서 상태 시점에는 추가 live run으로
> 검증하지 않았다. 다음 live 검증은 기존 실패 artifact를 고치지 않고 새 protocol root에서
> 수행해야 한다. 아직 326 live battle의 `complete.json`이나 promotion 결과는 없다.

> 위 세 root와 수치는 모두 **과거의 preview-memory 제외 설계**에서 나온 기록이다.
> 당시 팀 프리뷰는 bounded-memory retrieval/decision telemetry 밖에 있었으므로 새 계약의
> live 증거로 재해석하거나 resume할 수 없다. 아래 팀 프리뷰 계약을 포함한 소스 해시와
> protocol identity로 빈 immutable root를 만들고 Gate 0부터 다시 실행해야 한다. 기존
> frozen split/ledger와 감사된 P0 snapshot은 byte/hash 및 Showdown identity 검증을 다시
> 통과하면 재사용할 수 있지만, 기존 protocol root의 completion prefix는 재사용하지 않는다.

> **현재 환경의 LLM transport 계약:** 실험은 Ollama 직접 API가 아니라
> `http://127.0.0.1:11434`의 로컬 Ollama client를 경유하며, 모델명은
> `glm-5.1:cloud`다. 로컬 daemon이 Cloud 인증과 원격 실행을 proxy한다.

## 1. 실험 질문과 불변 조건

주효과는 다음 질문으로 고정한다.

> 동일한 감사 완료 parent store `P0`에서 독립적으로 진화한 세 store가, 학습에
> 사용하지 않은 팀 조합에서 `P0`보다 높은 승률을 보이는가?

계층별 계약은 다음과 같다.

- L1/L2 prompt·agent 구현은 프로토콜 시작 시 소스 해시로 고정한다.
- L3는 [`audit.json`](../../pokechamp/memory/seed/gen9ou-v2/audit.json)에 기록된
  Pokémon Showdown commit으로 고정한다.
- gameplay가 읽는 store는 항상 read-only다. gameplay 프로세스에는 write 모드가 없다.
- battle 결과와 원본 텔레메트리가 durable commit된 뒤에만 별도 post-battle
  orchestrator가 L4/L5를 갱신한다.
- 자식은 `P0 -> S1 -> ... -> S30` content-addressed chain이며, `S10`, `S20`,
  `S30` checkpoint를 보존한다.
- DEV/HOLDOUT은 frozen snapshot만 읽으며 authoring 입력으로 사용하지 않는다.
- 분석 보고서는 production store나 기본 설정을 자동 변경하지 않는다.

흐름은 다음과 같다.

```text
audited P0 (read-only)
        |
        v
N=1 gameplay -> durable result + prompt/action telemetry
        |                         gameplay write 없음
        v
post-battle public/schema/mechanics/replay gates
        |
        v
immutable child snapshot Si -> 다음 TRAIN battle의 read-only parent
```

일반 실행에서 `--memory_mode off`는 메모리 서비스를 만들지 않아 기존 prompt/action
경로를 보존한다. 이 프로토콜의 `shadow` arm은 P0를 검색하고 텔레메트리만 기록하며
prompt에는 주입하지 않고, `read_only`만 선택된 frozen L4/L5를 주입한다. retrieval은
L4/L5 각각 최대 3개, 합계 600 estimated tokens이며, wall-clock 대신
`experience_index`를 recency에 사용한다. 각 `choose_move()`는 `messages=[]`인 새 graph
state로 시작하므로 직전 ReAct 원문 transcript를 다음 결정에 넘기지 않는다. 다음
결정에서는 공개 battle state와 구조화된 battle-scoped plan을 바탕으로 bounded context를
새로 검색·조립한다.

매 TRAIN battle은 공개 상태 transition이 있는 L4 episode 하나를 추가한다. episode는
중요 decision segment를 최대 3개 보존하며, 정상 lead telemetry가 있으면 lead segment
하나를 우선 보존하고 나머지 두 슬롯을 비-lead importance 순으로 채운다. episode의
대표 matchup key는 시간상 첫 비-lead 공개 상태에서 가져온다. Guide
consolidation은 `S10`, `S20`, `S30`에서만 시도하고 최소 3개의 방향성 일치 episode를
요구한다. L5 후보는 lineage당 최대 6개이고, public/schema -> mechanics -> source
trigger/mistake -> duplicate/contradiction -> 동일 source state B=3 순으로 gate한다.
source mistake는 critic의 설명 문자열만으로 통과하지 않는다. critic이
`actual_action_id`와 적어도 한 개의 `public_snapshot.*`/`next_public_snapshot.*`
경로를 지정하면 시스템이 원본 transition에서 값을 다시 채우고, gate가 저장된
evidence와 원본 값의 정확한 일치를 확인한다.
B=3 재결정 judge에는 source의 `segment_id`, `public_snapshot`, `legal_action_ids`만
전달한다. actual/proposed action, 다음 상태, outcome, mistake/correction은 제거해 정답
누설 없이 source state에서 다시 결정한다. 세 응답이 모두 parse/legal이고 helpful이
2회 이상, hard-harm이 0회일 때만
probation이 된다. `S30`에서 평가 가능한 노출이 3회 이상, helpful 비율이 2/3 이상,
hard-harm이 0인 probation만 active로 승격한다. 통과 후보가 없는 null evolution도
정상 결과다.

## 2. 팀 프리뷰 범위

`LangChainPlayer.teampreview()`도 이제 bounded-memory decision이다. own descriptor에는
플레이어가 아는 packed set의 species/type/ability/item/moves/base stats를 사용할 수 있지만,
opponent descriptor는 preview에서 보이는 species/type/base stats/possible abilities만
허용한다. 상대의 exact ability/item/moves/Tera는 읽지 않는 fail-closed public contract다.
이 양 팀 roster와 own roster 순서로 `decision_type=lead`, turn/index `0/0`인 snapshot을 만들고,
현재 arm의 frozen L4/L5를 검색한 뒤 그 context를 실제 preview user prompt 앞에 붙인다.
각 프리뷰 요청은 기존 ReAct transcript와 무관한 fresh prompt다. `off`는 서비스를 만들지
않아 기존 prompt/action 경로를 보존하고, `shadow`는 검색과 telemetry만 수행하며 prompt에
주입하지 않고, `read_only`만 검색 결과를 주입한다.

결과 envelope의 `config.preview_memory_enabled`는 `memory_mode != off`이면서
`--enable-llm-lead-selection`일 때만 `true`여야 한다. 등록 프로토콜에서는 모든 arm이
`shadow` 또는 `read_only`이고 LLM lead selection이 고정되므로 항상 `true`다. 이때 battle
당 다음 항목이 정확히 하나씩 있어야 하며, memory summary의 decision cardinality에도 lead가
포함된다.

- `decisions.jsonl`의 `lead:<canonical-species>` DecisionTelemetry row
- `preview_llm_log.jsonl`의 실제 `system_prompt`, memory가 반영된 `user_prompt`, 최종
  `order`, `memory_decision`

검증기는 preview prompt의 SHA-256, snapshot ID/fingerprint, proposed/actual/legal lead ID,
최종 order의 첫 digit과 own roster species, memory mode/layers/injection/hit context를 두
artifact 사이에서 다시 대조한다. prompt hash는 정확히
`sha256((system_prompt + "\n\0\n" + user_prompt).encode("utf-8"))`이며, 여기의
`user_prompt`는 memory prepend까지 끝난 실제 요청이다. lead row는 LangGraph in-turn
prompt/tool join에서 분리하므로
팀 프리뷰 호출을 ReAct 호출로 잘못 결합하지 않는다. preview parse/fallback으로 정상 lead
decision을 남길 수 없으면 조용히 학습하지 않고 Gate 0/authoring 계약을 실패한다.

명시적 gameplay prompt contract는
`pokechamp/agents/react_agent.py`, `pokechamp/agents/common.py`,
`pokechamp/langchain_player.py`, `pokechamp/prompts.py` 네 파일이다. 따라서 preview prompt,
retrieval 위치 또는 lead telemetry 변경은 새 protocol identity를 요구한다.

현재 P0는 injectable L4가 비어 있고 active L5 skill도 lead trigger가 아니므로, M0 Gate 0의
정상 실행은 **preview retrieval 시도와 decision 기록**을 입증하지만 실제 hint가 preview
prompt에 주입됐음을 입증하지 않을 수 있다. read-only lead context 주입 자체는 unit/golden
fixture에서 검증한다. live injection 효과를 주장하려면 이후 snapshot에 평가 가능한 lead
record가 생긴 별도 frozen probe가 필요하다.

## 3. 사전 준비

Python 환경은 optional group을 함께 유지한다.

```bash
export PATH="$HOME/.local/bin:$PATH"
export PYTHONHASHSEED=0
export PYTHONNOUSERSITE=1
unset PYTHONPATH NODE_OPTIONS NODE_PATH
uv sync --extra langchain --extra dev
```

다음 조건도 live 실행 전에 충족해야 한다.

- split freezer가 vendored checkout에서 `node build`를 완료한 뒤, 로컬 Pokémon
  Showdown 서버를 `node pokemon-showdown start --skip-build --no-security`로
  시작해 port 8000에서 실행해야 한다. 등록 프로토콜은 이 명령
  형태와 compiled runtime hash를 검증한다.
- vendored `pokemon-showdown/`의 `HEAD`가 P0 audit의 full commit과 같아야 한다.
- **현재 환경의 등록 실행은 Ollama 직접 API를 사용하지 않는다.** gameplay와
  authoring 모두 `http://127.0.0.1:11434`의 로컬 Ollama client를 경유하고, 로컬
  daemon이 `glm-5.1:cloud`를 Cloud에 proxy한다. `ollama list`에 해당 모델이 있어야
  하며 daemon 자체가 `ollama signin`으로 인증된 상태여야 한다.
- controller는 `POKECHAMP_OLLAMA_ENDPOINT_MODE=local_client`를 고정하고 모든 gameplay
  및 authoring process에서 `OLLAMA_API_KEY`를 제거한다. 따라서 `.env`에 키가 있어도
  `https://ollama.com` 직접 API로 라우팅되지 않으며, endpoint drift는 protocol identity
  위반으로 중단된다.
- 실험 도중 prompt, memory, runner, Showdown commit, manifest, schedule, pool
  ledger, legality 보고서, artifact manifest, protected ledger, P0 audit을 수정하지
  않는다. 컨트롤러가 경계마다 이 identity를 다시 검증한다.

`freeze_agenticsts_splits.py`는 `dist/`를 다시 build하므로 서버를 먼저 시작하면
안 된다. 이미 Showdown이 실행 중이면 단계 4 전에 종료하고, freeze가 끝난
뒤 아래 절차로 다시 시작한다.

작업 경로 예시는 다음과 같다. 새 실행에는 비어 있는 경로를 사용한다.

```bash
export EXP_ROOT=".temp/experiments/agenticsts-evolution"
export FROZEN_ROOT="$EXP_ROOT/frozen"
export SNAPSHOT_ROOT="$EXP_ROOT/snapshots"
export PROTOCOL_ROOT="$EXP_ROOT/protocol"
```

## 4. split과 authoring 보호 ledger 동결

[`freeze_agenticsts_splits.py`](../../scripts/exp/freeze_agenticsts_splits.py)는
`modern_replays` 전체 pool을 raw-file SHA와 canonical packed-team SHA로 고정하고,
dynamic score rank 5분위마다 양쪽 역할에 TRAIN/DEV/HOLDOUT을 `6/1/6`개씩 배정한다.
seed는 `20260714`다. 결과는 30/5/30 pairings, 양 역할·모든 split에 걸쳐 130개의
서로 다른 exact team fingerprint다.

기존 `dynamic-v2`와 알려진 P0/source authoring 팀은 반드시 보호한다.
`--protect-manifest`와 `--protect-packed-sha`는 반복할 수 있다. 기본 `dynamic-v2`
manifest가 존재하면 CLI가 명시 여부와 관계없이 자동으로 추가하며, 기본
경로에 없으면 파일명에 `dynamic-v2`가 포함된 manifest를 명시해야 한다.

현재 v2 P0에는 team-derived active record가 없다. v1 L4 record는 모두 격리되었고,
active 상태인 다섯 L5 skill은 packed-team 입력 없이 synthetic public-state fixture만으로
재감사되었다. 따라서 P0 active record에서 보호 ledger에 추가할 packed-team fingerprint는
없으며, audit 파일 자체의 hash와 이 provenance 선언을 frozen artifact에 결합한다. 기존
frozen 디렉터리를 다른 내용으로 덮어쓰면 안 된다.

```bash
uv run python scripts/exp/freeze_agenticsts_splits.py \
  --out-dir "$FROZEN_ROOT" \
  --battle-format gen9ou \
  --set modern_replays \
  --dataset-revision v3 \
  --seed 20260714 \
  --workers 8 \
  --protect-manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json \
  --p0-audit-file pokechamp/memory/seed/gen9ou-v2/audit.json \
  --showdown-dir pokemon-showdown \
  --validate-showdown
```

`--p0-audit-file`은 P0 admission에 사용되는 감사 번들 그 자체를 보호
ledger에 hash로 결합한다. 선택적 `--p0-audit` 문구는 ledger의 설명만
덮어쓰며 audit 파일을 대체하지 않는다.

Freezer가 `node build`와 legality 검증을 끝낸 후에만, **별도 터미널**에서 다음
명령으로 그 compiled runtime을 사용하는 서버를 시작한다. 이후 실험 명령을 실행할
주 터미널은 계속 workspace root에 둔다. Freeze 후 `node build`를 다시 실행하지
않는다.

```bash
cd pokemon-showdown
node pokemon-showdown start --skip-build --no-security
```

이 단계는 선택된 130개 팀을 vendored Showdown validator로 확인한 후 다음 immutable
산출물을 만든다.

- `pool_ledger.jsonl`: 전체 pool의 파일/packed hash, score, quintile
- `protected_ledger.json`: 이전 실험과 알려진 P0/source team 보호
- `authoring_protected_ledger.json`: 위 보호 범위에 DEV/HOLDOUT team, pairing,
  manifest hash를 추가한 live-authoring 차단 ledger
- `train.manifest.json`, `dev.manifest.json`, `holdout.manifest.json`
- `showdown_legality.json`, `schedule.json`, `artifact_manifest.json`

`artifact_manifest.json`의 `selected_unique_team_count`는 130,
`schedule_jobs`는 326, `showdown_validation`은 `passed`여야 한다. 같은 경로에서 byte가
다른 재동결은 실패한다. 이 manifest는 pool/protected/authoring ledger,
Showdown legality, 세 split manifest, schedule의 byte size와 SHA-256 및 Showdown
commit을 함께 고정한다. `--no-validate-showdown`으로 만든 split은 registered
live pilot에 사용하지 않는다.

## 5. 감사된 P0 발행

P0 source bundle은
[`seed/gen9ou-v2`](../../pokechamp/memory/seed/gen9ou-v2/README.md)다. 이 bundle은
행동 근거가 없는 v1 L4와 방향이 뒤집힌 guide를 모두 격리해 injectable L4가 비어
있다. active 상태인 다섯 L5 skill은 packed-team 입력 없이 synthetic public-state
fixture로 재감사되었으며, Sucker Punch, Rapid Spin, Tera trigger fixture를 포함한다.
따라서 P0에는 team-derived active record가 없다.

다음 명령은 모든 v2 record를 strict parse하고 Showdown commit을 확인한 뒤 P0를
content-addressed snapshot repository에 import한다.

```bash
uv run python scripts/memory/evolve_lineage.py bootstrap-p0 \
  --snapshot-root "$SNAPSHOT_ROOT" \
  --source-store pokechamp/memory/seed/gen9ou-v2 \
  --showdown-dir pokemon-showdown \
  --lineage-id P0 \
  --assignment-id P0
```

표준 출력 JSON의 `snapshot_hash`를 복사해 고정한다. 아래 `<P0_HASH>`는 그 64자리
digest이며, 경로명이나 `latest` 별칭으로 대체하지 않는다.

```bash
export P0_HASH="<P0_HASH>"
uv run python scripts/memory/evolve_lineage.py verify \
  --snapshot-root "$SNAPSHOT_ROOT" \
  --snapshot "$P0_HASH"
```

snapshot object와 멤버 파일은 write bit가 제거되고, open할 때마다 manifest, SHA,
byte count, record count를 전부 재검증한다.

## 6. 고정된 326-battle schedule

| 단계 | 구성 | Battles | Processes |
|---|---|---:|---:|
| Reliability | EXP-075 M0 N=1 + 연속 M0 N=10 | 11 | 2 |
| TRAIN | 3 lineage x 30 EVOLVE | 90 | 90 |
| DEV | lineage 1: M0-M4 x 5; lineage 2/3: M1/M4 x 5 | 45 | 45 |
| HOLDOUT | 3 lineage x 30 pairings x M1/M4 | 180 | 180 |
| 합계 |  | **326** | **317** |

Arm은 다음 snapshot 계약을 가진다.

| Arm | 모드 | Store |
|---|---|---|
| M0 | `shadow`, prompt 미주입 | P0 L4/L5 검색과 텔레메트리만 수행 |
| M1 | `read_only` | 공통 frozen P0 |
| M2 | `read_only` | P0 + 해당 lineage의 evolved L4 episode/guide |
| M3 | `read_only` | P0 + 해당 lineage의 evolved L5 skill |
| M4 | `read_only` | 해당 lineage의 full S30 |
| EVOLVE | `read_only` gameplay + 외부 postrun | 직전 `Si-1`을 읽고 결과 commit 후 `Si` 발행 |

lineage seed는 `42`, `7`, `99`이고 동일한 TRAIN 30개를 각각 0, 10, 20칸 회전한다.
HOLDOUT arm block 순서는 lineage 1/3이 `M1 -> M4`, lineage 2가 `M4 -> M1`이다.
Reliability의 N=1 첫 assignment와 연속 N=10의 첫 matchup이 겹치는 것은 의도된
계약이다.

## 7. 명령 검토와 live 실행

전체 pilot은 하나의 fail-closed controller 호출이다. 별도의 `--phase`나
`--skip-gate0` 플래그는 없다. 같은 호출 안에서 먼저 N=1과 실제 연속 N=10 Gate 0를
완료하고 `gate0.json`이 `passed`일 때만 TRAIN, DEV, HOLDOUT으로 진행한다.

먼저 공통 인자를 고정한다.

```bash
AGENTICSTS_ARGS=(
  --protocol-root "$PROTOCOL_ROOT"
  --schedule "$FROZEN_ROOT/schedule.json"
  --train-manifest "$FROZEN_ROOT/train.manifest.json"
  --dev-manifest "$FROZEN_ROOT/dev.manifest.json"
  --holdout-manifest "$FROZEN_ROOT/holdout.manifest.json"
  --snapshot-root "$SNAPSHOT_ROOT"
  --p0-hash "$P0_HASH"
  --protected-ledger "$FROZEN_ROOT/protected_ledger.json"
  --authoring-protected-ledger "$FROZEN_ROOT/authoring_protected_ledger.json"
  --pool-ledger "$FROZEN_ROOT/pool_ledger.jsonl"
  --showdown-legality "$FROZEN_ROOT/showdown_legality.json"
  --frozen-artifact-manifest "$FROZEN_ROOT/artifact_manifest.json"
  --player-backend "ollama/glm-5.1:cloud"
  --player-model-version "ollama/glm-5.1:cloud"
  --player-name pokechamp
  --player-prompt-algo react
  --opponent-name abyssal
  --battle-format gen9ou
  --temperature 0.3
  --player-max-tokens 8192
  --max-tool-calls 5
  --enable-llm-lead-selection
  --author-backend "ollama/glm-5.1:cloud"
  --author-model-version "ollama/glm-5.1:cloud"
  --author-temperature 0.3
  --author-max-tokens 4096
  --showdown-dir pokemon-showdown
)
```

등록 실행은 `react`만 허용하고 gameplay/authoring backbone을 같게 요구한다.
`--player-model-version`은 현재 live runner가 보고하는 backend 문자열과 같아야 한다.
author prompt hash를 명시하지 않으면 컨트롤러가 현재
`pokechamp/memory/evolution/authoring.py`를 hash해 protocol identity에 기록한다.
`--runner-arg`로 protocol-owned team, memory, result, model, seed 플래그를 우회할 수 없다.

live/model 호출 없이 317개 subprocess command가 326개 schedule row를 모두 덮는지
먼저 렌더링한다. 아직 만들어지지 않은 lineage ref는 출력에서 `@lineage-...`로 보이는
것이 정상이다.

```bash
uv run python scripts/exp/run_agenticsts_evolution.py \
  "${AGENTICSTS_ARGS[@]}" \
  --dry-run \
  --dry-run-output "$EXP_ROOT/commands.json"
```

그 다음 동일 인자에서 dry-run 옵션만 제거해 live protocol을 시작한다.

```bash
uv run python scripts/exp/run_agenticsts_evolution.py \
  "${AGENTICSTS_ARGS[@]}"
```

dry-run과 live 모두 frozen `--authoring-protected-ledger`, `--pool-ledger`,
`--showdown-legality`, `--frozen-artifact-manifest`가 필수다. controller는 선택된
130개 team이 pool row와 일치하고 모두 해당 Showdown commit에서 legal하며, 모든
입력 byte가 artifact manifest에 고정되었는지 검증한다. `--evolution-root`를 명시할
경우 유일하게 허용되는 값은 `$PROTOCOL_ROOT/evolution`이다. controller가 그
경로에 TRAIN journal과 postrun response를 두므로 보통은 옵션을 생략한다.

Gate 0는 terminal outcome, hard-failure counter, parse/action fallback, graph/memory
오류, preview parse/retry/local-client gate 상태, `preview_memory_enabled=true`, 정확히 한
개의 lead decision/preview log와 양쪽의 prompt/action/context join, preview를 포함한 token
accounting을 모두 검사한다. M0이므로 이 Gate 0는 preview 검색·기록 경로를 검증하되, P0에
matching lead record가 없으면 non-empty context 주입의 live 검증은 아니다. 하나라도
실패하면 `gate0.json`과 `failure.json`을 남기고 TRAIN을 시작하지 않는다.
LLM/tool-resolution/preview-memory telemetry의 open·write·flush·fsync 실패는 provider 오류
fallback으로 흡수하지 않고 즉시 전파한다.

모델이 budget 0인 마지막 `tool_agent`, `plan_reconcile`, terminal `strategy_synthesis`
응답에서 구조화된 tool call을 함께 반환해도 해당 도구를 다시 실행하지 않는다. 대신 각
proposal ID에 `budget_exceeded`, `counts_toward_budget=false`인 canonical resolution을
즉시 durable append한다. 따라서 LLM log의 모든 tool proposal은
실행·duplicate·unknown·budget 등 정확히 하나의 disposition을 가져야 한다. 프롬프트가
status move를 `move_id [전략 설명]`으로 표시하므로 모델이 이 표시값을 JSON에 복사한
경우, parser는 공백으로 구분된 단일 trailing bracket 설명만 제거한다. 남은 move ID는
여전히 현재 public legal-action set과 exact match해야 하며, 일치하지 않으면 기존처럼
fallback과 Gate 0 실패로 남는다.

성공하면 다음 핵심 산출물이 생긴다.

- `$PROTOCOL_ROOT/protocol.json`: schedule, manifests, frozen artifact, P0 admission,
  runtime/model/prompt/implementation, Showdown identity
- `$PROTOCOL_ROOT/jobs/job-NNNN/`: immutable envelope, normalized row, completion record
- `$PROTOCOL_ROOT/evolution/`: TRAIN battle/result/postrun journal
- `$PROTOCOL_ROOT/refs/`: P0, lineage `S1..S30`, derived L4/L5 arm refs
- `$PROTOCOL_ROOT/results.normalized.jsonl`: 정확히 326개 분석 row
- `$PROTOCOL_ROOT/complete.json`: 326 완료 증명과 P0/S30 hash

## 8. 재시작과 실패 규칙

정상적인 process 중단 뒤에는 코드나 입력을 고치지 말고 **완전히 같은 명령**을 다시
실행한다. controller는 immutable completion prefix를 검증하고 snapshot ref를 복구한
후 다음 미완료 job부터 계속한다. 이미 durable result가 있는 TRAIN assignment는
gameplay를 다시 실행하지 않고 postrun만 이어간다.

TRAIN postrun을 시작하기 전에 decision/terminal뿐 아니라 LangGraph prompt/response,
canonical tool-call ID resolution, LLM lead-preview descriptor·digest·cardinality·battle
identity·local-client provider metadata뿐 아니라 lead DecisionTelemetry와 실제 preview
system/user prompt, prompt hash, snapshot/action/order/context join을 검증한다.
`draft.json`의 atomic install 직후 journal append 전에 중단된 경우에는 같은
assignment/parent/result artifact에 결박된 정상 draft만 재검증하여 commit event를
복구하고, author를 다시 호출하지 않는다.

재시도와 실패 경계는 다음과 같다.

- battle 시작 전 transport 실패만 최초 1회 + 재시도 3회, 총 4회까지 허용한다.
- lifecycle에 `battle_started`가 기록된 뒤 durable result가 없으면 같은 assignment를
  재실행하지 않고 실패한다. 연속 N=10 reliability block도 첫 battle 시작 뒤에는 block
  전체를 transport 재시도하지 않는다.
- battle 시작 뒤의 empty response, fallback, tie는 결과에서 삭제하거나 대체하지 않는다.
  tie는 분석에서 non-win이다.
- postrun은 durable battle result를 재사용해 최초 1회 + 재시도 3회까지 시도한다.
  모두 실패하면 parent를 변경하지 않고 lineage와 protocol을 실패시킨다.
- unresolved outcome, team/manifest mismatch, protected split 위반, frozen store mutation,
  start/end store hash 차이는 즉시 job 실패다.
- hidden/public/mechanics/memory fail-open/token ceiling 같은 hard failure는 Gate 0에서
  즉시 막히며, 이후 단계에서 기록되면 promotion hard gate를 실패시킨다.
- schedule, manifest, pool ledger, legality 보고서, artifact manifest, protected ledger,
  authoring ledger, P0 audit/admission, prompt/runtime source, Showdown commit이 시작
  identity와 다르면 resume를 거부한다.

`failure.json`이 생긴 protocol root는 자동 resume 대상이 아니다. marker를 지우거나
실패 row를 조용히 교체하지 않는다. 원인과 원본 산출물을 보존하고, 재실행이 승인되면
새 protocol root에서 전체 등록 절차를 다시 시작한다.

## 9. 분석과 promotion 판정

분석기는 `complete.json`과 `protocol.json`을 필수로 받는다. 정규화 결과의
경로/SHA-256, protocol canonical hash, schedule 경로/SHA-256, 326-job 완료를
먼저 검증한 뒤 `complete.json.snapshot_refs`에서 P0와 lineage 1~3의 S30 hash를
직접 가져온다. 따라서 수동으로 복사한 hash가 분석의 유일한 근거가 되지 않는다.
`analysis.json` 자체에도 protocol/result/schedule SHA, P0/S30, analyzer source hash,
bootstrap 설정과 5/5/10% cost threshold를 기록한다. 등록된 promotion 분석은
100,000회, seed `20260714`, threshold 5/5/10을 다른 값으로 override하면 실패한다.

```bash
uv run python scripts/exp/analyze_agenticsts_evolution.py \
  "$PROTOCOL_ROOT/results.normalized.jsonl" \
  --schedule "$FROZEN_ROOT/schedule.json" \
  --complete "$PROTOCOL_ROOT/complete.json" \
  --protocol "$PROTOCOL_ROOT/protocol.json" \
  --bootstrap-samples 100000 \
  --bootstrap-seed 20260714 \
  --max-token-regression-pct 5 \
  --max-call-regression-pct 5 \
  --max-time-regression-pct 10 \
  --out "$PROTOCOL_ROOT/analysis.json"
```

`--expected-p0-hash`와 lineage 1~3의 `--expected-s30-hash LINEAGE=HASH`를 추가하면
`complete.json`에서 도출한 값과의 추가 operator cross-check로만 작동한다.

분석기는 먼저 326개 row 전체가 frozen schedule과 일치하는지 검사한다. Primary는
3 lineage x 30 HOLDOUT matchup의 90개 paired cell에서 계산한 M4-M1 win-risk
difference다. lineage별 exact McNemar 결과와 lineage·matchup을 함께 resample하는
100,000회 two-way cluster bootstrap 95% CI를 보고한다. decision/turn/retrieval row는
독립 표본으로 세지 않는다.

새 계약에서 M4-M1은 팀 프리뷰 lead와 battle-turn action에 같은 frozen memory를 적용한
**joint 326-battle 효과**다. 이 설계만으로 개선을 lead retrieval에 단독 귀속하지 않는다.
lead-only 기여도를 추정하려면 preview memory만 켜거나 끄고 turn memory를 고정한 별도
사전등록 arm과 추가 live budget이 필요하며, 현재 326 schedule에는 그 arm이 없다.

promotion은 다음 조건을 **모두** 만족할 때만 `true`다.

- aggregate M4-M1 win delta가 `+10pp` 이상
- 세 lineage의 delta가 모두 0 이상
- two-way cluster bootstrap 95% CI 하한이 0보다 큼
- hidden leak, store mutation, team mismatch, memory fail-open, token ceiling,
  postrun/public/mechanics/prompt telemetry 등 hard failure 합계가 0
- M1 대비 total tokens 증가 5% 이하, preview를 포함한 LLM call 증가 5% 이하,
  elapsed 증가 10% 이하
- JSON parse failure와 action fallback이 M1보다 증가하지 않음

CI가 0을 포함하거나 다른 gate가 실패하면 결과는
`experimental_default_off`다. 보고서의 `followup_sample_estimate`는 pilot의 discordance와
lineage/matchup 분산으로 확증 실험 규모를 제안하며, lineage가 3개뿐이라 분산 추정이
불안정하다는 경고도 유지한다.

## 10. 해석 범위와 제외 항목

이 pilot이 통과해도 결론은 **Abyssal 정책 아래 unseen team-composition 일반화**로
제한한다. 비-Abyssal 전이는 별도 frozen probe가 필요하다. TRAIN 승률과
`S0/S10/S20/S30` 변화, DEV M0/M2/M3는 진단용이며 store 선택이나 primary 효과로
사용하지 않는다.

이번 구현은 accumulating raw transcript, L1/L2 prompt evolution, Python/tool evolution,
DEV/HOLDOUT 기반 재작성, production store 자동 승격을 포함하지 않는다. `off` 기본값은
analysis가 `promote`를 출력하더라도 자동으로 바뀌지 않는다.

## 11. live 실행 전 비파괴 검증

다음 테스트는 split/schedule, P0 gate fixture, immutable snapshot/orchestrator,
326-row fake protocol resume/failure, paired analysis를 검증한다. 외부 Showdown battle이나
모델 호출은 하지 않으며 성능 증거가 아니다.

```bash
uv run pytest -q \
  tests/test_memory_p0_audit.py \
  tests/test_agenticsts_splits.py \
  tests/test_evolution_snapshots.py \
  tests/test_evolution_orchestrator.py \
  tests/test_evolution_postbattle.py \
  tests/test_evolution_runner.py \
  tests/test_agenticsts_protocol.py \
  tests/test_agenticsts_evaluation.py
```

## 12. 강제 진화 효과 진단(등록 protocol 외)

L4 episode는 정상 evolution에서도 매 TRAIN battle마다 하나씩 추가된다. 실제로 진화가
느리게 보이는 병목은 L5가 `candidate=null`, lineage cap 6, source mistake, 중복/충돌,
B=3, probation 노출과 S30 승격을 모두 거치는 부분이다. 이를 분리해 관찰하기 위해
`forced_efficacy` diagnostic을 제공한다. 이 모드는 등록 326-battle protocol이나 production
promotion에 사용할 수 없다.

강제 진화는 무결성 검증까지 없애는 모드가 아니다. 다음 hard boundary는 계속 실패 시
중단한다.

- public-only/hidden-info 차단과 strict schema
- source segment 존재와 typed trigger 일치
- skill ID 유일성, protected split, immutable parent/child hash

대신 bounded Pokémon mechanics catalog, source mistake, duplicate, contradiction, B=3,
probation 노출/승격은 admission 조건으로 사용하지 않는다. 현재 mechanics validator는
Sucker Punch/Rapid Spin/Tera 소형 catalog 밖의 참인 일반 전략도 fail-closed하므로, 이 gate를
유지하면 강제 진화 진단 자체가 성립하지 않는다. mechanics/duplicate/contradiction/
source-mistake 결과는 advisory audit에 그대로 남고,
모델은 battle마다 정확히 하나의 transferable lesson을 내야 한다. hard boundary를 통과한
후보는 즉시 `active`가 되어 다음 battle부터 검색 가능하다. 후보가 null이거나 hard boundary를
통과하지 못하면 parent를 그대로 둔 채 postrun을 실패시킨다.

여기서 mechanics advisory는 L5 후보뿐 아니라 L4 episode annotation에도 동일하게 적용한다.
L4의 public-only/schema gate는 계속 hard이고, episode mechanics 실패 수는 child audit와
정규화 telemetry, 최종 `advisory_mechanics_failures` 합계에 남긴다. 기본 gated evolution은
L4/L5 mechanics를 모두 계속 hard gate로 사용한다.

Cloud critic이 JSON mode에서도 object 하나를 Markdown fence로 감싸는 경우를 위해
`forced_efficacy` author에만 좁은 transport 정규화를 둔다. 앞뒤에 다른 prose가 전혀 없는
단일 `json` fence만 제거하며, canonical `decision_type`이 없을 때 존재하는
`type`/`category` alias가 모두 같은 유효 값이면 `decision_type`으로 바꾼다. canonical 값과 함께 온
`type`/`category`가 모두 같은 값이면 의미가 같은 중복 alias로 감사 후 제거하고, 하나라도
다른 값이면 계속 hard failure로 처리한다. forced contract는 `content`를
요구하지 않고 누락 시 system이 `policy`와 같은 migration alias를 만들지만, 모델이 서로 다른
`policy/content`를 보내면 hard schema 실패로 남긴다. 적용 내역은 `author_records`에 남고 이후
동일한 public/schema/source-trigger hard gate를 다시 통과해야 한다. 등록 gated
author의 exact-JSON parser와 prompt bytes는 바뀌지 않는다.

forced critic에는 `SkillTrigger`가 허용하는 key를 response contract에 열거한다. 추가 공개
조건을 확신하지 못하면 source의 `decision_type` 하나만 사용하고, lead만 pre-decision preview
roster 조건을 최소 하나 더 요구한다. `own_active_species`처럼 schema에 없는 key를 추측해서
postrun 재시도를 소모하지 않게 하기 위한 forced-only 지시이며, trigger gate를 우회하지 않는다.

`evidence_decision_ids`가 비어 있지 않은 단일 문자열로 온 경우에만 한 원소 배열로 감싸고
이 보정도 audit한다. diagnostic `skill_id`는 모델 출력을 신뢰하지 않고 assignment ID에
결정적으로 bind해 battle마다 유일하게 만든다. lead lesson은 preview roster species와 표시된 type만 사용하며 source에
없는 item/ability/move/stat/speed/grounded 주장을 금지한다. 남은 hard gate 실패 시 gate명과
detail을 다음 author attempt에 전달해 동일 오류를 반복하지 않게 하지만, gate 자체를
우회하지는 않는다.

N=50 장기 방향 확인 실험은 frozen TRAIN 30 pairing을 한 번 모두 학습한 뒤 앞 10 pairing을
두 번 더 반복한다. 정확한 순서는 `0..29 + 0..9 + 0..9`이며 diagnostic identity에 배열로
고정한다. `P0→S1→…→S50`의 모든 ref와 `S10/S20/S30/S40/S50` checkpoint를 보존한다.
author는 prior parent의 active/probation skill과 guide를 압축해서 함께 읽되, 이것을 새 후보의
근거로 인용할 수는 없다. 목적은 기존 교훈을 좁게 재진술하지 않고 현재 battle의 public
segment에 근거한 보완적이고 전이 가능한 정책을 쓰게 하는 것이다.

강제 진단 Author의 Pokémon 지식은 gameplay 모델과 같은 근거면을 사용한다. Battle runner는
이미 Gate 0에서 검증한 `preview_llm_log.jsonl`, `langgraph_llm_log.jsonl`,
`langgraph_tool_log.jsonl`을 버리지 않고
`pokechamp-author-gameplay-knowledge-v1` 패킷으로 조립한다. 패킷에는 다음이 들어간다.

- 팀 프리뷰의 실제 system/user prompt와 최종 response: 공개 roster/type/base stat 및
  gameplay 모델에 제공된 Smogon 전략 정보
- 각 decision segment의 최초/최종 실제 prompt: 당시 team state, move effect, legal action,
  tool catalog, 장기 plan
- gameplay 모델의 응답·tool call과 call ID로 결합해 검증한 damage/type/matchup/prediction/
  simulation 결과, 그리고 최종 선택 응답

반복되는 중간 prompt는 최초/최종 checkpoint로 줄이되 모든 모델 응답과 tool resolution은
보존한다. provider-private thinking metadata는 gameplay 모델이 제공받은 지식이 아니므로
제외한다. `calculate_damage`는 `attacker_side=player|opponent`를 갖는 대칭형 계약이다. 기본은
player→opponent이고, 상대의 예상 공격은 반드시 `attacker_side=opponent`로 호출해
opponent→player로 계산한다. `source_species`와 `target_species`는 각 진영에서 strict lookup하며,
찾지 못한 종이나 플레이어가 실제로 보유하지 않은 기술은 active/move fallback 없이 오류로
종료한다. 상대의 미공개 기술은 predictor가 반환한 경우에만 계산하고
`predicted_opponent_move`/`advisory_scenario`로 표시한다.

damage result는 attacker/defender side·species, move knowledge, switch/prediction assumption을
함께 기록한다. `defender_hp_before/after`를 모두 남기고 `hp_lost`는 full HP 기준이 아니라
현재 HP의 실제 delta로 계산한다. Showdown effectiveness 또는 live type chart가 면역을
확정하면 LocalSim의 minimum-one fallback을 사용하지 않고 0%/`turns_to_ko=null`로 기록한다.
Runner는 이 방향성과 호출 인자를 다시 대조해 통과한 결과에만
`evidence_trust.authority=validated_calculation`을 부여한다. Author는 이 값이 있는 계산의 수치
mechanics만 내부 기억보다 우선하며, predicted move와 switch 전제는 계속 가정으로 취급한다.
move prediction과 strategy insight도 관측 사실이 아닌 advisory다. 이 패킷은
해석용 보조 지식이며 L4/L5의 `public_evidence_paths`로 직접 인용할 수 없다. 강제 진단에서
패킷이 없거나 schema/decision trace가 비어 있으면 Author 호출 전에 fail-closed한다.
등록 gated Author의 prompt bytes와 입력 계약은 그대로 유지한다.

이 재설계 전 실행
`.temp/experiments/agenticsts-forced-diagnostic/s50-glm52-seed42-c6baabd-r1`은 S32까지의
방향 탐색 산물로만 보존하고 resume하지 않는다. 지식 패킷은 Author 입력과 artifact hash를
바꾸는 실험 변수이므로, 새 commit·빈 immutable root에서 P0부터 다시 시작한다.
지식 패킷을 처음 적용한 `s50-glm52-seed42-a737029-r1`과 `-r2`도 구형 단방향 damage 도구가
상대 공격 요청을 player→opponent 계산으로 뒤집은 결과를 Author에게 전달했으므로 해석하거나
resume하지 않는다. 실제 FINAL HOLDOUT tombstone은 생성되지 않았으며, 대칭형 계약 commit의
새 immutable root에서 다시 시작한다.

Gameplay는 기존 `ollama/glm-5.1:cloud`를 유지한다. Post-battle author만
`ollama/glm-5.2:cloud`로 분리하고 Ollama native `think=max`, `num_ctx=1,000,000`,
`num_predict=131,072`, `format=json`을 고정한다. thinking과 최종 content가 같은 출력 예산을
쓰므로 본 실행 전 동일 설정의 author smoke가 반드시 성공해야 한다. 요청 모델 tag, 실제
provider model, thinking/content, token count, done reason, duration과 요청 option은 raw response
옆에 content-addressed audit로 남긴다. 이 cross-backbone 조건은 `forced_diagnostic_v2`에서만
허용되며 등록 protocol은 계속 동일 backbone/S30만 허용한다.
현재 Python client 0.6.0의 request type은 daemon이 지원하는 `max` literal을 누락하므로,
`max`일 때만 동일 localhost `ollama.Client`의 저수준 request transport를 사용한다. Cloud 직접
API로 전환하지 않으며 `client_request_path=ollama_client_raw_request`를 telemetry에 고정한다.

S50을 freeze한 뒤 frozen FINAL HOLDOUT 30 pairing에서 P0/S50을 paired 비교하므로 총 live
battle은 `50 + 30×2 = 110`이다. 이 실행은 FINAL HOLDOUT을 소비한다. 첫 HOLDOUT battle 전에
`frozen/final-holdout-consumed.json` tombstone을 원자적으로 발행하고, 이후 등록 controller는
같은 holdout 재사용을 거부한다. 결과는 한 lineage의 방향 확인값이며
`promotion_eligible=false`다. 각 pairing의 arm 순서는 `P0→S50`, `S50→P0`로 교차한다.

```bash
FROZEN=.temp/experiments/agenticsts-evolution/frozen
P0=2bd8d13dab76f45cf3492338fef2d2dabbe41ae3054a54a4ae0b9a42fff49f5a
ROOT=.temp/experiments/agenticsts-forced-diagnostic/s50-glm52-seed42-$(git rev-parse --short=7 HEAD)

env -u OLLAMA_API_KEY -u PYTHONPATH \
  PYTHONHASHSEED=0 PYTHONNOUSERSITE=1 SHOWDOWN_PORT=8000 \
  POKECHAMP_OLLAMA_ENDPOINT_MODE=local_client \
  POKECHAMP_OLLAMA_CLOUD_LOCK_PATH=/tmp/pokechamp-ollama-cloud-$UID.lock \
  POKECHAMP_OLLAMA_CLOUD_LOCK_TIMEOUT_SECONDS=3600 \
  POKECHAMP_OLLAMA_CLOUD_REQUEST_TIMEOUT_SECONDS=3600 \
  POKECHAMP_OLLAMA_CLOUD_MAX_EMPTY_RETRIES=3 \
  uv run python scripts/exp/run_forced_evolution_diagnostic.py \
  --root "$ROOT" \
  --source-snapshot-root .temp/experiments/agenticsts-evolution/snapshots \
  --p0-hash "$P0" \
  --train-manifest "$FROZEN/train.manifest.json" \
  --eval-manifest "$FROZEN/holdout.manifest.json" \
  --authoring-protected-ledger "$FROZEN/authoring_protected_ledger.json" \
  --train-battles 50 --train-repeat-prefix 10 \
  --eval-pairings 30 --eval-seeds 42 \
  --author-smoke-only

# 같은 명령에서 --author-smoke-only만 --initialize-only로 바꿔 identity를 동결한 뒤,
# 다시 두 플래그 없이 실행한다. full run도 smoke record의 identity를 재검증한다.
```

여기서 두 모델 호출 모두 Ollama 직접 API가 아니라 `127.0.0.1:11434`의 local client를
경유한다. 로컬 daemon이 Cloud 실행을 proxy하며 gameplay tag는 `glm-5.1:cloud`, author tag는
`glm-5.2:cloud`다. 모든 battle은 순차 실행되고 local-client capacity-1 lock,
pre-action-only process 재시도, 최대 3회의 durable postrun 재시도/재시작 feedback 복원 계약을
사용한다. 결과의 `analysis.json`은 paired win delta와 survivor/turn/token/call/time
차이, L4/L5 hit rate, 실제 forced skill retrieval coverage를 함께 기록하며
`promotion_eligible=false`를 고정한다.

Action provenance 검증은 move 이름의 문자열 포함 여부를 사용하지 않는다. Gameplay
parser가 실제 선택한 LLM 응답과 `json|prose` mode를 decision telemetry에 보존한다. JSON
경로는 그 원문을 `parse_action_json`으로 다시 파싱한 typed action ID, durable
`raw_action`, `proposed_action_id`가 모두 정확히 같아야 한다. 따라서
`move:terablast:tera`는 `{"terastallize":"terablast"}`와 일치하지만 plain Tera Blast나
Dynamax Tera Blast와는 일치하지 않는다. Prose로 선택한 legal action은 결과에는 남기되
`parse_valid=false`, `fallback_used=true`로 계수하고 proposed action 증거로 사용하지
않는다. Preview도 파생 order가 아니라 원본 `team_order`를 검증하며, critic revision이
적용된 경우에는 원본 `critic_response.revised_team_order`, 파생 `revised_order`, 최종
lead order가 모두 일치해야 한다.
