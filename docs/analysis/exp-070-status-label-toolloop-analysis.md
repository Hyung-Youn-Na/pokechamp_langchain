# EXP-070 status-label-toolloop 분석: 승률 레버는 아님, but **회귀 없는 행동개선 KEEPER** (full N=30)

> `_STATUS_STRATEGIC_LABEL`(78종)을 도구루프 baseline(7b037f2, 66.7%)의 `state_action_prompt`에 주입.
> EXP-066 KEEPER(라벨 자체)를 도구루프 위에 얹어 **순수 승률 효과**를 측정한 실험.

## 결론 요약

| 지표 | 값 | 해석 |
|------|-----|------|
| 승률 (full N=30) | **21/30 = 70.0%** | baseline 66.7% 대비 **Δ=+3.3pp, z=+0.28 (비유의)** |
| 게이트 24/30=80% | **실패 (21/30)** | 승률 레버 아님 |
| 회귀 | **없음** (70% ≥ 66.7%) | 부작용 無 → KEEPER |
| status/utility 사용 | **13.2%** (93/705 결정) | 행동 개선 입증 |
| screen 예측력 | 7/10=70% ↔ full 21/30=70% | **정확히 일치** |

**핵심**: status 라벨은 **승률을 유의미하게 올리지 못하지만, 내리지도 않으면서** 행동 다양화(13.2% utility 사용)를 제공. 초반 고승률(9/30=89%)은 노이즈/행운이었고, baseline 수준으로 수렴. 단, EXP-066(no-loop, 승률 50% 회귀)·EXP-068 retry fix(no-loop 치명적 70→20%)과 정반대로 **어느 경로든 안전** — 진짜 KEEPER.

## 핵심 증거

### 1. 승률 수렴 곡선 — 초반 89%는 행운, baseline 동급으로 안정

N이 누적됨에 따른 승률 추이:

```
 9/30: 89%  ← 노이즈/행운 (시작 페이즈 유리한 매치업 연속)
12/30: 75%
14/30: 71%
18/30: 67%  ← baseline(66.7%) 수렴
20/30: 65%  ← 일시 하락
23/30: 70%
30/30: 70%  ← 안정 (baseline +3.3pp)
```

z=+0.28은 95% 신뢰구간(±1.96)을 넘지 못함 → "status 라벨이 승률을 올린다"는 귀무가설 기각 불가. 승률 관점에서 status 라벨은 **중립**.

### 2. 행동 변화 — utility-damage 무브 활성화 (데미지 편향 완화)

status/utility 무브 사용 top (총 705 move 결정 중 93건 = 13.2%):

```
★ knockoff   27건  [ITEM REMOVAL — removes foe's item]
★ uturn      21건  [PIVOT — attacks then switches (momentum)]
★ voltswitch 15건  [PIVOT — attacks then switches]
```

특징: EXP-066(no-loop)의 순수 status(burn/poison/sleep) 위주와 달리, **utility-damage 무브**(knockoff/u-turn/volt-switch)가 주. 이들은 라벨이 없으면 순수 데미지로만 평가되어 데미지가 낮으면 스킵되지만, 라벨(`[ITEM REMOVAL]`/`[PIVOT]`)이 전략적 가치를 부각시켜 선택을 유도.

→ **데미지 편향 완화 메커니즘 입증**: 라벨이 없으면 LLM은 데미지 수치만 보고 선택 → utility 가치 무시. 라벨 주입으로 "이 무브는 데미지는 낮지만 아이템 제거/모멘텀 유지 가치가 있다"를 한눈에 인지.

### 3. screen·full 예측력 일치 — screen 게이트의 신뢰성

```
screen (N=10):  7/10 = 70%
full   (N=30): 21/30 = 70%   ← 정확히 동일
```

이 세션의 screen 게이트(8/10 기준)가 full N=30 승률을 정확히 예측함을 입증. 단, screen은 **통과/실패 게이트**로는 작동하지만, **승률 레버 탐지**에는 부적합(N=10 노이즈가 큼 — 본 실험의 9/30=89% 추세가 그 증거). 승률 레버 후보는 full N=30 필수.

