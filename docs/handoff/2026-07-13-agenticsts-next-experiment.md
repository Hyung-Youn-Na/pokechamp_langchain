# AgenticSTS 후속 실험 handoff — EXP-074 memory A/B replication

> 작성일: 2026-07-13
> 기준 브랜치/코드: `feat/agenticsts-bounded-memory` / `4a20cb2`
> 실행 결과: 자율 실행 승인 후 211 battles를 실행했으나 rep-02 off의 preview hard-zero
> gate가 초기+2회 재시도 모두 실패해 EXP-074를 중단했다. 아래 명령은 재실행용이 아닌
> 사전 등록 기록으로 보존한다. 최종 분석은
> `docs/analysis/exp-074-memory-ab-replication-analysis.md`를 따른다.

## 1. 결정

다음 실험은 새 memory write 기능이나 새 prompt를 추가하지 않는다. 현재 frozen seed
L4/L5의 `memory_mode=off` 대 `read_only`를 세 execution block에서 다시 비교한다.
각 block은 같은 dynamic-v2 30개 pairing을 공유하고, 조건 실행 순서를
`off→read_only`, `read_only→off`, `off→read_only`로 교차한다.

EXP-073은 infrastructure 실험으로는 성공했지만 performance promotion gate는 통과하지
못했다. read-only가 22/30, off가 24/30이었고, discordant pair는 4 대 6,
exact McNemar p≈0.754였다. 유의하지 않다는 사실은 무해성이나 비열등성을 입증하지 않는다.
같은 read-only 조건의 별도 N=30 실행도 17/30과 22/30으로 16.6pp 흔들렸다.

AgenticSTS 자체의 공개 ablation도 작은 N에서 방향성만 보이며, 자동 prompt evolution은
33/33 후보가 gate를 통과하지 못했다. 따라서 현재 evidence로 Phase C/D의 candidate write,
promotion, self-evolution을 켜는 것은 이르다.

## 2. 다른 agent 작업과의 충돌 감사

- 루트 worktree는 감사 시작 시 clean이었고, 다른 agent의 구현은 모두 다음 commit으로
  보존되어 있었다: Phase A `c346ba4`, main merge `1066ddf`, Phase B `87a66b0`, 문서
  `4bb13f1`, EXP-073 snapshot `4a20cb2`.
- EXP-073은 ignored `.temp/experiments/active/EXP-073-phaseb-memory-readonly/`에 남아 있다.
  기존 `battle_log_n30_ro`, `battle_log_n30_off`, candidate store를 재사용하거나 지우지 않는다.
- 전략/검색 runtime은 EXP-073과 동일하다. EXP-074 준비 과정에서 battle runner와
  `LangChainPlayer`에는 결과 스키마·오류 카운터만 추가했다. outcome/tie, battle tag/index,
  initiator, actual packed-team fingerprint, rejection count, preview status, retrieval error와
  graph invocation/telemetry error, retrieval attempt, `oracle_backend`를 기록하며 move 선택에는
  관여하지 않는다.
- nested `pokemon-showdown/`에는 사용자 runtime 변경과 실행 중인 서버가 있다. reset, commit,
  재빌드하지 않는다.
- 현재 root는 계획 문서와 observability/analyzer 변경으로 dirty다. 새 메타 수집기는 tracked와
  untracked dirty 파일 각각의 SHA-256을 기록한다. 6개 run 사이에 파일/해시가 달라지면
  analyzer가 결과를 거부한다. 실행 중에는 어떤 파일도 수정하지 않는다.

## 3. 재현성 함정

`--seed`는 Python과 NumPy만 seed하고 `OllamaChatModel._generate()`의 API 요청에는 model
seed를 전달하지 않는다. fixed manifest는 팀 pairing만 고정한다. EXP-074는 application
RNG에 대한 robustness를 보기 위해 {42, 7, 99}를 쓰지만 이를 “LLM seed 반복”이나
deterministic replay라고 부르지 않는다. 각 조건 실행은 비결정적인 model sample이며,
세 block만으로 run/time/model-cluster 분산이나 실행 순서 효과를 추정할 수 없다.

고정할 항목:

- code base: `4a20cb2` + EXP-074 observability-only dirty state. 6 run 모두 commit,
  dirty-file 목록, file SHA-256, tracked patch SHA-256이 같아야 한다.
