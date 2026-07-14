# EXP-074 memory A/B replication 결과 피드백

> 재검토일: 2026-07-14
> 대상: frozen AgenticSTS-style L4/L5 `off` 대 `read_only` 반복 실험
> 원 실행 분석: [EXP-074 실행 분석](exp-074-memory-ab-replication-analysis.md)
> 실행 원장: [EXP-074 archive README](../../.temp/experiments/archive/EXP-074-memory-ab-replication/README.md)
> 최종 판정: **protocol-stopped / inconclusive — 현재 seed bundle의 성능 이점 미입증**

## 0. 결론

EXP-074는 “memory가 성능을 높이는가”라는 사전 등록 질문에 답하지 못했다. 계획한 세
paired block 중 한 block만 유효했고, 그 결과도 `off 22/30` 대 `read_only 22/30`,
승패 전환 5 대 5였다. 단일 block의 사후 기술적 paired-effect 95% 구간은 약
`-21.9pp~+21.9pp`이므로 `p=1.0`을 동등성이나 무해성의 증거로 읽을 수 없다.

이번 실행에서 확인된 것은 세 가지다.

1. bounded context, fail-open, store 고정, telemetry와 공개 정보 sanitization 같은
   **read-only 인프라 계약은 안정적으로 작동**했다.
2. 실험은 teampreview 빈 응답 때문에 primary inference 전에 중단됐다. 이는 memory
   성능 실패가 아니라 **실험 신뢰성 실패**다.
3. 현재 처치는 AgenticSTS의 자기개선 시스템이 아니라 수작업
   `episode 5 + guide 3 + skill 5`의 frozen prompt bundle이다. key 방향성, episode
   actionability, trigger 정밀도와 seed 사실성에 결함이 있어 **AgenticSTS 접근 자체를
   기각하거나 지지하는 대표 실험이 아니다**.

따라서 memory는 계속 default-off로 두고 Phase C/D write를 열지 않는다. EXP-075의 live
reliability gate를 통과한 뒤에도 같은 bundle을 즉시 재실행하기보다, 아래의 memory contract
correctness를 먼저 고친 후 새 EXP로 `L5-only -> L4-only -> L4+L5`를 분리 평가하는 것이
타당하다.

| 질문 | 판정 | 근거 |
|---|---|---|
| frozen memory가 승률을 높였나? | **미입증** | 유효 block 1개, net 0, 매우 넓은 구간 |
| memory가 동등하거나 무해한가? | **미입증** | superiority의 비유의 결과는 equivalence/non-inferiority 증거가 아님 |
| read-only 인프라는 동작했나? | **예** | 유효 run에서 retrieval/telemetry/store/team 오류 0 |
| AgenticSTS 전체 접근이 실패했나? | **아니오** | rich episode, reflection, write gate, lifecycle은 처치에 없음 |
| 현재 snapshot을 활성화할 수 있나? | **아니오** | 성능 이점 미입증 + intervention correctness 결함 |

## 1. 실행 결과와 해석 가능한 범위

### 1.1 실행 감사

| 단계 | 조건 | 승수 | preview fallback | 판정 |
|---|---|---:|---:|---|
| smoke | read_only, N=1 | 1/1 | 0 | 유효 |
| rep-01 | off, seed 42 | 22/30 | 0 | 유효 |
| rep-01 attempt 1 | read_only | 21/30 | 1 | 제외 |
| rep-01 attempt 2 | read_only | 22/30 | 0 | 유효 |
| rep-02 | read_only, seed 7 | 21/30 | 0 | 유효 |
| rep-02 off attempt 1 | off | 21/30 | 2 | 제외 |
| rep-02 off attempt 2 | off | 24/30 | 1 | 제외 |
| rep-02 off attempt 3 | off | 22/30 | 2 | 제외 |
| rep-03 | seed 99 | 미실행 | - | 중단 |

- 완결된 result는 smoke 1회와 N=30 7회, 총 **211 battles**다.
- result의 elapsed 합은 약 **19.86시간**이다.
- N=30 preview 210건 중 6건(2.86%)이 빈 final content였다.
- 전체 strict analyzer는 `rep-02-off/battle_log`에 result JSON이 없어 rc=2로 종료했다.
  따라서 등록된 3-block cluster-t와 100,000회 bootstrap 산출물은 존재하지 않는다.

