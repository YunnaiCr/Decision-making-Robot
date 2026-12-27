"""语言示例的离线契约回归；不把这些检查当作真实模型的行为评测。"""

import copy
import json
import re

import pytest

from group_agent import llm, orchestrator, tools
from group_agent.minutes import Minutes, build_facts
from group_agent.models import (
    ActionRequest, Candidate, ChatLog, FinalDraft, FinalPlan, GroupState,
    PlannerDecision, Slot, StateDelta, Verdict, VerificationResult,
)
from group_agent.prompts import express, memory, minutes as minutes_prompt, planning, understanding, vocab
from group_agent.verifier import PRICE_KEY, verify


@pytest.fixture(autouse=True)
def _isolated_remote_candidates(monkeypatch):
    # Remote examples must not inherit candidates registered by another scenario.
    monkeypatch.setattr(tools, "_remote", {})


@pytest.fixture
def offline_routes(monkeypatch):
    calls = []

    def route(mode, origin, destination, **options):
        calls.append({"mode": mode, "origin": origin, "destination": destination, **options})
        return {"distance_m": 1200, "duration_s": 900, "walk_distance_m": 1200,
                "cost": None, "steps": 2}

    monkeypatch.setattr(tools.sources, "amap_route", route)
    return calls


def _register_remote_candidates(state):
    tools.remember_remote([option for group in state.found.values() for option in group
                           if option.attrs.get("source") == "amap"])


def _chat(example):
    messages = []
    for index, line in enumerate(example["chat"], 1):
        head, text = line.split("：", 1)
        messages.append({"i": index, "who": head.split(" ", 1)[1], "min": index, "text": text})
    return ChatLog(chat_id="synthetic", messages=messages)


def _scenario(case):
    return next(example for example in planning.EXAMPLES if example["case"] == case)


@pytest.mark.parametrize("example", understanding.EXAMPLES, ids=lambda example: example["note"])
def test_understanding_examples_have_grounded_constraints(example):
    chat = _chat(example)
    delta = StateDelta.model_validate(example["delta"])
    assert delta.date is None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", delta.date)
    assert len(delta.participants) == len(set(delta.participants))
    assert set(delta.participants) <= {message.who for message in chat.messages}
    for constraint in delta.add_constraints:
        assert constraint.id == ""
        assert set(constraint.who) <= set(delta.participants)
        assert any(constraint.evidence in message.text for message in chat.messages)
        if constraint.scope == "long_term":
            assert constraint.kind == "preference" and constraint.who
            for who in constraint.who:
                assert any(m.who == who and constraint.evidence in m.text for m in chat.messages)
    for note in delta.person_notes:
        assert note.who in delta.participants
        assert any(m.who == note.who and note.evidence in m.text for m in chat.messages)
    assert delta.drop_constraints == []  # these examples contain no historical ids


def test_withdrawn_person_leaves_no_personal_requirements():
    delta = StateDelta.model_validate(understanding.EXAMPLES[1]["delta"])
    assert delta.participants == ["小可"]
    assert not any("阿黄" in item or "包间" in item for item in delta.unknowns)
    assert all("阿黄" not in constraint.who for constraint in delta.add_constraints)


def test_new_activity_and_numeric_preference_are_preserved():
    delta = StateDelta.model_validate(understanding.EXAMPLES[2]["delta"])
    activity, budget = delta.add_constraints
    assert activity.want == ["pottery"]
    assert activity.severity == budget.severity == "soft"
    assert budget.per_person_max == 100
    assert any("硬要求" in item and "必须有包间" in item for item in delta.unknowns)
    assert all("10" not in item for item in delta.unknowns)  # no invented distance threshold


def test_activity_alternatives_are_not_conjunctive_constraints():
    # 按 note 找示例，不按索引：以后加示例不会把这条测试打挂
    example = next(item for item in understanding.EXAMPLES if "二选一" in item["note"])
    delta = StateDelta.model_validate(example["delta"])
    assert delta.add_constraints == []
    assert any("二选一" in item for item in delta.unknowns)


def test_activity_suggestion_and_preference_do_not_impose_dinner():
    example = next(item for item in understanding.EXAMPLES if "不自动确认" in item["note"])
    delta = StateDelta.model_validate(example["delta"])
    activities = [constraint for constraint in delta.add_constraints if constraint.kind == "activity"]
    assert len(activities) == 1
    assert activities[0].want == ["board_game"] and activities[0].severity == "soft"
    preference = next(constraint for constraint in delta.add_constraints
                      if constraint.kind == "preference")
    assert preference.avoid == ["hotpot"] and preference.severity == "hard"
    assert any("用餐" in item and "未确认" in item for item in delta.unknowns)


