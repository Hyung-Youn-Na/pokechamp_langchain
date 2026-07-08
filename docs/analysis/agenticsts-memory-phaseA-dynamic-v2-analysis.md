# AgenticSTS bounded-memory Phase A 검증 + dynamic-v2 baseline 분석 (post server-switch)

> **실행**: 2026-07-07 · 커밋 `1066ddf` (`feat/agenticsts-bounded-memory`) · 경로 `.temp/experiments/dynamic-v2-switch/{n1,n10,n30}/`
> **대상**: AgenticSTS 차용 bounded-memory(L4/L5 read-only) 레이어를 react + damagecalc oracle + dynamic-v2 고정 manifest 위에 얹어 **처음으로 full N=30** 실행한 결과. 쇼다운 서버 Tera Blast 밴 해제 전환 직후.
> **추적 상태**: `new_experiment.py`로 스캐폴드되지 않은 수동 단계별 측정(임시 EXP-073 후보). §5 이력표 등록은 사용자 결정 권고(아래 권고 4).

---

## 0. 결론 요약

| 지표 | 값 | 해석 |
|------|-----|------|
| 승률 (full N=30) | **17/30 = 56.7%** | dynamic-v2 react 계보 노이즈 대역 내 (EXP-044 56.7% · 061 66.7% · 070 70% · 072 80%) |
| 인프라 검증 | ✅ **전 게이트 통과** | 0 fallback · memory failopen 0 · 600토큰 천장 준수(max 120.77) · damagecalc init 실패 0 · local Ollama 全程 |
| 메모리 레이어 승률 효과 | **미해결** | 통제 비교(paired ablation) 부재 → 승률 변화를 메모리 레이어에 귀속 불가 |
| vs EXP-072(80%) | **−23.3pp** | 동일 070+071 콤보 코드 + memory 레이어. 단 양쪽 모두 단일 N=30(temp 0.3, ±15-20pp 노이즈) → 귀속 불가 |
| N=10(90%) | **소표본 행운** | 동일 10 매치업이 N=30에선 7/10=70% → N=10은 승률 추정치로 부적합(기존 EXP-055/072 경고와 일치) |

**핵심 ★**: 이 실행의 1차 가치는 **인프라 검증**(AgenticSTS Phase A 스택이 end-to-end로 무결하게 동작)이지 **승률 효과 측정**이 아니다. 메모리 레이어가 승률에 미치는 효과는 **측정되지 않았다** — 동일 커밋·동일 조건에서 `memory_mode off` vs `read_only` paired ablation이 필요(권고 1). 56.7%를 "메모리 레이어가 성능을 떨어뜨렸다"고 해석하면 안 됨.

---

## 1. 실험 조건

| 항목 | 값 |
|------|-----|
| 알고리즘 / 백엔드 | react · `ollama/glm-5.1:cloud` (**local Ollama `127.0.0.1:11434`**, `OLLAMA_API_KEY=""` 강제) |
| 상대 | abyssal (heuristic bot, gemini-2.5-pro/io 인자는 런타임 무시) |
| 포맷 / 온도 / 시드 | gen9ou · temp 0.3 · seed 42 |
| team_mode / manifest | fixed · `fixed-baselines/manifests/dynamic-v2.json` (sha256:`564353a6…`) |
| manifest 구성(§9 준수) | player = `dynamic_score_top` 30개 · opponent = `neutral_random` seed 42 30개 (disjoint) |
| oracle | `--enable_showdown_oracle` + `--oracle_backend damagecalc` (@smogon/calc, EXP-057 기본) |
| 기본 옵션(EXP-058) | `--enable_llm_lead_selection` · `--max_tokens 65536` |
| **memory(신규 변수)** | `--memory_mode read_only` · `--memory_store pokechamp/memory/seed/gen9ou` (snapshot sha256:`92945417…`, schema v1) |
| 커밋 | `1066ddf` — main(EXP-049~072)을 bounded-memory 브랜치에 병합 + L4/L5 레이어 |