### 1.2 유일한 유효 paired block

| paired outcome | 수 |
|---|---:|
| off 승 / read_only 승 | 17 |
| off 패 / read_only 패 | 3 |
| off 패 / read_only 승 | 5 |
| off 승 / read_only 패 | 5 |

| 메트릭 | off | read_only | 변화 |
|---|---:|---:|---:|
| 승률 | 22/30 | 22/30 | 0.0pp |
| exact McNemar | - | `p=1.0` | 방향 차이 없음 |
| 평균 total tokens | 345,564 | 347,412 | +0.53% |
| 평균 in-turn graph calls | 97.7 | 95.3 | -2.46% |
| 평균 elapsed | 346.6s | 333.3s | -3.84% |
| action JSON parse failures | 14 | 8 | -6회 |

비용과 파싱 수치는 engineering gate 범위 안이지만, 한 block의 기술통계다. memory가 호출을
줄이거나 속도를 높였다고 인과적으로 결론 내릴 근거는 아니다. EXP-073의 공식 pair도
`read_only 22/30` 대 `off 24/30`, net -2였으므로 현재까지 promotion을 지지하는 방향성은
없다. EXP-073 표본을 EXP-074에 합쳐 사후 검정해서는 안 된다.

### 1.3 사전 등록과 protocol deviation

보존된 실행 전 handoff는 preview fallback을 hard-zero engineering gate로 정의했지만,
다음 규칙은 정하지 않았다.

- whole-run 재시도 최대 횟수
- 실패 run을 대체할 표본 선택 규칙
- retry budget 소진 시 전체 실험을 중단하는 규칙

근거는 [실행 전 handoff snapshot](../../backups/code_state/EXP-074-memory-ab-replication/untracked/docs/handoff/2026-07-13-agenticsts-next-experiment.md)의
§6~7이다. 현재 handoff의 “초기+2회 재시도”는 실행 후 header에 추가됐고, 원본과의 diff에도
retry/stop 규칙 추가는 없다.

외부 세션에서 재시도가 승인됐을 가능성까지 부정할 수는 없다. 다만 보존된 산물만으로
사전 지정을 입증할 수 없으므로, EXP-074를 confirmatory replication 완료로 부르지 않는다.
preview hard-zero에 따른 제외 자체는 타당하지만 rep-01 attempt 2는 **descriptive evidence**로
등급을 낮추고, 다음 실험에는 replacement와 stopping rule을 명시해야 한다.

## 2. 중단 원인에 대한 피드백

### 2.1 관측된 사실

실패한 preview 여섯 건은 모두 다음 형태였다.

```json
{
  "status": "parse_fail_fallback",
  "order": null,
  "seed": {},
  "response": ""
}
```

exception 필드는 없었다. 당시 teampreview 경로는 이 경우 random team order를 반환하고
초기 `my_plan`과 `opp_win_condition`도 만들지 못했다. 그러므로 결과에 실제 영향을 주는
confound이며, hard-zero로 제외한 판단은 맞다.

반면 원시 로그에는 provider request ID, HTTP status, reasoning payload와 충분한 요청별
latency가 없다. 입증된 근본 원인은 “final content가 빈 문자열”까지다. Cloud capacity나
동시성을 **EXP-074 로그만으로 확정 원인이라고 단정하면 안 된다**.

### 2.2 gate 설계

관측률 6/210을 독립·동일률로 단순 대입하면 N=30 run이 preview 실패 0건일 확률은 약
42%다. 이는 사후 운영 진단일 뿐 추론 통계가 아니지만, 여섯 clean run을 요구하는 원래
계약이 얼마나 취약했는지는 보여준다.

