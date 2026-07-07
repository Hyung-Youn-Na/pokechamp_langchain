# 병렬 에이전트 작업 분할 가이드 (Parallel Agent Work Division)

> **목적**: opencode(본 문서 작성자)의 작업 방식을 Claude Code 등 다른 에이전트 세션에
> 전달하고, **여러 에이전트 세션이 동시에 일할 때 작업을 깔끔하게 분할·조율**하는 방법을 정의한다.
>
> 단일 진실 원본은 [`experiment-context.md`](../../experiment-context.md)(실험 규칙/상태/인덱스).
> **배틀 실행 병렬화**는 [`parallel-experiments.md`](parallel-experiments.md)(git worktree 로 code-change ablation 동시 실행).
> **본 문서는 그 상위 계층** = "에이전트의 코딩/분석/설계 **작업 자체**를 병렬로 분할"하는 방법.

---

## 0. 두 종류의 병렬 (혼동 주의) ★

| 계층 | 문서 | 대상 | 격리 단위 |
|------|------|------|-----------|
| **배틀 실행 병렬** | [`parallel-experiments.md`](parallel-experiments.md) | 여러 ablation 의 **배틀**(`--N 30`)을 동시 실행 | git worktree (코드 상태별) |
| **에이전트 작업 병렬** ★ 본 문서 | 본 문서 | 여러 에이전트 세션이 **코드 수정·분석·문서화·설계**를 동시 수행 | 작업 스코프(파일/디렉토리/EXP 슬롯) |

둘은 직교한다. **배틀은 사용자가 실행**([`experiment-context.md`](../../experiment-context.md) §0-8),
에이전트는 코드·디렉토리·명령어 준비까지만. 따라서 "병렬 에이전트 작업"은 주로 **코드 변경·분석·문서**를
여러 세션이 나눠 하는 것을 뜻한다. 단, 한 세션이 하나의 worktree EXP 를 책임지는 식으로 **두 계층을
겹쳐 쓰는 패턴**도 유효하다(§5).

---

## 1. opencode 의 작업 방식 (호환성을 위해 알 것)

다른 에이전트(Claude Code)와 병렬로 일하거나 인계받을 때, 아래 스타일을 가정한다.

### 1.1 사이클: 탐색 → 계획 → 구현 → 검증

1. **탐색 우선**: `grep`/`glob`/`read` 를 **병렬** 로 대량 호출해 코드베이스와 주변 컨벤션(import·인접 파일·`pyproject.toml`)을 먼저 파악. 파일 수정 전 반드시 읽는다.
2. **작업 분해**: 3단계 이상이면 `todowrite` 로 리스트화. `in_progress` 는 항상 1개.
3. **구현**: 기존 컨벤션 모방. 라이브러리는 "있다"고 가정하지 않고 먼저 확인. **주석은 요청받지 않는 한 추가 금지**.
4. **검증**: 변경 후 lint/typecheck/테스트(`uv run black . && uv run flake8 . && uv run mypy .` / `uv run pytest`).

### 1.2 소통 스타일

- **간결**: 본문 4줄 이내(요청 시 상세 허용). 서두/맺음말("Here is…", "Based on…") 생략.
- **코드 참조**: `file_path:line_number` 형식으로 건네줘 바로 이동 가능하게.
- **놀라게 하지 않기**: 요청된 범위 안에서만 행동. **커밋/푸시/PR 은 명시적 요청 시에만**. 후속 액션은 범위 내에서만.
- **사용자가 묻기 전에 설명 금지**: 행동 후 요약을 덧붙이지 않는다(요청 시만).

### 1.3 본 repo 특화 규칙 ([`experiment-context.md`](../../experiment-context.md) §0 요약)

- **범용 전략 우선** ★: abyssal 특화 공략 금지. 모든 변경은 "다른 gen9ou 상대에도 전이되는가" 충족.
- **변경 1개 원칙**: ablation 시 baseline 대비 변수 1개. `scripts/exp/verify_single_change.py` 로 자동 검증.
- **배틀은 사용자가 실행**(기본). 에이전트는 코드·디렉토리·명령어 안내까지만. 자율 모드([`experiment-context.md`](../../experiment-context.md) §10)는 명시적 권한 부여 시에만.
- **EXP 번호·README·분석**: 에이전트가 준비, 실행·결과는 사용자.
- **fork additive 원칙**: 신규 모듈은 원본 옆에. 레거시 algo 는 bit-for-bit 유지.