> **사전 검증(읽기 전용)**: 서버 전환 live(`formats.ts`/`dist` 모두 "Tera Blast" 0회, pid 재기동) · manifest 60/60 수용(player 12·opponent 13 Tera Blast 팀 전부 승인) · `damage-calc/calc/dist` 빌드 존재 · local Ollama `glm-5.1:cloud` 기동 · seed memory store 존재.

---

## 2. 단계별 결과 (staged gate)

| 단계 | N | exit | 승률 | 평균턴 | LLM/판 | 파싱실패 | 시간/판 | 게이트 |
|------|---|------|------|--------|--------|----------|---------|--------|
| Stage 1 smoke | 1 | 0 | 0/1 | 14.0 | 98 | 0 | 415.6s | ✅ 전 6게이트 통과 |
| Stage 2 | 10 | 0 | **9/10 (90%)** | 16.1 | 88.5 | 3 | 306.2s | ✅ |
| Stage 3 | 30 | 0 | **17/30 (56.7%)** | 16.9 | 98.0 | 4 | 353.1s | ✅ |

### 인프라 게이트 상세 (N=30 기준, 프로그램 검증)

- **0 팀 거절 / 0 폴백**: `used_player == config.teams.player.indices == manifest.player.indices` (all True), opponent 동일, **per-battle 폴백 0건**. manifest sha256 `564353a6…` == 디스크 == config. Tera Blast 밴 해제가 30배틀 전 구간에서 live임을 입증.
- **damagecalc 정상**: LLM 로그 기준 `Failed to initialize shared damage-calc oracle` = **0** · `type_source:showdown_oracle` 1,961건 · `hp_lost_min/max` 1,958건 (≈65건/배틀, 실 @smogon/calc 데미지 범위). 3건의 type-without-range는 graceful LocalSim 데미지 fallback(실패 아님).
- **memory 정상**: `decisions_total` 629 · `failopen_count` **0**(전 30배틀) · L5 hit **98.3%** · L4 hit 35% · `avg_tokens/decision` 94.77 · **max 120.77 (< 600 천장)** · retrieval latency 0.32ms.
- **local Ollama 정상**: `[OllamaChatModel] Local mode — model: glm-5.1:cloud` 매 백엔드 호출마다 출력(전 30배틀). Ollama Cloud로 우회 없음.
- **파싱 실패**: 4건/2,940 LLM 호출 = 0.14% (배틀 0·8·14·16). 4건 중 2승 2패 — 회복 가능, 손실과 무관.

---

## 3. 핵심 발견

### 3.1 인프라 검증 = 성공 (이 실행의 진짜 목표) ★

AgenticSTS bounded-memory Phase A 계약(`u_d = π(L1..L5)`, 600토큰 렌더 천장, oracle-leak 거부, fail-open)이 **실전 30배틀에서 무결하게 작동**:

- **fail-open 0**: store 오류로 배틀이 깨진 경우 0건 — Phase A 설계 원칙("store 오류 → 빈 컨텍스트, 배틀은 계속")이 실전에서 입증됨.
- **600토큰 천장 준수**: 렌더된 memory_context의 per-decision 토큰이 최대 120.77 — 천장(600)을 한참 아래. 설계 제약이 런타임에 유지됨.
- **`""` 바이트 동일성 보존**: memory_mode off일 때와 동일 프롬프트가 되는 성질(빈 검색 → `""`)은 N=1 단계에서 L5 hit 95.2%·failopen 0로 간접 확인.
- **sanitization 통과**: oracle-leak rejection이 한 번도 발화하지 않으면서도 L5 98.3% — 공개 정보만으로 skills가 발화함(OracleLeakError 0건).

→ **Phase A는 main 적용 가능 상태**. 유일한 미해결은 승률 효과(아래 3.4).

### 3.2 N=10(90%)은 소표본 행운 — 같은 10 매치업이 N=30에선 7/10