hard-zero 기준을 완화해 random preview를 포함하는 대신, transport-level empty content만
bounded retry하고 최초 실패와 모든 시도를 보존하는 접근이 맞다. 현재 EXP-075는 최대
3회의 추가 시도, 1/2/4초 backoff와 process 간 capacity-one lease를 구현했고 관련 offline
회귀 163개 통과로 실험 인덱스에 기록돼 있다. 이번 문서 감사에서도 핵심 retry/gate 테스트
43개를 재실행해 모두 통과했다. 다만 **live N=1/N=10 reliability gate 전에는 수정 완료로
간주하지 않으며 EXP-074를 재해석하지 않는다**.

## 3. AgenticSTS 차용 관점의 intervention audit

### 3.1 잘 보존된 계약

다음 요소는 원형에서 적절히 차용됐다.

- 매 결정에서 fresh typed context를 조립하고 prompt 크기를 bounded하게 유지한다.
- read-only snapshot과 off 경로를 분리하고 active store hash를 고정한다.
- store/retrieval 오류는 battle을 중단하지 않고 fail-open한다.
- 공개 정보 sanitization, provenance와 per-decision telemetry를 둔다.
- 원시 transcript 전체를 similarity RAG로 누적하지 않는다.

유효 rep-01에서 600 telemetry row, max 201 estimated tokens, retrieval/fail-open/telemetry 오류
0은 이 engineering contract가 실제 battle에서도 유지됐음을 보여준다. 이것이 EXP-074의
긍정적 결과다.

### 3.2 실제 처치의 정보량

| 신호 | rep-01 read_only | 해석 |
|---|---:|---|
| L5가 하나 이상 발화 | 584/600 (97.3%) | 거의 상시 노출 |
| `tera-timing` | 493/600 (82.2%) | 모든 normal move에 발화 |
| `hazard-preservation` | 283/600 (47.2%) | `turn>=8`이면 hazard와 무관하게 발화 |
| L4 episode hit | 277/600 (46.2%) | relevance가 실질적으로 0에 가까워도 포함 |
| L4 exact guide hit | 4/600 (0.7%) | 사실상 비활성, 아래 방향 오류 포함 |

이 분포는 “상황에 맞는 memory가 97% 정확히 검색됐다”는 뜻이 아니다. 범용 문장이 broad
trigger로 반복 노출됐다는 뜻에 가깝다. L4/L5 context는 tool-agent와 final synthesis 양쪽
prompt에 들어가므로, 같은 generic prior가 한 decision 안에서도 여러 model call을 anchor할
수 있다. hit rate 외에 tool 선택 변화, final action 변화와 plan/tool contradiction을 기록해야
한다.

### 3.3 P0 — matchup key가 우리/상대 방향을 잃는다

[현재 `matchup_key`](../../pokechamp/memory/keys.py)는 두 species를 정렬해
`A|B == B|A`로 만든다. 하지만 seed guide는 “우리 Dragonite/Gholdengo가 상대
Kingambit을 상대하는 법”처럼 방향이 있는 정책이다.

유효 rep-01의 exact guide 네 번은 모두 다음처럼 반대 방향에서 발화했다.

- 우리 Kingambit 대 상대 Gholdengo
- 우리 Kingambit 대 상대 Dragonite 3회

guide 본문은 각각 우리 쪽이 Gholdengo 또는 Dragonite라고 전제한다. rep-02 read_only의
guide 네 번도 모두 반대 방향이었다. 원 AgenticSTS는 `enemy_key`와 `character`를 별도
필드로 조회한다([원형 retriever](/tmp/AgenticSTS/AgenticSTS/src/memory/retriever.py)).

**피드백:** schema v2에서 `ours:<species>|opp:<species>@format`처럼 role-qualified key를
사용하고, 기존 seed guide를 자동 승격하지 말고 방향을 명시해 다시 검토한다.

### 3.4 P0 — L4 episode가 actionable experience가 아니다

현재 prompt renderer는 episode를 다음 한 줄로 축약한다.

```text
- Win in 24t vs gholdengo+kingambit (win)
```

구현은 [`_episode_hint`](../../pokechamp/memory/retriever.py)에 있다. 어떤 state에서 어떤
action을 골랐고, 무엇이 잘못됐으며, 어떤 correction이 유효했는지가 없다. Phase-B source
telemetry에는 chosen action, legal actions와 snapshot이 있지만 최종 `BattleEpisode`가 이를
보존하지 않는다는 공백은 이미 EXP-073에서도 확인됐다.

