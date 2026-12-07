"""路径规划：四种方式的解析、请求参数、工具接线与错误语义。"""

import json
from pathlib import Path

import pytest

from group_agent import routes, sources, tools
from group_agent.models import Candidate
from group_agent.sources import SourceError
from group_agent.tools import ToolError

REMOTE = Path(__file__).resolve().parent.parent / "fixtures" / "remote"


def load(name: str) -> dict:
    return json.loads((REMOTE / name).read_text(encoding="utf-8"))


def remote(place_id: str, location: str) -> Candidate:
    return Candidate(
        place_id=place_id,
        name=place_id,
        category="sports_center",
        attrs={"location": location, "source": "amap"},
    )


# --- 解析 ----------------------------------------------------------------


def test_driving_payload():
    data = routes.parse("driving", load("route_driving.json"))
    assert data["distance_m"] == 9350
    assert data["duration_s"] == 1200
    assert data["steps"] == 2
    # driving 的 cost 是高德返回的打车估价，不再丢掉
    assert data["cost"] == 32.0


def test_walking_payload():
    data = routes.parse("walking", load("route_walking.json"))
    assert data["distance_m"] == 9100
    assert data["duration_s"] == 7300
    assert data["walk_distance_m"] == 9100


def test_transit_payload():
    data = routes.parse("transit", load("route_transit.json"))
    assert data["duration_s"] == 2400
    assert data["cost"] == 5.0
    assert data["walk_distance_m"] == 800
    # 公交的换乘段数叫 segments，和路径的 steps 分开
    assert data["segments"] == 2
    assert "steps" not in data
    assert data["night"] is False


def test_bicycling_payload_uses_v4_shape():
    data = routes.parse("bicycling", load("route_bicycling.json"))
    assert data["distance_m"] == 9200
    assert data["duration_s"] == 2100


def test_bicycling_error_is_raised():
    with pytest.raises(routes.RoutePayloadError):
        routes.parse("bicycling", {"errcode": 1, "errmsg": "INVALID_PARAMS"})


def test_missing_paths_is_raised():
    with pytest.raises(routes.RoutePayloadError):
        routes.parse("driving", {"status": "1", "route": {"paths": []}})


# --- 请求 ----------------------------------------------------------------


def test_driving_request_carries_strategy_and_waypoints():
    seen = {}

    def transport(url):
        seen["url"] = url
        return load("route_driving.json")

    sources.amap_route(
        "driving",
        "116.39,39.90",
        "116.39,39.99",
        key="k",
        transport=transport,
        strategy=2,
        waypoints="116.40,39.95",
    )
    assert "/v3/direction/driving" in seen["url"]
    assert "strategy=2" in seen["url"]
    assert "waypoints=" in seen["url"]


def test_bicycling_hits_the_v4_endpoint():
    seen = {}

    def transport(url):
        seen["url"] = url
        return load("route_bicycling.json")

    data = sources.amap_route("bicycling", "116.39,39.90", "116.39,39.99", key="k", transport=transport)
    assert "/v4/direction/bicycling" in seen["url"]
    assert data["mode"] == "bicycling"


def test_transit_requires_city():
    with pytest.raises(SourceError) as caught:
        sources.amap_route("transit", "116.39,39.90", "116.39,39.99", key="k")
    assert caught.value.kind == "bad_args"


def test_unknown_mode_rejected_by_sources():
    with pytest.raises(SourceError) as caught:
        sources.amap_route("teleport", "1,1", "2,2", key="k")
    assert caught.value.kind == "bad_args"


# --- 工具接线 ------------------------------------------------------------


def register(monkeypatch):
    tools.remember_remote(
        [
            remote("amap-r1", "116.3975,39.9087"),
            remote("amap-r2", "116.3964,39.9928"),
        ]
    )


def test_route_tool_normalises_minutes(monkeypatch):
    register(monkeypatch)

    def fake_route(mode, origin, destination, **options):
        return {
            "mode": mode,
            "distance_m": 9350,
            "duration_s": 1200,
            "walk_distance_m": None,
            "cost": None,
            "steps": 2,
        }

    monkeypatch.setattr(sources, "amap_route", fake_route)
    data = tools.route("amap-r1", "amap-r2")
    assert data["distance_km"] == 9.35
    assert data["minutes"] == 20
    assert data["source"] == "amap"