Stage 2(N=10)과 Stage 3(N=30)의 **앞 10배틀은 동일 팀 인덱스**(고정 manifest = co-indexed, 검증 완료). 그런데 결과가 다르다:

| 배틀 | 매치업(player×opp idx) | N=10 결과 | N=30 결과 | 변화 |
|------|------------------------|-----------|-----------|------|
| 0 | 17696 × 20979 | 승 | **패** | ↘ |
| 1 | 25028 × 3651 | 승 | 승 | |
| 2 | 11964 × 819 | 승 | 승 | |
| 3 | 15565 × 24327 | 승 | 승 | |
| 4 | 11082 × 9022 | 승 | **패** | ↘ |
| 5 | 19519 × 8033 | 패 | 패 | |
| 6-9 | … | 승×4 | 승×4 | |
| **합계** | | **9/10 (90%)** | **7/10 (70%)** | −2 |

동일 팀·동일 seed·동일 커밋인데도 **배틀 0·4가 승→패로 반전**. 이것이 temp 0.3 LLM 비결정성의 직접 증거. fixed manifest는 **팀(pairing)**을 고정하지 **행동 선택(move)**은 고정하지 않는다. 따라서:

- N=10의 90%는 **승률 추정치가 아니라 노이즈**. 기존 EXP-055("N=10 과소평가")·EXP-072("N=10 노이즈 → N=30 역전") 경고와 정확히 일치하는 현상.
- Stage 1→N=10→N=30 gate 접근은 **인프라 게이트**로는 유효(회귀/충돌 조기 발견)하지만, **승률 레버 탐지**에는 부적합 — screen/N=10은 "명백한 회귀/기각" 필터로만 사용(EXP-070 권고와 동일).

### 3.3 승률 수렴 곡선 — 70% 정점 후 하향 안정, 56.7%로 수렴

N=30 누적 승률 추이:

```
 1/30:  0%   (b0 패)
 4/30: 75%   (초반 3연승)
10/30: 70%   ← Stage 2와 동일 구간, 정점
12/30: 58%   (b10·11 연패)
16/30: 56%   (b15 패)
20/30: 55%   (b19 패)
24/30: 58%   (b23·24 연승)
30/30: 56.7%  ← 안정
```

EXP-070(초반 89% 후 70% 수렴)과 달리 **초반 행운 없음** — 10배틀 정점 70%에서 점진 하향, 후반(15-30) 7/15=46.7%로 17/30=56.7%에 안정. 단일 실행 노이즈를 감안하면 분포 중심 ≈55-60%로 읽는 것이 합리적.

### 3.4 vs EXP-072(80%): −23.3pp이나 귀속 불가 ★ (분석의 핵심 쟁점)

커밋 `1066ddf`에서 EXP-072 콤보 코드가 **그대로 존재** 확인:

| EXP-072 구성요소 | 위치 | 1066ddf 존재 |
|------------------|------|---------------|
| `_STATUS_STRATEGIC_LABEL` (EXP-070, 78종 라벨) | `prompts.py` | ✅ (×2) |
| `_labeled_move_choices` 헬퍼 (EXP-070) | `prompts.py` | ✅ (×4) |
| `source_species` 벤치 데미지 도구 (EXP-071) | `battle_tools.py` | ✅ (×8) |
| `_find_player_pokemon` 헬퍼 (EXP-071) | `battle_tools.py` | ✅ (×4) |
| `When to Switch`/`switch_cost_note` 가드 (EXP-071) | `agents/react_agent.py` | ✅ (×5) |

즉 이번 실행 = **EXP-072 콤보 코드 + bounded-memory 레이어**. 의도적 유일 차이 = memory 레이어(`read_only`). 그런데 결과:

- EXP-072(commit `f9bb48e`, memory off, 단일 N=30) = **80.0% (24/30)**
- 본 실행(commit `1066ddf`, memory `read_only`, 단일 N=30) = **56.7% (17/30)** = **−23.3pp**

**해석 — 귀속 불가, 이유 3가지:**