원 AgenticSTS의 `CombatEpisode`는 round timeline, intent, damage와 context를 보존하고
retrieval도 단순 승패가 아니라 behavior sequence를 렌더한다
([원형 models](/tmp/AgenticSTS/AgenticSTS/src/memory/models_v2.py),
[원형 retriever](/tmp/AgenticSTS/AgenticSTS/src/memory/retriever.py)). Pokémon battle은 active
pair가 계속 바뀌므로 battle 전체를 첫 lead pair 하나로 keying하는 현재 extractor도 맞지
않는다.

**피드백:** battle summary와 별도로 per-decision 또는 contiguous matchup-segment episode를
만든다. 최소 필드는 role-qualified active pair, 공개 state, structured legal actions,
chosen action, 관련 tool evidence, next-state consequence, mistake/correction과 source
battle/turn이다.

### 3.5 P0 — seed와 trigger의 correctness가 보장되지 않는다

| 항목 | 문제 | EXP-074 노출 |
|---|---|---:|
| hazard preservation | 상대측 hazard chip을 보존하려 Rapid Spin을 피하라는 흐름이나, Rapid Spin은 사용자의 side hazards를 제거함 | 283회 |
| hazard trigger | `normal_move + turn>=8`뿐이며 hazard 존재나 Rapid Spin legality를 검사하지 않음 | 위 283회 중 snapshot의 우리측 hazard가 빈 경우 222회 |
| Sucker Punch bait | status move로 실패시킨 뒤 다음 턴 재선택할 수 없다고 잘못 설명함 | rep-01 발화 0회 |
| Tera timing | `normal_move` 외 전제가 없어 `can_tera`, 이미 사용 여부, win condition을 확인하지 않음 | 493회 |

Rapid Spin의 사용자 side 제거 동작은 vendored Showdown
[`moves.ts`](../../pokemon-showdown/data/moves.ts)에 있고, Sucker Punch도 매 턴 상대가 선택한
move category를 다시 검사한다. 따라서 두 문구는 단순 취향 차이가 아니라 mechanics audit
대상이다. Sucker Punch 문구는 이번 유효 run에서 발화하지 않았으므로 EXP-074 결과의 직접
원인으로 주장하지 않는다.

**피드백:** seed를 “사람이 썼다”는 이유로 trusted로 두지 않는다. mechanics fixture,
trigger-positive/negative fixture, contradiction 검사와 source evidence를 통과한 항목만 frozen
snapshot에 넣는다. `can_tera/tera_used`, own/opp hazards 분리, legal Rapid Spin,
speed/priority 관계와 current win condition을 trigger schema에 추가한다.

### 3.6 P1 — L4 hit가 relevance를 과장한다

episode score는 72시간 half-life를 사용한다. 2025-08 seed와 2026-07 EXP-074 snapshot의
recency factor는 약 `1e-35`인데, 현재 검색은 최소 relevance threshold 없이 `score > 0`이면
주입한다. 이 때문에 telemetry에는 반올림하면 `0.0000`인 episode도 L4 hit로 기록됐다.
또한 store에서 최신 9개를 먼저 자른 뒤 score를 계산하므로 store가 커지면 관련된 오래된
episode가 후보에도 들어오지 않는다.

**피드백:** typed hard filter와 calibrated minimum relevance를 먼저 적용하고, 전체 적격
후보를 score한 다음 top-k를 자른다. `hit`와 별도로 `applicable`, `score`, exclusion reason을
로그에 남긴다.

### 3.7 P1 — typed snapshot의 weather가 canonical하지 않다

`battle.weather`는 dict인데 현재 `_normalize_weather()`는 key를 꺼내지 않고 container 전체를
문자열화한다. 실제 telemetry에는 `"{<weather.sandstorm:7>:0}"` 같은 값이 남는다. weather
trigger는 canonical slug와 exact 비교하므로 향후 발화하지 않는다.