def test_novel_attributes_remain_grounded_natural_language():
    example = next(item for item in understanding.EXAMPLES if "陌生属性" in item["note"])
    delta = StateDelta.model_validate(example["delta"])
    wants = [c for c in delta.add_constraints if c.kind == "preference"]
    assert len(wants) == 2 and all(c.severity == "soft" for c in wants)
    assert wants[0].want == ["能坐着聊天的地方"]
    assert wants[1].want == ["灯光柔和些"]
    assert any("阿青的硬要求" in item and "必须不用搬车" in item for item in delta.unknowns)
    assert all("小禾的偏好" not in item for item in delta.unknowns)
    assert all(not re.search(r"\d", item) for item in delta.unknowns)


def test_current_chat_correction_replaces_old_requirements():
    example = next(item for item in understanding.EXAMPLES if "已撤回要求" in item["note"])
    delta = StateDelta.model_validate(example["delta"])
    budget = next(constraint for constraint in delta.add_constraints if constraint.kind == "budget")
    assert budget.per_person_max == 150 and budget.severity == "hard"
    assert budget.evidence in _chat(example).messages[-1].text
    preference = next(constraint for constraint in delta.add_constraints
                      if constraint.kind == "preference")
    assert preference.want == ["安静些"] and preference.severity == "soft"
    assert all("包间" not in item for item in delta.unknowns)
    assert delta.unknowns == []


def test_person_note_and_context_example_is_grounded():
    example = next(item for item in understanding.EXAMPLES if "人物事实" in item["note"])
    delta = StateDelta.model_validate(example["delta"])
    assert [note.text for note in delta.person_notes] == ["耳朵不太好，怕吵"]
    prefs = [c for c in delta.add_constraints if c.kind == "preference"]
    assert [c.context for c in prefs] == ["音乐会", "餐厅"]
    assert all(c.scope == "long_term" and c.severity == "soft" for c in prefs)