---

## 2. 작업 분할의 원칙 (언제/어떻게 나눌 것)

### 2.1 분할 가능한 작업의 조건 (세 조건 모두 만족)

1. **독립 입력**: 한 단위의 산출물이 다른 단위의 입력에 걸리지 않는다(또는 인터페이스만 먼저 합의하면 병렬 가능).
2. **비겹치는 파일**: 두 단위가 **같은 파일을 동시에 수정**하지 않는다(§3 매트릭스).
3. **비겹치는 공유 상태**: 같은 mutable 공유 자원(EXP 번호, [`experiment-context.md`](../../experiment-context.md) §5 인덱스, baseline)을 동시에 쓰지 않는다(§4).

### 2.2 좋은 분할 예시 (본 repo)

| 목표 | 자연스러운 분할 단위 | 병렬 세션 수 |
|------|---------------------|--------------|
| 3개 후보 ablation 동시 탐색 | 각 EXP = 1 세션 (각자 다른 소스 파일 수정) | 3 |
| 분석 보고서 N건 작성 | 각 `docs/analysis/exp-NNN-*.md` = 1 세션 (파일별 격리) | N |
| 구조 설계 + 도구 구현 + 테스트 | `docs/architecture/*.md` / `pokechamp/*.py` / `tests/*.py` (디렉토리별) | 3 |
| 베이지안 예측 + ReAct 도구 분리 | `bayesian/` vs `pokechamp/` (패키지별) | 2 |

### 2.3 분할 불가 → 직렬로 묶어야 하는 경우

- 같은 파일 2곳 이상 수정 → 한 세션이 순차 처리, 또는 파일을 인터페이스 단위로 쪼갠 뒤 병렬.
- A 의 결과가 B 의 설계 입력 → A 끝난 뒤 인계 문서(`docs/handoff/`) 쓰고 B 시작.
- 공유 상태 갱신(EXP §5 인덱스·baseline 테이블) → **반드시 직렬, 1명만**(§4).

---

## 3. 파일/디렉토리 소유권 매트릭스 ★

병렬 세션 할당의 핵심. **같은 셀(파일/디렉토리)에 둘 이상의 세션이 동시 쓰기 금지**.

### 3.1 독립 영역 (서로 다른 세션이 안전하게 병렬 편집 가능)

| 영역 | 내용 | 병렬 안전 근거 |
|------|------|----------------|
| `pokechamp/*.py` (개별 파일) | 프롬프트·플레이어·도구·백엔드 | 파일 단위 격리. 단 **동일 파일 2세션 금지** |
| `poke_env/*.py` | 배틀 엔진·시뮬레이터·baseline | 패키지 분리 |
| `bayesian/*.py` | 상대 예측 | 패키지 분리 |
| `scripts/exp/*.py`, `scripts/battles/*.py` | 실험 인프라 | 파일 단위 |
| `tests/test_*.py` | 테스트 파일 | 파일 단위. **단, 같은 conftest/공용 fixture 수정은 조율** |
| `docs/analysis/exp-NNN-*.md` | 분석 보고서 | EXP 번호별 고유 파일 |
| `docs/architecture/*.md`, `docs/handoff/*.md`, `docs/agent-notes/*.md` | 설계/인계/노트 | 파일 단위 |
| `.temp/experiments/active/EXP-NNN-*/` | 각 EXP 데이터 | EXP 슬롯별 디렉토리 격리 |

### 3.2 공유 가변 영역 (동시 쓰기 금지 → §4 조율 필수)