현재 seed에는 weather trigger가 없어 EXP-074 승률의 직접 confound는 아니다. 그러나
AgenticSTS식 typed retrieval 계약을 충족하지 못하므로 Phase C 전에 dict key iteration과
canonical slug fixture를 추가해야 한다.

### 3.8 이 결과가 AgenticSTS 전체 판정이 아닌 이유

EXP-074 처치에는 다음 원형 요소가 없었다.

- round/decision trajectory를 보존하는 rich episode
- 실패 turn을 찾는 mistake critic
- actual action과 correction의 counterfactual/replay A/B
- duplicate/conflict write gate
- probation, attribution, retirement lifecycle
- analysis/evolution model tier와 gated persistence

원형 자체의 공개 ablation도 prompt-only 4/10에서 L5 조건 6/10이라는 작은 방향성이고
Fisher `p≈0.37`이다. L5-only와 L4+L5가 모두 6/10이므로 L4 추가 이득도 입증하지 못했다
([AgenticSTS README](/tmp/AgenticSTS/README.md)). 따라서 source 결과를 근거로 현재
L4+L5 bundle 또는 GLM 전이를 당연시할 수 없다.

안전한 결론은 다음 한 문장이다.

> EXP-074는 현재 frozen seed prompt bundle의 승률 이점을 입증하지 못했으며, 그 bundle은
> correctness와 actionability 결함 때문에 AgenticSTS 접근 전체를 대표하지 않는다.

## 4. 실험 설계 피드백

### 4.1 유지할 점

- 같은 fixed manifest의 paired matchup을 사용했다.
- manifest, memory store, commit과 dirty-file hash를 고정했다.
- AB/BA/AB 실행 순서를 계획해 단순 순서 편향을 일부 완화했다.
- preview/team/store/retrieval 오류를 hard gate로 두고 실패 산물을 삭제하지 않았다.
- invalid off 세 시도 중 결과가 좋은 24/30만 고르지 않았고 primary 통계를 계산하지 않았다.

### 4.2 보완할 점

1. **재시도 계약:** run replacement 횟수, 동일 조건 재시도 사유, stopping rule과 실패 시
   판정을 실행 전에 적는다.
2. **확률성 명명:** application seed는 Python/NumPy만 고정한다. fixed manifest는 team
   pairing만 고정하며 Ollama sampling과 Showdown battle RNG를 deterministic replay로 만들지
   않는다.
3. **목표 분리:** 성능 향상은 superiority test로, 무해성은 사전 정의한 non-inferiority
   margin과 power로 검증한다. 비유의 superiority 결과를 무해성으로 바꾸지 않는다.
4. **mediator 관측:** injected skill별 applicable 여부, actual action/tool-call 변화, Tera와
   hazard compliance, plan contradiction을 기록한다.
5. **개발셋 과적합:** dynamic-v2는 EXP-044 이후 반복 사용한 development manifest다. 최종
   promotion은 disjoint manifest와 비-Abyssal 상대에서 확인한다.
6. **요청 추적:** preview provider request ID/status/latency와 retry attempt를 기록해 transport
   원인을 결과 parsing 실패와 구분한다.

## 5. 권장 다음 순서

### Gate 0 — EXP-075 live reliability

- [ ] cooperative capacity gate에 참여하지 않는 구버전 battle/CLI 프로세스를 종료한다.
- [ ] N=1 fault/offline fixture와 live N=10에서 first-empty, retry-success/exhausted, token/call
  합산과 gate wait/hold telemetry를 확인한다.
- [ ] 최종 `parse_fail_fallback=0`, duplicate charge/call=0을 확인한다.
- [ ] 통과 전에는 memory replication을 시작하거나 EXP-074 invalid run을 재사용하지 않는다.

### Gate 1 — memory contract v2 correctness

- [ ] matchup key를 ours/opp 방향 key로 바꾸고 schema/store version을 올린다.
- [ ] weather를 canonical slug로 만들고 own/opp hazards를 분리한다.
- [ ] legal switches의 object repr 대신 species/action ID를 저장한다.
- [ ] `can_tera/tera_used`, boosts/status, speed/priority belief와 current plan/win condition을
  snapshot에 포함한다.
