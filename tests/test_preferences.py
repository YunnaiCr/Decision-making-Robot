"""preference 约束：avoid 校验、want 只参考；长期项按群记住，下次带进同一份 constraints。"""

import pytest

from group_agent import llm, orchestrator, store, verifier
from group_agent.models import (
    Budget, Candidate, ChatLog, FinalDraft, GroupState, Message, PersonNote,
    PlannerDecision, Preference, Slot,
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


def test_context_is_part_of_preference_identity():
    a = Preference(severity="soft", evidence="x", want=["安静"], context="餐厅", scope="long_term")
    b = Preference(severity="soft", evidence="x", want=["安静"], context="音乐会", scope="long_term")
    same = Preference(severity="soft", evidence="别的话", want=["安静"], context="餐厅")
    assert orchestrator.constraint_key(a) != orchestrator.constraint_key(b)
    assert orchestrator.constraint_key(a) == orchestrator.constraint_key(same)


def test_person_notes_are_remembered_and_loaded_per_group():
    note = PersonNote(who="成员1", text="耳朵不太好，怕吵", evidence="我耳朵不太好")
    state = GroupState(participants=["成员1"], person_notes=[note])
    seen = {}

    def capture(s):
        seen["notes"] = [n.text for n in s.person_notes]
        seen["text"] = orchestrator.format_state(s)
        return _ask(s)

    orchestrator.run(_chat(), understand_fn=lambda _: state, plan_fn=capture, group_id="20002")
    assert store.remembered_person_notes("20002")
    assert store.remembered_person_notes("20003") == []
    assert "耳朵不太好" in seen["text"]
    assert "关于成员的事实" in seen["text"]

    orchestrator.run(_chat(), understand_fn=lambda _: GroupState(participants=["成员1"]),
                     plan_fn=capture, group_id="20002")
    assert seen["notes"] == ["耳朵不太好，怕吵"]


def test_extract_rejects_evidence_not_in_chat(monkeypatch):
    bad = {"participants": ["成员1"], "add_constraints": [
        {"kind": "preference", "severity": "hard", "who": ["成员1"],
         "evidence": "编的原话", "avoid": ["peanut"]}]}
    monkeypatch.setattr(llm, "complete_json",
                        lambda **kwargs: llm.LLMResult(data=bad, tokens=0, ms=0))
    with pytest.raises(RuntimeError):
        orchestrator.extract(ChatLog(chat_id="c", messages=[
            Message(i=1, who="成员1", min=1, text="我不吃花生")]))


def test_long_term_entries_get_a_timestamp_and_notes_show_it():
    state = GroupState(participants=["成员1"], constraints=[
        Preference(severity="hard", who=["成员1"], evidence="我不吃花生", avoid=["peanut"],
                   scope="long_term")],
        person_notes=[PersonNote(who="成员1", text="耳朵不太好", evidence="我耳朵不太好")])
    seen = {}

    def capture(s):
        seen["state_text"] = orchestrator.format_state(s)
        return _ask(s)

    orchestrator.run(_chat(), understand_fn=lambda _: state, plan_fn=capture, group_id="20002")
    assert '"saved_at": "' in seen["state_text"]
    assert "记于" in seen["state_text"]
    saved = store.remembered_constraints("20002")[0]
    assert '"saved_at"' in saved and '"saved_at": ""' not in saved


def test_consolidate_memories_merges_and_rewrites(monkeypatch):
    old = Preference(severity="soft", who=["成员1"], evidence="喜欢安静", want=["安静"],
                     context="餐厅", scope="long_term")
    store.remember_constraint("20002", orchestrator.constraint_key(old),
                              old.model_dump_json(exclude={"id"}, exclude_none=True))
    store.remember_person_note("20002", "n1",
                               PersonNote(who="成员1", text="耳朵不太好", evidence="我耳朵不太好").model_dump_json(exclude_none=True))
    store.remember_constraint("20003", "keep", '{"kind": "preference", "text": "别的群"}')

    def fake_complete(**kwargs):
        return llm.LLMResult(data={
            "preferences": [{"who": ["成员1"], "want": ["安静"], "avoid": [],
                             "severity": "soft", "context": "餐厅", "evidence": "餐厅安静点"}],
            "person_notes": [{"who": "成员1", "text": "耳朵不太好", "evidence": "我耳朵不太好"}],
        }, tokens=1, ms=1)

    monkeypatch.setattr(llm, "complete_json", fake_complete)
    message = orchestrator.consolidate_memories("20002")
    assert "已整理" in message
    assert len(store.remembered_constraints("20002")) == 1
    assert len(store.remembered_person_notes("20002")) == 1
    assert store.remembered_constraints("20003") != []