- manifest: `dynamic-v2.json`, SHA-256
  `564353a6f58a7a3b2e9d01b9bf2ec03d48e25c3714779626d449ade61064ba8c`
- memory store: `pokechamp/memory/seed/gen9ou`, store hash
  `92945417ed73cbbf32b7134697cb9062045a733e3c755a202eaf82d66c61bf57`
- backend: local Ollama `ollama/glm-5.1:cloud`, `OLLAMA_API_KEY=`
- oracle: `damagecalc`를 default에 의존하지 않고 CLI에 명시
- algorithm/options: react, temp 0.3, max_tokens 65536, lead selection on
- opponent: abyssal

## 4. 가설과 단일 변경

- A: `--memory_mode off`
- B: `--memory_mode read_only --memory_store pokechamp/memory/seed/gen9ou`
- paired run 안에서 유일한 의도적 변경은 memory mode/store다.
- H1: B의 paired win delta가 양수다.
- H0: B가 A보다 낫다는 증거가 없다.

현재 seed store는 episode 5, guide 3, skill 5로 작고, Phase-B read-only에서는 L4 hit
38.1%, L5 hit 97.2%였다. 특히 generic `tera-timing` skill이 거의 모든 normal move에
발화한다. 따라서 이 실험은 “풍부한 episodic learning”이 아니라 **현재 frozen seed
context의 총 효과**를 재검증한다.

## 5. 실행 순서와 명령

각 run은 순차 실행한다. 같은 log directory를 재사용하지 않는다.

### Replicate 1: off → read_only

```sh
OLLAMA_API_KEY= uv run python scripts/battles/local_1v1_langchain.py \
  --player_name pokechamp --player_prompt_algo react \
  --player_backend ollama/glm-5.1:cloud \
  --opponent_name abyssal --opponent_backend gemini-2.5-pro \
  --opponent_prompt_algo io \
  --N 30 --battle_format gen9ou --temperature 0.3 --seed 42 \
  --team_mode fixed \
  --team_manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json \
  --max_tokens 65536 --enable_showdown_oracle \
  --oracle_backend damagecalc --enable_llm_lead_selection \
  --memory_mode off \
  --log_dir .temp/experiments/active/EXP-074-memory-ab-replication/rep-01-off/battle_log

OLLAMA_API_KEY= uv run python scripts/battles/local_1v1_langchain.py \
  --player_name pokechamp --player_prompt_algo react \
  --player_backend ollama/glm-5.1:cloud \
  --opponent_name abyssal --opponent_backend gemini-2.5-pro \
  --opponent_prompt_algo io \
  --N 30 --battle_format gen9ou --temperature 0.3 --seed 42 \
  --team_mode fixed \
  --team_manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json \
  --max_tokens 65536 --enable_showdown_oracle \
  --oracle_backend damagecalc --enable_llm_lead_selection \
  --memory_mode read_only --memory_store pokechamp/memory/seed/gen9ou \
  --log_dir .temp/experiments/active/EXP-074-memory-ab-replication/rep-01-read-only/battle_log
```

### Replicate 2: read_only → off (`--seed 7`)

Replicate 1 명령의 `--seed 42`를 `--seed 7`로 바꾸고 조건을 반대로 실행한다.
log directory는 다음처럼 쓴다.

- `rep-02-read-only/battle_log`
- `rep-02-off/battle_log`

### Replicate 3: off → read_only (`--seed 99`)

Replicate 1 명령의 `--seed 42`를 `--seed 99`로 바꾸고 같은 조건 순서로 실행한다.
log directory는 다음처럼 쓴다.

- `rep-03-off/battle_log`
- `rep-03-read-only/battle_log`

## 6. 실행 전·후 gate

실행 전:

1. root에서 battle/pytest 프로세스가 없는지 확인한다.
2. 현재 의도된 observability/analyzer diff를 확인하고 이후 6 run 사이에는 worktree를
   변경하지 않는다.
3. manifest와 memory store hash를 위 고정값과 비교한다.
4. Showdown port 8000, local Ollama 11434, `glm-5.1:cloud` availability를 확인한다.
5. EXP-074 log directory가 비어 있는지 확인한다. 기존 결과가 있으면 덮어쓰지 않고 중단한다.

각 run 후:

1. exit code 0, 명시적 win/loss outcome 30개, tie/unresolved 0을 확인한다.
2. recorded pairing이 manifest 순서와 같고, actual/expected packed-team fingerprint가 일치하며
   team rejection 0인지 확인한다.
3. graph invocation/init/retrieval/telemetry error 0, failopen 0, oracle-leak 0,
   per-decision 600-token ceiling 위반 0, retrieval-attempt/telemetry-row 불일치 0을
   확인한다.
4. memory store hash가 실행 전과 동일한지 확인한다.
5. parse failure, fallback, battle crash, prompt/completion token, calls, latency를 기록한다.

## 7. 사전 정의 분석

Primary unit은 replicate 안의 동일 team pairing이다.

1. 각 replicate에서 `read_only win/off loss`와 `read_only loss/off win`을 센다.
2. replicate별 paired delta와 exact McNemar p를 보고한다.
3. application RNG seed {42, 7, 99}의 세 block, 총 90 cell을 합쳐 descriptive paired
   delta를 계산한다. 같은 matchup이 3회 반복되므로 pooled McNemar p는 계산하지 않는다.
4. 각 matchup의 세 block 효과를 먼저 평균낸 30개 cluster에 대해 cluster-t interval과
   matchup-ID percentile bootstrap(100,000회, seed 740074)을 계산한다. 이 interval은 관측된
   세 execution block에 **조건부**이며 run/time/model 분산에 일반화하지 않는다.
5. block별 delta와 leave-one-block-out delta를 함께 보고해 R=3 민감도를 드러낸다.
6. EXP-073의 30 pair는 EXP-074에 합치지 않고 external historical comparison으로
   따로 표시한다.

Development-set gate:

- EXP-074만으로 global default-on은 **금지**한다. point estimate, cluster-t 하한,
  matchup-bootstrap 하한이 모두 0보다 크고 engineering gate를 통과하면 fresh holdout으로만
  진행한다.
- engineering 사전 기준: tie/unresolved/crash/team fallback/retrieval fail/oracle leak/store
  mutation은 0, parse failure는 off 이하, paired mean total-token/in-turn graph-call 증가는
  각각 5% 이하, elapsed 증가는 10% 이하다. graph-call은 preview call을 제외함을 명시한다.
- interval이 0을 포함하면 read-only는 experimental/default-off 유지. Phase C/D write 금지.
- point estimate가 음수이거나 2개 이상 replicate에서 음수: 현재 seed store를 성능 기능으로
  기각하고 generic L5 제거/L4 actionability 보강을 offline shadow 설계로 전환한다.

## 8. EXP-074 이후 의사결정

승률과 안전 gate를 통과하더라도 곧바로 자동 write를 켜지 않는다.

1. 현재 Phase-B `BattleEpisode`는 per-turn chosen action, legal actions, snapshot을 최종
   episode에 보존하지 않는다. reuse assessment의 원래 계약에 맞게 schema/join부터 보강한다.
2. candidate는 live prompt에 넣지 않는 shadow store에서 actual baseline action과
   Showdown/calc counterfactual을 비교한다.
3. dynamic-v2는 EXP-044 이후 반복 사용돼 final holdout이 아니다. 새로운 disjoint manifest와
   비-Abyssal 상대를 추가한다.
4. total memory 이점이 입증된 뒤에만 `off/L4-only/L5-only/L4+L5`로 기여도를 분해한다.
5. Phase D persistence는 shadow replay와 fresh holdout을 통과한 candidate만 canary로 허용한다.

분석 명령:

```sh
uv run python scripts/exp/analyze_paired_replicates.py \
  .temp/experiments/active/EXP-074-memory-ab-replication \
  --expected-commit 4a20cb2 \
  --expected-manifest-hash sha256:564353a6f58a7a3b2e9d01b9bf2ec03d48e25c3714779626d449ade61064ba8c \
  --expected-memory-hash 92945417ed73cbbf32b7134697cb9062045a733e3c755a202eaf82d66c61bf57 \
  --expected-application-seeds 42 7 99
```

## 9. 준비 검증

memory, preview, ReAct strategy, experiment infra와 EXP-074 synthetic
integrity/statistics를 묶은 명시적 회귀 suite는 최종 상태에서 통과했다. 신규 파일은
`flake8 --max-line-length=88`, 변경 파일은 `py_compile`과 `git diff --check`로 검증했다.
배틀 행동 로직은 수정하지 않았다.
