# 병렬 실험 (Parallel Experiments) — 운용 메뉴얼

> Ollama Cloud 병렬 구독을 활용해 **여러 code-change ablation 을 동시에 실행**하는 워크플로우.
> 단일 진실 원본은 [`experiment-context.md`](../../experiment-context.md) (§0 행동 규칙, §9 고정 팀
> 격리, §10 자율 파이프라인). 본 문서는 **병렬 실행의 아키텍처 제약과 운용 절차**를 다룬다.

---

## 0. 언제 병렬인가 (핵심 전제)

병렬은 **"여러 후보 ablation 을 동시에 돌려 후보 탐색 시간을 단축"** 할 때 의미가 있다. 단,
[`experiment-context.md`](../../experiment-context.md) §0-4(변경 1개 원칙)·§10.2(gate)는 병렬에서도
**그대로 적용** — 각 EXP 는 baseline 대비 변수 1개만 변경하고 smoke→screen→N=30 게이트를 밟는다.

**병렬이 가능해진 이유**: Ollama Cloud 구독 업그레이드로 동시 요청 한계가 해제. 이전엔 LLM API
rate limit 이 직렬 실행을 강제했고, 그래서 §10 파이프라인도 후보 1개씩 순차 게이트였다.

> ⚠️ **병렬 ≠ 게이트 생략**. 병렬은 "3개 후보를 동시에 smoke/screen 까지 돌려 가장 유망한
> 것만 N=30 으로 올리는" 시간 단축 수단이지, 검증 기준(8/10, paired net +1, §10.2.7)을 낮추지
> 않는다. EXP-055의 교훈(N=10 7/10을 N=30 로 올렸다가 역행) 참조.

---

## 1. 아키텍처: 무엇이 공유되고 무엇이 격리되는가

배틀은 **클라이언트-서버** 구조다: Python player 들이 WebSocket 으로 Showdown Node 서버에 연결해
`/challenge` 를 보내면, 서버가 배틀 시뮬레이션을 실행하고 결과를 스트리밍한다.

| 자원 | 병렬 시 상태 | 비고 |
|------|-------------|------|
| **코드 상태 (working dir)** | ❌ 충돌 → **격리 필수** | 각 ablation 이 다른 dirty code 를 가짐. 같은 worktree 에선 동시 실행 불가 |
| Showdown 서버 (port 8000) | ⚠️ **공유 (단일)** | WebSocket 멀티룸 지원 → 다중 동시 배틀 OK. 각 배틀은 고유 room |
| Showdown 사용자명 | ✅ 안전화됨 | `common.py:49` PID 기반 → 병렬 프로세스 고유 (§3) |
| Oracle worker | ✅ **격리** | 각 Python 프로세스가 `subprocess.Popen` 으로 자기 전용 Node worker 생성 (stdin/stdout, 포트 無) |
| 전역 RNG | ✅ **격리** | 별개 OS 프로세스. 고정 팀 모드(§9)면 프로세스 내 RNG 도 팀 선택에 무관 |
| `--log_dir` | ✅ **격리** | CLI 인자. 각 EXP 고유 디렉토리 |
| LLM 호출 / 토큰 상태 | ✅ **격리** | 프로세스 내 Player 객체 |
| API 키 (`.env`) | 공유 | 환경변수로 주입 — 병렬에서도 동일 키 사용 |

**핵심 제약 = 코드 상태**. 두 개의 서로 다른 code-change ablation 은 같은 working directory 에서
동시에 실행될 수 없다(각기 다른 `prompts.py` 수정을 담을 수 없음). → **격리된 working directory 가
필수**이며, 본 메뉴얼은 이를 **git worktree** 로 해결한다.

---

## 2. 왜 Docker 가 아닌 git worktree 인가

| 항목 | Docker (container 당 git clone) | **git worktree (채택)** |
|------|--------------------------------|------------------------|
| 코드 상태 격리 | ✅ 완전 | ✅ 각 worktree 별 dirty/commit |
| `.venv` (7.6G) | ❌ container 마다 재설치 | ✅ 메인의 것 심볼릭 링크 공유 (재설치 0) |
| `pokemon-showdown` (474M + `npm install && node tools/build`) | ❌ container 마다 빌드 | ✅ 빌드된 dist 심볼릭 링크 공유 |
| Showdown 서버 | ✅ container 별 고유 포트(완전 격리) | ⚠️ port 8000 공유 (사용자명 PID 안전화로 해결, §3) |
| `bayesian_dataset` (6.9M, tracked) | clone 시 포함 | worktree checkout 시 자동 포함 |
| 환경 구성 시간 | 수 분~ (이미지 빌드) | 초 단위 (`git worktree add`) |
| 기존 사용 | — | ✅ 이미 사용 중 (`.claude/worktrees/`) |

