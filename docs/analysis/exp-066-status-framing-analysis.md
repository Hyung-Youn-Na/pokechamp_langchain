# EXP-066 status-framing screen 분석: 상태이상 전략사고 **활성화 입증** (승률은 base 한계)

> 작성: 2026-07-03 · EXP-066 screen 4/10(2W/2L=50%, 8/10 불가·중단)
> 목적: status/utility 무브 전략 라벨 pre-compute 추가(방향 1)가 상태이상 기반 전략사고를 활성화하는가
> 상위: [`exp-064-thinking-trace-analysis.md`](exp-064-thinking-trace-analysis.md) 데미지 편향 원인 A 표현 갭

## 결론 요약

**status-framing은 상태이상/setup-견제 전략사고를 강력히 활성화**했다 (행동 10배 변화 + 진짜 견제 추론).
그러나 승률은 ~50%(EXP-064와 동일) — **no-loop base의 구조적 회귀(stateless retry·근시안)가 status-framing의 이점을 상쇄**. status-framing 자체는 유효하며, **승률로 전환하려면 표준 도구 루프(baseline)에 적용**해야.

## 핵심 증거

### 1. 행동 변화 — status/utility 무브 사용 10배 증가

| 지표 | EXP-064 (라벨 無) | EXP-066 (라벨 有) |
|------|------------------|------------------|
| status/utility 무브 사용 | 2/139 = **1.4%** | 14/97 = **14.4%** (**10×)** |
| Roar(필퇴) 사용 | 0 | **2** (t14, t20) |
| Encore(설트 고정) 사용 | 1 | **1** (t16, 명시적 견제 계획) |
| 그 외 | — | knockoff·drainingkiss·mysticalfire·voltswitch/uturn/flipturn |

→ EXP-064에선 데미지 무브 84/2 status 였던 편향이, 라벨 추가 후 status/utility 14건(그 중 setup-카운터 Roar/Encore 포함)로 반전.

### 2. 진짜 setup-견제 다단계 전략사고 (thinking trace)

**turn 14 Roar 결정** (Iron Moth +1 SpA setup 위협 감지):
> "Roar out Iron Moth to force Corviknight... in. ... When Iron Moth returns,
> **use Encore to lock it into Sludge Wave (preventing further Fiery Dance SpA boosts)**"

**Encore 추론** (다턴 시뮬레이션):
> "If I lock Iron Moth into Sludge Wave, it can't boost anymore. Turn 1/2/3: Sludge Wave..."

**필퇴 한계 인지**:
> "Roar forces Iron Moth to switch out — but Iron Moth will just come back later"

→ EXP-064(데미지 최대화, Hatterene +4/+4 방치 패배)엔 불가능했던 사고. status-framing이 setup-견제 전략을 **인지적·행동적**으로 활성화.

### 3. 승률 — 여전 ~50% (base 한계)

- 4/10 = 2W/2L = 50% (8/10 불가, 중단). EXP-064(3/6=50%)과 동일.
- status-framing이 행동을 개선했음에도 승률 미회복 → **no-loop base의 다른 회귀 원인이 지배**:
  - stateless retry 버그(원인 A, 가비지 결정) 미수정
  - no-loop 구조적 근시안(사전 위협 탐색 부재, 원인 B)
- 즉 status-framing의 이점이 base 회귀를 넘지 못함.

## 종합: "상태이상 기반 전략사고도 작동하는가?"

**YES — 강력히 작동** (사용자 질문에 대한 답):
- ✅ 라벨 표시 → ✅ thinking 인지 → ✅ 행동 변화(10×) → ✅ 진짜 견제 전략 수립
- status/utility 무브가 데미지와 **동등한 일급 옵션**으로 의사결정에 진입.

단, **승률 전환은 base에 의존** — no-loop(회귀 base) 위에선 행동 개선이 승률로 이어지지 않음.

## 권고 (사용자 귀환 시)

1. **★ status-framing을 표준 도구 루프 baseline에 적용** — 깔끔한 단일 변수("status 표현이 승률에 도움인가").
   no-loop 회귀와 분리되어 status-framing의 순수 승률 효과 측정 가능. 가장 유망한 다음 실험.
2. **stateless retry fix(원인 A) 우선 적용** — no-loop 계열·baseline 모두의 가비지 결정 제거. status-framing 실험 전 전제 조건.
3. `_STATUS_STRATEGIC_LABEL`(78종)은 **KEEPER** — 어느 경로에든 적용 가능한 순수 표현 개선(동작 변경: status 무브 가시화 only).
4. status-framing + stateful retry + (선택) 상대 setup/boost 감지 nudge를 결합한 **"전략적 방어 강화" 통합 실험**이 장기적으로 050a 70% 천장 돌파 후보.

## 비고
- EXP-065 번호 충돌(claude code plan-reconcile-detector) → 본 실험은 EXP-066으로 기록.
- screen 4/10 중단(8/10 수학적 불가) — 부분 데이터이나 행동 변화·추론 품질은 명확.
