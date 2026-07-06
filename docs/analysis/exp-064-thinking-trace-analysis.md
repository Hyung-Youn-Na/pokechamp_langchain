# EXP-064 Thinking-Trace 정성 분석: "추론 품질 ≠ 결정 품질" 격차 규명

> 작성: 2026-07-03 (자율 실행 후) · 대상: EXP-064 screen 6배틀(1777-1782, 3승3패)
> 목적: thinking trace(처음으로 관측 가능해짐, 문제01 fix)로 "thinking이 도구를 대체 못 한 이유" 구체화
> 상위: `experiment-context.md` §5 EXP-063/064 행 · [`react-architecture-redesign.md`](../architecture/react-architecture-redesign.md)

## 결론 요약

EXP-064(no-loop + 매턴 thinking)의 thinking trace는 **품질이 탁월**했다 (진짜 가상 추론: 속도/상성/
damage range/OHKO/"if I stay in"). 그러나 승률 ~50%(baseline 66.7% 미달). **"추론≠결정" 격차의
3가지 구체적 원인**을 식별했다:

| # | 원인 | 빈도 | 실행 가능성 |
|---|------|------|------------|
| **A** | **stateless retry 버그** — 첫 응답(산문) 미파싱 시 retry가 전투 상태 없이 `HumanMessage("Your JSON:")`만으로 재시도 → thinking이 "no battle data" 선언 → 가비지 JSON("placeholder"/"Struggle") | no-loop 3-5%(LOSS 편향) · baseline 0.1% | **★ fixable(고임팩트)**: retry에 상태 포함 |
| **B** | **반응적 vs 사전적 추론** — thinking은 lost position을 정확히 진단하지만 **setup sweep을 사전 방지 못함**(Hatterene +4/+4 허용 후 "lost game" 선언) | LOSS 2/3 배틀(1779·1777) | 구조적(simulate_turn "상대 setup 시?" 사전 탐색 상실) |
| **C** | **낙관적 도박** — "I believe Pelipper survives" 식 생존 도박(정확 damage calc 기반이었으면 회피) | 산발 | 도구 루프 damage 정밀도 상실과 연관 |

## 데이터

### 승패 (HTML faint 기반, 6배틀)
- WIN: 1778, 1780, 1781 (abyssal 6 faints)
- LOSS: 1777(p1, 6 faints), 1779(p2, 6 faints), 1782(p2, 6 faints)

### 원인 A — stateless retry 버그 (★ 핵심 발견)

`react_agent.py` strategy_synthesis의 retry(`7b037f2` 원본 코드):
```python
if parse_action_json(response.content, None) is None:   # 첫 응답 산문/비JSON
    retry_messages = [
        SystemMessage(content=system_content + "...Output ONLY raw JSON"),
        HumanMessage(content="Your JSON:"),              # ← 전투 상태 누락!
    ]
    response = json_llm.invoke(retry_messages)           # 상태 없는 재시도
```

**문제**: retry의 `HumanMessage`가 `"Your JSON:"`만 — `state_prompt`/`precomputed_data`/`memory_brief`
**전부 누락**. thinking 모드는 이 빈 컨텍스트를 보고 "I don't have any battle data or tool results"
선언 후 가비지 JSON 출력.

**관측된 가비지 출력 샘플**:
- `{"move": "placeholder - no battle state provided"}` (1782 t6)
- `{"move": "Struggle"}` (1781 t7)
- `{"move": "waiting for battle data"}` (1782 t7)
- `"I don't have any battle state information, tool results..."` (1782 t11)

**빈도 + 상관**:
| 배틀 | 결과 | no-data failure / 총 호출 |
|------|------|---------------------------|
| 1777 | LOSS | 1/25 |
| 1778 | WIN | 1/19 |
| 1779 | LOSS | 0/19 |
| 1780 | WIN | 0/25 |
| 1781 | WIN | 1/17 |
| 1782 | LOSS | 3/28 |

