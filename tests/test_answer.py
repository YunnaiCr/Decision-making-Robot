"""直接回答（kind=answer）：护栏、出口和与 research 的接线。

answer 不经过校验器，所以这里重点是两条护栏：
本轮必须先有 research 事实；引用必须真的来自 research。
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
from group_agent.orchestrator import run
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
        if not current.rejections:
            return answer()
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("research" in item for item in state.rejections)


def test_answer_rejects_citation_not_returned_by_research():
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})

    def plan(current):
        if not current.rejections:
            return answer(citations=["https://made-up.example/x"])
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("来源" in item for item in state.rejections)


def test_answer_without_citation_is_rejected_when_research_has_sources():
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact()})

    def plan(current):
        if not current.rejections:
            return answer(citations=[])
        return PlannerDecision(kind="final", draft=final_draft())

    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "好的",
    )
    assert plan_result.status == "ok"
    assert any("citations" in item for item in state.rejections)


def test_answer_can_skip_citations_when_research_had_none():
    """research 本身没给来源时，不强迫编一个出来。"""
    state = GroupState(participants=["小明"], facts={RESEARCH_KEY: research_fact(citations=[])})
    plan_result = run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: answer(citations=[]),
        express_fn=lambda *args: "x",
    )
    assert plan_result.status == "answered"
    assert plan_result.citations == []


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
