"""Offline route decisions, multi-stop guards and privacy of live diagnostics."""

import json

import pytest

from experiments.qq_bridge.diagnostics import Trace
from experiments.qq_bridge.itinerary import GateError, check_action, check_draft
from experiments.qq_bridge.worker import compute
from group_agent import llm, tools
from group_agent.models import ActionRequest, Candidate, FinalDraft, GroupState, Slot


def place(key, lng):
    return Candidate(place_id=key, name="测试门店" + key, category="indoor", price_per_person=40,
                     open_min=600, close_min=1300, attrs={"location": f"{lng},39.900000", "source": "amap"})


def act(tool, **arguments):
    return {"kind": "act", "action": {"tool": tool, "arguments": arguments, "why": "private reason"}}


@pytest.fixture
def stops():
    remote = {key: place(key, lng) for key, lng in [("amap-games", "116.4"), ("amap-food", "116.5")]}
    slots = [Slot(start_min=start, end_min=start + 60, place_id=c.place_id, place_name=c.name,
                  activity=activity, attrs={"cost_per_person": 40})
             for c, start, activity in zip(remote.values(), (900, 980), ("board_game", "dinner"))]
    return remote, FinalDraft(participants=["成员1"], slots=slots)


def simulate(monkeypatch, log, *steps):
    replies = iter([{"participants": ["成员1"], "unknowns": ["起点坐标待确认", "需要电梯"]}, *steps])
    seen = []

    def complete(**kwargs):
        seen.append(kwargs["user"])
        return llm.LLMResult(data=next(replies), tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", complete)
    payload = {"group_id": "1234509876", "chat": {"chat_id": "private-id", "messages": [
        {"i": 1, "who": "成员1", "min": 700, "text": "private chat body"}]}}
    result = compute(payload, "live", trace=Trace(log))
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return result, rows, seen


def test_live_anchor_and_two_stops_with_real_dispatch(monkeypatch, stops, tmp_path):
    remote, draft = stops
    start = place("school", "116.3")
    draft.slots[0].attrs.update(origin_id="a1", arrival_mode="bike")
    routes = []

    def places(keyword, city, **kwargs):
        return [start] if keyword == "private landmark" else [remote[keyword]]

    def route(mode, origin, destination, **kwargs):
        routes.append((mode, origin, destination))
        return {"distance_m": 800, "duration_s": 480 if mode == "bicycling" else 660,
                "cost": None, "walk_distance_m": 0, "steps": 2}

    def measure(origins, destination, measure_type):
        assert len(origins) == 2 and measure_type == 3
        return [{"origin_id": i, "distance_m": 600, "duration_s": 500} for i in range(2)]

    monkeypatch.setattr(tools.sources, "amap_places", places)
    monkeypatch.setattr(tools.sources, "amap_route", route)
    monkeypatch.setattr(tools.sources, "amap_measure", measure)
    transfer = act("route", from_option_id="amap-games", to_option_id="amap-food", mode="walking")
    path = tmp_path / "trace.jsonl"
    result, rows, seen = simulate(
        monkeypatch, path,
        act("locate", name="private landmark", city="北京"),
        act("search_remote", keyword="amap-games", city="北京"),
        act("search_remote", keyword="amap-food", city="北京"),
        act("measure", from_option_ids=list(remote), to_option_id="a1"),
        act("route", from_option_id="a1", to_option_id="amap-games", mode="bicycling"),
        transfer, transfer, {"kind": "final", "draft": draft.model_dump()},
        {"message": "先去玩桌游，然后吃饭，人均80元。"})
    assert all(f"- {name}(" in seen[1] for name in ("locate", "route", "measure"))
    assert "- research(" not in seen[1] and "- search_options(" not in seen[1]
    assert "高德已根据匹配到的坐标" in seen[-1] and "需要电梯" in seen[-1]
    assert routes == [("bicycling", "116.300000,39.900000", "116.400000,39.900000"),
                      ("walking", "116.400000,39.900000", "116.500000,39.900000")]
    assert result["status"] == "ok"
    assert all(s in result["message"] for s in ("桌游", "吃饭", "80元", "骑行约8分钟", "步行约11分钟"))
    assert rows[-1]["event"] == "run_end" and rows[-1]["status"] == "ok"
    assert rows[-1]["calls"] == 7 and rows[-1]["cached"] == 1
    assert [r["kind"] for r in rows if r["event"] == "plan_end"] == ["act"] * 7 + ["final"]
    assert [r["travel_min"] for r in rows if "travel_min" in r] == [8, 11, 11]
    assert any(r["event"] == "express_end" for r in rows)
    assert all(r["ms"] >= 0 for r in rows if r["event"].endswith("_end"))
    assert not any(s in path.read_text(encoding="utf-8") for s in
                   ("private", "amap-games", "116.3", "测试门店", "1234509876", "北京"))


@pytest.mark.parametrize("tool, args", [
    ("route", {"from_option_id": "unseen", "to_option_id": "unseen"}),
    ("route", {"from_option_id": "a1", "to_option_id": "amap-games", "waypoint_ids": ["p001"]}),
    ("measure", {"from_option_ids": ["amap-games", "unknown"], "to_option_id": "a1"}),
    ("measure", {"from_option_ids": "amap-food", "to_option_id": "a1"}),
    ("get_option", {"option_id": "a1"}),
])
def test_route_ids_cannot_use_fixtures_or_treat_anchor_as_venue(stops, tool, args):
    remote, _ = stops
    with pytest.raises(GateError):
        check_action(ActionRequest(tool=tool, arguments=args), remote, {"a1": object()})


def test_transfer_requires_direction_mode_and_time(stops):
    remote, draft = stops
    fact = {"source": "amap", "from": "amap-games", "to": "amap-food", "mode": "walking", "minutes": 20}
    state = GroupState(participants=draft.participants)
    for invalid in ({}, {"measure {}": [fact]}, {"route {}": dict(fact, source="fixture")},
                    {"route {}": {**fact, "from": "amap-food", "to": "amap-games"}}):
        state.facts = invalid
        with pytest.raises(GateError) as caught:
            check_draft(state, draft, remote)
        assert caught.value.code == "missing_route"
    state.facts = {"route {}": dict(fact, minutes=21)}
    with pytest.raises(GateError) as caught:
        check_draft(state, draft, remote)
    assert caught.value.code == "short_transfer"
    state.facts = {"route {}": fact}
    assert len(check_draft(state, draft, remote)) == 1
    draft.slots[1].attrs["arrival_mode"] = "bicycling"
    with pytest.raises(GateError):
        check_draft(state, draft, remote)


@pytest.mark.parametrize("change", ["empty", "name", "price", "opening", "overlap", "origin"])
def test_every_stop_is_checked(stops, change):
    remote, draft = stops
    second = draft.slots[1]
    if change == "empty":
        draft.slots.clear()
    elif change == "name":
        second.place_name = "另一家店"
    elif change == "price":
        second.attrs["cost_per_person"] = 10
    elif change == "opening":
        remote[second.place_id].close_min = None
    elif change == "overlap":
        second.start_min = 950
    else:
        draft.slots[0].attrs["origin_id"] = "missing"
    state = GroupState(participants=draft.participants, facts={
        "route {}": {"source": "amap", "from": "amap-games", "to": "amap-food", "mode": "walking", "minutes": 5}})
    with pytest.raises(GateError) as caught:
        check_draft(state, draft, remote)
    assert caught.value.code == {"empty": "empty", "name": "unknown_place", "price": "price",
                                 "opening": "missing_hours", "overlap": "overlap", "origin": "unknown_origin"}[change]


def test_trace_records_tool_error_and_gate_without_leaking_text(monkeypatch, tmp_path):
    def unavailable(*args, **kwargs):
        raise tools.sources.SourceError("unavailable", "private external error")

    monkeypatch.setattr(tools.sources, "amap_places", unavailable)
    path = tmp_path / "trace.jsonl"
    result, rows, _ = simulate(monkeypatch, path, act("locate", name="private school", city="北京"),
                               act("route", from_option_id="p001", to_option_id="p002"))
    assert result["status"] == "needs_input"
    assert any(r.get("error") == "unavailable" and not r["ok"] for r in rows)
    assert any(r.get("gate") == "unknown_id" and r["returned"] == "ask" for r in rows)
    assert "private" not in path.read_text(encoding="utf-8")


def test_trace_is_incremental_and_failure_safe(tmp_path):
    path = tmp_path / "trace.jsonl"
    trace = Trace(path)
    with pytest.raises(RuntimeError):
        with trace.stage("plan"):
            assert json.loads(path.read_text(encoding="utf-8"))["event"] == "plan_start"
            raise RuntimeError("private details")
    assert "private" not in path.read_text(encoding="utf-8")
    assert "RuntimeError" in path.read_text(encoding="utf-8")
    Trace(path / "invalid").emit("run_start")  # an unwritable path does not abort planning
