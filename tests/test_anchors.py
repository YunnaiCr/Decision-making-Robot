"""锚点：只当路线端点，不参与候选检索。"""

import pytest

from group_agent import orchestrator, sources, tools
from group_agent.models import ActionRequest, Anchor, Candidate, GroupState
from group_agent.tools import ToolContext, ToolError


def company() -> Candidate:
    return Candidate(
        place_id="amap-company",
        name="某某公司",
        category="company",
        attrs={"location": "116.480,39.996", "source": "amap"},
    )


def remote_place() -> Candidate:
    return Candidate(
        place_id="amap-cafe",
        name="某某咖啡馆",
        category="restaurant",
        attrs={"location": "116.410,39.980", "source": "amap"},
    )


def test_locate_registers_an_anchor(monkeypatch):
    monkeypatch.setattr(sources, "amap_places", lambda *a, **k: [company()])
    data = tools.locate("某某公司", "北京", ToolContext(GroupState()))
    assert data["anchor_id"] == "a1"
    assert data["label"] == "某某公司"
    assert data["location"] == "116.480,39.996"


def test_locate_assigns_the_next_id(monkeypatch):
    monkeypatch.setattr(sources, "amap_places", lambda *a, **k: [company()])
    state = GroupState(anchors={"a1": Anchor(label="家", location="116.4,39.9")})
    assert tools.locate("某某公司", "北京", ToolContext(state))["anchor_id"] == "a2"


def test_locate_without_context_is_bad_args():
    with pytest.raises(ToolError) as caught:
        tools.locate("某某公司", "北京")
    assert caught.value.kind == "bad_args"


def test_locate_without_results_is_not_found(monkeypatch):
    monkeypatch.setattr(sources, "amap_places", lambda *a, **k: [])
    with pytest.raises(ToolError) as caught:
        tools.locate("不存在的地方", "北京", ToolContext(GroupState()))
    assert caught.value.kind == "not_found"


def test_remember_stores_locate_into_anchors():
    state = GroupState()
    orchestrator.remember(
        state,
        ActionRequest(tool="locate", arguments={"name": "某某公司", "city": "北京"}),
        {"anchor_id": "a1", "label": "某某公司", "location": "116.480,39.996"},
    )
    assert state.anchors["a1"].label == "某某公司"
    assert not state.facts        # 不重复塞进 facts


def test_route_accepts_an_anchor_endpoint(monkeypatch):
    seen = {}

    def fake_route(mode, origin, destination, **options):
        seen["origin"] = origin
        return {
            "mode": mode,
            "distance_m": 2000,
            "duration_s": 600,
            "walk_distance_m": None,
            "cost": None,
            "steps": 1,
        }

    monkeypatch.setattr(sources, "amap_route", fake_route)
    tools.remember_remote([remote_place()])
    state = GroupState(anchors={"a1": Anchor(label="家", location="116.4,39.9")})
    data = tools.route("a1", "amap-cafe", context=ToolContext(state))
    assert data["from"] == "a1"
    assert data["to"] == "amap-cafe"
    assert seen["origin"] == "116.400000,39.900000"


def test_route_unknown_endpoint_is_not_found():
    with pytest.raises(ToolError) as caught:
        tools.route("nope", "p001", context=ToolContext(GroupState()))
    assert caught.value.kind == "not_found"


def test_measure_accepts_anchor_origins(monkeypatch):
    seen = {}

    def fake_measure(origins, destination, measure_type=1):
        seen["origins"] = list(origins)
        return [{"distance_m": 1500, "duration_s": 300}]

    monkeypatch.setattr(sources, "amap_measure", fake_measure)
    tools.remember_remote([remote_place()])
    state = GroupState(anchors={"a1": Anchor(label="家", location="116.4,39.9")})
    rows = tools.measure(["a1"], "amap-cafe", measure_type=3, context=ToolContext(state))
    assert rows[0]["from"] == "a1"
    assert seen["origins"] == ["116.400000,39.900000"]


def test_format_state_lists_anchors():
    state = GroupState(anchors={"a1": Anchor(label="家", location="116.4,39.9")})
    assert "a1 家" in orchestrator.format_state(state)