1. **양쪽 모두 단일 N=30**: temp 0.3에서 repo가 공식적으로 경고하는 ±15-20pp 노이즈. 80%의 95% CI ≈ [61%, 91%], 56.7%의 CI ≈ [39%, 74%] — [61%, 74%]에서 겹침. 같은 분포의 두 표본일 가능성 존재.
2. **run-to-run 분산의 직접 증거**: 3.2에서 동일 10 매치업이 N=10↔N=30에서 90%↔70%로 ~20pp 변동. 이는 동일 커밋·동일 config에서도 temp 0.3이 ~20pp 흔들을 만든다는 실측. EXP-072의 80% 자체도 고드로우일 수 있음.
3. **통제 부재**: 본 실행은 memory off 대비군이 **같은 커밋 1066ddf에 없음**. EXP-072는 다른 커밋(`f9bb48e`)·memory off — 따라서 56.7% vs 80% 차이는 "memory 레이어 + 커밋 차이 + 노이즈"가 혼재.

→ **memory 레이어가 승률을 떨어뜨렸다는 증거도, 올렸다는 증거도 없다.** 차이를 분리하려면 동일 커밋 1066ddf에서 `memory_mode off` vs `read_only` paired ablation이 필수(아래 권고 1).

### 3.5 damagecalc / 메모리 회로 — 건전

- damagecalc: 0-damage 0%(showdown 43.6% systematic 버그 해소, EXP-061 결론 재확인). 1,958건 실 데미지 범위.
- memory: L5 hit 98.3%는 react 매 결정마다 skill이 발화함을 의미 — memory_context가 프롬프트에 실제로 주입되고 있음(빈 문자열이 아님). L4 35%는 episode/guide가 일부 매치업에서만命中(동적 무브 밀집 매치업이라 guide 풀 커버리지 제한일 수 있음 — 향후 L4 seed 보강 후보).

### 3.6 메커니즘 상세 — 실제로 무엇이 어떻게 주입됐나 (코드 + 런타임 telemetry)

> 본 절은 bounded-memory가 **결정당 어떻게 작동**하는지를 코드 메커니즘과 N=30 런타임 telemetry(`decisions.jsonl` 629행)로 분해. "무엇이 주입됐나"는 정확히 측정됐지만 "그것이 행동·승률을 바꿨나"는 §3.4·§4의 통제 부재와 본 절의 compliance 메트릭 부재로 미해결.

#### 3.6.1 결정당 파이프라인 (코드)

매 `choose_move`(턴당 1회)마다 아래 파이프라인이 실행된다(`service.py`·`retriever.py`·`composer.py`·`react_agent.py:475,586`).

```
build_memory_snapshot(battle, state, decision_index)
  → 공개 정보만: turn / active·opp 종 / decision_type / matchup_key(active|opp@format)
    / revealed opp moves·abilities / hp_bucket / field_state(weather·terrain·hazards)
    / available_actions  (opponent은 revealed-only, oracle-leak 거부)
      ↓
service.retrieve → query_for_decision(snapshot, episodes, guides, skills)
  ├─ L5 skills : category = decision_type→category (normal_move/forced_switch→combat,
  │              lead→lead, other→general); skill_store.query = status=active
  │              ∧ category∈(category,"general") ∧ trigger.matches(snapshot)
  │              → score=relevance×priority(+탐색보너스) → 결정적 tie-break
  │              (score,priority,id) → 상위 L5_MAX_ITEMS=3
  ├─ L4 guide  : guide_store.get(matchup_key) 정확 매칭, confidence≥0.3
  └─ L4 episode: 포맷 일치 → _score_episode(matchup 정확+1.0/부분+0.7
                 + team_overlap + importance×1.5if won + 72h recency) → 상위 3, score>0
      ↓
_fit_rendered(wc, per-decision 예산) → _fit_rendered(wc, 600 천장)
  → 렌더된 크기(헤더 포함) 기준 반복 트림; 낮은 우선순위부터
    (episode→short_term→guide→skill); 문장 경계에서만 잘림(단어 중간 X);
    한 hint가 예산 넘기면 통째 drop
      ↓
render_memory_context(wc) → "## Skills / ## Matchup Guide / ## Past Experience / ## Short-Term"
  → 빈 WorkingContext면 "" (no-memory와 바이트 동일) + 후행 "\n\n"
      ↓
state["memory_context"] = rendered   (예외 시 "" = fail-open, 배틀 중단 無)
      ↓
react_agent.py:475,586 → react 루프의 각 LLM 호출마다 user prompt 선두에 prepend
      ↓
record_decision → decisions.jsonl (회수 id·토큰·latency·action_chosen)
```