| 영역 | 위험 | 조율 방식 |
|------|------|-----------|
| `experiment-context.md` | §5 인덱스·baseline 표 동시 갱신 충돌 | **1명만 순차 편집** 또는 append-only 섹션 분할(§4.2) |
| `.temp/experiments/` EXP 번호 할당 | `new_experiment.py` 가 스캔 → 경쟁 동일 번호 | **시작 전 한 번에 직렬 할당**(§4.1) |
| `backups/code_state/` | worktree 별 분산 저장 위험 | **보존·검증·분석은 메인 repo(`/workspace`)에서만** |
| `.venv` (심볼릭 링크 공유) | 의존성 변경 시 공유 venv 재동기화 | **병렬 중 의존성(pyproject/uv.lock) 변경 금지** |
| `CLAUDE.md` / `AGENTS.md` | 환경 가이드 동시 수정 | 직렬, 1명 |
| `docs/README.md` | 인덱스 동시 갱신 | 직렬, 또는 마지막에 한 번 병합 |
| Showdown 서버(port 8000) | 재시작 시 연결된 배틀 전부 끊김 | **병렬 런 중 재시작 금지** |
| 공유 `.git` 객체 DB | `git gc`/`prune` 동시 시 이론적 이슈 | 병렬 중 git 정리 명령 금지 |

### 3.3 읽기 전용 (안전하게 병렬 참조)

`baselines/`(공식 baseline, 수정 금지), `pokemon-showdown/`(vendored, 수정 금지),
`backups/baselines/`(recovery-only), `requirements.txt`/`pyproject.toml`(병렬 중 변경 금지).

---

## 4. 공유 가변 상태 조율 프로토콜

### 4.1 EXP 번호 할당 — 시작 전 한 번에 직렬 ★

[`scripts/exp/new_experiment.py`](../../scripts/exp/new_experiment.py) 가 `.temp/experiments/` 를
스캔해 번호를 할당하므로, **병렬 세션 시작 전 메인 repo에서 한 번에 모든 번호를 할당**한다.

```sh
# 메인 /workspace 에서 — 병렬 세션 띄우기 전, 직렬로 한 번에
uv run python scripts/exp/new_experiment.py --name <change-a> --team_mode fixed
uv run python scripts/exp/new_experiment.py --name <change-b> --team_mode fixed
uv run python scripts/exp/new_experiment.py --name <change-c> --team_mode fixed
# → EXP-072, 073, 074 할당. 이후 각 세션은 자기 번호만 사용.
```

> [`parallel-experiments.md`](parallel-experiments.md) §4.1 과 동일 규칙. 에이전트 작업 병렬에서도
> 번호 할당은 예외 없이 직렬이다.

### 4.2 `experiment-context.md` 편집 — 섹션 분할 또는 순차

가장 충돌하기 쉬운 파일. 두 전략:

- **A. 순차(권장)**: 병렬 세션 종료 후 **메인 repo 1명이** §5 인덱스·baseline 표를 한 번에 갱신.
  각 세션은 자기 결과를 `docs/analysis/exp-NNN-*.md` 와 EXP README 에만 남기고, §5 갱신은 맡기지 않는다.
- **B. append-only 섹션 분할**: 각 세션이 서로 다른 표/섹션만 건드린다고 사전 합의. 예:
  - 세션 A → "고정 팀 oracle 시리즈" 표의 자기 행만
  - 세션 B → "전체 실험 이력" 표의 자기 행만
  - 단, **같은 표/같은 행 동시 편집은 절대 금지**. 행 단위 락이 안 되므로 A 가 안전.

### 4.3 코드 합류(merge) — 브랜치 분리 후 직렬 병합

각 병렬 세션(=worktree)은 **자기 전용 브랜치**에서 커밋. 메인 브랜치로의 merge 는
**메인 repo에서 순차**. 동일 브랜치 2 worktree 동시 체크아웃 불가(git 차단) → 헬퍼는 `--detach` 기본.

```sh
# 각 worktree 에서 (자기 브랜치)
git add -A && git commit -m "feat: ... [EXP-NNN]"
# 메인 /workspace 에서 (순차 병합)
git merge <branch-a>
git merge <branch-b>   # 충돌 시 같은 파일이면 재분할 필요 → §7 안티패턴
```

### 4.4 코드 상태 보존·검증·분석 — 메인 repo 전용

[`backups/code_state/`](../../backups/code_state/) 는 tracked 라 worktree 마다 별도 체크아웃된다.
worktree 에서 `preserve_code_state.py` 를 돌리면 로컬에 분산 저장 → **반드시 메인 repo에서 실행**.

```sh
# 메인 /workspace 에서만
uv run python scripts/exp/preserve_code_state.py EXP-NNN-name
uv run python scripts/exp/verify_single_change.py EXP-NNN-name --baseline react
```

