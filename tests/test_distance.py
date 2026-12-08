"""距离工具：坐标优先，没坐标退回实测路程。"""

import pytest

from group_agent import tools
from group_agent.models import Candidate
from group_agent.tools import ToolError


def remote(place_id: str, name: str, location: str, category: str = "ski") -> Candidate:
    return Candidate(
        place_id=place_id,
        name=name,
        category=category,
        attrs={"location": location, "source": "amap"},
    )


def register_pair() -> None:
    """天安门 → 国家体育场：两个带坐标的远程候选。"""
    tools.remember_remote(
        [
            remote("amap-d1", "天安门", "116.3975,39.9087"),
            remote("amap-d2", "国家体育场", "116.3964,39.9928", category="sports_center"),
        ]
    )


def test_distance_falls_back_to_measured_minutes():
    data = tools.distance("p001", "p003")
    assert data["source"] == "fixture"
    assert data["minutes"] == 8
    assert data["distance_km"] is None
    # 实测表只有分钟数，没有出行方式；回显请求的 walk 会被读成事实
    assert data["mode"] is None


def test_distance_same_place_is_zero():
    assert tools.distance("p001", "p001")["minutes"] == 0


def test_distance_from_coordinates():
    register_pair()
    data = tools.distance("amap-d1", "amap-d2")
    assert data["source"] == "coords"
    assert 8 <= data["distance_km"] <= 10
    assert data["minutes"] > 0


def test_mode_changes_the_estimate():
    register_pair()
    car = tools.distance("amap-d1", "amap-d2", mode="car")
    walk = tools.distance("amap-d1", "amap-d2", mode="walk")
    assert walk["minutes"] > car["minutes"]


def test_unknown_mode_is_bad_args():
    with pytest.raises(ToolError) as caught:
        tools.distance("p001", "p003", mode="plane")
    assert caught.value.kind == "bad_args"


def test_missing_option_is_not_found():
    with pytest.raises(ToolError) as caught:
        tools.distance("p001", "nope")
    assert caught.value.kind == "not_found"


def test_nearby_works_for_remote_origin():
    """以前的 bug：远程候选做起点时永远返回空列表。"""
    tools.remember_remote(
        [
            remote("amap-n1", "起点雪场", "116.3975,39.9087"),
            remote("amap-n2", "隔壁影院", "116.3980,39.9100", category="movie"),
            remote("amap-n3", "很远的地方", "116.9000,40.4000", category="park"),
        ]
    )
    got = tools.nearby_options("amap-n1", max_travel_min=15)
    assert "amap-n2" in [option.place_id for option in got]
    assert "amap-n3" not in [option.place_id for option in got]
