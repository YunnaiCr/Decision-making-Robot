"""人物标签：按群隔离，来自本轮带名字的忌口约束。"""

from group_agent import orchestrator, store
from group_agent.models import (
    Availability, Budget, ChatLog, Diet, GroupState, Message, PlannerDecision,
)


def chat() -> ChatLog:
    return ChatLog(chat_id="c1", messages=[Message(i=1, who="成员1", min=900, text="我不吃花生")])


def test_diet_constraints_become_group_person_tags():
    state = GroupState(
        participants=["成员1"],
        constraints=[Diet(severity="hard", who=["成员1"], evidence="我不吃花生", avoid=["peanut"])],
    )
    result = orchestrator.run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: PlannerDecision(kind="ask", reason="先确认", questions=["哪天？"]),
        group_id="20002",
    )
    assert result.status == "needs_input"
    assert [(row["who"], row["tag"], row["kind"]) for row in store.person_tags("20002")] == [
        ("成员1", "peanut", "diet")
    ]
    assert store.person_tags("20003") == []


def test_person_tags_appear_in_state_for_their_group_only():
    store.record_person_tag("20002", "成员1", "peanut", "diet", "我不吃花生")
    text = orchestrator.format_state(GroupState(group_id="20002"))
    assert "成员1 忌口：peanut" in text
    assert "peanut" not in orchestrator.format_state(GroupState(group_id="20003"))


def test_budget_and_time_are_not_saved_as_person_tags():
    state = GroupState(
        participants=["成员1"],
        constraints=[
            Budget(severity="hard", who=["成员1"], evidence="人均最多一百", per_person_max=100),
            Availability(severity="hard", who=["成员1"], evidence="我七点以后才有空",
                         free_start_min=1140, free_end_min=1440),
        ],
    )
    orchestrator.run(
        chat(),
        understand_fn=lambda _: state,
        plan_fn=lambda _: PlannerDecision(kind="ask", reason="先确认", questions=["哪天？"]),
        group_id="20002",
    )
    assert store.person_tags("20002") == []