---

## 5. worktree ↔ 에이전트 세션 매핑 (두 계층 겹쳐 쓰기)

[`parallel-experiments.md`](parallel-experiments.md) 의 worktree 인프라를 **에이전트 작업 병렬에도 재사용**.
"한 에이전트 세션 = 하나의 worktree + 하나의 EXP 슬롯" 패턴이 가장 깔끔하다.

| 단계 | 위치 | 액션 |
|------|------|------|
| 1 | 메인 `/workspace` | EXP 번호 일괄 직렬 할당(§4.1) |
| 2 | 메인 `/workspace` | 각 EXP 마다 worktree 생성: `./scripts/exp/worktree_exp.sh create EXP-NNN-<name>` |
| 3 | 각 worktree | 에이전트 세션 1개 할당. baseline 코드 상태에서 **코드 1개 변경**(§0-4) |
| 4 | 각 worktree | smoke(`--N 1`) — 단, **배틀 실행은 사용자**(§0-8). 에이전트는 명령어 안내 |
| 5 | 각 worktree | (게이트 통과 시) screen/N=30 — 역시 사용자 실행 |
| 6 | 메인 `/workspace` | 보존·검증·분석·§5 인덱스 갱신(§4.4) — 1명 순차 |
| 7 | 메인 `/workspace` | `./scripts/exp/worktree_exp.sh remove EXP-NNN-<name>` |

> worktree 는 `.venv`·`pokemon-showdown`·`.temp`·`.env` 를 메인에 심볼릭 링크 → **코드만 격리, 환경·데이터는 중앙**.
> 동일 Showdown(port 8000) 에 PID 기반 사용자명으로 동시 연결해도 충돌 없음([`parallel-experiments.md`](parallel-experiments.md) §3).

---

## 6. 인계(handoff) 프로토콜

병렬 세션 간, 또는 세션 종료 후 다음 세션에 상태를 넘길 때.

### 6.1 인계 문서 (`docs/handoff/`)

파일명: `YYYY-MM-DD-<topic>-handoff.md`. 최소 포함:
- **작업 스코프**: 이 세션이 담당한 파일/EXP 번호/결론
- **미완/후속**: 다음 세션이 이어받을 것 + 의존 관계
- **검증 상태**: smoke/screen/N=30 어디까지, 게이트 통과 여부
- **참조**: 관련 `docs/analysis/exp-NNN-*.md`·커밋 해시·`backups/code_state/` 경로

### 6.2 세션 시작 시 읽을 것 (표준 순서)

1. [`experiment-context.md`](../../experiment-context.md) §0(행동 규칙) + §5(인덱스) — 상태 복원
2. [`CLAUDE.md`](../../CLAUDE.md) / [`AGENTS.md`](../../AGENTS.md) — 환경·아키텍처
3. 최신 `docs/handoff/*.md` — 직전 세션 인계
4. 본 문서 — 병렬 분할 시 자기 스코프 확인
5. (배틀 실행 병렬 시) [`parallel-experiments.md`](parallel-experiments.md)

### 6.3 병렬 세션 간 실시간 조율

에이전트 세션끼리 직접 통신은 불가(독립 프로세스). 따라서:
- **정적 합의 먼저**: 세션 시작 전 사용자가 스코프·EXP 번호·파일 영역을 본 문서 §3 기준으로 확정 분할.
- **공유 상태는 파일로**: 진행 상황을 각 EXP README(`.temp/experiments/active/EXP-NNN/README.md`)에 남겨 다른 세션/사용자가 읽게 함.
- **임계 영역은 사용자가 직렬화**: §4.2(A) §4.3 §4.4 는 사용자가 한 세션씩 순차 진행 지시.

---

## 7. 안티 패턴 (분할하면 안 되는 것) ★