- [ ] episode를 decision 또는 matchup segment 단위의 action/correction record로 확장한다.
- [ ] 모든 seed에 mechanics·trigger·source-evidence audit를 적용하고 잘못된 두 seed를
  비활성화하거나 수정한다.
- [ ] minimum relevance 후 top-k가 적용되는 fixture를 추가한다.

### Gate 2 — offline shadow attribution

- [ ] 실제 decision snapshot과 legal actions를 고정해 baseline action 대 candidate-guided
  action을 비교한다.
- [ ] avoidable KO, missed KO, immunity, hazard loss, stale-plan 같은 공개 정보 기반 후보 turn만
  critic에 보낸다.
- [ ] candidate는 quarantine/shadow store에만 쓰고 live prompt와 tracked seed를 바꾸지 않는다.
- [ ] skill별 applicability precision, harmful action 증가, action/tool/plan 변화율을 보고한다.

### Gate 3 — 새 frozen live ablation

- [ ] 새 EXP 번호와 frozen store hash로 `off -> vetted L5-only`를 먼저 비교한다.
- [ ] actionable episode가 준비된 뒤 별도 EXP에서 `off -> L4-only`를 비교한다.
- [ ] 각 component가 독립 gate를 통과한 뒤에만 `L4+L5` 조합을 평가한다.
- [ ] 최소 세 execution block, 사전 등록된 replacement/stop rule과 block-order를 사용한다.
- [ ] superiority 목적이면 point estimate와 95% interval 하한이 모두 0보다 큰 경우에만 fresh
  holdout으로 승격한다.
- [ ] 비용/안전 gate는 parse/crash/leak/store mutation 0, token/call +5% 이하, elapsed +10%
  이하를 유지한다.

### Gate 4 — promotion과 write

- [ ] fresh disjoint manifest와 두 번째 상대군에서 재현한다.
- [ ] frozen read-only 이점이 확인된 후에만 Phase C candidate generation을 연다.
- [ ] shadow replay와 paired live promotion을 통과한 candidate만 canary snapshot에 넣는다.
- [ ] Phase D에서도 gameplay worker가 active library를 직접 쓰지 못하게 유지한다.

## 6. 최종 의사결정

| 항목 | 결정 |
|---|---|
| EXP-074 primary hypothesis | 미판정; 실험 중단 |
| rep-01 | descriptive net 0, equivalence 근거 아님 |
| invalid attempts | sensitivity 외 공식 비교 금지 |
| 현재 frozen memory | experimental / default-off |
| AgenticSTS 접근 | 기각하지 않음; 현재 adaptation correctness부터 보강 |
| Phase C/D | 금지 유지 |
| 다음 실험 | EXP-075 live gate -> memory contract v2 -> 새 번호의 component ablation |

## 7. 근거 위치

- 실행 결과와 failed attempts:
  [EXP-074 archive](../../.temp/experiments/archive/EXP-074-memory-ab-replication/README.md)
- 실행 전 등록본:
  [handoff snapshot](../../backups/code_state/EXP-074-memory-ab-replication/untracked/docs/handoff/2026-07-13-agenticsts-next-experiment.md)
- rep-01 memory telemetry:
  [decisions.jsonl](../../.temp/experiments/archive/EXP-074-memory-ab-replication/rep-01-read-only/battle_log/memory/decisions.jsonl)
- memory key/retrieval:
  [`keys.py`](../../pokechamp/memory/keys.py),
  [`retriever.py`](../../pokechamp/memory/retriever.py),
  [`service.py`](../../pokechamp/memory/service.py)
- frozen seed:
  [`skills.json`](../../pokechamp/memory/seed/gen9ou/skills.json),
  [`guides.json`](../../pokechamp/memory/seed/gen9ou/guides.json),
  [`episodes.jsonl`](../../pokechamp/memory/seed/gen9ou/episodes.jsonl)
- 원형 비교:
  [AgenticSTS README](/tmp/AgenticSTS/README.md),
  [combat retriever](/tmp/AgenticSTS/AgenticSTS/src/memory/retriever.py),
  [memory models](/tmp/AgenticSTS/AgenticSTS/src/memory/models_v2.py)