@pytest.mark.parametrize("label, expected_run, expected_saved", [
    ("同一句区分", [("阿青", "hard", [], ["spicy"])], [("阿青", "soft", ["坐窗边"], [])]),
    ("转述、玩笑", [("阿青", "soft", ["安静"], [])], []),
    ("拒绝记忆", [("小禾", "soft", ["靠窗"], [])], [("阿青", "hard", [], ["peanut"])]),
])
def test_memory_examples_round_trip_through_group_store(monkeypatch, label, expected_run, expected_saved):
    example = next(item for item in understanding.EXAMPLES if label in item["note"])
    chat = _chat(example)

    def complete(system, user, schema):
        assert system == understanding.SYSTEM
        assert user.startswith(understanding.RULES) and user.endswith(orchestrator.format_chat(chat))
        return llm.LLMResult(data=copy.deepcopy(example["delta"]), tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", complete)
    state = orchestrator.understand(chat)
    state.group_id = chat.chat_id
    assert not state.person_notes
    assert all(c.kind == "preference" for c in state.constraints)
    assert [(c.who[0], c.severity, c.want, c.avoid) for c in state.constraints
            if c.scope == "run"] == expected_run
    orchestrator.remember_long_term_constraints(state)
    later = GroupState(group_id=state.group_id, participants=state.participants)
    orchestrator.load_remembered_constraints(later)
    assert [(c.who[0], c.severity, c.want, c.avoid) for c in later.constraints] == expected_saved
    if any("peanut" in c.avoid for c in later.constraints):
        assert any("花生" in item and "核实" in item for item in state.unknowns)


@pytest.mark.parametrize("module", [understanding, planning, express, memory], ids=lambda m: m.__name__)
def test_counter_examples_reach_the_prompt(module):
    rules = planning.build_rules("") if module is planning else module.RULES
    assert module.COUNTER_EXAMPLES
    for pair in module.COUNTER_EXAMPLES:
        assert set(pair) == {"input", "wrong", "why", "correct"}
        assert all(value and json.dumps(value, ensure_ascii=False) in rules for value in pair.values())
        assert pair["wrong"] != pair["correct"]


def test_allergy_label_preserves_the_food_not_a_similar_food():
    delta = StateDelta.model_validate(understanding.EXAMPLES[0]["delta"])
    preference = next(constraint for constraint in delta.add_constraints
                      if constraint.kind == "preference")
    assert preference.avoid == ["seafood"]
    assert preference.severity == "hard"
    assert vocab.AVOID_ALIASES["花生"] != vocab.AVOID_ALIASES["海鲜"]


@pytest.mark.parametrize("example", planning.EXAMPLES, ids=lambda example: example["case"])
def test_planning_examples_follow_runtime_schema(example):
    state = GroupState.model_validate(example["state"])
    decision = PlannerDecision.model_validate(example["decision"])
    assert (decision.answer is not None) == (decision.kind == "answer")
    if decision.kind == "act":
        assert decision.draft is None and decision.questions == []
        assert decision.action.why
    elif decision.kind == "final":
        assert decision.action is None and decision.questions == []
        assert decision.draft.participants == state.participants
        assert decision.draft.date == state.date
    elif decision.kind == "answer":
        assert decision.action is None and decision.draft is None and decision.questions == []
        assert 1 <= len(decision.answer.citations) <= 3
        assert len(decision.answer.text) <= 300
        assert orchestrator.answer_problem(state, decision.answer) == ""
    else:
        assert decision.action is None and decision.draft is None
    assert decision.reason


def _rendered_decisions(rules):
    return [json.loads(line) for line in re.findall(r"^决定：\n(.+)$", rules, re.MULTILINE)]


def test_location_clues_preserve_scope_without_predicted_lookup_results():
    example = next(e for e in understanding.EXAMPLES if "补齐出发地" in e["note"])
    delta = StateDelta.model_validate(example["delta"])
    location, limit = delta.unknowns
    assert "青禾学院东门" in location and "未确认" not in location and "坐标" not in location
    assert "到第一站步行最多20分钟或骑车最多10分钟" in limit and "硬要求" in limit
    assert not delta.add_constraints and not delta.person_notes
    unclear = next(e for e in understanding.EXAMPLES if "地标缺少参照" in e["note"])
    question, access = StateDelta.model_validate(unclear["delta"]).unknowns
    assert "哪个地点" in question and "电梯" in access and "硬要求" in access


def test_answer_and_minutes_counter_examples_reach_the_prompt():
    for pairs, rules in [
        (planning.ANSWER_COUNTER_EXAMPLES, planning.build_rules(tools.describe_tools())),
        (minutes_prompt.COUNTER_EXAMPLES, minutes_prompt.RULES),
    ]:
        assert pairs
        for pair in pairs:
            assert set(pair) == {"input", "wrong", "why", "correct"}
            assert all(value and json.dumps(value, ensure_ascii=False) in rules for value in pair.values())
            assert pair["wrong"] != pair["correct"]


def test_full_menu_renders_all_examples_and_five_exits():
    menu = tools.describe_tools()
    rules = planning.build_rules(menu)
    assert rules.count(menu) == 1
    decisions = _rendered_decisions(rules)
    assert decisions == [example["decision"] for example in planning.EXAMPLES]
    assert {d["kind"] for d in decisions} == {"act", "final", "ask", "give_up", "answer"}


def test_candidate_only_menu_excludes_route_evidence_and_local_examples():
    from experiments.qq_bridge.worker import ALLOWED as available

    rules = planning.build_rules(tools.describe_tools(only=available))
    assert "禁止 answer" in rules
    assert all(name not in rules for name in ("research", "fetch_page", "catalog", "search_options",
                                               "check_plan", "route", "find_place", "p001", "p004"))
    assert all(pair["input"] not in rules for pair in planning.ANSWER_COUNTER_EXAMPLES)
    decisions = _rendered_decisions(rules)
    assert {d["kind"] for d in decisions} == {"act", "final", "ask", "give_up"}
    assert _scenario("remote")["decision"] in decisions
    for decision in decisions:
        if decision["kind"] == "act":
            assert decision["action"]["tool"] in available
        if decision["kind"] == "final":
            slot, = decision["draft"]["slots"]
            assert slot["place_id"].startswith("amap-")


@pytest.mark.parametrize("tool, case", [("research", "answer_research"), ("fetch_page", "answer_page")])
def test_either_web_tool_alone_teaches_only_its_own_evidence(tool, case):
    # fetch_page 的工具说明也提到 research，但不代表可以调用它。
    rules = planning.build_rules(tools.describe_tools(only={tool}))
    decisions = _rendered_decisions(rules)
    assert [d for d in decisions if d["kind"] == "answer"] == [_scenario(case)["decision"]]
    assert all(d["action"]["tool"] == tool for d in decisions if d["kind"] == "act")
    assert ("先 act 调 research" in rules) == (tool == "research")
    assert ("fetch_page 只核对" in rules) == (tool == "fetch_page")
    assert "find_place" not in rules


@pytest.mark.parametrize("menu", ["", "没有签名，只提到 research(question) 和 weather(city)"])
def test_no_recognized_signatures_does_not_enable_actions_or_answers(menu):
    rules = planning.build_rules(menu)
    assert "禁止 act" in rules and "禁止 answer" in rules
    assert {d["kind"] for d in _rendered_decisions(rules)} == {"ask", "give_up"}


def test_new_tool_needs_no_prompt_registration_or_substring_matching():
    menu = "   - research_notes(weather=None) -> dict：读取笔记，不调用 research(question)"
    rules = planning.build_rules(menu + "\n补充文字：fetch_page(url) -> dict")
    assert menu in rules and "补充文字" not in rules and "禁止 act" not in rules
    assert "禁止 answer" in rules
    assert not any(d["kind"] in {"act", "answer"} for d in _rendered_decisions(rules))


def test_partial_menu_filters_missing_evidence_and_failure_dependencies():
    rules = planning.build_rules(tools.describe_tools(only={"search_remote", "distance", "estimate_cost"}))
    assert _scenario("remote_cost")["note"] in rules
    assert _scenario("route_fallback")["note"] not in rules
    assert "route" not in rules and "check_plan" not in rules
    assert "weather" not in rules and "catalog" not in rules
    local = planning.build_rules(tools.describe_tools(only={"search_options", "estimate_cost"}))
    assert _scenario("cost")["note"] not in local  # 还缺示例中的两地路程事实
    assert _scenario("remote_cost")["note"] not in local


@pytest.mark.parametrize("example", [example for example in planning.EXAMPLES
                                   if example["decision"]["kind"] == "act"],
                         ids=lambda example: example["case"])
def test_example_tool_requests_run_offline(example, monkeypatch, offline_routes):
    # External examples use injected fake sources, never credentials or a live network.
    from group_agent.models import Candidate

    monkeypatch.setattr(tools.sources, "amap_places", lambda keyword, city, limit=5, classify=None: [
        Candidate(place_id="amap-synthetic", name="虚构陶艺地点", category="pottery_studio",
                  attrs={"source": "amap"})])
    monkeypatch.setattr(tools.sources, "amap_weather", lambda city, date=None: {"city": city, "weather": "晴"})
    monkeypatch.setattr(tools.research_api, "ask", lambda question, limit: {"answer": "离线示例", "citations": []})
    state = GroupState.model_validate(example["state"])
    _register_remote_candidates(state)
    action = ActionRequest.model_validate(example["decision"]["action"])
    observation = tools.dispatch(action, tools.ToolContext(state))
    assert observation.ok, observation.error
    assert observation.data


@pytest.mark.parametrize("example", planning.EXAMPLES, ids=lambda example: example["case"])
def test_planning_example_data_matches_available_tool_evidence(example, monkeypatch, offline_routes):
    state = GroupState.model_validate(example["state"])
    _register_remote_candidates(state)
    actual_options = tools.places_by_id()
    for group in state.found.values():
        for option in group:
            assert option == actual_options[option.place_id]
    for key, expected in state.facts.items():
        tool, arguments = key.split(" ", 1)
        # 外部来源用示例报文回放，真实工具分发和主循环的事实键必须与示例相符。
        action = ActionRequest(tool=tool, arguments=json.loads(arguments))
        if tool == "research":
            assert action.arguments["question"] == state.goal
            monkeypatch.setattr(tools.research_api, "ask", lambda question, limit: expected)
        elif tool == "fetch_page":
            assert action.arguments["url"] == expected["requested_url"]
            monkeypatch.setattr(tools.webpage, "fetch", lambda url: expected)
        observation = tools.dispatch(action, tools.ToolContext(state))
        assert observation.ok, observation.error
        replay = GroupState()
        orchestrator.remember(replay, action, observation.data)
        assert replay.facts == {key: expected}


def test_anchor_examples_require_both_location_and_route_tools():
    available = {"search_remote", "locate", "route"}
    for missing in (None, "locate", "route"):
        rules = planning.build_rules(tools.describe_tools(only=available - {missing}))
        for case in ("anchor_ready", "route_ready"):
            assert (_scenario(case)["note"] in rules) == (missing is None)


def test_route_replay_distinguishes_planner_evidence_from_writer_input(monkeypatch, offline_routes):
    # Characterize the current handoff. The caller deliberately supplies no QQ-specific note.
    start, end = _scenario("anchor_ready"), _scenario("route_ready")
    state = GroupState.model_validate(copy.deepcopy(start["state"]))
    original = list(state.unknowns)
    prompts = []

    def understand(_):
        _register_remote_candidates(state)
        return state

    def complete(system, user, schema):
        if system == planning.SYSTEM:
            prompts.append(user)
            assert orchestrator.format_state(state) in user
            step = (start, end)[len(prompts) - 1]
            assert state.facts == step["state"]["facts"]
            data = step["decision"]
        else:
            assert system == express.SYSTEM
            facts = json.loads(user.removeprefix(express.RULES))
            assert facts["open_questions"] == original
            assert "anchors" not in facts and "facts" not in facts
            data = {"message": "日期还没定，可以先考虑下午去虚构陶艺工坊，人均80元。"}
        return llm.LLMResult(data=copy.deepcopy(data), tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", complete)
    result = orchestrator.run(ChatLog(chat_id="synthetic-route"), understand_fn=understand)
    assert result.status == "ok" and len(prompts) == 2
    assert state.unknowns == original and "坐标未确认" in original[0]
    assert len(offline_routes) == 1 and offline_routes[0]["mode"] == "walking"
    fact, = state.facts.values()
    assert fact["from"] == "a1" and fact["to"] == result.slots[0].place_id
    assert fact["minutes"] == 15 and fact["mode"] == "walking"


@pytest.mark.parametrize("case, status", [("answer_research", "answered"), ("ask_no_citations", "needs_input")])
def test_research_examples_follow_the_real_answer_guard(monkeypatch, case, status):
    start = _scenario("research")
    end = _scenario(case)
    state = GroupState.model_validate(start["state"])
    fact, = end["state"]["facts"].values()
    monkeypatch.setattr(tools.research_api, "ask", lambda question, limit: fact)
    steps = iter([start, end])

    def plan(current):
        step = next(steps)
        assert current.facts == step["state"]["facts"]
        return PlannerDecision.model_validate(step["decision"])

    result = orchestrator.run(ChatLog(chat_id="synthetic"), understand_fn=lambda _: state, plan_fn=plan)
    assert result.status == status and not state.answer_failures
    answer = PlannerDecision.model_validate(_scenario("answer_research")["decision"]).answer
    if status == "answered":
        assert result.citations == fact["citations"] and result.message == answer.text
        invented = answer.model_copy(update={"citations": ["https://example.org/invented"]})
        assert orchestrator.answer_problem(state, invented)
    else:
        assert result.questions == end["decision"]["questions"]
        assert orchestrator.answer_problem(state, answer)


@pytest.mark.parametrize("case", ["remote_filter", "remote_cost"])
def test_remote_planning_examples_reuse_registered_quotes(case):
    example = _scenario(case)
    state = GroupState.model_validate(example["state"])
    _register_remote_candidates(state)
    action = ActionRequest.model_validate(example["decision"]["action"])
    observation = tools.dispatch(action)
    assert observation.ok, observation.error
    if case == "remote_filter":
        assert [option.place_id for option in observation.data] == ["amap-synthetic-pottery"]
    else:
        assert observation.data == {"per_person": 80, "total": 160, "headcount": 2, "missing": []}


@pytest.mark.parametrize("source", ["amap", "injected"])
def test_route_example_uses_coordinates_from_either_candidate_source(source, offline_routes):
    example = _scenario("route")
    state = GroupState.model_validate(copy.deepcopy(example["state"]))
    options = [option for group in state.found.values() for option in group]
    for option in options:
        option.attrs["source"] = source
    if source == "amap":
        _register_remote_candidates(state)
    else:
        tools.use_places(options)
    action = ActionRequest.model_validate(example["decision"]["action"])
    observation = tools.dispatch(action, tools.ToolContext(state))
    assert observation.ok, observation.error
    assert offline_routes == [{"mode": "walking", "origin": "116.397500,39.908700",
                               "destination": "116.407500,39.908700"}]
    assert observation.data["source"] == "amap"
    assert observation.data["mode"] == "walking"
    assert observation.data["minutes"] == 15 and observation.data["distance_km"] == 1.2


@pytest.mark.parametrize("has_coordinates", [True, False])
def test_route_fallback_example_needs_actual_distance_data(monkeypatch, has_coordinates):
    example = _scenario("route_fallback")
    state = GroupState.model_validate(copy.deepcopy(example["state"]))
    if not has_coordinates:
        for group in state.found.values():
            for option in group:
                option.attrs.pop("location")
    _register_remote_candidates(state)
    tools.use_travel({})

    def unavailable(*args, **kwargs):
        raise tools.sources.SourceError("unavailable", "模拟路线服务不可用")

    monkeypatch.setattr(tools.sources, "amap_route", unavailable)
    route = ActionRequest.model_validate(_scenario("route")["decision"]["action"])
    failed = tools.dispatch(route, tools.ToolContext(state))
    assert not failed.ok
    assert failed.error.kind == ("unavailable" if has_coordinates else "not_found")
    action = ActionRequest.model_validate(example["decision"]["action"])
    fallback = tools.dispatch(action, tools.ToolContext(state))
    if has_coordinates:
        assert fallback.ok and fallback.data["source"] == "coords"
        assert fallback.data["mode"] == "walk" and fallback.data["minutes"] > 0
    else:
        assert not fallback.ok and fallback.error.kind == "not_found"


@pytest.mark.parametrize("case", ["pass", "over_budget", "unverified_preference"])
def test_self_check_example_uses_current_constraints_and_keeps_undecided(case):
    example = _scenario("self_check")
    state_data = copy.deepcopy(example["state"])
    if case == "over_budget":
        state_data["constraints"][0].update(per_person_max=80, evidence="人均八十以内")
    elif case == "unverified_preference":
        state_data["constraints"].append({"kind": "preference", "id": "c4", "severity": "hard",
                                          "who": ["小李"], "evidence": "海鲜过敏", "avoid": ["seafood"]})
    state = GroupState.model_validate(state_data)
    action = ActionRequest.model_validate(example["decision"]["action"])
    draft = FinalDraft.model_validate(action.arguments["draft"])
    assert draft.participants == state.participants and draft.date == state.date
    assert draft.model_dump() == FinalDraft.model_validate(_scenario("final")["decision"]["draft"]).model_dump()
    expected = verify(state.constraints, draft, orchestrator.candidates_by_id(state), tools.places_by_id().values())
    observation = tools.dispatch(action, tools.ToolContext(state))
    assert observation.ok, observation.error
    assert observation.data == {"passed": expected.passed,
                                "violations": [v.model_dump() for v in expected.violations],
                                "undecided": [v.model_dump() for v in expected.undecided]}
    assert observation.data["passed"] is (case != "over_budget")
    if case == "over_budget":
        assert observation.data["violations"][0]["constraint_id"] == "c1"
    if case == "unverified_preference":
        assert observation.data["undecided"][0]["constraint_id"] == "c4"


def test_tag_conflict_example_preserves_the_prohibition_and_changes_search():
    example = _scenario("tag_conflict")
    state = GroupState.model_validate(example["state"])
    decision = PlannerDecision.model_validate(example["decision"])
    option = next(iter(state.found.values()))[0]
    assert "火锅" in option.name and "hotpot" not in option.tags
    assert state.constraints[0].severity == "hard" and state.constraints[0].avoid == ["hotpot"]
    assert decision.kind == "act" and decision.draft is None
    assert decision.action.tool == "search_remote"
    assert decision.action.arguments == {"keyword": "家常菜馆", "city": "北京"}


def test_final_example_is_grounded_and_has_valid_schedule():
    example = _scenario("final")
    state = GroupState.model_validate(example["state"])
    draft = FinalDraft.model_validate(example["decision"]["draft"])
    options = orchestrator.candidates_by_id(state)
    result = verify(state.constraints, draft, options, options.values())
    assert result.passed and result.undecided == []
    for index, slot in enumerate(draft.slots):
        option = options[slot.place_id]
        assert slot.place_name == option.name
        assert slot.attrs == {PRICE_KEY: option.price_per_person}
        assert option.open_min <= slot.start_min < slot.end_min <= option.close_min
        if "max_people" in option.attrs:
            assert len(draft.participants) <= option.attrs["max_people"]
        if index:
            previous = draft.slots[index - 1]
            travel = tools.distance(previous.place_id, slot.place_id, prefer="measured")["minutes"]
            assert slot.start_min - previous.end_min >= travel
    facts = orchestrator.plan_facts(state, draft)
    assert facts["per_person"] == 83 and facts["total_cost"] == 249


def test_give_up_example_has_a_provable_time_conflict():
    state = GroupState.model_validate(_scenario("give_up")["state"])
    windows = [constraint for constraint in state.constraints if constraint.kind == "availability"]
    assert all(constraint.severity == "hard" for constraint in windows)
    assert max(constraint.free_start_min for constraint in windows) >= min(
        constraint.free_end_min for constraint in windows)
    assert {who for constraint in windows for who in constraint.who} == set(state.participants)


def test_ask_example_needs_headcount_for_total_budget():
    state = GroupState.model_validate(_scenario("ask")["state"])
    decision = PlannerDecision.model_validate(_scenario("ask")["decision"])
    assert state.participants == []
    assert state.constraints[0].total_max == 300
    assert len(decision.questions) == 1


def test_new_category_and_boolean_attribute_need_no_fixture_changes(monkeypatch):
    # Synthetic data lives only in this test, never in shared fixtures or tool code.
    from group_agent.models import Candidate

    option = Candidate(place_id="synthetic-pottery", name="虚构陶艺候选", category="pottery_studio",
                       attrs={"private_room": True, "wheel_type": "electric"})
    monkeypatch.setattr(tools, "_places", [option])
    assert tools.search_options(category="pottery_studio", attrs={"private_room": True}) == [option]
    assert tools.search_options(category="pottery_studio", attrs={"private_room": "true"}) == []
    assert tools.search_options(attrs={"wheel_type": "electric"}) == [option]


def test_runtime_plan_receives_new_rules_and_real_state(monkeypatch):
    example = _scenario("attributes")
    state = GroupState.model_validate(example["state"])
    before = state.model_dump()
    seen = {}

    def capture(system, user, schema):
        seen.update(system=system, user=user, schema=schema)
        return llm.LLMResult(data=copy.deepcopy(example["decision"]), tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", capture)
    decision = orchestrator.plan(state)
    assert decision.action.arguments["attrs"]["private_room"] is True
    assert orchestrator.planning_rules() in seen["user"]
    assert orchestrator.format_state(state) in seen["user"]
    assert seen["schema"] == PlannerDecision.model_json_schema()
    assert state.model_dump() == before


def test_runtime_plan_accepts_extra_context_and_system(monkeypatch):
    seen = {}

    def capture(system, user, schema):
        seen.update(system=system, user=user)
        return llm.LLMResult(data={"kind": "ask", "reason": "确认日期", "questions": ["哪天？"]},
                             tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", capture)
    state = GroupState()
    orchestrator.plan(state, context="\n附加说明", system_extra="\nQQ 规则")
    assert seen["system"] == planning.SYSTEM + "\nQQ 规则"
    assert "\n附加说明" in seen["user"]
    assert seen["user"].index("\n附加说明") < seen["user"].index(orchestrator.format_state(state))


@pytest.mark.parametrize("example", minutes_prompt.EXAMPLES, ids=lambda example: example["note"])
def test_minutes_examples_match_runtime_input_shape_and_task_evidence(example):
    facts = example["facts"]
    minutes = Minutes.model_validate(example["minutes"])
    chat = ChatLog(chat_id="synthetic", messages=[{**message, "min": index}
                   for index, message in enumerate(facts["chat"])])
    slots = [Slot(start_min=int(slot["start"][:2]) * 60 + int(slot["start"][3:]),
                  end_min=int(slot["end"][:2]) * 60 + int(slot["end"][3:]),
                  activity=slot["activity"], place_name=slot["place"],
                  attrs={PRICE_KEY: slot["cost_per_person"]}) for slot in facts["plan"]["slots"]]
    plan = FinalPlan(**{**facts["plan"], "slots": slots})
    state = GroupState(constraints=facts["constraints"], unknowns=facts["unknowns"])
    assert build_facts(chat, plan, state) == facts
    for todo in minutes.todos:
        matching = [message for message in chat.messages if todo.evidence in message.text]
        assert matching, todo.evidence
        if todo.who:
            assert any(message.who == todo.who for message in matching)
        assert todo.due is None  # neither example explicitly assigns a deadline
    assert all(question.endswith("？") for question in minutes.open_questions)


@pytest.mark.parametrize("example", express.ROUTE_EXAMPLES)
def test_route_replies_match_runtime_input(monkeypatch, example):
    from group_agent.models import VerificationResult

    facts = example["facts"]
    state = GroupState(date=facts["date"], unknowns=facts["open_questions"])
    slot, = facts["slots"]
    draft = FinalDraft(participants=facts["participants"], slots=[
        Slot(start_min=15 * 60, end_min=17 * 60, activity=slot["activity"], place_name=slot["place"],
             attrs={PRICE_KEY: slot["cost_per_person"]})])

    def reply(system, user, schema):
        assert json.loads(user.removeprefix(express.RULES)) == facts
        assert example["message"] in express.RULES
        return llm.LLMResult(data={"message": example["message"]}, tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", reply)
    assert orchestrator.express(state, draft, VerificationResult(passed=True)) == example["message"]


def test_minutes_does_not_turn_plan_into_booking_commitment():
    minutes = Minutes.model_validate(minutes_prompt.EXAMPLES[0]["minutes"])
    assert minutes.todos[0].who == "小王"
    assert minutes.todos[1].who == ""
    assert all(todo.who != "小明" for todo in minutes.todos)
    pending = Minutes.model_validate(minutes_prompt.EXAMPLES[1]["minutes"])
    assert pending.decisions == [] and pending.todos == [] and pending.open_questions


def test_route_note_does_not_hide_other_needs_or_turn_a_limit_into_an_estimate():
    routed, pending = express.ROUTE_EXAMPLES
    assert "电梯" in routed["message"] and "坐标" not in routed["message"]
    assert "20 分钟内" in pending["message"] and "能不能" in pending["message"]
    entry = next(e for e in minutes_prompt.EXAMPLES if "路线有估算" in e["note"])
    minutes = Minutes.model_validate(entry["minutes"])
    assert not minutes.todos and any("电梯" in q for q in minutes.open_questions)
    assert all("坐标" not in q for q in minutes.open_questions)


@pytest.mark.parametrize("example", express.EXAMPLES)
def test_expression_examples_match_runtime_facts_and_pass_existing_lint(example, monkeypatch):
    facts = example["facts"]
    draft = FinalDraft(participants=facts["participants"], slots=[
        Slot(start_min=int(slot["start"][:2]) * 60 + int(slot["start"][3:]),
             end_min=int(slot["end"][:2]) * 60 + int(slot["end"][3:]), activity=slot["activity"],
             place_name=slot["place"], attrs={PRICE_KEY: slot["cost_per_person"]})
        for slot in facts["slots"]])
    state = GroupState(date=facts["date"], participants=draft.participants, unknowns=facts["open_questions"])
    result = VerificationResult(passed=True, undecided=[
        Verdict(constraint_id=f"c{i}", ok=None, detail=detail)
        for i, detail in enumerate(facts["unverified"], 1)])

    def complete(system, user, schema):
        assert system == express.SYSTEM and user.startswith(express.RULES)
        assert json.loads(user.removeprefix(express.RULES)) == facts
        return llm.LLMResult(data={"message": example["message"]}, tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", complete)
    assert express.lint_message(facts, example["message"]) == []
    assert orchestrator.express(state, draft, result) == example["message"]
    if facts["date"] is None:
        assert "日期还没定" in example["message"]
    for detail in facts["unverified"]:
        if "peanut" in detail:
            # A user-facing reminder can translate technical diagnostics instead of copying them.
            assert "花生" in example["message"] and "未核实" in example["message"]
        else:
            assert detail in example["message"]


def test_accessibility_example_keeps_the_need_private_reason_out_of_the_reply():
    example = next(e for e in express.EXAMPLES if any("电梯" in q for q in e["facts"]["open_questions"]))
    message = example["message"]
    assert "电梯" in message and "问" in message
    assert "成员2" not in message and "腿疼" not in message
    assert "青禾陶艺（南门店）" in message


def test_unknown_allergen_reaches_final_message_without_changing_core(monkeypatch):
    example = _scenario("peanut_advice")
    state = GroupState.model_validate(example["state"])
    expected = next(e for e in express.EXAMPLES if any("peanut" in d for d in e["facts"]["unverified"]))
    seen = []

    def complete(system, user, schema):
        seen.append(user)
        assert system == express.SYSTEM
        assert json.loads(user.removeprefix(express.RULES)) == expected["facts"]
        assert "可以给与需求相关的建议" in system
        return llm.LLMResult(data={"message": expected["message"]}, tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", complete)
    result = orchestrator.run(
        ChatLog(chat_id="synthetic-peanut"), understand_fn=lambda chat: state,
        plan_fn=lambda current: PlannerDecision.model_validate(copy.deepcopy(example["decision"])),
    )
    assert result.status == "ok"  # existing status means no known violation, not confirmed safety
    assert result.message == expected["message"]
    assert all(word in result.message for word in ("可能", "未核实", "建议", "配料", "交叉接触"))
    assert "小雨" not in result.message and "peanut" not in result.message
    assert "已确认安全" not in result.message and "放心吃" not in result.message
    assert result.total_cost == 88
    assert len(seen) == 1
    assert state.constraints[0].severity == "hard"


def test_expression_receives_open_questions_without_guaranteeing_reminder_presence(monkeypatch):
    # Characterize the documented boundary: prompt guidance is not semantic enforcement.
    example = _scenario("peanut_advice")
    state = GroupState.model_validate(example["state"])
    state.unknowns = ["小雨的偏好：最好安静点"]
    draft = FinalDraft.model_validate(example["decision"]["draft"])
    options = orchestrator.candidates_by_id(state)
    result = verify(state.constraints, draft, options, tools.places_by_id().values())
    assert result.undecided

    def omit_reminders(system, user, schema):
        facts = json.loads(user.removeprefix(express.RULES + "\n\n"))
        assert facts["open_questions"] == state.unknowns
        assert facts["unverified"] == [v.detail for v in result.undecided]
        return llm.LLMResult(data={"message": "可以先考虑这个选项。"}, tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", omit_reminders)
    assert orchestrator.express(state, draft, result) == "可以先考虑这个选项。"


def test_forecast_example_preserves_requested_date(monkeypatch):
    from pathlib import Path

    fixture_dir = Path(__file__).resolve().parents[1] / "fixtures/remote"
    fixture_path = fixture_dir / "amap_weather_forecast.json"
    if not fixture_path.is_file():
        fixture_path = fixture_dir / "amap_weather.json"  # legacy combined sample
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    seen = []
    actual_source = tools.sources.amap_weather

    def weather(city, date=None):
        return actual_source(city, date, key="test-key", transport=lambda url: seen.append(url) or payload)

    monkeypatch.setattr(tools.sources, "amap_weather", weather)
    request = copy.deepcopy(_scenario("forecast")["decision"]["action"])
    # Use a recorded date: fixture updates can change the forecast coverage.
    request["arguments"]["date"] = payload["forecasts"][0]["casts"][-1]["date"]
    action = ActionRequest.model_validate(request)
    observation = tools.dispatch(action)
    assert observation.ok
    assert observation.data["kind"] == "forecast"
    assert observation.data["date"] == action.arguments["date"]
    assert "extensions=all" in seen[0]


@pytest.mark.parametrize("message", [
    "人均249，总共83。",
    "凌晨三点开始，晚上九点结束。",
    "已经确认不含花生，放心吃。",
])
def test_documented_lint_blind_spots_are_not_semantic_approval(message):
    # Characterization of limits only: these are unacceptable outputs, despite an empty lint result.
    # Replace this test when a future semantic checker deliberately addresses these cases.
    facts = {"participants": ["a", "b", "c"], "per_person": 83, "total_cost": 249,
             "slots": [{"start": "15:00", "end": "17:00"}]}
    assert express.lint_message(facts, message) == []


def test_lint_catches_invented_number():
    assert express.lint_message({"participants": ["a", "b"], "total_cost": 249},
                                "人均 120，一共 249") == ["数字 120 不在给定事实里"]


def test_lint_catches_empty_value():
    assert any("None" in problem for problem in express.lint_message({"date": None}, "定在 None 那天"))


def test_lint_allows_colloquial_time():
    facts = {"participants": ["a"], "slots": [{"start": "15:00", "end": "17:00"}]}
    assert express.lint_message(facts, "下午三点开始，五点结束") == []


def test_lint_counts_headcount_as_known():
    assert express.lint_message({"participants": ["a", "b", "c"]}, "3 个人一起去") == []


def test_lint_catches_newline_and_too_many_sentences():
    assert "不要换行" in express.lint_message({}, "第一句。\n第二句。")
    assert any("超过" in problem for problem in express.lint_message({}, "一。二。三。四。五。"))


def test_lint_allows_four_sentences():
    assert express.lint_message({}, "一。二。三。还有一条没核实。") == []
    assert express.MAX_SENTENCES == 4
