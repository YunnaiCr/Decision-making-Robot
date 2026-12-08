"""直接回答（kind=answer）：护栏、出口和与 research 的接线。

answer 不经过校验器，也不经过表达层，所以护栏守三件事：
本轮必须先联网查过；必须给出可引用的来源（research 没给来源也不许答）；
正文要过形状检查（空值、换行、句数）。
"""

import pytest
from pydantic import ValidationError

from group_agent import research as research_api
from group_agent.models import (
    ActionRequest,
    AnswerDraft,
    ChatLog,
    FinalDraft,
    FinalPlan,
    GroupState,
    PlannerDecision,
    Slot,
)
from group_agent.orchestrator import format_state, run
from group_agent.verifier import PRICE_KEY

RESEARCH_KEY = 'research {"question": "北京下雨天 8 个人能干嘛"}'
CITED = "https://example.com/indoor"


def research_fact(citations=None):
    return {
        "answer": "可以去室内展馆、桌游店或剧本杀。",
        "citations": [CITED] if citations is None else citations,
        "sources": [{"title": "室内清单", "url": CITED, "snippet": "展馆、桌游"}],
        "provider": "perplexity",
    }


def final_draft():
    return FinalDraft(
        participants=["小明"],
        slots=[
            Slot(
                start_min=900,
                end_min=1020,
                activity="board_game",
                place_id="p001",
                place_name="骰子桌游",
                attrs={PRICE_KEY: 45},
            )
        ],
    )


def answer(text="建议去室内展馆、桌游店或剧本杀。", citations=None):
    return PlannerDecision(
        kind="answer",
        answer=AnswerDraft(text=text, citations=[CITED] if citations is None else citations),
    )


def chat() -> ChatLog:
    return ChatLog(chat_id="answer-test")


def test_answer_returns_directly_without_express():
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})
    steps = []

    def plan(_state):
        steps.append(1)
        return answer()

    def explode(*args):
        raise AssertionError("answer 不该走 express")

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=explode,
    )
    assert plan_result.status == "answered"
    assert plan_result.message.startswith("建议去室内")
    assert plan_result.citations == [CITED]
    assert plan_result.slots == []
    assert len(steps) == 1


def test_answer_requires_research_first():
    state = GroupState(participants=["小明"])

    def plan(current):
        if not current.answer_failures:
            return answer()
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("research" in item for item in state.answer_failures)
    # 回答被打回不是方案被否：这条不能占方案的无解次数
    assert state.rejections == []


def test_answer_rejects_citation_not_returned_by_research():
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})

    def plan(current):
        if not current.answer_failures:
            return answer(citations=["https://made-up.example/x"])
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("来源" in item for item in state.answer_failures)


def test_answer_without_citation_is_rejected_when_research_has_sources():
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})

    def plan(current):
        if not current.answer_failures:
            return answer(citations=[])
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("citations" in item for item in state.answer_failures)


def test_answer_is_rejected_when_research_returned_no_sources():
    """research 没给来源时不能放行：没有可引用的东西，硬答就是凭记忆编。"""
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact(citations=[])})

    def plan(current):
        if not current.answer_failures:
            return answer(citations=[])
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("没有给出可引用的来源" in item for item in state.answer_failures)


def test_answer_can_cite_a_fetched_page():
    """只抓了页面、没做 research，也可以基于读到的页面回答。"""
    key = 'fetch_page {"url": "https://example.com/indoor"}'
    state = GroupState(
        participants=["小明"],
        facts={
            key: {
                "url": "https://example.com/indoor",
                "requested_url": "https://example.com/indoor",
                "title": "室内清单",
                "text": "展馆、桌游、剧本杀。",
                "truncated": False,
            }
        },
    )
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(citations=["https://example.com/indoor"]),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert plan_result.citations == ["https://example.com/indoor"]


def test_answer_decision_requires_payload():
    with pytest.raises(ValidationError):
        PlannerDecision(kind="answer")


