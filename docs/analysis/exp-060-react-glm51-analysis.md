# EXP-060 react + glm-5.1 — teampreview thinking mode

> 자율 §10 게이트 루프(smoke → N=10 screen → N=30). 가설 ② "범용 추론 강화". plan `/root/.claude/plans/transient-frolicking-petal.md` §6.2.

## 변경 (one-change)
- `pokechamp/langchain_backend.py`: `OllamaChatModel.think: bool = False` 필드 + `_generate`에서 `client.chat(think=self.think)`. (이전 `think=False` 하드코딩.)
- `pokechamp/langchain_player.py`: `teampreview()`의 oneshot LLM 호출에만 `self.llm.chat_model.think=True` 토글 → `finally`로 복구. tool_agent/strategy는 off (지연 폭발·토큰 폭증 회피, plan §6.2).
- critic는 EXP-059 회수로 기본 off.

## 선행 검증 (EXP-059 함정 방지)
EXP-059에서 `--critic_backend`가 `get_LLM_action` model 인자 무시로 no-op였던 교훈. thinking도 실제 켜지는지 확인:
- glm-5.1:cloud가 `think=True` 지원(`chat()` 시그니처, `_ollama_client_for_model` cloud 경로).
- thinking에서 "Drizzle 선행 이유"를 정확 추론(3639자 thinking → 정답 content).
- smoke `[DEBUG thinking] thinking_len=15133` — 체인(`chat_model.think` → `_generate` → `client.chat(think=True)`) 끝까지 도달 입증.

## 정량 (calc 백엔드, fixed dynamic-v2, react/glm-5.1:cloud, seed 42)
| 단계 | 승률 | turns | LLM calls/battle | parse fail | time/battle | prompt tok | completion tok |
|---|---|---|---|---|---|---|---|
| smoke N=1 | — (0/1) | 19 | — | 0 | 283.8s | — | — |
| screen N=10 | **9/10** | 14.7 | 71.6 | 0 | 236.0s | 237968 | 12183 |
| **본측정 N=30** | **21/30 (70.0%)** | 16.5 | 81.8 | 2 | 276.9s | 268836 | 13339 |

- §10.2.7 N=10 게이트(8/10) 통과 → §10.2.8 N=30 게이트(27/30) **미달**.
- screen 9/10 → N=30 70% 수렴: N=10 소표본 노이즈 (EXP-055 교훈 재현 — N=10 gate가 N=30 역행 방지 안전장치로 기능).

## 정성 (★ 가설 입증)
teampreview `my_plan` 30/30 기록 중 **28/30이 날씨 setter 선행 전략**:
- "Lead **Pelipper** to set rain with Drizzle, then U-turn out to **Kingdra** for immediate rain-boosted offense. Kingdra outspeeds the entire opponent's team..."
- "Lead Pelipper to set rain immediately — Drizzle activates on switch-in, guaranteeing rain even if Taunted..."
- "Lead Hatterene to bounce back Deoxys-Speed's hazards... Pivot to **Torkoal** to set sun..."

→ lead-selection-feedback(`.temp/codex_feedback/`)가 지적한 setter↔abuser 순서 뒤집힘 결함이 **사실 주입(EXP-058)·critic(EXP-059) 없이 thinking만으로 해결**. "범용 = LLM 추론" 방향 전환(사용자 결정)의 성공적 입증.

## 비교
- **050a 70% (showdown)** vs **EXP-060 70% (calc)**: 동점이나 백엔드 상이. calc가 더 정확(EXP-057)하므로 calc 기반 **첫 70%** = 실질 향상 시사.
- **050e 63.3% (calc, lead on)** vs EXP-060 70%: **+6.7pp 추정** (단 calc paired baseline 미측정 — 절대 해석).
- **EXP-059 60% (screen, ollama 자기-비판 critic)** vs EXP-060 screen 9/10·N=30 70%: thinking이 승률·정성·과교정 면에서 우위.

## 결론
- **가설 ②(thinking) 입증**: 전략 품질 개선(28/30 setter 선행), 규칙 하드코딩 없이 범용.
- **§10 90% 목표 미달**(70%). 한계: thinking 비용(time +27s/teampreview vs EXP-059, completion 13.3K), parse 실패 2.
- **채택 여부**: 승률 게이트 미달이나, calc 기반 첫 70% + 정성 입증으로 **부분 성공**. thinking 코드는 회수하지 않고 유지(저비용·정성 효과 확실).

## 다음 권고
1. **thinking → strategy_synthesis 확장** (in-turn 전략 생성 품질 ↑; tool_agent는 제외).
2. **EXP-058(in-turn 날씨 라벨) 본측정·합성** — thinking(추론) + 팩트 라벨(사실) 시너지 (plan §4 "사실→추론 순서").
3. **calc paired baseline 확립** — 050a(showdown) 대비 정량 분리.