**설계 핵심**: 결정적 검색(임베딩·jitter 없음, `(score,priority,id)` tie-break) · typed/categorical 조회 · 600토큰 천장=**렌더 크기 기준**(헤더 포함) · fail-open(예외→`""`) · `""` 바이트 동일성(memory off = empty retrieval = no-memory prompt).

`Trigger.matches`(`models.py:346`)는 AND 로직: 설정된 필드(decision_type/opponent_species_prefix/requires_moves/requires_enemy_abilities/min_turn/max_turn/hp_bucket/weather/terrain) 각각이 snapshot과 일치해야 발화; 설정 필드 0개(pure wildcard)면 항상 relevance 1.0으로 매치. 카테고리 fallback(`stores.py:262`): `skill.category not in (category, "general")` → combat 쿼리도 general 스킬 회수.

#### 3.6.2 실제 주입 분포 (N=30, 629 결정)

| 지표 | 값 | 비고 |
|------|-----|------|
| failopen | 0/629 | 검색 실패 無 |
| decision_type | normal_move 505 / forced_switch 124 | lead·pivot_reselect는 이 배틀군에 거의 無 |
| L5 skill 발화 | 618/629 = 98.3% | 거의 모든 결정에 skill |
| L4 guide 발화 | 3/629 = 0.5% | 사실상 비활성 |
| L4 episode 발화 | 220/629 = 35.0% | 부분적 |
| tokens/결정 | min 0 / **max 201** / avg 94.8 / p95 148 | **600 천장 미발동** |

**L5 skill 발화 분포 ★** — 단일 스킬이 전 결정의 80% 점유:

| skill | 발화 | 트리거 | 역할 |
|-------|------|--------|------|
| **tera-timing** | **505**(=모든 normal_move) | `decision_type: normal_move` + 나머지 wildcard | "초반 방어용 Tera 금지, 승리조건 턴까지 아껴라" |
| hazard-preservation | 295 | `min_turn: 8` + normal_move | "해저드 후 무심코 Rapid Spin 금지" |
| speed-control-switch | 113 | 속도제어 트리거 | "속도제어 포켓몬 보존" |
| endgame-wincon | 15 | 종반 트리거 | "종반 승리조건 집중" |

tera-timing은 트리거가 `decision_type=normal_move` 하나뿐인 pure wildcard-on-attacks → 공격 결정마다 무조건 발화. 나머지 좁은 트리거 스킬(Kingambit suckerpunch bait 등)은 거의 발화 안 함.

**에이전트가 실제로 본 문자열**(LLM 로그 추출):
```
## Skills
- **Hold Terastallize for the win-con turn**: Do not Terastallize early purely
  for defense. Save Tera for the turn it secures a sweep, blocks a KO on your
  win condition, or flips a key matchup; early defensive Tera usually loses tempo.

Historical turns:
Battle start: You sent out Quaquaval. Opponent sent out Ogerpon.
Turn 1: Current battle state: ...
```
`## Skills` 블록 + `\n\n` + 기존 배틀 프롬프트. tera-timing 1줄이 매 결정 최상단에 고정.