def test_route_tool_needs_coordinates():
    with pytest.raises(ToolError) as caught:
        tools.route("p001", "p003")
    assert caught.value.kind == "not_found"
    assert "坐标" in caught.value.message


def test_route_tool_rejects_unknown_mode(monkeypatch):
    register(monkeypatch)
    with pytest.raises(ToolError) as caught:
        tools.route("amap-r1", "amap-r2", mode="teleport")
    assert caught.value.kind == "bad_args"


def test_route_tool_requires_city_for_transit(monkeypatch):
    register(monkeypatch)
    with pytest.raises(ToolError) as caught:
        tools.route("amap-r1", "amap-r2", mode="transit")
    assert caught.value.kind == "bad_args"


def test_waypoints_are_driving_only(monkeypatch):
    register(monkeypatch)
    # 步行接口根本不用 waypoints：直接按参数错报，别绕到「没有坐标」
    with pytest.raises(ToolError) as caught:
        tools.route("amap-r1", "amap-r2", mode="walking", waypoint_ids=["p001"])
    assert caught.value.kind == "bad_args"
    assert "途经点" in caught.value.message


def test_driving_waypoint_without_coordinates(monkeypatch):
    register(monkeypatch)
    with pytest.raises(ToolError) as caught:
        tools.route("amap-r1", "amap-r2", mode="driving", waypoint_ids=["p001"])
    assert caught.value.kind == "not_found"


# --- 距离测量 ------------------------------------------------------------


def test_measure_payload_keeps_origin_id():
    rows = routes.parse_measure(load("route_measure.json"))
    assert [row["origin_id"] for row in rows] == [0, 1]
    assert rows[0]["distance_m"] == 9350
    assert rows[0]["duration_s"] == 1200
    assert rows[1]["duration_s"] == 7300


def test_measure_rejects_bad_type_in_sources():
    with pytest.raises(SourceError) as caught:
        sources.amap_measure(["116.39,39.90"], "116.39,39.99", measure_type=2, key="k")
    assert caught.value.kind == "bad_args"


def test_measure_tool_returns_one_row_per_origin(monkeypatch):
    register(monkeypatch)

    def fake_measure(origins, destination, measure_type=3):
        return [
            {"origin_id": 0, "distance_m": 9350, "duration_s": 1200},
            {"origin_id": 1, "distance_m": 9100, "duration_s": 7300},
        ]

    monkeypatch.setattr(sources, "amap_measure", fake_measure)
    rows = tools.measure(["amap-r1", "amap-r2"], "amap-r2")
    assert [row["from"] for row in rows] == ["amap-r1", "amap-r2"]
    assert rows[0]["distance_km"] == 9.35
    assert rows[0]["minutes"] == 20
    assert rows[1]["minutes"] == 122
    assert all(row["source"] == "amap" for row in rows)


def test_measure_defaults_to_walking(monkeypatch):
    """不传方式时按步行算，和高德 type=3 对齐。"""
    register(monkeypatch)
    seen = {}

    def fake_measure(origins, destination, measure_type=3):
        seen["measure_type"] = measure_type
        return [{"origin_id": 0, "distance_m": 1000, "duration_s": 600}]

    monkeypatch.setattr(sources, "amap_measure", fake_measure)
    tools.measure(["amap-r1"], "amap-r2")
    assert seen["measure_type"] == 3


def test_measure_accepts_mode_words(monkeypatch):
    register(monkeypatch)
    seen = {}

    def fake_measure(origins, destination, measure_type=3):
        seen["measure_type"] = measure_type
        return [{"origin_id": 0, "distance_m": 1000, "duration_s": 600}]

    monkeypatch.setattr(sources, "amap_measure", fake_measure)
    tools.measure(["amap-r1"], "amap-r2", mode="walk")
    assert seen["measure_type"] == 3
    tools.measure(["amap-r1"], "amap-r2", mode="car")
    assert seen["measure_type"] == 1