**결론**: 단일 대형 머신(128 CPU / 125Gi)에서 `.venv`·Showdown 빌드를 container 마다 중복하는
Docker 는 비용만 크다. worktree 는 **코드만 격리하고 환경은 공유** — 본 repo 의 요구에 정확히
부합하고, 이미 팀이 쓰는 패턴이다.

**Docker 가 나은 경우**(§7 확장): (a) 별도 머신으로 분산 실행, (b) 공유 port 8000 서버가 병목
(수십 동시 배틀) → container 별 고유 Showdown, (c) 외부에 hermetic 재현환경 전달.

---

## 3. 사용자명 충돌 안전화 (이미 적용됨)

병렬 프로세스들이 같은 Showdown 서버에 연결할 때, **사용자명이 같으면 두 번째 로그인이 거부**돼
배틀이 조용히 실패한다.

- 이전: `common.py:49` — `PNUMBER1 = str(np.random.randint(0,10000))`. 프로세스마다 난수 → 두
  프로세스가 같은 값을 뽑으면(player 명 + 같은 suffix) 충돌. k개 병렬 시 충돌 확률 ≈ k²/20000.
- 현재: `PNUMBER1 = str(os.getpid() % 1000000)`. **PID 는 동시 실행 프로세스 간 OS 보장 고유** →
  충돌 확률 0 (PIDs 가 정확히 1,000,000 차이로 같은 mod 값을 가질 때만 이론적 충돌, 현실적 無).
- 사용자명 길이: `pokechamp`(9) + 6자리 ≤ 15 < Showdown 제한 18. 모든 bot 명에 안전.

> 단일 실행(비병렬)에도 영향 없음 — PID 는 매 실행마다 다르므로 기존 난수와 동일하게 고유.

---

## 4. 워크플로우: worktree 로 병렬 ablation 실행

도구: [`scripts/exp/worktree_exp.sh`](../../scripts/exp/worktree_exp.sh) (create / remove / list).

### 4.1 EXP 준비 (메인 repo 에서)

각 병렬 후보마다 EXP 번호를 할당받는다. **주의**: `new_experiment.py` 가 `.temp/experiments/` 를
스캔해 번호를 할당하므로, 병렬로 동시에 여러 번 돌리면 같은 번호를 할당할 수 있다(경쟁) →
**번호 할당은 직렬로 한 번에**.

```sh
# 메인 repo (/workspace) 에서 — EXP 디렉토리/README 생성 (중앙 .temp 에 저장)
uv run python scripts/exp/new_experiment.py --name <change-a> --team_mode fixed
uv run python scripts/exp/new_experiment.py --name <change-b> --team_mode fixed
uv run python scripts/exp/new_experiment.py --name <change-c> --team_mode fixed
# → EXP-061, EXP-062, EXP-063 할당 (예시)
```

### 4.2 worktree 생성 (후보마다 1개)

```sh
# 메인 repo 에서. baseline 코드 상태(HEAD)에서 분기.
./scripts/exp/worktree_exp.sh create EXP-061-<change-a>
./scripts/exp/worktree_exp.sh create EXP-062-<change-b>
./scripts/exp/worktree_exp.sh create EXP-063-<change-c>
# 각 worktree 는 .venv · pokemon-showdown · .temp · .env 를 메인에 심볼릭 링크.
# → 코드만 격리, 환경·실험 데이터는 중앙 집중.
```

옵션: 특정 커밋/브랜치에서 시작하려면 `--commit <hash>` 또는 `--branch <name>`.

### 4.3 각 worktree 에서 코드 1개 변경 + smoke