**샘플 결정(주입→행동)**: t1 normal_move, 주입=[tera-timing] 61토큰 → `closecombat`(초반 Tera 아님, 스킬 조언과 일관). 단 인과(스킬이 move를 바꿨다)인지 상관(원래 안 할 행동)인지는 compliance 메트릭 부재로 불가(§3.6.4).

#### 3.6.3 구조적 관찰

1. **지배적 단일 신호**: Phase A의 실제 행동 = "공격 결정마다 tera-timing 1줄 prepend". 다양한 상황 지식 검색이 아니라 **지속적 전략 prior 주입**에 가깝다. seed 7개 skill 중 트리거 넓은 것이 압도 발화, 좁은 것은 거의 無.
2. **L4 거의 비활성**: guide 0.5% — seed guide 3개가 특정 매치업쌍(dragonite|gholdengo, dragonite|kingambit, gholdengo|kingambit)만 커버하는데 dynamic-v2 30 매치업이 그 정확 `active|opp` 쌍을 거의 안 만듦. episode 35%는 부분 겹침. → **"풍부한 L4 경험"은 Phase A에선 얇다**(seed store 작음: guide 3 · skill 7 · episode 소수).
3. **600 천장은 안전망**: max 201 ≪ 600. 실제 제약은 per-decision 300 예산이나 그것도 p95=148로 느슨. **"bounded"의 bound가 거의 안 걸림** — 작은 타겟 힌트(~95토큰)만 주입.
4. **결정적·fail-open 검증**: 0 failopen, `(score,priority,id)` tie-break. skill 안 걸리면 `""` 주입 → no-memory와 바이트 동일(`""` 동일성 보존, forced_switch 샘플에서 확인).
5. **compliance 메트릭 부재 ★**: telemetry는 `action_chosen`를 기록하나, **그 행동이 주입된 skill 조언을 따랐는지 측정 안 함**. "무엇을 주입했나"는 정확, "move를 바꿨나"는 미측정.

#### 3.6.4 효과 미해결의 메커니즘적 이유 + compliance 메트릭 제안

메커니즘이 보여주는 것: bounded-memory가 **행동 입력(prompt)을 확실히 변화**시킨다(98.3% 결정에 skill prepend). 그러나:

- **인과 추단 불가**: tera-timing 주입 t1 → Close Combat(초반 Tera 아님)이 일관되나, LLM이 원래 초반 Tera를 안 할 수도. compliance 메트릭 없이 "스킬이 move를 바꿨다" 증명 불가.
- **통제 부재**(§3.4·§4): memory off 대비군이 같은 커밋에 없음 → 승률 효과 분리 불가.
- **지배 신호 단순**: 전 결정 80%가 같은 1줄 → 승률 큰 영향 가능성 낮, 부정적 영향(프롬프트 편향) 가능성도 낮 → **중립일 가능성 최고 but 미측정**.

**compliance 메트릭 추가 제안**(후속 실험 후보, §5.1 paired ablation과 결합): `record_decision`에 "action이 주입된 skill 조언과 일치하는가" 플래그를 추가하면, 주입→행동 인과를 telemetry만으로 부분 측정 가능. 예: tera-timing 주입 결정 중 실제 초반 Tera 한 비율을 memory on vs off 군에서 비교. 이 메트릭이 있어야 memory가 "말을 듣는지"를 알 수 있고, paired ablation과 결합해 승률 효과의 인과를 분리 가능.

---

## 4. 한계