- LOSS 배틀: 4/72 = **5.6%** · WIN 배틀: 2/61 = 3.3% → LOSS에 편향.
- calc baseline(EXP-061): 3/2405 = **0.1%** (거의 미발생). → no-loop에서 prose 첫 응답이 많아
  retry 발생 빈도가 ~50배 증가, 가비지 결정이 LOSS 기여.
- **숨은 실패**: 가비지 JSON은 parse는 되어 `parse_fail`에 안 잡힘 (smoke parse_fail 0이었으나
  실제론 가비지 결정 존재). `parse_fail` metric의 맹점.

**★ 수정안 (fixable, 고임팩트)**: retry_messages에 전투 상태 포함:
```python
retry_messages = [
    SystemMessage(content=system_content + "...Output ONLY raw JSON"),
    HumanMessage(content=user_content + "\n\nYour JSON:"),  # state 포함
]
```
→ retry도 정상 결정. baseline(0.1%→0%)·no-loop(5.6%→↓) 모두 개선. 단일 파일(`react_agent.py`),
동작 변경 최소(상태만 추가), 회귀 위험 낮음.

### 원인 B — 반응적 추론 (setup sweep 사전 방지 실패)

**1779 (LOSS)** 후반 thinking:
- t10: "Raging Bolt is dead, our main sweeper is gone"
- t12: "this might be a lost game"
- t13: "34% HP facing a **+4/+4 Hatterene** is a very difficult position" / "our team lacks an effective answer"
- t15: "our Hatterene is last Pokemon and gets KO'd by Psyshock"

→ thinking은 **정확히 진단**했으나, 상대 Hatterene이 +4/+4까지 setup하는 것을 **사전에 막지 못함**.
도구 루프의 `simulate_turn("opp uses Calm Mind → ?")`가 제공하던 **사전 위협 탐색**이 thinking-only엔
부재. thinking은 결과를 진단할 뿐, 미래 수순을 능동적으로 차단하지 못함.

### 원인 C — 낙관적 도박

**1777 (LOSS) t14**: "Kingambit attacks first. The question is whether Pelipper survives.
Given the data, **I believe Pelipper survives**. Going with Weather Ball."
→ 도구 루프의 정박 damage calc(N-roll range) 기반이었으면 생존 확률을 정량적으로 판단할 수 있었을
위험 수용을, thinking의 추정만으로 도박. (Pelipper가 쓰러졌을 가능성)

## 종합: "thinking은 도구를 대체하는가"

- **추론 품질**: ✅ 탁월 (trace가 진짜 가상 추론). cause ②(가상 시뮬레이션) **부분 해소 관측**.
- **결정 품질**: ❌ 미달. 3가지 격차(A·B·C)로 승률 회복 실패.
- **결론**: 도구 루프의 가치는 "출력 정규화 + 가상 추론 + **사전 위협 탐색(구조적)** + 정박 damage"의
  복합. thinking은 "가상 추론" 축만 부분 커버 → 단순 치환 불가 (EXP-063·064 일관).

## 권고 (사용자 귀환 시)

1. **★ 원인 A 수정 (stateful retry)** — 단일 파일, 고임팩트, baseline+no-loop 양쪽 개선.
   가장 비용-효율적인 즉시 적용 가능 fix. 별도 EXP 없이 버그 fix 커밋 권장.
2. **원인 B (사전 추론)** — no-loop 계열 한계 확인. 향후 레버는 도구 루프 **유지** + strategy_synthesis
   강화 방향(050a 70% 천장 돌파). thinking trace 캡처(문제01 fix)는 이 분석의 관측 인프라로 **main 채용**.
3. **`parse_fail` metric 보완** — 가비지-JSON(parse 되나 의미없는 결정)을 잡기 위해 retry 발생·
   "no data" 응답을 별도 metric으로 추적 권장.