| 안티패턴 | 결과 | 대안 |
|----------|------|------|
| 두 세션이 **같은 소스 파일**(`prompts.py`, `react_agent.py`…) 동시 수정 | merge 충돌 + §0-4 변경 1개 원칙 위반 검증 불가 | 파일을 인터페이스로 쪼개거나 순차 |
| 두 세션이 **`experiment-context.md`** 동시 편집 | §5 인덱스/표 손실 | §4.2-A: 메인 1명 순차 갱신 |
| 병렬 중 **EXP 번호 할당** | 같은 번호 중복 → 디렉토리 충돌 | §4.1: 시작 전 직렬 일괄 할당 |
| 병렬 중 **의존성 변경**(pyproject/uv.lock) | 공유 `.venv` 재동기화 → 다른 세션 깨짐 | 병렬 중 의존성 변경 금지, 직렬 |
| 병렬 중 **Showdown 서버 재시작** | 연결된 배틀 전부 끊김 | 재시작은 병렬 런 전/후만 |
| worktree 에서 **`preserve`/`verify`/분석** 실행 | `backups/code_state/` 분산, §5 갱신 누락 | 메인 repo 에서만(§4.4) |
| 같은 브랜치 2 worktree 동시 체크아웃 | git 차단 | 헬퍼 `--detach` 또는 브랜치별 분리 |
| **abyssal 특화** 변경을 병렬 단위로 삼음 | §0-1 위반, baseline 비교 무효 | 범용 gen9ou 개선만 단위화 |
| N=10 게이트 미달 후보를 **N=30 으로 올림** | EXP-055 교훈: 역행. 병렬이라고 게이트 생략 불가 | [`experiment-context.md`](../../experiment-context.md) §10.2 게이트 준수 |

---

## 8. 병렬 세션 시작 체크리스트

세션을 띄우기 **전** 메인 repo(`/workspace`)에서:

- [ ] 목표를 §2.1 세 조건(독립 입력/비겹치는 파일/비겹치는 공유 상태)으로 검토
- [ ] EXP 번호 일괄 직렬 할당(§4.1)
- [ ] 각 세션 스코프를 §3 매트릭스로 확정(어느 파일/어느 EXP/어느 디렉토리)
- [ ] 공유 영역 편집 순서 지정(`experiment-context.md` §5 → 메인 1명 순차)
- [ ] 각 EXP worktree 생성(`worktree_exp.sh create`) — 배틀 실행 병렬까지 겸할 경우
- [ ] Showdown 서버 1개 실행 확인(`pgrep -f "pokemon-showdown start"`)
- [ ] 의존성 변경 계획 없음 확인
- [ ] 각 세션에 "§6.2 표준 순서로 읽고 자기 스코프만 작업" 지시

세션 **종료 후** 메인 repo에서:

- [ ] 각 worktree 코드 메인 브랜치로 순차 merge(§4.3)
- [ ] `preserve_code_state.py` 각 EXP(§4.4)
- [ ] `verify_single_change.py` 각 EXP(§0-4)
- [ ] `experiment-context.md` §5 인덱스·baseline 표 1명 순차 갱신(§4.2-A)
- [ ] 분석 보고서 `docs/analysis/exp-NNN-*.md` 작성
- [ ] 인계 문서 `docs/handoff/` (후속 있을 시)
- [ ] worktree 정리(`worktree_exp.sh remove`)

---

## 9. 관련 문서

| 문서 | 역할 |
|------|------|
| [`experiment-context.md`](../../experiment-context.md) | ★ 실험 규칙·행동 규칙·baseline 인덱스(단일 진실 원본). §0 행동 규칙, §5 인덱스, §10 자율 파이프라인 |
| [`parallel-experiments.md`](parallel-experiments.md) | **배틀 실행 병렬화**(하위 계층). git worktree 로 code-change ablation 동시 실행 |
| [`CLAUDE.md`](../../CLAUDE.md) / [`AGENTS.md`](../../AGENTS.md) | 환경·아키텍처 가이드(에이전트가 자동 읽기) |
| [`docs/handoff/`](../handoff/) | 세션 간 인계 문서 |
| [`scripts/exp/worktree_exp.sh`](../../scripts/exp/worktree_exp.sh) | worktree create/remove/list |
| [`scripts/exp/new_experiment.py`](../../scripts/exp/new_experiment.py) | EXP 번호 할당(직렬) |
| [`scripts/exp/verify_single_change.py`](../../scripts/exp/verify_single_change.py) | 변경 1개 원칙 검증 |
| [`scripts/exp/preserve_code_state.py`](../../scripts/exp/preserve_code_state.py) | 더티 코드 보존(메인 repo) |