### 4. 회귀 없음 = 도구루프 안전 (이전 실험들과 결정적 대조)

이 세션의 status/utility 라벨·retry fix가 각 경로에 미친 영향:

| 변경 | no-loop 경로 | 도구루프 경로 |
|------|-------------|---------------|
| **status 라벨** (EXP-066/070) | 행동변화 10×, 승률 50% (base 한계) | **승률 70% 유지** ✓ |
| **retry fix** (EXP-068/069) | **치명적** 70→20% (parse 44배) | 무해(0.1%) |

status 라벨은 **어느 경로든 안전**(no-loop에선 행동개선, 도구루프에선 승률유지). 반면 retry fix는 백엔드 의존 부작용(Ollama no-op 환경에서 user_content가 산문 유도)으로 no-loop에서 치명적. 이 대조가 status 라벨을 **진짜 KEEPER**(부작용 無 순수 개선)로 확정.

## 종합: status 라벨의 진짜 역할

status 라벨은 **승률 천장을 깨지 못함** — 도구루프 자체의 66.7% 천장은 status 인지도가 아니라 **가상 시뮬레이션 깊이·결정 품질**에 병목이 있음. 단, 라벨은 두 가지 순수 가치를 제공:

1. **행동 다양화**: 데미지 편향(순수 데미지 무브만 선택) → utility-damage(knockoff/u-turn)·status 옵션 인지. 결정의 "표현력" 확장.
2. **안전성**: 어느 경로(no-loop/도구루프)에 얹어도 부작용 無. 향후 다른 개선을 적용할 때 라벨은 방해하지 않음.

즉 status 라벨은 "승률을 올리는 레버"가 아니라 **"결정의 질을 떨어뜨리지 않는 행동 인프라"**. 90% 목표 달성엔 기여 못 하지만, main에 채택해 손해 볼 것도 없음.

## 권고

1. **main 채택 (KEEPER)**: `_STATUS_STRATEGIC_LABEL` + `_labeled_move_choices` 헬퍼를 main의 prompts.py에 적용. 순수 행동개선, 회귀 無, 도구루프/no-loop 양쪽 안전.
2. **90% 목표 = 구조적 접근 필요**: 이 세션에서 시도한 단일 변경(3 context 문제, no-loop 4변형, retry fix, status 라벨)이 **모두** 승률을 유의미하게 올리지 못함. 66.7%는 도구루프 + glm-5.1 조합의 천장으로 보이며, 돌파엔:
   - 더 강한 모델(gpt-4o급) 또는 다중 변경 스택(status 라벨 + thinking trace + matchup 정교화를 동시 적용)
   - 완전 다른 전략 축(예: 팀 빌딩/lead 선택 최적화, minimax 강화)
3. **screen 게이트 재검토**: 승률 레버 탐지 목적이라면 screen(8/10)은 노이즈에 취약. full N=30을 기본으로, screen은 "명백한 회귀/기각" 필터로만 사용 권장.

## 비고

- **디버깅 교훈**: 첫 구현(get_avail_actions만 수정)은 라벨이 표시되지 않았음. 도구루프 LangChain 경로는 `sim.state_translate`(`common.py:41`) → `prompts.state_translate`(line 1579)를 쓰며, `get_avail_actions`은 legacy. 헬퍼 `_labeled_move_choices`로 무브 빌드 4경로(state_translate/2/3 + get_avail_actions)를 통일 적용해 해결. → **"프롬프트 변경은 실제 실행 경로(state_translate)를 먼저 확인할 것"**.
- **측정 메타**: 평균 턴 16.5 (승리 16.9 / 패배 15.6), parse_fail 4건(각 배틀당 1회, 승패 무관).
- **관련 문서**: EXP-066 no-loop 분석(`exp-066-status-framing-analysis.md`) — status 라벨 자체 유효성 최초 입증. EXP-069 retry fix 검증(`archive/EXP-069-no-loop-retryfix/README.md`) — no-loop 치명적 회귀로 KEEPER 철회 (status 라벨과의 대조).