def test_answered_plan_serialises_citations():
    data = FinalPlan(
        status="answered", message="建议去展馆。", citations=[CITED]
    ).model_dump(mode="json")
    assert data["status"] == "answered"
    assert data["citations"] == [CITED]


def test_research_then_answer_end_to_end(monkeypatch):
    """先 act=research，再 answer：引用来自 research 事实，不需要真 key。"""
    monkeypatch.setattr(
        research_api,
        "ask",
        lambda question, limit=5: research_fact(),
    )
    state = GroupState(participants=["小明"])

    def plan(current):
        if not current.facts:
            return PlannerDecision(
                kind="act",
                action=ActionRequest(
                    tool="research",
                    arguments={"question": "北京下雨天 8 个人能干嘛"},
                ),
            )
        # 只看 research 事实，不自己编 URL
        fact = next(value for key, value in current.facts.items() if key.startswith("research "))
        return answer(citations=[fact["citations"][0]])

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert plan_result.citations == [CITED]
    assert plan_result.message.startswith("建议去室内")


def test_answer_with_newline_is_rejected():
    """answer 也是发到群里的一段话：换行会被打回。"""
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})

    def plan(current):
        if not current.answer_failures:
            return answer(text="建议一：去展馆。\n建议二：桌游。")
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("换行" in item for item in state.answer_failures)


SIX_SENTENCES = "去展馆。也可桌游。剧本杀也行。避开户外。早点订位。雨天备选商场。"


def test_answer_sentence_limit_is_six():
    """6 句放行、7 句打回：上限和 planning 规则里的数字是同一个。"""
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})
    passed = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(text=SIX_SENTENCES),
        express_fn=lambda *args: "x",
    )
    assert passed.status == "answered"

    state2 = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})

    def plan(current):
        if not current.answer_failures:
            return answer(text=SIX_SENTENCES + "再带把伞。")
        return PlannerDecision(kind="final", draft=final_draft())

    rejected = run(
        chat(),
        understand_fn=lambda _: state2,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert rejected.status == "ok"
    assert any("超过 6 句" in item for item in state2.answer_failures)


def test_answered_message_carries_unknowns():
    """群里提过、没落成约束的要求，不能因为走 answer 就消失。"""
    state = GroupState(
        participants=["小明"],
        unknowns=["别太吵", "能坐得下 8 个人"],
        facts={RESEARCH_KEY: research_fact()},
    )
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert "（没确认：别太吵；能坐得下 8 个人）" in plan_result.message


def test_unknowns_are_not_repeated_when_the_model_says_them():
    state = GroupState(participants=["小明"], unknowns=["别太吵"], facts={RESEARCH_KEY: research_fact()})
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(text="建议去展馆，找个别太吵的场子。"),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert "没确认" not in plan_result.message


def test_unknowns_never_inject_a_line_break():
    """提醒是补上去的，不能反过来破坏「一段话、不换行」这个约束。"""
    state = GroupState(
        participants=["小明"],
        unknowns=["别太吵\n最好有包间"],
        facts={RESEARCH_KEY: research_fact()},
    )
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert "\n" not in plan_result.message
    assert "别太吵 最好有包间" in plan_result.message


def test_unknowns_are_redacted_before_reaching_the_group():
    """这段是我们自己拼进群消息的，出群前先过 privacy。"""
    state = GroupState(
        participants=["小明"],
        unknowns=["有事打 13800138000"],
        facts={RESEARCH_KEY: research_fact()},
    )
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert "13800138000" not in plan_result.message
    assert "138****8000" in plan_result.message


def test_bad_answers_stop_with_a_real_reason():
    """连答三次不合格：收手时说真实原因，不是「试了几次都不满足条件」。"""
    state = GroupState(participants=["小明"])
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "infeasible"
    assert "还没有联网结果" in plan_result.message
    assert len(state.answer_failures) == 3
    assert state.rejections == []


def test_answer_failure_is_visible_to_the_planner():
    """原因必须进提示词，否则模型只会重复同一种错。"""
    state = GroupState(participants=["小明"], answer_failures=["还没有联网结果"])
    assert "还没有联网结果" in format_state(state)