def test_measure_backfills_by_origin_id_not_position(monkeypatch):
    """上游把结果顺序打乱时，按 origin_id 回填，不能按位置硬贴。"""
    register(monkeypatch)
    monkeypatch.setattr(
        sources,
        "amap_measure",
        lambda origins, destination, measure_type=3: [
            {"origin_id": 1, "distance_m": 2000, "duration_s": 600},
            {"origin_id": 0, "distance_m": 1000, "duration_s": 300},
        ],
    )
    rows = tools.measure(["amap-r1", "amap-r2"], "amap-r2")
    assert [row["from"] for row in rows] == ["amap-r1", "amap-r2"]
    assert [row["distance_km"] for row in rows] == [1.0, 2.0]


def test_measure_short_upstream_response_is_an_error(monkeypatch):
    """上游少返回一条：必须报错，不能让后面的结果整体前移。"""
    register(monkeypatch)
    monkeypatch.setattr(
        sources,
        "amap_measure",
        lambda origins, destination, measure_type=3: [
            {"origin_id": 0, "distance_m": 1000, "duration_s": 300}
        ],
    )
    with pytest.raises(ToolError) as caught:
        tools.measure(["amap-r1", "amap-r2"], "amap-r2")
    assert caught.value.kind == "upstream"


def test_measure_rejects_unknown_type():
    with pytest.raises(ToolError) as caught:
        tools.measure(["amap-r1"], "amap-r2", measure_type=2)
    assert caught.value.kind == "bad_args"


def test_measure_rejects_unknown_mode():
    with pytest.raises(ToolError) as caught:
        tools.measure(["amap-r1"], "amap-r2", mode="fly")
    assert caught.value.kind == "bad_args"


def test_measure_limits_origin_count():
    with pytest.raises(ToolError) as caught:
        tools.measure([f"p{i:03d}" for i in range(51)], "amap-r2")
    assert caught.value.kind == "bad_args"
    assert "50" in caught.value.message


def test_measure_without_duration_leaves_minutes_empty(monkeypatch):
    """直线测距没有时长，分钟数应该是 None 而不是 1。"""
    register(monkeypatch)
    monkeypatch.setattr(
        sources, "amap_measure", lambda origins, destination, measure_type=3: [
            {"origin_id": 0, "distance_m": 9360, "duration_s": None}
        ]
    )
    rows = tools.measure(["amap-r1"], "amap-r2", mode="straight")
    assert rows[0]["distance_km"] == 9.36
    assert rows[0]["minutes"] is None


# --- 起终点相同、词表、参数校验 -------------------------------------------


def test_route_same_place_is_zero_minutes():
    """同一件事不能两个工具两个答案：route 和 distance 都返回 0。"""
    data = tools.route("p001", "p001")
    assert data["minutes"] == 0
    assert data["distance_km"] == 0.0
    assert data["source"] == "same"


def test_route_accepts_colloquial_mode(monkeypatch):
    register(monkeypatch)
    seen = {}

    def fake_route(mode, origin, destination, **options):
        seen["mode"] = mode
        return {
            "mode": mode,
            "distance_m": 1000,
            "duration_s": 600,
            "walk_distance_m": None,
            "cost": None,
            "steps": 1,
        }

    monkeypatch.setattr(sources, "amap_route", fake_route)
    data = tools.route("amap-r1", "amap-r2", mode="walk")
    assert seen["mode"] == "walking"
    assert data["mode"] == "walking"


def test_sources_reject_misspelled_options():
    """四个接口共用一个 **options，拼错的键要当场报错。"""
    with pytest.raises(SourceError) as caught:
        sources.amap_route(
            "driving", "116.39,39.90", "116.39,39.99", key="k", citys="北京"
        )
    assert caught.value.kind == "bad_args"
    assert "citys" in caught.value.message


def test_transit_requires_city_before_coordinates():
    """纯参数错误先报，不能被「没有坐标」盖住。"""
    with pytest.raises(ToolError) as caught:
        tools.route("p001", "p003", mode="transit")
    assert caught.value.kind == "bad_args"
    assert "city" in caught.value.message


def test_transit_route_reports_segments(monkeypatch):
    register(monkeypatch)

    def fake_route(mode, origin, destination, **options):
        return {
            "mode": mode,
            "distance_m": 9600,
            "duration_s": 2400,
            "walk_distance_m": 800,
            "cost": 5.0,
            "segments": 2,
        }

    monkeypatch.setattr(sources, "amap_route", fake_route)
    data = tools.route("amap-r1", "amap-r2", mode="transit", city="北京")
    assert data["segments"] == 2
    assert "steps" not in data
