"""preference 约束：avoid 校验、want 只参考；长期项按群记住，下次带进同一份 constraints。"""

from group_agent import orchestrator, store, verifier
from group_agent.models import (
    Budget, Candidate, ChatLog, FinalDraft, GroupState, Message, PlannerDecision,
    Preference, Slot,
)


def _chat():
    return ChatLog(chat_id="c1", messages=[Message(i=1, who="成员1", min=900, text="我不吃花生")])


def _ask(_state):
    return PlannerDecision(kind="ask", reason="先确认", questions=["哪天？"])


def test_want_only_preference_is_reference_only():
    c = Preference(id="c1", severity="hard", evidence="想安静点", want=["安静"])
    draft = FinalDraft(participants=["成员1"], slots=[
        Slot(start_min=900, end_min=960, activity="dinner", place_id="p001")])
    result = verifier.verify([c], draft, {}, [])
    assert result.passed and not result.violations and not result.undecided


def test_avoid_still_blocks_a_hit():
    place = Candidate(place_id="amap-hot", name="辣店", category="restaurant", tags=["spicy"])
    c = Preference(id="c1", severity="hard", who=["成员1"], evidence="不吃辣", avoid=["spicy"])
    draft = FinalDraft(participants=["成员1"], slots=[
        Slot(start_min=900, end_min=960, activity="dinner", place_id="amap-hot")])
    result = verifier.verify([c], draft, {"amap-hot": place}, [place])
    assert not result.passed and result.violations


def test_long_term_preference_is_remembered_and_loaded_for_the_same_group():
    state = GroupState(participants=["成员1"], constraints=[
        Preference(severity="hard", who=["成员1"], evidence="我不吃花生", avoid=["peanut"],
                   scope="long_term")])
    orchestrator.run(_chat(), understand_fn=lambda _: state, plan_fn=_ask, group_id="20002")
    assert len(store.remembered_constraints("20002")) == 1
    assert store.remembered_constraints("20003") == []

    seen = {}

    def capture(s):
        seen["constraints"] = s.constraints
        seen["state_text"] = orchestrator.format_state(s)
        return _ask(s)

    orchestrator.run(_chat(), understand_fn=lambda _: GroupState(participants=["成员1"]),
                     plan_fn=capture, group_id="20002")
    assert [c.kind for c in seen["constraints"]] == ["preference"]
    assert seen["constraints"][0].scope == "long_term"
    assert seen["constraints"][0].avoid == ["peanut"]
    assert '"scope": "long_term"' in seen["state_text"]


def test_current_preference_wins_over_a_remembered_duplicate():
    old = Preference(severity="hard", who=["成员1"], evidence="旧原话", avoid=["peanut"],
                     scope="long_term")
    store.remember_constraint("20002", orchestrator.constraint_key(old),
                              old.model_dump_json(exclude={"id"}, exclude_none=True))
    state = GroupState(participants=["成员1"], constraints=[
        Preference(severity="hard", who=["成员1"], evidence="新原话", avoid=["peanut"])])
    seen = {}

    def capture(s):
        seen["constraints"] = s.constraints
        return _ask(s)

    orchestrator.run(_chat(), understand_fn=lambda _: state, plan_fn=capture, group_id="20002")
    assert len(seen["constraints"]) == 1
    assert seen["constraints"][0].evidence == "新原话"
    assert seen["constraints"][0].scope == "run"


def test_only_preference_is_persisted_as_long_term():
    state = GroupState(participants=["成员1"], constraints=[
        Budget(severity="hard", evidence="人均一百", per_person_max=100, scope="long_term")])
    orchestrator.run(_chat(), understand_fn=lambda _: state, plan_fn=_ask, group_id="20002")
    assert store.remembered_constraints("20002") == []
