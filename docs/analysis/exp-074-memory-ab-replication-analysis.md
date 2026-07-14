# EXP-074 memory A/B replication 실행 분석

> 실행: 2026-07-13~14 · commit `4a20cb2` + 고정 observability dirty state
> 조건: react · `ollama/glm-5.1:cloud` · abyssal · dynamic-v2 fixed manifest ·
> damagecalc · lead selection · frozen seed memory
> 상태: **retry budget 소진으로 중단 — primary 3-block inference 미산출**
> 후속 설계·통계 피드백:
> [`exp-074-memory-ab-replication-feedback.md`](exp-074-memory-ab-replication-feedback.md)

## 1. 결론

EXP-074는 memory 성능 가설을 확정하거나 기각하기 전에 **preview reliability gate에서
중단**됐다. 유일하게 완성된 paired block은 off 22/30 대 read_only 22/30,
read-only 신규승 5/역퇴행 5, net 0, exact McNemar p=1.0이었다. rep-02 read-only는
21/30으로 유효했지만 대응 off 조건이 초기 실행과 두 재시도 모두 preview fallback을
포함해 유효 pair를 만들지 못했다. rep-03은 시작하지 않았다.

따라서 사전 등록한 30-matchup conditional cluster-t와 100k bootstrap은 계산하지 않는다.
invalid run 중 결과가 좋은 것을 고르거나 preview hard-zero를 사후 완화하지 않는다.
frozen read-only memory는 계속 default-off이며 Phase C/D write도 금지한다.

## 2. 실행량과 gate 결과

| 단계 | 조건 | 결과 | preview fallback | 판정 |
|---|---|---:|---:|---|
| smoke | read_only, N=1 | 1/1 | 0 | 통과 |
| rep-01 | off, seed 42 | 22/30 | 0 | 유효 |
| rep-01 attempt 1 | read_only | 21/30 | 1 | 제외 |
| rep-01 attempt 2 | read_only | 22/30 | 0 | 유효 |
| rep-02 | read_only, seed 7 | 21/30 | 0 | 유효 |
| rep-02 off attempt 1 | off | 21/30 | 2 | 제외 |
| rep-02 off attempt 2 | off | 24/30 | 1 | 제외 |
| rep-02 off attempt 3 | off | 22/30 | 2 | 제외·budget 소진 |
| rep-03 | seed 99 | 미실행 | — | 중단 |

- 총 실행: N=30 7회 + smoke = **211 battles**, result battle elapsed 합 약 **19.9h**.
- N=30 preview 210건 중 `parse_fail_fallback` 6건(2.9%). 모두 LLM response가 빈
  문자열이었고 exception은 없었다.
- graph invocation, memory retrieval/telemetry, team integrity/rejection, tie/unresolved
  오류는 모든 완결 run에서 0이었다.
- 단순 독립·동일률 진단으로 관측 fallback rate를 대입하면 N=30 한 run의 zero-fallback
  확률은 약 42%다. 이는 사전 추론이 아니라 hard-zero 운영 위험을 설명하는 post-hoc
  진단이다.

## 3. 유효 paired block

| 메트릭 | off | read_only | 변화 |
|---|---:|---:|---:|
| 승률 | 22/30 | 22/30 | 0.0pp |
| RO win/OFF loss | — | 5 | — |
| RO loss/OFF win | — | 5 | — |
| exact McNemar | — | 1.0 | 비유의 |
| 평균 in-turn calls | 97.7 | 95.3 | −2.5% |
| 평균 total tokens | 345,564 | 347,412 | +0.5% |
| 평균 elapsed | 346.6s | 333.3s | −3.8% |
| parse failures | 14 | 8 | 개선 |

read-only telemetry는 600행, max 201 tokens, L4 hit 46.2%, L5 hit 97.3%였다. 즉 memory가
거의 발화하지 않아 net 0이 된 것이 아니다. generic L5를 포함한 frozen context가 충분히
주입됐지만 승패 전환 5개씩이 상쇄됐다.

## 4. 불완전 rep-02 민감도

유효 read-only 21/30에 gate 위반 off attempt를 단지 민감도로 대응하면 read-only paired
net은 각각 0, −3, −1이다. 이는 invalid run을 공식 비교군으로 승격하는 분석이 아니며,
어느 선택에서도 양의 memory 신호가 보이지 않았다는 방향성 점검일 뿐이다.

EXP-073의 공식 pair도 read-only 22/30 대 off 24/30, net −2였다. 현재까지의 유효 증거는
EXP-073 음수와 EXP-074 rep-01 중립뿐이므로 memory 성능 promotion 근거가 없다.

## 5. 근본 원인과 다음 단계

중단 원인은 memory가 아니라 teampreview LLM이 간헐적으로 final content를 빈 문자열로
반환한 것이다. `think=True` preview가 reasoning을 수행해도 final JSON content가 비면
`parse_fail_fallback`으로 random order가 적용된다. hard-zero gate는 confound를 막았지만,
관측 2.9% 실패율에서 6개 N=30 run을 모두 무실패로 얻기에는 지나치게 취약했다.

다음 순서:

1. EXP-075로 **empty preview response reliability**를 별도 등록한다. 현재 구현은 빈
   content에만 최대 3회 추가 시도하고 전체 1/2/4초 backoff 동안 process 간 capacity-one
   lease를 유지하며 retry count/status를 기록한다. offline 검증은 완료됐지만 live gate는
   미실행이다. 상세 후속 판정은 별도 피드백 문서를 따른다.
2. fixture/offline preview와 N=1/N=10 gate에서 empty response, duplicate charge, token/time
   회귀를 검증한다. 실패를 숨기지 말고 first-response-empty와 retry-success를 모두 기록한다.
3. reliability fix가 통과한 뒤 새 EXP 번호로 memory replication을 처음부터 재등록한다.
   EXP-074 invalid attempt를 새 공식 표본과 합치지 않는다.
4. 그 전까지 memory default-off, Phase C/D write 금지, global default-on 금지를 유지한다.

## 6. 산물과 검증

- 유효 viewer 3종 생성: rep-01 off/read_only, rep-02 read_only.
- failed attempts는 각 condition의 `failed_attempt_NN_battle_log/`에 원본 JSON/HTML/JSONL/
  dirty patch와 함께 보존했다.
- 코드 상태: `backups/code_state/EXP-074-memory-ab-replication/`.
- `verify_single_change.py`는 hardcoded `fixed-baselines/react-glm51` 경로가 없어 rc=2였다.
  대신 strict paired analyzer가 config 차이를 memory 관련 네 필드로 제한하고 commit,
  dirty-file content hash, manifest, initiator, team fingerprint를 검증했다.