1. **통제 비교 부재(★)**: memory 레이어 효과를 측정하려면 동일 커밋·동일 manifest·동일 seed에서 `off` vs `read_only` paired 비교 + 다중 seed 필요. 본 실행은 memory on 단일 그룹만.
2. **단일 N=30 + temp 0.3**: ±15-20pp 노이즈. 56.7% 점추정치는 넓은 CI(~[39%, 74%])를 갖음. EXP-072 80%와의 비교도 같은 한계.
3. **하이브리드 커밋**: `1066ddf`는 main(EXP-049~072) 병합 + bounded-memory. EXP-071 변수코드는 main에서 "회수" 이력이 있으나 본 커밋에는 tool-side(`source_species`)+guard 모두 존재(재도입 상태로 보임). EXP-072의 80% 달성 코드와의 정확 대응은 git archaeology로 추가 검증 권장(아래 비고).
4. **opponent 강도**: dynamic-v2는 랜덤팀 baseline보다 동적 무브 밀집 매치업 → 승률이 낮은 구간(random react 76.7% vs dynamic 계보 56.7-80%).abyssal(휴리스틱) 상대이므로 player 팀 tera 사용에 효과 의존.
5. **L4 seed 커버리지**: L4 hit 35% — guide/episode가 일부 matchup_key에서만命中. seed 보강이 L4 히트율을 올릴 수 있으나 승률 효과는 미해결.

---

## 5. 권고

1. **★ paired ablation(최우선)**: 동일 커밋 `1066ddf` · 동일 dynamic-v2 manifest · seed 42 · N=30 · 2-3 seed 반복으로 `--memory_mode off` vs `read_only` 비교. 이것만이 memory 레이어의 승률 효과를 분리·측정. 권장: seed {42, 7, 99} 각 off/read_only → 6 실행. paired net으로 memory 효과의 부호·크기·유의성 판정.
2. **Phase A → main 적용 검토**: 인프라 검증(failopen 0, 600토큰 천장, sanitization, `""` 동일성)은 통과 → 메모리 레이어 자체는 main 적용 안전. 단 승률 효과가 권고 1에서 중립/긍정 확인된 후 main 채택. 부정이면 회수 또는 L4/L5 seed 개선.
3. **screen 게이트 재검토(기존 EXP-070 권고 재강조)**: 승률 레버 탐지 목적이라면 N=10은 노이즈에 취약(본 실행 90%→70% 반전이 증거). full N=30을 기본, screen은 "명백한 회귀/기각" 필터로만.
4. **공식 EXP 등록(선택)**: 본 실행을 §5 이력표에 EXP-073로 등록하려면 `scripts/exp/new_experiment.py --name agenticsts-memory-phaseA --team_mode fixed --team_manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json --baseline react-calc-glm51` 실행 후 §5 행 추가. (할당기는 `.temp/experiments/{active,archive}/`+§5표만 스캔하므로 `docs/analysis/` 파일명만으로는 번호 점유 안 됨 — 등록 원하면 명시적 scaffold 필요.)

---

## 6. 비고

- **산물**: `.temp/experiments/dynamic-v2-switch/n30/battle_log/experiment_react_ollama_glm-5.1:cloud_20260707_152624.json` (run JSON) · `langgraph_llm_log.jsonl` (32.5MB) · `pokechamp9463 - battle-gen9ou-{12..41}.html` (30 리플레이). n1/n10 동일 구조.
- **코드 상태**: `meta.git_commit=1066ddf` · branch `feat/agenticsts-bounded-memory` · dirty `AGENTS.md`만(1 file, +102/−41) — 본 측정 중 코드 변경 없음.
- **관련 문서**:
  - [`agenticsts-architecture-and-principles.md`](agenticsts-architecture-and-principles.md) · [`agenticsts-reuse-assessment.md`](agenticsts-reuse-assessment.md) — Phase A 설계 원칙·재사용 평가.
  - [`fixed-baselines-dynamic-baseline-analysis.md`](fixed-baselines-dynamic-baseline-analysis.md) — dynamic-v1 baseline(§9 위반으로 아카이빙, dynamic-v2의 전신).
  - [`exp-070-status-label-toolloop-analysis.md`](exp-070-status-label-toolloop-analysis.md) — status 라벨 KEEPER + N=10 노이즈 교훈.
  - `archive/EXP-072-status-bench-combo/README.md` — 80% 달성 콤보(본 실행과 동일 코드 베이스).
- **측정 메타**: 총 시간 10,594s(≈2.9h, N=30) · 평균 prompt 338k / completion 15.7k 토큰/배틀 · 평균 353s/배틀.