```sh
# 터미널 A
cd /workspace/.claude/worktrees/EXP-061-<change-a>
# 코드 1개 변경 (예: prompts.py 시스템 프롬프트 수정) — §0-4 변경 1개 원칙
uv run python scripts/battles/local_1v1_langchain.py \
  --player_name pokechamp --player_prompt_algo react \
  --player_backend ollama/glm-5.1:cloud --opponent_name abyssal \
  --N 1 --battle_format gen9ou --temperature 0.3 --seed 42 \
  --max_tokens 65536 --team_mode fixed \
  --team_manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json \
  --enable_showdown_oracle --enable_llm_lead_selection \
  --log_dir .temp/experiments/active/EXP-061-<change-a>/battle_log
# → .temp 심볼릭 링크로 로그가 중앙 /workspace/.temp/... 에 저장됨

# 터미널 B, C 도 동일(각 worktree · 각 EXP 의 --log_dir)
```

> **포인트**: 세 worktree 가 같은 Showdown(port 8000)에 동시 연결해도, PID 기반 사용자명으로
> 충돌 없다. oracle worker 도 각 프로세스가 자기 것을 spawn 한다.

### 4.4 screen → N=30 (gate 통과한 후보만)

smoke 가 정상이면 같은 worktree 에서 `--N 10`(screen) → 게이트(8/10, paired net +1, §10.2.7)
통과 시 `--N 30`. 게이트 미달 후보는 코드 회수 후 worktree 제거(4.6).

### 4.5 상태 모니터링

```sh
./scripts/exp/parallel_status.sh            # 전체 현황 1회
./scripts/exp/parallel_status.sh --watch    # 15초 간격 자동 새로고침
./scripts/exp/parallel_status.sh --watch 30 # 30초 간격
# 각 프로세스: PID · 경과시간 · worktree · EXP · 진행도(html수/N) · oracle worker 수 · 부하
```

### 4.6 정리

```sh
./scripts/exp/worktree_exp.sh remove EXP-061-<change-a>   # 코드 상태 폐기
# EXP 결과는 중앙 .temp/experiments/active/EXP-061/ 에 남음 → 분석 후 archive 로 이동 (§4 완료 체크리스트)
```

코드 상태 보존(`preserve_code_state.py`)·검증(`verify_single_change.py`)·분석은 기존과 동일
(메인 repo 에서). dirty patch 는 `backups/code_state/` 에 tracked 보존.

---

## 5. Showdown 서버 (공유 자원) 운용

- **1개만 실행**: port 8000 에 Showdown 서버가 이미 실행 중이면 추가 실행 금지(포트 충돌).
  확인: `pgrep -f "pokemon-showdown start"`. 없을 때만 시작 (§10.2.5).
- **용량**: 단일 Showdown 서버는 수십 개 동시 배틀 room 을 처리할 수 있다(WebSocket 멀티룸).
  본 머신 규모(128 CPU)에서 react N=30 수십 개를 동시에 돌려도 서버 자체는 병목이 아닐 가능성이
  높다. 실제 병목이 관측되면(배틀 지연·타임아웃 급증) → 동시 실행 수를 줄이거나 §7 Docker 로
  서버 분산.
- **서버 재시작 시**: 실행 중인 배틀 프로세스는 연결이 끊겨 실패할 수 있다. 병렬 런 중에는
  서버를 재시작하지 않는다.

---

## 5.5 코드 충돌 가능성 점검

> **결론: 실험 코드 자체는 충돌하지 않는다.** 남은 것은 공유 mutable 상태에 대한 운영 주의.

**코드가 충돌하지 않는 이유**: 각 worktree 는 물리적으로 별개의 working directory 로, tracked 소스
(`pokechamp/`·`poke_env/`·`prompts.py`·`scripts/` …)를 worktree 마다 **독립 체크아웃**한다. 두 실험이
`prompts.py`를 서로 다르게 수정해도 각자 자기 디렉토리의 복사본을 편집한다. `__pycache__` 도
코드 디렉토리가 분리되므로 worktree 별로 따로 쌓인다. → 이것이 git worktree 를 쓰는 핵심 이유.

**공유 상태(충돌 가능) — 코드가 아닌 환경/데이터**:

| 항목 | 위험 | 대응 |
|------|------|------|
| EXP 번호 할당 | `new_experiment.py` 가 `.temp` 스캔 → 동시 실행 시 같은 번호 할당(경쟁) | **직렬로 1회에 할당** (§4.1) |
| `.venv` (심볼릭 링크 공유) | ablation 이 의존성(pyproject.toml/uv.lock)을 바꾸면 `uv run` 이 공유 venv 재동기화 → 다른 worktree 영향 | **의존성 변경 금지**, 코드만 변경 |
| `backups/code_state/` | tracked 라 worktree 마다 별도 체크아웃 → worktree 에서 `preserve` 돌리면 로컬에 분산 저장 | **보존·검증·분석은 메인 repo 에서 실행** (§4.6) |
| git 브랜치 중복 체크아웃 | 같은 브랜치 2 worktree 동시 체크아웃 불가(git 차단) | 헬퍼 `--detach` 기본으로 회피. `--branch` 재사용 금지 |
| 공유 `.git` 객체DB | `git gc`/`prune` 동시 실행 시 이론적 이슈 | 병렬 런 중 git 정리 명령 금지 |
| Showdown 서버(8000) 재시작 | (코드 충돌 아님) 재시작 시 연결된 모든 배틀 끊김 | 병렬 런 중 서버 재시작 금지 (§5) |

즉 "코드 충돌"은 구조적으로 불가능하고, 남은 위험은 **운영 규칙**(번호 직렬 할당·의존성 변경 금지·
보존은 메인에서)으로 통제 가능하다.

---

## 6. 병렬 실험 규칙 요약 (기존 규칙 + 병렬 추가분)

| 규칙 | 출처 | 병렬 시 주의 |
|------|------|-------------|
| 변경 1개 원칙 | §0-4 | 각 worktree 마다 baseline 대비 1개만. `verify_single_change.py` 로 확인 |
| baseline 우선 | §0-3 | baseline 미측정 상태면 ablation 시작 불가 |
| 고정 팀 격리 | §9 | 같은 manifest(dynamic-v2) → paired 비교 가능. 병렬에서도 동일 manifest |
| EXP 번호 할당 | §8.3 | **직렬로 한 번에** (경쟁 회피) |
| smoke 우선 | §0-9 | 본측정 전 `--N 1` smoke 각 worktree 에서 |
| 게이트 | §10.2 | 병렬이라도 8/10·paired net +1 유지. N=10 미달 후보 N=30 승격 금지(EXP-055 교훈) |
| **worktree 격리** | 본 문서 | 서로 다른 code-change 는 반드시 별개 worktree |
| **사용자명 PID 안전화** | 본 문서 §3 | `common.py` 변경으로 이미 보장. 되돌리지 말 것 |

---

## 7. 확장: Docker 로 서버 분산 (필요 시)

공유 port 8000 Showdown 이 병목(수십 동시 배틀로 지연)되면, container 별 고유 Showdown 서버로
분산한다. 본 메뉴얼(초안) 작성 시점엔 미검증이므로, 실제 병목 관측 후 도입을 권장.

- 기대 효과: container 마다 고유 포트(8001, 8002, …)의 Showdown → 완전 격리, 사용자명 충돌도
  container 단위로 소멸.
- 비용: `.venv`(7.6G)·`pokemon-showdown` 빌드를 이미지로 구웠다 재사용(이미지 1회 빌드).
- 설계 시 `ServerConfiguration` 의 포트를 환경변수화해야 함 (현재 `team_util.py:492` 는
  `ShowdownServerConfiguration` 고정).
- **먼저 확인할 것**: 병목이 진짜 Showdown 서버인지, Ollama Cloud 동시 한계인지, 디스크 I/O 인지.
  `parallel_status.sh --watch` 로 부하 추세를 보고 판단.

---

## 8. 관련 파일

| 파일 | 역할 |
|------|------|
| [`scripts/exp/worktree_exp.sh`](../../scripts/exp/worktree_exp.sh) | worktree create/remove/list + 공유 자원 심볼릭 링크 |
| [`scripts/exp/parallel_status.sh`](../../scripts/exp/parallel_status.sh) | 병렬 실행 현황 모니터링 (--watch) |
| [`common.py`](../../common.py) `:49` | PID 기반 사용자명 접미사 (병렬 충돌 방지) |
| [`scripts/exp/new_experiment.py`](../../scripts/exp/new_experiment.py) | EXP 번호 할당 + scaffold (직렬 실행) |
| [`scripts/exp/verify_single_change.py`](../../scripts/exp/verify_single_change.py) | 변경 1개 원칙 검증 |
| [`experiment-context.md`](../../experiment-context.md) §9/§10 | 고정 팀 격리·자율 파이프라인 게이트 |
