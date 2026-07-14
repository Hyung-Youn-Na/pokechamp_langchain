# Performance Improvement Experiment Context

> LLM agent(pokechamp)가 abyssal player 상대 **승률 90%+ 달성**을 위한 실험의 세션 간 컨텍스트 문서.
> 새 세션 시작 시 이 파일을 먼저 읽어 context를 복원하고, 섹션 0의 행동 규칙을 따르세요.
> **team preview(050) 마무리 후 로드맵 진행 세션**: [`docs/handoff/2026-06-29-team-preview-handoff.md`](docs/handoff/2026-06-29-team-preview-handoff.md)를 먼저 읽을 것 (050 시리즈 결과/학습 + 다음 EXP).

---

## 0. Agent 행동 규칙 (READ FIRST)

1. **범용 전략 우선 (★)**: abyssal의 특정 규칙 허점(matchup score 임계값, Tera 미고려 등)을 *직접 공략*하는 실험·코드 변경은 **금지**. 모든 개선안은 "이 변경이 다른 gen9ou 상대(다른 LLM agent, human, ladder)에게도 동일하게 도움이 되는가?"를 만족해야 함. 승률 90%는 **범용 gen9ou 전략 능력 향상의 결과**여야 함.
2. **EXP 번호 확인**: 새 실험 시작 전 반드시 [섹션 5](#5-실험-인덱스)에서 다음 EXP 순번을 확인.
3. **Baseline 우선**: EXP-001 baseline 미측정 상태면 어떤 ablation도 시작하지 않음.
4. **변경 1개 원칙**: ablation 시 baseline 대비 변수 1개만 변경. 다른 모든 조건은 baseline과 동일. **자동 검증**: [§8.4](#84-변경-1개-원칙-자동-검증-0-4) `scripts/exp/verify_single_change.py`.
5. **재현성**: 모든 실험에서 `--seed 42`, `--N 30` 이상. **ablation 비교 시 고정 팀 모드(`--team_mode fixed`) 우선** ★ — `--seed`는 첫 배틀만 재현한다(전역 RNG를 매 배틀마다 가변 소비하므로 2번째 배틀부터 팀이 달라짐). 고정 팀 모드는 player/opponent 매치업까지 완전 격리해 **승률 변화 = 코드 변경 효과**만 남긴다. 상세는 [§9](#9-고정-팀-모드-ablation-격리) · [`docs/architecture/fixed-team-mode.md`](docs/architecture/fixed-team-mode.md). 랜덤 팀 baseline(`baselines/`)은 최종 평균 성능 비교용으로 보존.
6. **코드 변경 동반 시**:
   - 커밋 메시지에 EXP-ID 포함 (예: `feat(prompt): macro_prompt to user [EXP-002]`)
   - 코드 상태(commit·argv·dirty patch)는 배틀 로그 `meta` 블록에 **자동 기록**됨 ([§8](#8-실험-코드파라미터-변경-자동-추적)). README 수동 해시 기록은 폐지(준수율 0%로 실패).
7. **로그 분리**: `--log_dir`로 실험 전용 디렉토리 지정. `./battle_log/one_vs_one` (기본값) 사용 금지.
8. **배틀 실행 (★)** — 두 모드:
   - **기본(사용자 실행)**: `--N` 배틀은 에이전트가 직접 실행하지 않음. 에이전트는 (a) 코드 변경, (b) 디렉토리/README 준비, (c) **실행 명령어 안내**까지만 담당. 사용자가 명령어를 직접 실행 후 결과를 알려주면 분석 진행.
   - **자율 모드**: 사용자가 자율 실험을 **goal/권한으로 명시적 부여**하면, 에이전트가 [§10 자율 실험 파이프라인](#10-자율-실험-파이프라인-gate-기반-폐쇄-루프)에 따라 `--N` 배틀을 **직접 실행**한다 (gate 기반 smoke → screen → N=30 폐쇄 루프). 자율 모드가 아닌 한 사용자 실행이 기본.
9. **Smoke test 권장 (★)**: 코드 변경 후 본 측정(`--N 30`) 전에 **smoke test**(`--N 1` 단일 배틀)로 회귀·충돌·brief 출력을 먼저 확인한다(실험 전 검증 게이트). [`new_experiment.py`](scripts/exp/new_experiment.py)가 scaffold 시 smoke 명령을 자동 안내. smoke도 배틀이므로 **사용자가 실행**(§0-8). 비용이 적고 회귀·충돌을 조기 발견 — 잘못된 변경으로 `--N 30`을 낭비하는 것을 방지.

---

## 1. 프로젝트 목표

- **Player**: `pokechamp` (LLM-backed minimax agent)
- **Opponent**: `abyssal` (heuristic baseline, LLM 없음)
- **Target**: 승률 ≥ 90% (battle_format: `gen9ou`)
- **달성 방식**: **범용 gen9ou 전략 능력 향상** (abyssal 특화 공략 금지 — 섹션 0-1 참조)

---

## 2. Abyssal Player 요약

**위치**: [poke_env/player/baselines.py](poke_env/player/baselines.py) — `AbyssalPlayer` 클래스

**결정 로직**:
1. `_estimate_matchup`: 타입 상성 + 스피드 + HP 비율 → 점수. 점수 `< -2`면 스위치.
2. 엔트리 해저드: 상대 필드 미설치면 setup, 내 필드 설치되어 있으면 제거.
3. 부스트 무브: HP 100% + 매치업 > 0 + 부스트 합 ≥ 2 + self 대상이면 setup.
4. 공격 선택: `base_power × STAB × 명중률 × 예상 타수 × 타입상성` 최대값.
5. Dynamax: 마지막 완전 HP 포켓몬 또는 (남은 1마리 + HP ≤ 25%).

**결정 특성** (참고용 — *직접 공략 금지*, 섹션 0-1 참조):
- 반응형 의사결정 (현재 매치업·HP 기반, 미래 턴 예측 없음)
- Terastallize / 팀 시너지 / 장기 전략 미고려
- 1턴 EV 최적화에 집중

→ 위 특성을 직접 공략하지 말고, **범용 gen9ou 강화를 통해 자연스럽게 우위 확보**. 다른 상대(LLM agent, ladder)에 전이되지 않는 abyssal 특화 변경은 거부.

---

## 3. Baseline 실행

> ⚠️ **실험 실행 정책**: 배틀 실험(`--N 30` 등)은 **에이전트가 직접 실행하지 않고 명령어만 안내**. 사용자가 터미널에서 직접 실행. 에이전트는 실험 준비(디렉토리 생성, README 템플릿 작성, 코드 변경)까지만 수행.

### 명령어 안내 (사용자 직접 실행)

```sh
OLLAMA_API_KEY= uv run python scripts/battles/local_1v1.py \
  --player_name pokechamp \
  --player_prompt_algo minimax \
  --player_backend ollama/glm-5.1:cloud \
  --opponent_name abyssal \
  --N 30 \
  --battle_format gen9ou \
  --temperature 0.3 \
  --seed 42 \
  --log_dir .temp/experiments/EXP-001-baseline/battle_log
```

**사전 조건**:
- Pokémon Showdown 서버가 `localhost:8000`에서 실행 중
- **로컬 Ollama daemon** (`127.0.0.1:11434`)이 `glm-5.1:cloud`를 서빙 — 로컬 daemon이 Ollama Cloud 원격 모델을 프록시하므로 클라이언트 인증 불필요. 실행 시 **`OLLAMA_API_KEY=` (빈 값) prefix 필수**: `OLLAMA_API_KEY`가 env에 있으면 `langchain_backend`(`pokechamp/langchain_backend.py:56-64`)가 `https://ollama.com` Cloud로 라우팅하고 Cloud 키 만료로 **401 Unauthorized** 발생(2026-07-08 확인). 빈 값이면 `localhost:11434` 로컬 daemon으로 폴백. `ollama list` 로 `glm-5.1:cloud` 모델 확인 가능.
- `uv sync` 완료

> **모델 정책**: `--player_backend`는 로컬 Ollama daemon(`127.0.0.1:11434`, Cloud 원격 모델 프록시)이 서빙하는 모델 중 선택. 별도 지정이 없으면 `ollama/glm-5.1:cloud`를 기본값으로 사용(`ollama list`로 확인). 다른 모델로 교체해 ablation 가능 (예: `ollama/qwen3-coder:cloud`, `ollama/nemotron-3-super:cloud`, `ollama/deepseek-v4-flash:cloud`). 모든 실행 명령은 **`OLLAMA_API_KEY=` (빈) prefix**를 붙여 로컬 daemon으로 라우팅 — env에 `OLLAMA_API_KEY`가 있으면 Cloud 직접 라우팅되어 401(사전조건 참조).

### 핵심 설정

| 항목 | 값 | 비고 |
|------|-----|------|
| Prompt algo | `minimax` | LLM leaf evaluation 사용 |
| K (depth) | `2` | [LLMPlayer.__init__](pokechamp/llm_player.py) |
| 턴당 LLM 호출 | ~8회 | depth=2 기준 |
| Temperature | `0.3` | CLI에서 전달, 백엔드 기본값 0.7 무시 |
| `--enable_*` 플래그 | 전부 OFF | 정적 무브 정보만 사용 |
| Player 팀 | `get_metamon_teams("gen9ou", "competitive")` | 실패시 static teams |
| Opponent 팀 | `get_metamon_teams("gen9ou", "modern_replays")` | 실패시 static teams |

### 측정 항목 (ablation 비교용)

| 항목 | 단위 | 출처 |
|------|------|------|
| 승률 | % (X/Y판) | 배틀 결과 카운트 |
| 평균 턴 수 | 턴/판 | 배틀 로그 |
| LLM 호출 수 | calls/판 | `LLMPlayer.llm_call_count` |
| JSON 파싱 실패 | 회/판 | `retries=10` 도달 빈도 |
| 토큰 사용량 | prompt + completion | `LLMPlayer.prompt_tokens`, `completion_tokens` |
| 평균 응답 시간 | ms/call | 총 시간 ÷ 호출 수 |

> ✅ **baseline 측정 완료** — io/react/minimax 3종 baseline(`baselines/`)이 EXP-031~033으로 측정됨. [섹션 5](#5-실험-인덱스) 상단 "현재 baseline 전경" 참조. 새 ablation은 위 baseline 중 하나를 기준으로 변수 1개만 변경.

---

## 4. 실험 규칙

### 디렉토리 구조 (3분할)

```
.temp/experiments/
├── baselines/                 # ★ 공식 baseline (랜덤 팀, 수정 금지) — 평균 성능 비교 기준
│   ├── io-glm51/              #   ← EXP-032 (io, 53.3%)
│   ├── react-glm51/           #   ← EXP-031 (react, 76.7%)
│   └── minimax-glm51/         #   ← EXP-033 (minimax, 80.0%)
├── active/                    # 현재/다음 실험 (번호는 new_experiment.py 가 자동 할당)
│   └── EXP-NNN-name/
├── archive/                   # 종료된 실험 (EXP-001~030, EXP-TEST, + 2026-06-19-fix123-prefix-reset)
│   ├── EXP-NNN-name/
│   └── 2026-06-19-fix123-prefix-reset/  # 구 fixed-baselines + EXP-042/043 (pre-fix 리셋·§9 원칙 위반으로 무효)
└── model-timing/              # 모델별 응답속도 벤치마크
```

**이동 규칙**: 새 실험은 `active/`에서 시작 → 분석 완료 후 `archive/`로 이동. baseline은 `baselines/`에 영구 보관.

### 네이밍

- baseline: `baselines/{algo}-{model}/` (예: `minimax-glm51`)
- 실험: `EXP-{NNN}-{kebab-case-name}` — NNN은 3자리 순번. **다음 순번**은 `scripts/exp/new_experiment.py` 가 자동 할당.

### baseline 보존 규칙 ★

- `baselines/` 3종(io/react/minimax)은 **동일 조건**(glm-5.1, temp 0.3, seed 42, N=30, 상대 abyssal)으로 공정 비교 가능한 공식 baseline.
- **임의 수정·재실행 금지**. ablation의 "변경 1개 원칙"(섹션 0-4) 비교 기준이므로 고정.
- (구) `fixed-baselines/` 3종 + manifest(`v1.json`/`dynamic-v1.json`)은 pre-fix 리셋·§9 manifest 원칙 위반으로 `archive/2026-06-19-fix123-prefix-reset/` 으로 이동됨. 새 고정 팀 baseline은 §9 원칙(player=실험변수 / opponent=통제) 기반 manifest 재설계 후 측정.
- 재측정 필요 시 `active/EXP-0NN` 신규 번호로 새 실험 생성, baseline은 그대로 유지.

### README.md 템플릿

```markdown
# EXP-{NNN}: {제목}

## 목적
{검증하려는 것}

## 가설
{변경 → 기대 효과}

## 설정 (baseline 대비 변경점만 명시)
- 변경: ...
- 코드 커밋: <hash> (있는 경우)

## 결과
- 승률: X/Y (Z%)
- 평균 턴 수: ...
- JSON 파싱 실패: N회
- (그 외 측정 항목)

## 분석
{해석, 다음 단계}
```

### 완료 체크리스트

- [ ] `battle_log/`에 잔여 파일 정리 완료
- [ ] README.md에 결과/분석 작성
- [ ] [섹션 5 실험 인덱스](#5-실험-인덱스)에 한 줄 추가
- [ ] 코드 변경 있으면 커밋 해시 README에 기록

---

## 5. 실험 인덱스

### 현재 baseline 전경 (★ 동일 조건 공정 비교)

> 조건: glm-5.1, temp 0.3, seed 42, N=30, 상대 abyssal (gemini-2.5-pro, io). 경로: `.temp/experiments/baselines/`.

| Baseline ★ | algo | 승률 | 평균 턴 | LLM 호출/판 | prompt tok | completion tok | 비고 |
|-------------|------|------|---------|------------|------------|----------------|------|
| io-glm51 | io | 53.3% (16/30) | 39.0 | 31.2 | 65,221 | 2,777 | 장기전 붕괴 |
| react-glm51 | react | 76.7% (23/30) | 24.4 | 119.1 | 357,737 | 11,610 | 426s/판, 토큰 다소 |
| minimax-glm51 | minimax | 80.0% (24/30) | 28.9 | 61.0 | 116,837 | 9,558 | 최고, 성능/비용 양호 |

> ablation은 위 3종 중 하나를 기준으로 변수 1개만 변경. **다음 EXP 번호**는 `scripts/exp/new_experiment.py` 가 자동 할당한다 (§8.3).

### 고정 팀 dynamic-resolve baseline (⚠️ deprecated · 아카이빙됨 — §9 원칙 위반)

> **상태**: pre-fix 리셋 + manifest 구성 원칙(§9) 재정비로 **무효화 → 아카이빙**(`archive/2026-06-19-fix123-prefix-reset/`). 원래 조건은 `--team_manifest .../dynamic-v1.json`(player rank1-30 × opponent rank31-60, *같은 dynamic 기준* disjoint)이었으나, 이는 **opponent도 변경점에 큐레이션된 원칙 2 위반**. 아래 수치는 역사 참고용.

| Baseline (dynamic) | algo | 승률 | 평균 턴 | LLM/판 | prompt tok | comp tok | vs random |
|--------------------|------|------|---------|--------|------------|----------|-----------|
| io-glm51-dynamic | io | 46.7% (14/30) | 17.6 | 21.6 | 40,097 | 1,855 | −6.6pp |
| react-glm51-dynamic | react | 66.7% (20/30) | 15.5 | 47.6 | 131,713 | 4,889 | −10.0pp |
| minimax-glm51-dynamic | minimax | 53.3% (16/30) | 15.6 | 52.2 | 88,862 | 7,711 | **−26.7pp** |

**핵심 (★)**: dynamic 매치업(동적 무브 밀집 강팀)에서 모든 알고리즘 승률 하락 + 턴 대폭 단축(동적 위력 무브의 빠른 KO). **minimax −26.7pp가 최대** → minimax가 sim dynamic resolve 정확도에 가장 크게 의존함이 입증됨(react/io는 LLM 직접 추론으로 완충). 이 dynamic 매치업 + minimax 조합이 EXP-035~038 fix1/2/3(시뮬레이터 정확도) 효과를 승률로 측정하기에 가장 민감한 지점. 분석 [`docs/analysis/fixed-baselines-dynamic-baseline-analysis.md`](docs/analysis/fixed-baselines-dynamic-baseline-analysis.md).

> **opponent 필드 기록 안내 (abyssal).** `--opponent_name abyssal`일 때 config의 `opponent_backend`/`opponent_algorithm`은 argparse 원값(기본 `gemini-2.5-pro`/`io`)의 직렬화일 뿐, abyssal 동작과 무관한 **노이즈 필드**. `AbyssalPlayer`(`poke_env/player/baselines.py:559`)은 LLM 미사용 순수 휴리스틱(`Player` 서브클래스)이며, `get_llm_player`(`poke_env/player/team_util.py:307-314`)의 abyssal 분기가 `backend`/`algo` 인자를 무시한다. ablation 공정성을 위해 baseline/EXP 모두 동일값(`abyssal`/`gemini-2.5-pro`/`io`) 유지 — `verify_single_change.py`가 값 변경을 §0-4 위반(FAIL)으로 잡는다.

### 고정 팀 oracle 시리즈 (dynamic-v2)

> **조건**: 고정 팀 모드, manifest `.temp/experiments/fixed-baselines/manifests/dynamic-v2.json` (player·opponent 모두 `modern_replays`(25,192) 풀에서 30 매치업, sha256:`564353a6`), glm-5.1, react, temp 0.3, seed 42, N=30. 동일 30 매치업으로 **paired 비교** 가능. 랜덤팀 baseline(위)보다 dynamic 무브 밀집 매치업이라 승률이 낮은 구간.

| EXP | 변경점 (baseline=EXP-044) | 승률 | 평균턴 | 비고 |
|-----|---------------------------|------|--------|------|
| EXP-044 | oracle **off** (baseline) | 56.7% (17/30) | 16.8 | dynamic-v2 기반 react baseline. 분석 보고서 없음(045~048이 인용) |
| EXP-045 | oracle on (pre-fix) | 53.3% (16/30) | 17.7 | 동적 위력 무브 damage=0 버그(attacker 식별 결함). `docs/analysis/exp-045-react-glm51-analysis.md` |
| EXP-046 | oracle attacker 식별 fix | 43.3% (13/30) | 16.6 | damage 정확화→단기 damage 맹신으로 −13.4pp. `docs/analysis/exp-046-react-glm51-analysis.md` |
| EXP-047 | oracle **전무브 통일** | **63.3% (19/30)** | 16.8 | 혼합 척도 편향 해소, +6.6pp vs 044. `docs/analysis/exp-047-react-glm51-analysis.md` |
| EXP-048 | oracle N-roll 난수 분산 | 53.3% (16/30) | 16.4 | 정확도 한계 도달 → react/langGraph 구조 병목 확인. `docs/analysis/exp-048-react-glm51-analysis.md` |
| EXP-049a | + 턴 간 메모리(D) | 40.0% (12/30) | 17.6 | 매턴 brief 블로트 + my_plan 단기 재진술(역효과). `docs/analysis/exp-049a-react-glm51-analysis.md` · ⚠️oracle 버그 하 |
| EXP-049b | + B 노드 분리 | 60.0% (18/30) | 18.2 | strategy 노드 clean-rebuild 종합. `docs/analysis/exp-049b-react-glm51-analysis.md` · ⚠️oracle 버그 하 |
| EXP-049c | + Smogon 도구(방식1) | 60.0% (18/30) 재검 | 16.5 | overview 빈 결함 복구 후 재검. `docs/analysis/exp-049c-react-glm51-analysis.md` · ⚠️oracle 버그 하 |
| **EXP-050a** | + teampreview 풀 정보 + **oracle 버그 수정**(pack `c9ac112` + max_hp `dd9b040`) | **70.0% (21/30)** | 18.0 | **시리즈 최고, oracle 정상 후 첫 측정**. `docs/analysis/exp-050a-react-glm51-analysis.md` |
| **EXP-050b** | + 자기 팀 역할 매 턴 state 주입(낙후 a 해소) + `unknown_item` fix | ❌ 역효과(회수) | **53.3% (16/30)** | 050a(70%) 대비 **−16.7pp**, paired net −5. 진단: per-mon 라벨 장황 → 매 턴 brief 블로트 + 역할 라벨 오용(049a 패턴 재현). **회수** → 050c에서 teampreview matrix로 대체. |
| **EXP-050c** | + teampreview lead payoff matrix (codex) + 050b 매턴 주입 회수 | ⚠️ 보류 | **60.0% (18/30)** | 050a(70%) 대비 **−10pp**, paired net −3. matrix 자기모순(preserve mon rank1 추천 — mode vs ranking 기준 충돌) + ability Unknown 제약. parse failures 5=matrix 무관(턴 결정 위기). **050e에서 fix/재평가**. |
| **EXP-050d** | + own pack 회수 + matrix 유지 | ❌ 역효과 | **50.0% (15/30)** | 050a(70%) 대비 **−20pp**, net −6. ability 회수 + matrix 충돌(role `preserve` 88개 vs weather ability — Kingdra Swift Swim/Excadrill Sand Rush가 핵심 lead인데 회피 권고). matrix 제거(050e). |
| **EXP-050e** | + matrix 제거(ability 회수만) | ✅ 완료(선발 마무리) | **63.3% (19/30)** | 16.5 | 050d(50%) 대비 **+13.3pp 회복**(matrix 제거 효과, net +4). 050a(70%) 대비 −6.7pp(net −2). matrix 없이 ability(Drizzle/Sand Stream)로 자율 선발. **050a(70%)이 showdown 시리즈 최고**. |
| **EXP-061** | **calc 백엔드 baseline** (oracle_backend showdown→damagecalc, 코드변경 無·clean HEAD `7b037f2`·격리 worktree) | ✅ **calc baseline** | **66.7% (20/30)** | 16.3 | **calc 기반 react 기준점** → `fixed-baselines/react-calc-glm51`. vs 050a(showdown 70%) delta −3pp, paired net −1, **z=−0.30 비유의**. **0-damage 0%**(showdown 43.6% systematic 버그 해소). −14.6% 빠름·−7% 저렴. EXP-054/057 역설("정확성 역행?") 노이즈로 해소 — calc가 신뢰성·속도·비용 3축 우위. 진단: showdown false-alive(43.6%)가 승률 무영향 → 에이전트 결정은 휴리스틱/타입/스피드 의존. **calc 기반 ablation(EXP-060 thinking 등)의 비교 기준**. |

**핵심 (★)**: EXP-044~049c는 **oracle 데미지 버그**(`_pack_pokemon` 빈 pack → `Teams.unpack` 랜덤 폴백 + `active_state.max_hp`=100 → dex maxhp 덮어쓰기, EXP-050a에서 발견·수정) 하의 측정 — 절대 승률이 무작위 왜곡. "정확성≠승률" 가설은 이 가짜 상태의 산물. **EXP-050a(70%)가 oracle 수정 후 첫 정상 측정** → 정확한 oracle에서 오히려 +10~16pp 향상으로 **"정확성=승률" 재확립**. teampreview 풀 정보(Smogon overview 12종 + 역할 + 상대 선발 예측) + 정확 oracle 시너지. 다음: opp stats 정확화 / 사람 사고 후속(050b+). [`docs/analysis/exp-050a-react-glm51-analysis.md`](docs/analysis/exp-050a-react-glm51-analysis.md) · [`react-architecture-redesign.md`](docs/architecture/react-architecture-redesign.md).

### 전체 실험 이력

| ID | 이름 | 날짜 | 상태 | 승률 | 비고 |
|----|------|------|------|------|------|
| EXP-001 | Baseline 측정 | 2026-06-04 | ✅ 완료 | 83.3% (25/30) | minimax + deepseek-v4-flash:cloud, 변경 없음 |
| EXP-002 | 전술 원칙 프롬프트 | 2026-06-04 | ✅ 완료 | 73.3% (22/30) | 장황한 프롬프트 역효과, -10pp |
| EXP-003 | 최소 프롬프트 추가 | 2026-06-04 | ✅ 완료 | 66.7% (20/30) | 1문장 추가도 역효과, -16.6pp |
| EXP-004 | Value Function 수정 | 2026-06-04 | ✅ 완료 | 70.0% (21/30) | 리프 평가 변경도 역효과, -13.3pp |
| EXP-005 | Dynamic Flags (KAG) | 2026-06-04 | ✅ 완료 | 73.3% (22/30) | 데이터 증강도 역효과, 턴수 81.8 |
| EXP-006 | IO + Nemotron-3-Super | 2026-06-05 | ✅ 완료 | 6.7% (2/30) | io+nemotron 치명적, -76.6pp, 스위칭 루프 |
| EXP-007 | Verbose Prompt + IO+Ne | 2026-06-05 | ✅ 완료 | 13.3% (4/30) | 장문 프롬프트 약간 개선, 턴수 98.7 |
| EXP-008 | Minimal Prompt + IO+Ne | 2026-06-05 | ✅ 완료 | 23.3% (7/30) | 1줄 추가 최고성능(io+ne), 턴수 110 |
| EXP-009 | Value Func + IO+Ne | 2026-06-05 | ⏭️ SKIP | — | value_func은 io 알고리즘 미사용 |
| EXP-010 | Dynamic Flags + IO+Ne | 2026-06-05 | ✅ 완료 | 13.3% (4/30) | 데이터증강 효과미미, 턴수 62.1 |
| EXP-011 | IO Baseline + glm-5.1 | 2026-06-05 | ✅ 완료 | 53.3% (16/30) | io+glm-5.1, 118s/판, 턴수 55.4 |
| EXP-012 | IO Baseline + deepseek-v4-pro | 2026-06-05 | ✅ 완료 | 20.0% (6/30) | io+deepseek-pro, 105s/판, 턴수 94.6, 스위칭 루프 의심 |
| EXP-013 | IO Baseline + nemotron-3-s | 2026-06-05 | ✅ 완료 | 23.3% (7/30) | io+nemotron3s, 턴수 132.5, 스위칭 루프 심각 |
| EXP-014 | IO Baseline + deepseek-v4-flash | 2026-06-05 | ✅ 완료 | 53.3% (16/30) | io+deepseek-flash, 턴수 51.2, minimax 대비 -30pp |
| EXP-015 | IO Baseline + gemma4:31b | 2026-06-05 | ✅ 완료 | 70.0% (21/30) | io+gemma4 최고성능, 턴수 36.1, 효율적 전투 |
| EXP-016 | IO Baseline + kimi-k2.6 | 2026-06-05 | ✅ 완료 | 56.7% (17/30) | io+kimi-k2.6, 648s/판(매우느림), 턴수 51.6, completion 28k |
| EXP-017 | IO + gemma4 + LLM Lead | 2026-06-08 | ✅ 완료 | 50.0% (15/30) | io+gemma4+llm_lead, 턴수 34.4, JSON실패 394회, -20pp vs EXP-015 |
| EXP-018 | IO + GLM-5.1 속도 측정 | 2026-06-08 | ✅ 완료 | 60.0% (3/5) | io+glm-5.1, 190s/판, 턴수 30.0, 속도 측정 목적 (N=5) |
| EXP-019 | IO+Gemma4+LLM Lead+Temp0 | 2026-06-08 | ✅ 완료 | 50.0% (15/30) | EXP-017 대비 승률 변화없음, JSON실패 143회, temp0 효과미미 |
| EXP-020 | — | — | ⏭️ SKIP | — | 번호 스킵 (실험 미진행) |
| EXP-021~030 | ReAct 중간 산물 (10건) | 2026-06-09~11 | 📦 archive | — | stopping-criteria 개선 전 비효율 실행. 30판 배틀 수행됐으나 metrics 산출·README 누락. `archive/EXP-021~030` (약 250MB, EXP-030 단일 jsonl=177MB). 최종 성공은 EXP-031, 비교 근거는 `docs/archive/exp-030-react-glm51-analysis.md` |
| EXP-031 ★ | Baseline: ReAct + glm-5.1 | 2026-06-12 | ✅ baseline | 76.7% (23/30) | **react baseline** → `baselines/react-glm51`. 24.4턴, 119.1 LLM호출, 426s/판 |
| EXP-032 ★ | Baseline: IO + glm-5.1 | 2026-06-12 | ✅ baseline | 53.3% (16/30) | **io baseline** → `baselines/io-glm51`. 39.0턴, 31.2 LLM호출. 장기전 붕괴 |
| EXP-033 ★ | Baseline: Minimax + glm-5.1 | 2026-06-12 | ✅ baseline | 80.0% (24/30) | **minimax baseline** → `baselines/minimax-glm51`. 28.9턴, 61.0 LLM호출. 최고 성능 |
| EXP-034 | ReAct BUDGET 힌트 정밀화(안 A) | 2026-06-16 | ✅ 완료 | 76.7% (23/30) | 승률 유지 + 비용절감(토큰 −42%, LLM호출 −38.5%, 시간 −43%). 조기종료율 34→80%. `react_agent.py` 단일 변경(§0-4 PASS). ⚠️ 메트릭 수집 버그(turns/won) 발견·fix. 분석 `docs/analysis/exp-034-react-glm51-analysis.md` |
| EXP-035 | ReAct 동적 타입/위력 리졸브(안 B B-1) | 2026-06-17 | ❌ 기각 | 56.7% (17/30) | −20pp 역효과(단 n=30 비유의, z≈1.64 p≈0.10). 기술 결함: 동적 위력 override가 sim `modify_base_power`와 중복 보정(acrobatics no-item 110→×2=220 BP, 2× 과대평가). ivycudgel 거짓 OHKO는 sim 본연 버그라 미해결. `battle_tools.py` 단일 변경이나 §0-4에서 smogon 메타 3개 섞여 런타임 무영향 확인. B-1 기각, 안 A 최선. 분석 `docs/analysis/exp-035-react-glm51-analysis.md` |
| EXP-036 | sim 행동순서 정확도(fix1) | 2026-06-17 | ✅ 완료 | 80.0% (24/30) | **+3.3pp vs react baseline**(비유의 z≈0.31 p≈0.75, 하락 아닌 상승). 시뮬레이터 코어 버그 시리즈 1/3. `local_simulation.py calculate_remaining_hp` priority 전 범위 정렬(기존 `==1`만 → protect/Extreme Speed/Sucker Punch 등 전 범위 + p2 priority) + protosynthesis p2 인자 복붙 fix. 비용 213k/76.5 LLM 유지. 단위 테스트 5/5 PASS. 패배 808(111턴)은 ivycudgel 거짓 OHKO 매몰(EXP-038 영역). 분석 `docs/analysis/exp-036-react-glm51-analysis.md`. →EXP-037(protect/item), EXP-038(ivycudgel/tera) |
| EXP-037 | sim protect/item(fix2) | 2026-06-17 | ⚠️ 보류 | 66.7% (20/30) | −13.3pp vs EXP-036(80%)(비유의 z≈−1.17 p≈0.24, 인과 불명). protect 계열 0데미지(early return, 최소1데미지규칙 우회) + LifeOrb명 정규화(`"LifeOrb"`→`"lifeorb"`). fix1 누적. fix2는 **올바른 동작**(단위테스트 3/3, showdown 스펙)이라 기각 아닌 **보류**. LifeOrb는 metamon 팀 빈도 낮아 효과 미미; protect tool_result 71→15·LLM언급 161→100 감소, ohko언급 323→371 증가, 보수화 지표(setup/heal)는 변화 없음. long구간 62.5%→45.5%. 분석 `docs/analysis/exp-037-react-glm51-analysis.md`. EXP-038(fix3) 누적 후 fix2 순효과 재평가 |
| EXP-038 | sim tera/ivycudgel(fix3) | 2026-06-18 | ⚠️ 무효(시리즈 완결) | 66.7% (20/30) | 승률·거짓OHKO(16.7%) 변화 없음. **z(037 vs 038)=0.00** → fix3 단독 효과 이론상 0 확인. tera 언급 **0.7%**(16/2254턴)·ivycudgel/ogerpon 등장 3배틀로 fix3 영향 범위 0(abyssal 휴리스틱이라 tera·Ogerpon 극히 드묾). **시리즈 종합**: fix1(80%) > fix1+2(66.7%)=fix1+2+3(66.7%). fix2가 시리즈 하락 원인(037=038 일관, 비유의 z≈−1.17), fix3 무효. 단위테스트 12/12 PASS. **핵심 교훈: "sim 정확도≠승률"** — fix1(매턴 영향)만 전이, fix2/3(조건부/희귀 기믹)는 비전이·역효과. 근본 병목은 agent 맹신(EXP-034 P0-1) → 다음 레버는 sim이 아닌 **agent self-verification + 팀분석**. 분석 `docs/analysis/exp-038-react-glm51-analysis.md`. 시리즈 권고: fix1 단독 채택(80%), fix2 기각/재검토, fix3는 코드 유지(tera 빈번 매칭서 재검증) |
| EXP-039~041 | — | — | ⏭️ SKIP | — | 번호 미사용 |
| EXP-042/043 | fixed-baseline dynamic-v1 재검증 | 2026-06-19 | ❌ 무효화 | — | §9.2 원칙 위반 → `archive/2026-06-19-fix123-prefix-reset/` 이동. dynamic-v2 기반으로 재설계 |
| EXP-044 | react oracle baseline (oracle off) | 2026-06-22 | ✅ 완료 | 56.7% (17/30) | 고정팀 dynamic-v2 oracle ablation baseline. 분석 보고서 없음(045~048이 인용) |
| EXP-045 | react oracle on (pre-fix) | 2026-06-22 | ✅ 완료 | 53.3% (16/30) | 동적 위력 무브 damage=0 버그(attacker 식별 결함) |
| EXP-046 | react oracle attacker fix | 2026-06-22 | ✅ 완료 | 43.3% (13/30) | damage 정확화→단기 damage 맹신으로 −13.4pp |
| EXP-047 | react oracle 전무브 통일 | 2026-06-23 | ✅ 완료 | 63.3% (19/30) | 혼합 척도 편향 해소, +6.6pp vs 044 |
| EXP-048 | react oracle N-roll 난수 분산 | 2026-06-23 | ✅ 완료 | 53.3% (16/30) | 정확도 한계 도달 → react/langGraph 구조 병목 확인 |
| EXP-049a | react-memory-d (턴 간 메모리) | 2026-06-24 | ✅ 완료 | 40.0% (12/30) | 매턴 brief 블로트 + my_plan 단기 재진술(역효과). ⚠️oracle 버그 하 |
| EXP-049b | react-strategy-node (B 노드) | 2026-06-24 | ✅ 완료 | 60.0% (18/30) | strategy 노드 clean-rebuild 종합. ⚠️oracle 버그 하 |
| EXP-049c | react-smogon-tool (방식1) | 2026-06-25 | ✅ 완료 | 60.0% (18/30) 재검 | overview 빈 결함 복구 후 재검. ⚠️oracle 버그 하 |
| EXP-050a | react-teampreview (풀 정보 + oracle 버그 수정) | 2026-06-26 | ✅ 완료 | **70.0% (21/30)** | 시리즈 최고. oracle 정상 후 첫 측정(pack/max_hp 버그 수정). `docs/analysis/exp-050a-react-glm51-analysis.md` |
| EXP-050b | react-own-role-injection (자기 팀 역할 매 턴 주입) | 2026-06-26 | ❌ 역효과(회수) | 53.3% (16/30) | 050a(70%) 대비 **−16.7pp**, paired net −5(신규승 4 / 역퇴행 9). 진단: per-mon 라벨 장황(tyranitar 역할 6개) → 매 턴 brief 블로트 + 역할 라벨 오용(049a "매턴 주입 역효과" 재현). **회수**(050c에서 teampreview matrix로 대체, `unknown_item` fix만 유지). |
| EXP-050c | react-lead-payoff-matrix (codex teampreview 구조화) | 2026-06-28 | ⚠️ 보류 | 60.0% (18/30) | 050a(70%) 대비 **−10pp**, paired net −3. matrix 자기모순(preserve mon rank1 추천 — `classify_lead_mode` worst-case vs ranking avg 충돌) + ability Unknown(105/105 own, weather setter 모르고 plan) 제약. parse failures 5=matrix 무관(턴 결정 위기 JSON→산문). **050e에서 preserve fix + ability 회수 위에서 재평가**. |
| EXP-050d | react-own-pack-recovery (ability/item/EV/nature/IV) | 2026-06-29 | ❌ 역효과(보류) | 50.0% (15/30) | 050a(70%) 대비 **−20pp**, net −6(역퇴행 9). ability 회수는 정상이나 **matrix와 충돌** — role 기반 `preserve`(88개, weather sweeper)가 ability 기반 weather 전략(Sand Rush/Swift Swim=핵심 lead)과 정면 충돌. matrix 제거(050e). |
| EXP-050e | react-ability-only-lead (matrix 제거) | 2026-06-29 | ✅ 완료(선발 마무리) | 63.3% (19/30) | 050d(50%) 대비 **+13.3pp**(matrix 제거 효과, paired net +4). 050a(70%) 대비 −6.7pp(net −2) — ability/EV 회수가 050a(ability Unknown·EV=0)보다 낮음(추정: weather setter lead 편향 tyranitar 13번 + oracle EV 회수 데미지 변화). **050a(70%) 시리즈 최고**. matrix·ability 충돌(050d −20pp)은 matrix 제거로 해소 입증. 선발 실험 마무리. |
| EXP-051 | react-plan-resilience (KO 감지→소프트 replan nudge) | 2026-06-30 | ⚠️ N=10 진행(본측정 필요) | **90.0% (9/10)** | plan resilience 첫 EXP. 내 active species 변화(KO) 감지→`PLAN DISRUPTED` 1턴 nudge. vs **050e paired net +3**(60%→90%, z=1.34), vs 050a net +1. ⚠️**결함**: detect가 KO뿐 아니라 **Volt Switch/pivot 자발 교체까지 오탭**→DISRUPTED 과발동(평균 ~40% 턴)→**my_plan 단기 재진술 퇴화**(050a 95.4% 실패 모드 재현). 승률 90%는 plan resilience 인과라기보다 oracle+teampreview+pivot 전술 지배 가능. 후속 실험 **(KO 전용 감지로 pivot 오탭 제거, 번호 자동 할당)**에서 오탭 제거 후 순수 효과 측정. `docs/analysis/exp-051-react-glm51-analysis.md` |
| EXP-052 | react-opp-alive-accurate (opp_alive 집계 정확화, 051 위 합성) | 2026-06-30 | ❌ 기각(합성+게이트 미달) | 60.0% (6/10) | opp_alive revealed-only 집계 버그 수정(teampreview 6명 ∪ revealed species 병합 헬퍼, fork additive). 단 **051(plan-resilience) 합성 상태**로 측정. vs 050e paired net **+0**, vs 050a **-2**, vs 051 **-3** → gate(8/10·net+1) 미달. 051 과발동(PLAN DISRUPTED 346/10배틀) 지배 하에 opp_alive 정확화가 역행; 합성 정합성 문제. **기각**, 후보는 052 제외 + KO-only(EXP-053). `docs/analysis/exp-052-react-glm51-analysis.md` |
| EXP-053 | react-plan-disruption-ko-only (실제 own-KO 전용 nudge, 052 제외) | 2026-06-30 | ❌ 기각(N=10 게이트 미달) | 60.0% (6/10) | 051 detect 과발동 수정 — species 변화만 → **직전 active `fainted` 확인**(pivot/U-turn/Volt Switch/일반/강제 switch nudge=0). 050e+051 기반, **052(opp_alive) 제외**. 단위테스트 46 passed. **PLAN DISRUPTED 346→123/10배틀(-64%, KO-only 정밀도 검증)**. 그러나 승률 6/10 — vs 050e paired net **+0**, vs 050a **-2**, vs 051 **-3** → gate(8/10·net+1) 미달. 시사: 051 겉보기 +3pp는 정확한 plan 갱신이 아닌 **과발동-유도 단기 plan 재작성(050a 실패 모드)**에서 왔을 가능성; KO-only(정확 감지)는 050e 대비 효과 0. plan-resilience 레버는 전이 안 됨. **기각**, 후보는 도구 정확성·결정 품질 레버로 전환. |
| EXP-054 | react-simulate-hp-context (simulate_turn oracle HP 맥락 보존) | 2026-07-01 | ❌ 기각(N=10 게이트 미달) | 50.0% (5/10) | 도구 정확성 레버. `battle_tools.py:766-771` oracle HP 보정 `100-pmed`(풀피 가정)→`hp_before*100-pmed`(현재 HP 절대 차감; damage_pct=MAX HP 기준 절대%). 053 net 0 유지 베이스(독립 메커니즘). smoke에서 **정확 동작 확인**(opp 0.27→1%, 0.15→0% KO, 거짓 생존 74%/85%/100% 제거). 그러나 승률 5/10 — vs 050a paired net **-3**(승→패 3만), vs 050e **-1**(z 0.00) → gate(8/10·net+1) 미달. **"정확성=승률" 반례** — 정확한 잔여 HP가 낙관적 공격 KO 유도를 약화(050a 거짓 생존이 유리했을 가능성) 또는 매턴 변동 신호로 과부하. 단독 도구 정확성은 역행; 결정 품질 구조(EXP-055 strategy_synthesis 교정)와 결합 필요. **기각**, 코드 회수 → 050e 순수 베이스에서 EXP-055. `docs/analysis/exp-054-react-glm51-analysis.md` |
| EXP-055 | react-synthesis-correction-frame (strategy_synthesis 교정 프레임) | 2026-07-01 | ❌ 기각(N=30 역행) | **56.7% (17/30)** | 결정 품질 레버. `react_agent.py` STRATEGY_SYSTEM_PROMPT `## Tool credibility`(oracle=정확/heuristic=추정/충돌 시 oracle 우선) + 헤더 ESTIMATES. screen N=10 **7/10**(vs 050e +1, "가장 유망")에서 N=30 확증 → **17/30 (56.7%)**, vs 050a paired net **-4**(승→패 8), vs 050e **-2**(z<1) 역행. **결정적 교훈: N=10 7/10은 노이즈** — §10.2 gate(8/10) 미달 후보를 N=30로 올린 실수; 30매치업에서 수렴 역행. N=10 gate는 N=30 역행 방지 안전장치 → **미달 후보 N=30 승격 금지**. 결정 품질 단독도 050a 천장 미돌파. **3후보(054/055/056) 전부 기각**, 코드 회수. `docs/analysis/exp-055-react-glm51-analysis.md` |
| EXP-056 | react-find-move-validate (_find_move 가짜 move 차단) | 2026-07-01 | ❌ 기각(smoke 진단·screen 생략) | (N=1 smoke) | 도구 정확성 레버. `battle_tools.py:_find_move` dex 부재 move id → `None`(기존 무조건 `Move()` 생성) + simulate_turn/calculate_damage/get_move_details None 가드→`"unknown move"` error. 050e 순수 베이스. 회귀 155 passed(dex 체크 valid/garbage 분류 정상). smoke 진단: **'unknown move' 차단 0회** — LLM 추정 opp move는 항상 dex에 존재 → 코드가 런타임에 발동 안 함 → screen 결과 050e 동급 예상 → **screen 생략(자원 절약), 진단 기각**. 한계: dex 부재 move만 차단, valid-but-wrong(다른 포켓몬 move)은 미해결(opp movepool 교차검증 필요, 더 무거움). 도구 정확성 세분화 — move 존재 검증은 실효 없음; HP 맥락(EXP-054)/priority가 실영역. **3후보 완결**, EXP-055 N=30 확증으로 집중. `docs/analysis/exp-056-react-glm51-analysis.md` |
| EXP-057 | damage-backend-compare (calc vs oracle 데미지 백엔드 비교) | 2026-07-02 | ✅ 측정완료(비승률 게이트) | (승률 metric 제외) | calc(`@smogon/calc`) vs Showdown oracle 비교. 제어 스위트 16케이스 + 실배틀 compare(N=10, 527레코드). type 일치율 100%/99.62%, 양쪽 백엔드 가용 100%. **★ oracle 43.6%(230/527) 0-데미지 반환**(`runMove` 체계적 실패, 신무브/신종족 아닌 범용 케이스); calc는 동일 payload 정상. calc가 정확도(동적무브 견고)+신뢰성(0-데미지 無)+편리성(dist 2.4M vs 101M=42×) 3축 우위 → **calc 기본 백엔드 전환(아래 메모)**. worker 변환 버그 3종(toMoveName/toSpeciesName) 수정. `docs/analysis/exp-057-react-glm51-analysis.md` |
| EXP-058 | react-weather-field-label (in-turn 날씨·지형 라벨 주입) | 2026-07-02 | ⏳ 진행(smoke 통과, 본측정 전) | (smoke만) | 가설 1 (B) "사실 접근성" 레버. `prompts.py` `_format_field_state` + `_WEATHER_LABEL`/`_TERRAIN_LABEL`(rules §8/§9 발췌) → `state_translate` `battle_prompt`에 매 턴 날씨/지형 한 줄 라벨 + 덮어쓰기 규칙. 단위·회귀 통과. **★ smoke 교훈: teampreview 게이트** — `--enable_llm_lead_selection` 누락 시 random 폴백 → `new_experiment.py` build_command가 react 계열에 lead+oracle+65536 기본 포함(위 메모). plan §1-5(`/root/.claude/plans/transient-frolicking-petal.md`). 본측정은 EXP-059(critic) 정합 후 권장(in-turn 라벨이 teampreview 올바른 출발 위에서 의미). |
| EXP-059 | react-preview-critic (teampreview 2차 LLM 모순 검증) | 2026-07-02 | ❌ screen 기각(6/10 게이트 미달) | **60.0% (6/10)** | 가설 1 연장 "범용 전략 판단" — 주입 한계(사용자 결정) → LLM 일반 지능. `langchain_player.py` teampreview 첫 LLM(team_order+my_plan) 후 critic LLM(`_PREVIEW_CRITIC_PROMPT`, 규칙 하드코딩 無 "조건부 능력 전제·역할 배치·필드 간 정합성")이 revised_team_order 반환. CLI `--critic_backend`(권장 stronger gemini-2.5-pro). **★ smoke 입증: 날씨 연계 팀(17696)에서 "Excadrill lead + Kingdra 2번" → critic가 setter/abuser 모순 3점 지적 → revised setter(Pelipper) 선행**(lead-selection-feedback 급 결함, 규칙 주입 無 범용). 그러나 N=10 screen **6/10**(§10.2.7 8/10 미달) + **critic consistent=False 9/10, revised 적용 9/10 — 과교정 의심**(거의 모든 order를 모순으로 판정; 일부 revised가 도움 無/해로울 가능성). §10.4 회수. 다음 후보: critic 신중화(consistent 임계/revised 경고only) 또는 EXP-060(thinking) 또는 EXP-058 본측정. plan §6. |
| EXP-060 | react-preview-thinking (teampreview thinking mode) | 2026-07-03 | ⚠️ N=30 90%게이트 미달(정성 성공·승률 050a 동점) | **70.0% (21/30)** | 가설 ② "범용 추론" 레버. `langchain_backend.py` `OllamaChatModel.think` 필드 + `_generate` `client.chat(think=self.think)`; `langchain_player.py` teampreview 호출에만 `chat_model.think=True` 토글(finally 복구, tool_agent/strategy는 off → 지연 폭발 회피). glm-5.1:cloud thinking 지원 선행 검증(날씨 규칙 정확 추론). **★ smoke 입증: thinking 10/10 일관 켜짐(debug print 15133자), my_plan이 setter 선행 전략 자기 수립**("Lead Pelipper set rain→Kingdra", "→Tyranitar set sand") — lead-selection-feedback 결함을 사실 주입·critic 없이 해결. N=10 screen 9/10(게이트 통과) → N=30 70% 수렴(N=10 노이즈, EXP-055 교훈 재현). **050a(70%)와 동점이나 050a는 showdown·EXP-060은 calc 기반 → calc 기반 첫 70%, 050e(63.3%) 대비 +6.7pp 추정**. 정성(N=30 28/30 setter 선행 plan)은 가설 ② 입증. §10 90% 목표엔 미달. 다음: thinking을 strategy_synthesis에도 확장(생성 품질), 또는 EXP-058(in-turn 라벨) 본측정·합성, 또는 calc paired baseline 확립. plan §6. `docs/analysis/exp-060-react-glm51-analysis.md` |
| EXP-061 | react-calc-baseline (calc 백엔드 baseline 측정) | 2026-07-03 | ✅ **baseline** | **66.7% (20/30)** | **calc 기반 react 기준점** → `fixed-baselines/react-calc-glm51` 승격. 병렬 worktree(parallel-experiments.md §4)에서 clean HEAD `7b037f2` 측정(코드변경 無, EXP-058/060 dirty 미포함). vs **050a(showdown 70%)** delta −3pp, paired net −1, **z=−0.30 비유의**. **0-damage 0.0%**(1502건, showdown 43.6% systematic 버그 해소)·−14.6% 빠름·−7% 저렴 → calc가 신뢰성·속도·비용 3축 우위, EXP-054/057 역설 노이즈 해소. 진단: showdown false-alive가 승률 무영향 → 결정은 휴리스틱/타입/스피드 의존. **EXP-060(calc+thinking 70%) − 본 baseline(66.7%) = thinking 순수 효과(+3.3pp)** 추정 자. |
| EXP-063 | react-no-tools-preinline (도구 루프 제거 + 데미지 pre-inline) | 2026-07-03 | ❌ screen 기각(7/10·net −1) | **7/10 (screen)** | 구조 ablation(해석 B). `--disable_tool_loop`: build_context가 데미지/matchup pre-inline → strategy_synthesis 직행. 단위 7 passed. **비용 절감 강력**: LLM 호출 −74%(20.7 vs 80)·시간 −55%(96s vs 242s)·prompt −83%. 그러나 **회귀**: vs calc baseline 동일 10매치업 8/10=80% 대비 7/10, paired net **−1**(z=−0.58). 원인 ① 산문 회귀(198개 비-JSON 응답, parse 실패 5/10) — `response_format=json_object`가 Ollama에서 **no-op**임을 발견, JSON 준수는 도구 호출 컨텍스트에 의존했는데 루프 제거로 상실. 원인 ② 가상 시뮬레이션(`simulate_turn`) 상실 → 근시안화. **결론: 도구 루프는 net 이익**(출력 정규화 + 가상 추론). no-loop 코드는 EXP-064에 재사용. 부수: `_log_preview` makedirs 사전존재 버그 fix. |
| EXP-064 | react-thinking-per-turn (no-loop + 매턴 thinking, 도구→thinking 대체 가설) | 2026-07-03 | ❌ screen 기각(3/6, 8/10 불가·중단) | **~50% (3/6 screen)** | EXP-063 계승. `--disable_tool_loop --enable_per_turn_thinking`: no-loop + strategy_synthesis 매턴 ollama thinking. 기준 `7b037f2`+think port(b11bf90)+**trace capture(문제01 fix)**. **★ 연구 산물 1(KEEPER)**: thinking trace 캡처(`response.message.thinking`→`response_metadata`→llm_log) — 139/139 100% 캡처, **순수 observability(동작변경 無), main 채택 권장**. trace가 진짜 가상 추론(속도/상성/damage range/OHKO/"if I stay in") → **② 해소 입증**. parse_fail 0 → **① 해소**. 그러나 **승률 ~50%(baseline 66.7% 대비 회귀)** + time 520s(2.1x baseline, 비용전제 반박) → 기각. **시사: "추론 품질 ≠ 결정 품질"** — thinking이 잘 추론해도 move로 전환 안 됨; 도구 루프 가치는 출력정규화+가상추론+구조적탐색의 복합(단순치환 불가). trace capture·think port는 향후 thinking 실험 관측 인프라로 가치. |
| EXP-066 | status-framing (no-loop+thinking + status/utility 무브 전략 라벨) | 2026-07-03 | ⚠️ screen 중단(2/4=50%, 8/10 불가) | **~50% (2/4 screen)** | EXP-064 베이스 + `_STATUS_STRATEGIC_LABEL`(78종) — 순수 status 무브 전용 섹션 + utility-데미지 무브(knockoff/rapidspin/u-turn)에 전략 태그 병기. NOTOOLS 프롬프트 status 전략 일급 격상. **★ 상태이상 전략사고 활성화 입증**: status/utility 무브 사용 **1.4%→14.4%(10×)**, Roar(필퇴) 0→2·Encore 견제 계획 수립(thinking "Roar out Iron Moth → Encore lock to prevent boosts"). EXP-064(데미지 편향·setup 방치)엔 불가능했던 견제 사고. 단 승률 ~50%(EXP-064 동일) — no-loop base 회귀(stateless retry·근시안)가 이점 상쇄. **결론: status-framing 자체 유효(KEEPER), 승률 전환은 표준 도구 루프 baseline 적용 시 측정 권장**. `_STATUS_STRATEGIC_LABEL`은 어느 경로에든 적용 가능한 순수 표현 개선. 분석 `docs/analysis/exp-066-status-framing-analysis.md`. |
| EXP-067 | strategy-loop (propose⇄checklist-critique, 도구루프→전략루프 대체) | 2026-07-06 | ⚠️ screen 중단(3/5=60%, 8/10 불가) | **~60% (3/5 screen)** | 도구 루프를 전략 숙고 루프(propose→critique 체크리스트→revise)로 대체. pre-compute+status라벨(63종). thinking 無·도구 無. **★ 비용 목표 달성**: ~108s/판=baseline(242s)의 **45%**(no-loop 계열 최快·EXP-064 520s의 1/5). parse_fail 0·propose 전략적(switch/pivot 비데미지). critique는 좋은 제안 승인(안전망). 단 승률 60%(baseline 66.7% 미달). **★ 결정적 패턴**: 도구 루프 제거/대체 4변형(EXP-063/064/066/067)이 **모두 baseline 미달**(~50-60%) — 비용·JSON·전략·status 행동변화는 달성했으나 **승률 일관 회귀**. 도구 루프의 "구조적 가상 탐색"(simulate_turn 반복)이 불가결. **결론: no-loop 교체는 dead end → 도구 루프 위에서 강화**(stateless retry fix·status 라벨 주입·도구 루프 후 critique·trace 캡처)가 정답. 분석 `archive/EXP-067-strategy-loop/README.md`. |
| EXP-068 | stateful-retry (strategy_synthesis retry에 전투상태 포함) | 2026-07-06 | smoke 통과; **EXP-069로 no-loop 효과 검증 → 폐기 권장** | **n/a (도구루프) / 치명적(no-loop)** | `react_agent.py` strategy_synthesis의 JSON retry가 `HumanMessage("Your JSON:")`만으로 전투 상태(user_content) 누락. fix: retry_messages에 `user_content` 포함. ~~KEEPER 선언했으나 EXP-069 검증으로 **철회**~~. 도구루프 baseline에선 무해(parse_fail 1/30, retry 거의 발생 無) but 효과 미미. **no-loop에선 치명적**(EXP-069: 70→20%, parse 5→220). 기전: Ollama `response_format` no-op 환경에서 긴 user_content가 산문 유도 → retry JSON 회복 실패. **조건부 부작용** → 순수 개선 아님, 이익<위험으로 **폐기 권장**. 코드 `backups/code_state/EXP-068-stateful-retry/stateful_retry.patch` (참고용 보존, 미채택). |
| EXP-069 | no-loop-retryfix (retry fix의 no-loop 효과 정량 검증) | 2026-07-06 | screen 완료(N=10) | **20% (2/10)** | **★ 검증 실험**: "retry fix가 no-loop를 가장 크게 개선할 것" 추정을 측정. 결과 **가설 정반대**: EXP-063 no-loop(7/10=70%, parse_fail 5) → +retry fix = **2/10=20%, parse_fail 220(44배)**. 기전: Ollama response_format no-op 환경에서 긴 user_content(전투상태)가 산문 유도 → retry JSON 회복 실패. 역설적("Your JSON:" 단독이 JSON에 유리). **두 결론 동시 도출**: (1) no-loop 회귀 원인 = retry 버그 **아님**(fix로 악화) → 도구루프 부재 자체, dead end 완전 확정; (2) EXP-068 retry fix KEEPER 철회 → 폐기. **교훈: "이론적 개선"은 반드시 정량 검증**. 사용자 검증 제안이 KEEPER 오선언 방지. 분석 `archive/EXP-069-no-loop-retryfix/README.md`. |
| EXP-070 | status-label-toolloop (`_STATUS_STRATEGIC_LABEL`을 도구루프 state_action_prompt에 주입) | 2026-07-06 | **full N=30 완료** | **70.0% (21/30)** | EXP-066 KEEPER(`_STATUS_STRATEGIC_LABEL` 78종)를 도구루프 baseline(7b037f2) 위에 얹어 순수 효과 측정. 헬퍼 `_labeled_move_choices`로 무브 리스트 빌드 4곳(state_translate/2/3 + get_avail_actions) 통일 적용 — **★ 디버깅**: 첫 시도(get_avail_actions만) 라벨 미표시 → 도구루프 실제 경로는 `sim.state_translate`(common.py:41)→prompts.state_translate(1579), get_avail_actions은 legacy. 헬퍼로 4경로 통일 후 knockoff[ITEM REMOVAL]·uturn[PIVOT] 라벨 표시 확인. **★ full N=30 결과: 21/30=70.0%** (baseline 20/30=66.7%, Δ=+3.3pp, **z=+0.28 비유의**). 게이트 24/30=80% **실패**. status/utility 사용 13.2%(93/705). 추세 수렴: 9/30=89%(노이즈/행운)→20/30=65%→30/30=70%. **결론: status 라벨은 승률 레버 아님**(초반 고승률은 노이즈). 단 **회귀 없음(70%≥66.7%) + 행동 개선 + 부작용 無 → KEEPER 확정**. retry fix(no-loop 치명적)와 정반대 — 어느 경로든 안전. main 채택 권장(순수 행동개선) but 90% 목표엔 기여 못 함. 분석 `docs/analysis/exp-070-status-label-toolloop-analysis.md` · `archive/EXP-070-status-label-toolloop/README.md`. |
| EXP-071 | bench-damage-attacker (damage 도구 source_species + 교체 비용 가드) | 2026-07-06 | ❌ N=30 기각(60%, net −2) | **18/30 (60.0%)** | 도구 정확성 레버. EXP-065 분석(도구 호출 15%가 벤치 move를 active로 왜곡 계산) 기반. `calculate_damage`/`get_move_details`에 `source_species`(벤치 attacker 지정), `analyze_matchup` 기존 `attacker_species` 활성화, `_find_player_pokemon` 헬퍼; `battle_state_mapper._determine_sides`를 객체 **identity 기반** 수정(종전 active 매칭이 벤치 attacker를 opponent p2로 오분류 → calc/oracle 양쪽 왜곡 치명 원인); `react_agent` `## When to Switch` 섹션 + Decision 5b + `switch_cost_note` 인라인 경고(가드). smoke ✅(source_species 28회·§11.4 viewer 렌더). screen **8/10 net 0**(가드 작동 입증: hard switch 배틀당 13.3→10.5 **−21%**) → 사용자 결정 N=30 확증 → **18/30 (60%) net −2 역행**. **가설 기각**: 벤치 데미지 노출이 교체 과유도, 가드 21% 감소에도 tempo/hazard 비용 못 상쇄 → baseline 66.7% 대비 −6.7pp. **"정보 정확성=승률" 3번째 반례**(EXP-054/056 계열) — 단독 도구 개선은 결정 품질로 전이 안 됨. 코드 회수(실험 변수 3파일); 인프라 fix(`response_metadata` None→{}, `SHOWDOWN_PORT` 포트 격리)는 KEEPER 유지. 분석 `archive/EXP-071-bench-damage-attacker/README.md`. |
| EXP-072 | status-bench-combo (EXP-070 status 라벨 + EXP-071 벤치 데미지/가드 **합성**) | 2026-07-07 | ⚠️ N=30 90%게이트 미달(80%) but **사상 최고·KEEPER** | **24/30 (80.0%)** | 합성 레버. EXP-070(78종 라벨, prompts.py) + EXP-071(`source_species` 벤치 데미지/가드, battle_tools 등) — 파일 무충돌. screen **6/10**(N=10 노이즈, net −3 vs EXP-070로 회귀 오독) → 사용자 결정 N=30 → **24/30=80% 역전**(EXP-055 교훈 역방향: N=10 과소평가). paired net: baseline **+4**·EXP-070 **+3**·EXP-071 **+6**. **★ 시너지 입증**: EXP-070 전체 category 라벨(데미지 외 utility 가치 인식)이 EXP-071 벤치 데미지의 교체 과유도를 **상쇄** → hard switch 최저(10.9/배틀) + 정확 벤치 정보 → 균형 결정(평균턴 15.3 최단). **정보 합성→결정 품질 전이 긍정 사례**(EXP-054/056/071 "정보=승률" 반례 3종의 정반대). calc 기반 dynamic-v2 **새 최고**(종전 EXP-070 70%). baseline +13.3pp = 시리즈 사상 최대 delta. 90% 게이트(27/30)엔 3pp 미달. **KEEPER(main 채택 권장)**. 다음: 90% 도달 레버(bloat 최적화·strategy_synthesis 교정). 인프라 fix 2개(`response_metadata`·`SHOWDOWN_PORT`) main 필수. 분석 `archive/EXP-072-status-bench-combo/README.md`. |
| EXP-073 | phaseb-memory-readonly (AgenticSTS bounded L4/L5 + offline L4 extraction) | 2026-07-08 | ✅ 인프라 통과 · ⚠️ promotion 보류 | **read_only 22/30 (73.3%) vs off 24/30 (80.0%)** | 동일 dynamic-v2 30 pairing·`--seed 42`의 paired 비교. read_only−off **−6.7pp**, discordant 4승/6패, exact McNemar p≈0.754(비유의). snapshot 578/578, failopen 0, oracle leak 0, 추출 30·quarantine 0, eval pairing 30/30 제외, 재추출 byte-identical. **Phase B 인프라는 입증됐지만 memory 승률 이점은 미입증** → 기본 off 유지, Phase C/D 금지. `--seed`는 Python/NumPy만 고정하고 Ollama sampling은 고정하지 않으므로, EXP-074는 이를 명시한 application RNG seed {42, 7, 99}의 fresh paired replicate 3개로 확증. 산물 `.temp/experiments/active/EXP-073-phaseb-memory-readonly/`; 코드 상태 `1066ddf`+보존 patch(현재 runtime과 동일), 백업 `backups/code_state/EXP-073-phaseb-memory-readonly/`. |
| EXP-074 | memory-ab-replication (frozen L4/L5 off/read_only 3-block 확증) | 2026-07-13~14 | ⛔ **retry budget 소진·중단** | 유효 rep-01 **22/30 vs 22/30, net 0, p=1.0** | 자율 실행 N=1 smoke + N=30 7 runs = **211 battles, 약 19.9h**. rep-01 off 22/30, read_only 유효 attempt 22/30(첫 attempt preview fallback 1로 제외), discordant 5/5. rep-02 read_only 21/30은 유효했으나 off 초기+2 retry가 모두 preview `parse_fail_fallback` hard-zero gate 실패(각 fallback 2/1/2; wins 21/24/22) → 매뉴얼상 중단, rep-03 미실행, 3-block CI 미산출. 총 210 N=30 preview에서 empty response 6건(2.9%), 나머지 graph/retrieval/telemetry/team/tie hard error 0. **memory 이점 미입증·default-off·Phase C/D 금지**. 다음은 memory 재추출이 아니라 empty preview response bounded retry를 별도 EXP-075로 검증. 실행 분석 `docs/analysis/exp-074-memory-ab-replication-analysis.md`; 설계 피드백 `docs/analysis/exp-074-memory-ab-replication-feedback.md`; 산물 `archive/EXP-074-memory-ab-replication/`; 코드 백업 `backups/code_state/EXP-074-memory-ab-replication/`. |
| EXP-075 | ollama-cloud-preview-empty-retry (preview reliability 인프라) | 2026-07-14 | 🛠️ **구현·offline 검증 완료, live gate 미실행** | empty preview 시 추가 최대 3회 + Cloud capacity-one hold | LangChain·legacy/VGC의 모든 Ollama Cloud SDK 호출을 동일 POSIX `flock` 기반 프로세스 간 capacity-one semaphore로 직렬화한다. preview에서 `None`/empty/whitespace final content가 오면 동일 system/user/options로 추가 최대 3회 재요청하고, 1/2/4초 backoff를 포함한 전체 시퀀스 동안 하나의 outer lease를 유지한다. 기본 lock wait/request timeout은 각각 3600/600초이며 env로 조절한다. nonempty malformed·tool-call empty content·첫 호출 exception은 재시도하지 않는다. 기존 4개 retry field를 유지하면서 attempt/empty/exhausted/backoff 및 gate wait/hold/timeout 텔레메트리를 preview JSONL·battle result·summary에 확장하고, 모든 시도 token을 정확히 한 번 합산한다. 관련 회귀 **163 passed**. 이미 실행 중인 구버전 프로세스·외부 Ollama CLI는 재시작/동일 lock wrapper 전에는 cooperative gate에 참여하지 않는다. N=1/N=10 live reliability gate 전에는 EXP-074를 재해석하지 않으며 memory default-off·Phase C/D 금지를 유지한다. |

> **2026-07-02 기본 데미지 백엔드 전환 (EXP-057 근거)**: `showdown`→**`damagecalc`**(`@smogon/calc`) 기본. `--enable_showdown_oracle` 게이트는 **유지**(이름은 showdown 이지만 의미 = damage backend 활성화; calc 도 같은 게이트). `oracle_backend.DEFAULT_BACKEND="damagecalc"`, CLI `--oracle_backend` 기본값 동일. **050a(showdown) 재현은 `--oracle_backend showdown` 명시**. **★ calc 기반 react baseline 확립 (EXP-061, 2026-07-03)**: `fixed-baselines/react-calc-glm51` = 66.7% (20/30). calc 기반 새 ablation 은 본 baseline 대비 delta 로 평가(050a 대비 단순 비교는 백엔드 차이 섞임). calc vs showdown = z=−0.30 비유의(동일 승률) + calc 가 0-damage 0%(showdown 43.6% 해소)·−14.6% 빠름 → calc 가 올바른 기본. compare/showdown 워커는 빌드 유지 → 명시적 선택 시 즉시 사용.

> **2026-07-02 react 기본 옵션 정리 (EXP-058 smoke 교훈)**: react / dynamic-v2 실험은 `--enable_llm_lead_selection`(teampreview lead 분석) + `--enable_showdown_oracle`(calc) + `--max_tokens 65536` 셋을 **기본**. `--enable_llm_lead_selection` 누락 시 `langchain_player.py:218-219` 게이트가 `random_teampreview`로 폴백 → `predict_opp_leads`/`gather_preview_strategy`/`_render_preview_analysis`/BattleMemory seed(`my_plan`/`opp_win_condition`) 전부 skip (EXP-058 첫 smoke에서 발견 — preview 산물 grep 0건, tool log turn 1부터). `scripts/exp/new_experiment.py` 의 `build_command` 가 react 계열(`local_1v1_langchain.py`)에 이 셋을 기본 포함하도록 수정 → 향후 scaffold 자동 적용. 050a~055 dynamic-v2 실험은 모두 동일 manifest sha256 `564353a6` + lead/oracle/65536(battle_log JSON `config` 로 2차 검증 가능).

---

## 6. 핵심 코드 위치

| 위치 | 역할 |
|------|------|
| [pokechamp/prompts.py](pokechamp/prompts.py) L1054-1076 | 시스템 프롬프트 (Active/Fainted 두 분기) |
| [pokechamp/prompts.py](pokechamp/prompts.py) `_apply_dynamic_calcs_to_move` L170-256 | 동적 무브 증강 (flags/calcs/oracle) |
| [pokechamp/llm_player.py](pokechamp/llm_player.py) L429-490 | 프롬프트 조합 (system + state + state_action + constraint) |
| [pokechamp/minimax_optimizer.py](pokechamp/minimax_optimizer.py) | Minimax tree search |
| [poke_env/player/local_simulation.py](poke_env/player/local_simulation.py) | `LocalSim` 턴 시뮬레이션 |
| [poke_env/player/baselines.py](poke_env/player/baselines.py) | `AbyssalPlayer` 등 휴리스틱 baseline |
| [bayesian/pokemon_predictor.py](bayesian/pokemon_predictor.py) | 베이지안 예측 프로덕션 인터페이스 |

---

## 7. Baseline 백업 ★

> `baselines/` 3종은 `.temp/` (gitignore)에만 존재해 디스크 장애 시 **복구 불가**. 이를
> git-tracked blob 으로 보존해 `git clone` 한 번에 복원 가능하게 한다.

- **도구**: [`scripts/backup/backup_baselines.py`](scripts/backup/backup_baselines.py) — `backup` / `verify` / `restore` 서브커맨드. stdlib only.
- **산물**: [`backups/baselines/`](backups/baselines/) — `baselines-full-vN.tar.zst` (전체 162파일, ~2.97MB zstd) + `.sha256manifest.json` (파일별 sha256). `RESTORE.md` 참조.
- **왜 tar.zst**: `.gitignore` 가 `*.html`·`*.jsonl` 을 전역 무시 → blob 으로 우회. 매니페스트는 `.json` (`.jsonl` 은 ignore됨).
- **내구성 = push ★**: blob 가 로컬 `.git` (`.temp/` 와 동일 디스크) 에 있으므로, **`git push` 해야만** GitHub 원격에 복제본이 생겨 디스크 장애에서 살아남음. commit 후 반드시 push + 원격 확인(`git cat-file -s`, RESTORE.md 검증 D).
- **canonical vs snapshot**: `.temp/experiments/baselines/` 가 canonical live copy, `backups/baselines/` 는 recovery-only snapshot (편집 금지).
- **범위**: 현재 baseline 3종만. `active/`·`archive/` 백업은 별도 결정 (archive는 `experiment_*.json` 이 없어 별도 접근 필요).
- **갱신**: `BASELINE_NAMES` 에 baseline 추가 후 `backup` 재실행 → 새 버전 blob. 상세는 [`backups/baselines/RESTORE.md`](backups/baselines/RESTORE.md).
- **코드 상태 한계 ★**: baseline 3종은 2026-06-12 에 **더티(커밋 전) 작업트리**에서 실행됐다. 당시 `experiment_*.json` 의 `meta` 로깅 코드는 커밋되지 않은 채 이후 덮어쓰기돼 **코드 상태가 영영 소실** 됐다. 따라서 baseline의 *정확한 코드 커밋을 역추론하거나 태그로 고정하는 것은 불가능*. baseline은 **데이터**(JSON·replay·로그) 만 공식이며, 코드 비교 기준은 JSON `config`(파라미터) 한정. 상세 한계는 [§8.5](#85-baseline-코드-상태-한계-선언).

---

## 8. 실험 코드·파라미터 변경 자동 추적

> [§0-6](#0-agent-행동-규칙-read-first) 수동 기록(commit 해시를 README에 적으라)은
> 준수율 0%로 실패했다. 대신 배틀 스크립트가 JSON `meta` 블록에 **자동** 으로 기록한다.
> §7 백업과 동일 철학("수동 규칙은 실패 → 자동화로 마찰 제거, 결론은 git에").

### 8.1 자동 meta 기록 ★

배틀 스크립트(`scripts/battles/local_1v1.py`, `local_1v1_langchain.py`)가 각 실험
`experiment_*.json` 최상위에 `meta` 블록을 자동 추가한다. 공통 헬퍼:
[`scripts/battles/_experiment_meta.py`](scripts/battles/_experiment_meta.py) (stdlib only,
git 호출 전부 예외 방어 — git 없는 환경에서도 배틀은 죽지 않음).

| 필드 | 의미 |
|------|------|
| `git_commit` / `git_commit_short` | 실험 실행 시점 HEAD 커밋 |
| `git_branch` | 브랜치명 |
| `git_dirty` | 작업트리 더티(커밋 전 변경) 여부 |
| `git_dirty_files` | 변경된 파일 목록 (tracked 수정 + untracked 신규) |
| `git_dirty_stat` | `git diff HEAD --stat` 요약 줄 (tracked 수정만) |
| `git_error` | git 호출 실패/비-repo 시 메시지 (정상 `null`) |
| `dirty_patch_file` | 더티 diff patch 파일명 (log_dir 내; clean tree면 `null`) |
| `argv` | `sys.argv` 전체 = 실행 명령 100% 재현 |
| `python_version`, `repo_root` | 실행 환경 |

구 baseline JSON(`meta` 없음)과 호환 — 분석 스크립트는 `.get("meta", {})` 로 읽는다.

### 8.2 더티 코드 보존 ★

실험은 보통 코드 수정 후 커밋 전(더티 트리)에 돈다. 더티 diff는 log_dir에 patch로
남지만 `.temp/` 전체가 gitignore라 **push 하면 소실**. 배틀 후 보존:

```sh
uv run python scripts/exp/preserve_code_state.py EXP-NNN-name
#   → backups/code_state/EXP-NNN-name/ 에 patch + meta.json 복사 (tracked, .temp/ 바깥)
git add backups/code_state/ && git commit -m "exp: preserve code state [EXP-NNN]" && git push
```

`backups/code_state/` 는 `.temp/` 바깥이라 tracked. push = 오프디스크 내구성
([§7](#7-baseline-백업-) RESTORE.md 검증 D 와 동일 원칙).

- **untracked 새 파일**은 `git diff HEAD` patch 에 내용이 없으므로, preserve 가
  `backups/code_state/EXP-NNN/untracked/` 로 파일을 직접 복사해 보존한다.
- **clean tree**(코드를 이미 커밋한 뒤 배틀)는 더티 patch 가 없다. preserve 가 그
  커밋이 origin 에 도달했는지(`git branch -r --contains`) 확인하고 미push 면 경고한다
  (커밋만 있고 push 안 하면 디스크 장애에 소실).

### 8.3 실험 시작 도우미

```sh
uv run python scripts/exp/new_experiment.py --name {kebab-name} --baseline {io|react|minimax}
```

다음 EXP 번호 자동 할당(`active/`+`archive/`+§5 이력표 스캔) → 디렉토리 + README(§4
템플릿) 생성 + baseline 맞춤 실행 명령 안내 + 더티 경고. §0-2(번호 확인)·§0-7(로그
분리) 자동 준수.

### 8.4 "변경 1개 원칙" 자동 검증 (§0-4)

```sh
uv run python scripts/exp/verify_single_change.py EXP-NNN-name --baseline {io|react|minimax}
```

실험 `config` 와 baseline `config` 비교 → **파라미터 diff 수 + 코드 파일 수 = 총 변경**.
1 이면 ✅ PASS, 아니면 ❌ FAIL + 변경 내역. 도구 자체(`scripts/exp/`,
`_experiment_meta.py`) 변경은 노이즈로 자동 제외.

### 8.5 Baseline 코드 상태 한계 선언 ★

baseline 3종의 정확한 **코드 커밋은 소실** 됐다 (§7 "코드 상태 한계" 참조). 따라서:
- baseline 코드 상태를 재현하거나 태그로 고정하는 것은 **불가능**.
- §8.4 코드 변경 검증은 "실험 시점 더티 파일" 기준이지, baseline 코드와의 직접 diff가 아님.
- 파라미터 diff 는 baseline JSON `config`(canonical) 와 정확히 비교.
- **§8 자동 추적은 본 시스템 도입 이후 신규 실험부터 유효**. 이전 실험(archive)은 `meta`가 없어 코드 변경 검증 불가.

### 8.6 예시 walkthrough

> 한 사이클(`new_experiment` → 배틀 → `preserve` → `verify`)을 구체적 예시로.
> 시나리오: minimax baseline(80%)에서 시스템 프롬프트에 "상대 어빌리티 추론"
> 범용 지침 1줄을 추가하는 ablation (§0-1 범용 원칙, abyssal 특화 아님).

| # | 액션 | 산출물 / 결과 | 누가 |
|---|------|---------------|------|
| 1 | `new_experiment.py --name infer-ability-prompt --baseline minimax` | `EXP-034` 자동 할당 · dir/README + 실행 명령 안내 | 도구 |
| 2 | `prompts.py` 시스템 프롬프트 1줄 추가 (커밋 X) | 작업트리 더티 | 도구(수정) |
| 2b | **smoke test** — 안내된 smoke 명령(`--N 1`) 실행 | 회귀·충돌·brief 출력 확인. 이상 시 코드 수정 후 재-smoke; 정상이면 ③으로 | **사용자** (§0-9) |
| 3 | 안내 명령으로 **본 배틀 실행**(`--N 30`) | `experiment_*.json`에 `meta`(`git_commit`, `git_dirty:true`, `git_dirty_files:["prompts.py"]`, `argv`…) 자동 기록 + `log_dir/*_dirty.patch`(gitignored) | **사용자** (§0-8) |
| 4 | `preserve_code_state.py EXP-034-infer-ability-prompt` | `backups/code_state/EXP-034-…/` ← patch(tracked) + `meta.json` | 도구 |
| 5 | `git add … && commit && git push origin main` | GitHub 도달 = 오프디스크 내구성 | 커밋(도구)/push(사용자) |
| 6 | `verify_single_change.py EXP-034 --baseline minimax` | 파라미터 0 + 코드 1 = **PASS** (§0-4). `temperature`까지 바꿨으면 2 → FAIL | 도구 |
| 7 | `ANALYSIS_MANUAL.md` → `docs/analysis/exp-034-minimax-glm51-analysis.md` | 분석 보고서 + README 결과 | 도구 |
| 8 | `active/` → `archive/`, §5 한 줄 추가 | 이력 갱신 | 도구 |

**변형 케이스**:
- **untracked 새 파일**(예: `ability_inference.py`) 추가 시 — patch는 기존 파일만 담지만 `preserve`가 untracked를 식별해 `backups/…/untracked/`로 직접 복사 (§8.2).
- **clean tree**(코드 커밋 후 배틀) — `preserve`가 그 커밋의 origin 도달을 `git branch -r --contains`로 검사, 미push면 경고 (§8.2).

**예전 vs 지금**: 예전엔 단계 3의 `meta`가 없어 "이 승률이 어느 코드에서 나왔나"를 재현 불가(README 해시 수동 기록, 준수율 0%). 지금은 ③에서 `meta` 자동 + ④⑤에서 patch 오프디스크 → 디스크 장애 후에도 `git clone` + patch 적용으로 코드 상태 100% 복원.

---

## 9. 고정 팀 모드 (ablation 격리)

> [§0-5](#0-agent-행동-규칙-read-first) 재현성 규칙의 실행 체계. 상세 설계는
> [`docs/architecture/fixed-team-mode.md`](docs/architecture/fixed-team-mode.md).

### 9.1 배경: 왜 `--seed`만으로는 부족한가

`--seed 42`는 프로세스 시작 시 전역 RNG를 **한 번만** 초기화한다. 매 배틀마다
`TeamSet.yield_team()`이 `random.choice`로 팀을 뽑아 전역 RNG를 소비하고, 배틀
진행 중에도 `random.shuffle`/`random.random`/`np.random.randint`가 가변 개수로
난수를 소비한다. 결과: **첫 배틀만 재현되고 2번째부터는 직전 배틀의 턴 수·LLM
응답에 따라 팀이 달라진다.** 같은 seed여도 ablation 간 매치업이 달라져 승률 변화의
인과(코드 변경 vs 팀 구성)를 분리할 수 없다.

### 9.2 해결: 고정 팀 모드

`--team_mode fixed --team_manifest <path>` 로 **미리 선별된 팀 매치업 N개**를
manifest에서 인덱스로 결정적 로드한다(player+opponent 양쪽). `random.choice`를
쓰지 않으므로 전역 RNG에 영향을 주지 않고, 매 배틀마다 같은 팀 쌍이 주입된다.
→ **ablation 간 동일 매치업 → 승률 변화 = 코드 변경 효과.**

manifest(`fixed-baselines/manifests/v1.json`, 공통 세트):

- player: metamon `competitive`(16팀) modulo 순환
- opponent: metamon `modern_replays`(25192팀)에서 30개 균등 간격 유일 추출
- → 30판 매치업 쌍 모두 유일 (player 팀은 반복되나 opponent가 매번 달라 다른 배틀)

맞춤 세트(stall matchup 등 검증 목적)는 동일 스키마 + `custom_purpose` 로 별도 manifest 작성 가능.

**manifest 구성 원칙 — player=실험변수, opponent=통제 ★**

고정 팀 manifest의 player/opponent 풀 선별 원칙. **실험 변경점(fix 대상 메커니즘)은
player 풀에만 반영하고, opponent 풀은 neutral 통제로 둔다.**

1. **player 풀 = 실험 변수 (변경점 반영).** 측정 대상 fix의 메커니즘을 player가
   *보유 + 실사용 가능*한 팀으로 큐레이션. 단 **보유≠실사용**: 팀이 메커니즘을
   가져도 LLM이 의사결정에 안 쓰면 신호 0 (tera는 react/io에서 발동 0%, minimax에서만
   30%). 대상 algo의 유효 채널을 고려해 설계하고, 배틀 로그(`|-terastallize` 등)로
   실사용 빈도를 사후 검증.
2. **opponent 풀 = neutral 통제 (변경점 미반영) ★핵심.** opponent는 fix 대상 기준으로
   선별하지 않는다. 일관된 neutral 메타 풀(표준 상위 또는 균등 랜덤). opponent
   (abyssal, 휴리스틱) 자체의 dynamic은 player agent의 sim dynamic resolve를 직접
   촉발하지 않고, opponent 공격의 dynamic 처리가 player 수비 의사결정에 노이즈만 더한다.
   player/opponent를 같은 기준으로 선별하면 공격 신호가 섞여 fix 한계 효과의 인과
   해석이 불가능하다. → **opponent 풀은 player와 다른(neutral) 기준이어야 한다.**
3. **그룹 내 ablation은 동일 manifest.** 한 fix 그룹의 baseline(처리 포함) vs
   ablation(제거)은 같은 player 풀 + 같은 opponent 풀 + 같은 seed, 코드만 변경 →
   순수 fix 한계 효과(`baseline − ablation = fix 기여`). 단, fix 그룹마다 player 풀은
   달라도 되나(동적 타입 그룹 ≠ tera 그룹), **opponent 풀은 모든 그룹에서 동일 neutral
   풀** 권장.
4. **재현성 + disjoint.** `FixedTeamProvider`(전역 RNG 비소비) 결정론적 로드,
   player/opponent 풀 중복 방지.

> **⚠️ 위반 사례(deprecated, 아카이빙됨): `manifests/dynamic-v1.json`.** 기존
> [`select_dynamic_teams.py`](scripts/exp/select_dynamic_teams.py) 는 player=rank1-30 ·
> opponent=rank31-60 으로 *같은 dynamic score 기준* disjoint 선별 → **원칙 2 위반**
> (opponent도 fix 대상 메커니즘으로 큐레이션됨). 게다가 react/io는 tera 발동 0%라
> fix3 tera 신호가 무의미했음. 이 manifest와 fix1/2/3 기반 fixed-baseline·EXP-042·043은
> `archive/2026-06-19-fix123-prefix-reset/` 으로 이동됨. 스크립트는 player 풀만 fix 대상
> 기준으로 선별하고 opponent는 neutral 풀에서 추출하도록 재설계 필요(후속).

### 9.3 워크플로우

**0. 고정 팀 baseline 1회 측정**(각 algo, 사용자 실행 — §0-8):

```sh
OLLAMA_API_KEY= uv run python scripts/battles/local_1v1_langchain.py \
  --player_name pokechamp --player_prompt_algo minimax \
  --player_backend ollama/glm-5.1:cloud --opponent_name abyssal \
  --N 30 --battle_format gen9ou --temperature 0.3 --seed 42 \
  --team_mode fixed \
  --team_manifest .temp/experiments/fixed-baselines/manifests/v1.json \
  --log_dir .temp/experiments/fixed-baselines/minimax-glm51/battle_log
# (react/langchain, io/local_1v1 도 동일 — algo·script·log_dir 만 교체;
#  모두 OLLAMA_API_KEY= 빈 prefix 필수 — 로컬 11434 라우팅, §3 사전조건)
```

**1. ablation 시작**:

```sh
uv run python scripts/exp/new_experiment.py --name <change> --team_mode fixed
# → active/EXP-NNN/ 스캐폴드 + --team_mode fixed 안내 명령
# (맞춤 세트면 --team_manifest <custom.json> 추가)
```

**2. 코드 1개 변경 → 3. 안내 명령으로 배틀(사용자) → 4. 검증**:

```sh
uv run python scripts/exp/verify_single_change.py EXP-NNN --baseline minimax --zone fixed-baselines
# 같은 manifest → team_manifest_hash 값 동일 → 팀 키 변경 0 + 코드 1 = PASS (§0-4)
```

**5. 분석**: `ANALYSIS_MANUAL.md` 절차 + `template.md` "0. 실험 조건"(팀 모드·manifest hash).

### 9.4 verify 정합성 (§0-4 "변경 1개 원칙")

`verify_single_change.py` 의 `config_diff` 는 **양쪽 공통 키만 값 비교**한다.
`team_manifest_hash` 는 IGNORE 가 아니므로:

| 비교 (fixed-baseline → ablation) | manifest | 코드 | 결과 |
|---|---|---|---|
| **같은 manifest** (일반적) | same | 1파일 | 팀 키 0 + 코드 1 = **1 → PASS** |
| 다른 manifest (맞춤 세트) | diff | 0파일 | hash diff 1 = **1 → PASS** (manifest 자체가 ablation) |
| 다른 manifest + 코드 | diff | 1파일 | **2 → FAIL** (의도) |

`--zone fixed-baselines` 로 fixed-baseline config 를 비교 기준으로 지정. (지정
안 하면 랜덤 `baselines/` 기준이 되는데, 이때 `team_*` 키가 스키마 차이로 제외돼
여전히 PASS 이긴 하나, 의미상 fixed-baseline 비교가 정확.)

### 9.5 한계 ★

- **LLM 응답 비결정성**(temp 0.3): 팀을 고정해도 동일 ablation 2회 실행이 완전히
  일치하지는 않는다. 고정 팀 모드가 보장하는 것은 **ablation 간 매치업 공정성**이지,
  실행 간 완전 재현이 아니다. 분석은 N판 평균 ± 표준편차로.
- **competitive 풀 16개 vs N=30**: player 팀 modulo 순환 (opponent 30개 유일이
  매치업 유일성을 보장). 매치업 다양성을 더 원하면 N=16 또는 player 풀 확장 검토.
- **archive(EXP-001~038)와의 단절**: 과거는 랜덤 팀. `baselines/`(랜덤)는 과거
  archive 비교 기준, `fixed-baselines/`(고정)는 신규 비교 기준 — 두 체계 병존.
  중요 결론은 고정 팀 모드로 재검증(신규 EXP 번호) 가능.
- manifest(`fixed-baselines/manifests/`)는 git 추적 권장 — 재현성은 hash 로 검증.

### 9.6 EXP-035~038 재검증 ablation (dynamic-resolve 매치업)

시리즈 종합("fix1만 전이, fix2 역효과, fix3 무효")은 랜덤풀 dynamic resolve 빈도 부족(tera 0.7%)으로 fix2/fix3 효과가 애초에 측정 불가했기 때문이다. 고정 팀 dynamic baseline(§9.2 `dynamic-v1`, 동적 무브 밀집)에서 **leave-one-out 제거 ablation**으로 각 fix의 한계 효과를 재검증한다. 상세 절차·revert 지침: [`docs/analysis/ablation-guide-exp035-038-revalidation.md`](docs/analysis/ablation-guide-exp035-038-revalidation.md).

| 상태 | 제거 fix | EXP | 기대 |
|------|----------|-----|------|
| ❌ 무효화 | −fix3 (tera/ivycudgel) | EXP-042 | §9.2 원칙 위반(dynamic-v1 manifest) → `archive/2026-06-19-fix123-prefix-reset/` 이동. dynamic-v2 기반으로 재설계 필요 |
| 예정 | −fix2 (protect/item) | (순번 자동 할당) | 역효과(−13.3pp) dynamic 재평가 |
| 예정 | −fix1 (priority/protosynthesis) | (순번 자동 할당) | 최대 전이 예상 (매 턴 영향) |

> EXP 번호는 `new_experiment.py` 가 자동 할당(§0-2). 위 표의 예정 번호를 고정 문자로 적으면 scan 이 선점하므로, 예정 행은 번호 없이 표기한다.

---

## 10. 자율 실험 파이프라인 (gate 기반 폐쇄 루프)

> 사용자가 자율 실험을 **goal/권한으로 명시적 부여**할 때 적용 (§0-8 자율 모드).
> 로그 분석 → 가설 → 코드 수정 → 테스트 → battle 실행 → 결과 분석 → 후속 실험을
> 에이전트가 폐쇄 루프로 수행하며, **배틀을 직접 실행**한다. EXP-052/053(2026-06-30)에서
> 정립. 목표: 고정 매치업에서 abyssal 상대 N=30 **승률 90% (27/30)** 이상 — 단,
> abyssal 구현 허점 직접 공략이 아닌 **범용 gen9ou 전략 개선**만 허용 (§0-1).

### 10.1 공통 실험 조건 (fixed-team ablation)
- 알고리즘: **react** · 백엔드: `ollama/glm-5.1:cloud` (로컬 Ollama daemon `127.0.0.1:11434` 서빙, **`OLLAMA_API_KEY=` 빈 prefix 필수** — §3 사전조건 참조) · 상대: **abyssal**
- `gen9ou` · `--temperature 0.3` · `--seed 42` · `--max_tokens 65536`
- 팀 모드: **fixed** · manifest: `.temp/experiments/fixed-baselines/manifests/dynamic-v2.json` (sha256 `564353a6`, 050 시리즈 동일 30 매치업 → paired 비교)
- Showdown oracle on (`--enable_showdown_oracle`) · LLM lead selection on (`--enable_llm_lead_selection`)
- 한 실험당 **하나의 기능적 메커니즘**만 변경 (§0-4). 번호는 `scripts/exp/new_experiment.py` 자동 할당.

### 10.2 후보별 게이트 (smoke → screen → N=30)
각 후보는 아래 순서를 지킨다.
1. **컨텍스트 복원**: 관련 문서·`git status`/`diff`/history·직전 EXP 로그를 source of truth로.
2. **코드 상태 보존**: `preserve_code_state.py`로 직전/합성 상태 백업 (`backups/code_state/`).
3. **paired 분석**: baseline(동일 매치업) 대비 승패 전환·토큰·도구 호출·신호 정밀도 비교 (`exp_analysis/ANALYSIS_MANUAL.md` 절차).
4. **단위·회귀 테스트** 작성·실행 (`pytest tests/`).
5. **port 8000 확인**: 서버 없을 때만 Showdown 시작. 중복 프로세스 금지.
6. **N=1 smoke** (`battle_log/_smoke/`): 아래를 **모두** 충족해야 screen 진행.
   - battle 정상 종료 · JSON/tool 치명 오류 없음 · 변경 신호가 의도한 이벤트에서만 발생
   - oracle·teampreview·memory 정상 · prompt↔tool 정보 충돌 없음
7. **N=10 screen** (`battle_log/`): 아래를 **모두** 충족해야 N=30 승격.
   - **8/10 이상** · baseline 동일 10 매치업 대비 **paired net win +1 이상**
   - correctness regression·과발동 없음 · 심각 tool error/parse failure/prompt bloat 없음
8. **N=30 본측정**: N=10 로그를 `_screen/`으로 보존 후 **깨끗한 `battle_log/`**에서 실행.
   - **27/30 (90%) 이상** = 성공.

### 10.3 battle 실행 세부
- background(PTY)로 실행, **60초 이내 간격**으로 상태(html 수·`run*.log` tail) 확인.
- **중복 프로세스 금지** (실행 전 `pgrep -af local_1v1`). 일시적 실패는 원인 확인 후 **최대 2회 재시도**, 부분 실행을 정상 결과로 집계하지 않는다.

### 10.4 후보 반복 · 정리
- screen/N=30 실패 시 README·분석에 근거 기록 → **reversible local commit으로 회수** → 다음 후보.
- 후속 후보: 로그에서 확인된 **범용 P0**에서 선택. (EXP-052/053 학습: 메모리/plan 레버는 050a(70%) 천장 → 다음은 **도구 정확성·결정 품질** 레버 — simulate_turn 정확화 / opp stats 추정 / strategy_synthesis 교정 구조. [`react-architecture-redesign.md`](docs/architecture/react-architecture-redesign.md) 참조.)
- **최대 3개 후보** 중 가장 유망 1개만 N=30 확증. 모두 gate 미달 또는 N=30이 90% 미달이면 **추가 실험 없이 결과·다음 권고 보고**.
- 각 EXP 후(성공·기각 무관): `preserve_code_state` · `verify_single_change.py`(한계 기록) · README 결과·분석 갱신 · `docs/analysis/exp-NNN-{algo}-{model}-analysis.md` 보고서 · **§5 인덱스 갱신** · `active/`→`archive/` 이동 · **EXP-ID scoped local commit** (push 금지).
- **보호 규칙**: 기존 dirty worktree·사용자 변경 보존, 실험 무관 파일(`AGENTS.md` 등) 커밋 제외, `git reset --hard`/`git checkout -- <file>`·vendored `pokemon-showdown/` 수정·비밀값 출력·sub-agent 사용 금지, public CLI·battle-log 하위 호환성 유지.

### 10.5 실험 결과 정리 (각 EXP 공통 보고 항목)
EXP별 변경 · N=1/N=10/N=30 결과 · paired 변화 · 채택/기각 근거 · 로컬 commit 목록 ·
남은 dirty 파일 · 90% 달성 여부 · 다음 권고. (최종 보고 템플릿은 [`exp_analysis/template.md`](exp_analysis/template.md) + 위 항목.)

3종 알고리즘(io/react/minimax) 각각 측정, 같은 `dynamic-v1` manifest. baseline(fix1+2+3) 대비 델타 = fix 한계 기여(양수=도움, 음수=해). 각 EXP 후 **반드시 `git checkout HEAD -- poke_env/player/local_simulation.py` 원복**(다음 케이스 오염 방지).

---

## 11. 관측 가능성 (observability) — viewer ↔ 로깅 계약

> 실험 산물(LLM 추론·teampreview 결정·도구 호출·plan 변화)은 **로그로 내보내고 viewer로 읽는다**.
> 양쪽이 안 맞으면 관측이 끊긴다 — 이 절은 그 계약을 규정한다(★). viewer/로그 스키마의 단일
> 스펙은 [`tools/battle_viewer.py`](tools/battle_viewer.py) 모듈 docstring에 위임(본 절은 절차·게이트).

### 11.1 왜 필요한가 (★)

EXP-060(think 분리·critic·`plan_reconcile`)·EXP-064(thinking trace)·EXP-067(strategy loop:
propose⇄critique)·EXP-050a/059(teampreview 풀 정보 + critic)이 LangGraph ReAct 경로에 새 관측 신호를
계속 도입했다. 그러나 `tools/battle_viewer.py`는 이를 렌더링하지 못해 정성 분석
([`ANALYSIS_MANUAL.md`](exp_analysis/ANALYSIS_MANUAL.md) Step 3)이 사각지대에 빠졌다 — 분석자가
raw JSONL을 직접 뒤져야 했다. **근본 원인**: 본 §11 도입 전까지 `experiment-context.md`(SSOT)는
viewer를 **0회 언급**했고, viewer가 공식 규격 밖 부수 도구로 방치됐다.

근거 사례 — EXP-064: thinking trace가 진짜 가상 추론(속도/상성/damage range/OHKO/"if I stay in")임이
입증됐으나, viewer가 LangGraph 로그의 `thinking` 필드를 무시해 분석자가
`langgraph_llm_log.jsonl`을 직독해야 했다. **로깅은 됐는데 viewer가 못 읽는 사태**(=계약 위반의 원형)를
재발 차단이 본 절의 목적.

### 11.2 관측 격차 표 (현재 viewer가 놓치는 7가지 신호)

> "본 회수" 열 = 2026-07-06 일괄 반영(§11 도입 동기). 나머지는 후속(§11.6).

| # | 관측 신호 | 로깅 현황 | viewer 현황 | 격차 유형 | 본 회수 |
|---|----------|-----------|-------------|-----------|---------|
| 1 | **노드 구분** (tool_agent / strategy_synthesis / plan_reconcile / critique) | node 필드 **없음** ([`llm_logging.py:200-213`](pokechamp/agents/llm_logging.py) log_entry에 node 미기록) | flat step 시퀀스; `tool_calls` 유무로만 final 추정 ([`battle_viewer.py:485,533`](tools/battle_viewer.py)) → plan_reconcile·critique를 "final"로 오분류 | 로깅 누락 + viewer 추정 불완전 | **viewer 휴리스틱 라벨**(node 필드 향후 머지 시 우선) |
| 2 | **system_prompt** (REACT/STRATEGY/PLAN_RECONCILE) | **항상 빈 문자열** (`on_chat_model_start` 미구현 → `_pending_prompts`가 비어 system 추출 불가, [`llm_logging.py:136-151`](pokechamp/agents/llm_logging.py)) | 빈 값 주입 → 미표시 | 로깅 누락 | 후속(`on_chat_model_start` 구현, 본 범위 밖) |
| 3 | **thinking trace** (EXP-064 KEEPER, 순수 observability) | main 미머지 — `langchain_backend._generate`가 content/tool_calls만 추출([`:208-212`](pokechamp/langchain_backend.py)); 회수 코드는 [`backups/code_state/EXP-064-react-thinking-per-turn/exp064.patch`](backups/code_state/EXP-064-react-thinking-per-turn/exp064.patch)에 온전 보존 | 레거시 `run.log` `=== THINKING ===` 정규식 전용 → LangGraph JSON `thinking` 필드 무시([`battle_viewer.py:42,213-218`](tools/battle_viewer.py)) | 로깅 main 누락(회수 비용 낮음) + viewer 파서 미지원 | **회수**(로깅 캡처 1블록 + viewer 파서/렌더링) |
| 4 | **`preview_llm_log.jsonl`** (teampreview oneshot·critic·`my_plan` seed) | 별도 스트림으로 정상 기록([`langchain_player.py:644-695`](pokechamp/langchain_player.py) `_log_preview` + `_preview_trace_extra:479-489`) | **전혀 안 읽음** (viewer가 jsonl 참조 0건) | viewer 미지원(로깅은 정상) | **회수**(통합 파서 + teampreview 섹션 렌더링) |
| 5 | **plan 흐름** (plan_status / my_plan / opp_win_condition 의 keep→revise→abandon) | BattleMemory에 저장되나 별도 로그로 export 안 됨 | 미표시 | 로깅 누락 | 후속(별도 export 스키마 설계) |
| 6 | **`langgraph_tool_log` 결합키** (llm_call_in_turn / decision_index) | tool_log에 결합키 없음([`llm_logging.py:249-275`](pokechamp/agents/llm_logging.py)) | 이름 기반 매칭 → 동일(battle_tag,turn) 내 동일 도구 반복 시 꼬임 위험([`battle_viewer.py:516-528`](tools/battle_viewer.py)) | 로깅 누락 + viewer 취약 | 후속(결합키 로깅); viewer 매칭 견고화(선택) |
| 7 | **가비지 JSON 결정** (parse는 되나 의미 없는 `placeholder`/`Struggle` — exp-064 지적) | parse_fail은 로그엔 남으나 final action 추출 실패·무의미 결정 구분 부재 | 가비지 flag 없음 | 로깅 + viewer 양쪽 | 후속 |

### 11.3 관측 계약 명세 (로그 필드 ↔ viewer 렌더링 대응)

> 코드 스펙의 단일 진실 소스는 [`tools/battle_viewer.py`](tools/battle_viewer.py) 모듈 docstring. 본 절은 대응 관계 요약.

**표 A — 표준 경로 (io/minimax, `LLMPlayer`)**

| 로그 소스 | 필드 | viewer 렌더링 |
|-----------|------|---------------|
| `run.log` | `Message content:` 블록 | reasoning |
| `run.log` | `=== THINKING ===` 정규식 | thinking 블록 (Ollama 전용) |
| `llm_log.jsonl` | `system_prompt` / `user_prompt` / `llm_response` / `tool_calls` / `token_usage` / `battle_tag` / `turn` | reasoning·프롬프트·턴 매칭 |

**표 B — LangGraph ReAct 경로 (react/io_langchain/cot_langchain, `LangChainPlayer`)**

| 로그 소스 | 필드 | 필수/선택 | viewer 렌더링 | 본 회수 |
|-----------|------|-----------|---------------|---------|
| `langgraph_llm_log.jsonl` | `thinking` | 선택(EXP-064 캡처 on 시) | thinking 블록 | ✅ 회수 |
| `langgraph_llm_log.jsonl` | `node` | 선택(현재 로깅 없음) | 노드 라벨 — 있으면 우선, 없으면 휴리스틱(`?` 부착) | ✅ 회수(휴리스틱) |
| `langgraph_llm_log.jsonl` | `system_prompt` | 선택(현재 빈 값) | system 블록 — 있으면 표시 | 후속 |
| `langgraph_tool_log.jsonl` | `llm_call_in_turn` / `decision_index` | 선택(현재 없음) | 도구 결과 매칭 결합키 — 있으면 우선 | 후속 |
| `preview_llm_log.jsonl` | `status` / `order` / `seed.my_plan` / `seed.opp_win_condition` / `response` / `critic` / `preview_backend` / `preview_think` | 필수(teampreview 실험 시) | teampreview 섹션 + index 요약 | ✅ 회수 |

### 11.4 의무 체크리스트 — 새 관측 신호 도입 시 (★)

새 관측 신호(thinking / critic / plan_reconcile 산물 / teampreview 산물 / status 라벨 / 기타)를 도입하는
실험은 smoke(`--N 1`) 실행 **이전**에 아래 3단계를 **모두** 완료해야 한다. 한 단계라도 누락 시 관측이
끊기고(EXP-064 thinking 사례), 정성 분석이 raw JSON 직독에 의존하게 된다.

1. **(1) 로깅**: 신호를 jsonl/run.log에 필드로 내보낸다. 대상:
   - LangGraph 노드 LLM 호출 → [`pokechamp/agents/llm_logging.py`](pokechamp/agents/llm_logging.py) (`on_llm_end` log_entry).
   - teampreview/critic oneshot → [`pokechamp/langchain_player.py`](pokechamp/langchain_player.py) `_log_preview`/`_preview_trace_extra`.
2. **(2) viewer 파서**: [`tools/battle_viewer.py`](tools/battle_viewer.py)의 해당 파서(`parse_langgraph_logs` / `parse_llm_log_jsonl` / `parse_preview_log`)에서 필드를 읽어 dataclass에 채운다.
3. **(3) viewer 렌더링**: `generate_react_viewer` / `generate_react_index`에서 렌더링 블록을 추가한다.

**게이트 연결 (★)**:
- **§0-9 smoke**: smoke(`--N 1`) 실행 후 **viewer를 재생성**(`uv run python tools/battle_viewer.py <exp_dir>`)하여 새 신호가 렌더링되는지 확인. 렌더링 안 되면 smoke 통과 불가 — "(1)로깅은 됐는데 (2)(3)viewer가 못 읽는" 계약 위반 차단.
- **§8(자동 추적)**: §8.1 자동 meta 기록은 코드·파라미터 추적(본 절과 대상 상이). §8.4 "변경 1개 원칙" 검증 시 본 §11.4 체크리스트 통과 여부를 **참조**로만 연결(중복 정의 금지).
- **§10.2.6 N=1 smoke 게이트**: "신규 관측 신호가 viewer에 렌더링되는가"를 **통과 조건에 추가**. 단 §10.2.7 screen/N=30 승률 게이트(8/10·27/30)는 건드리지 않는다 — 관측은 smoke에서만 검증(승률 게이트를 대체하지 않음).

### 11.5 §8 / §10 과의 중복·충충 회피

- **§8**(실험 코드·파라미터 변경 자동 추적) = "코드 상태 추적", **§11** = "관측 신호 추적" — 대상이 다름.
  §8.4 검증에 §11.4 체크리스트를 1줄 참조로만 연결.
- **§10**(자율 파이프라인) 게이트는 "승률"이 중심. §11은 smoke 단계(§10.2.6)에만 "관측 렌더링 확인"을
  끼워넣고, screen/N=30 게이트는 건드리지 않는다 — §11이 승률 게이트를 대체하지 않음.
- **분량 절제**: 본 절은 매뉴얼(절차·게이트)에 집중. 개별 필드의 상세 스펙·포맷은
  [`tools/battle_viewer.py`](tools/battle_viewer.py) 모듈 docstring(단일 진실 소스)에 위임 — 본 절에
  코드 스펙을 중복 기술하지 않는다.

### 11.6 후속 작업 (본 일괄 반영 범위 밖, 명시적 추적)

- **node 필드 main 머지**: `react_agent.py` 각 노드에서 콜백에 노드명 전달 → `llm_logging.py`가 node 기록.
  (§11.2 #1 — viewer 휴리스틱 라벨을 확정 라벨로 승격)
- **`on_chat_model_start` 구현**: system_prompt 복원([`llm_logging.py`](pokechamp/agents/llm_logging.py)에 정의 없음).
  (§11.2 #2)
- **per-turn thinking 동작 변경**: `--enable_per_turn_thinking` CLI 플래그 + think port(EXP-064 동작 부분).
  본 회수는 **캡처 인프라만**(think=False일 땐 None, 무해); "언제 thinking을 켤까"는 별도 ablation.
- **BattleMemory plan 흐름 export**: `plan_status`/`my_plan`/`opp_win_condition` 시퀀스를 별도 로그로.
  (§11.2 #5)
- **tool_log 결합키**: `llm_call_in_turn`/`decision_index` 추가 → 도구 결과 매칭 확정화. (§11.2 #6)
- **가비지 JSON final action flag**: parse_fail metric의 맹점 보완(무의미 결정 식별). (§11.2 #7)
