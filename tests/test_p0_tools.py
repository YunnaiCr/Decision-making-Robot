"""P0 三件：日历、典型时长、交卷前自查。"""

import datetime

import pytest

from group_agent import tools
from group_agent.models import (
    ActionRequest,
    Budget,
    Candidate,
    FinalDraft,
    GroupState,
    Slot,
)
from group_agent.tools import ToolError, dispatch


def test_calendar_starts_today():
    data = tools.calendar(7)
    assert data["today"] == datetime.date.today().isoformat()
    assert len(data["days"]) == 7
    assert data["days"][0]["date"] == data["today"]
    assert data["days"][0]["weekday"] == data["today_weekday"]
    # 周末标记要和真实星期对得上
    for row in data["days"]:
        day = datetime.date.fromisoformat(row["date"])
        assert row["weekend"] is (day.weekday() >= 5)


@pytest.mark.parametrize("days", [0, -1, 31])
def test_calendar_bounds(days):
    with pytest.raises(ToolError) as caught:
        tools.calendar(days)
    assert caught.value.kind == "bad_args"


def test_duration_prefers_the_attribute():
    # p006 是影院，attrs 里有 duration_min=120
    data = tools.duration_of("p006")
    assert data["source"] == "attr"
    assert data["minutes"] == 120


def test_duration_falls_back_to_the_category():
    data = tools.duration_of("p001")  # board_game，没有 duration_min
    assert data["source"] == "category"
    assert data["minutes"] == 120


def test_duration_unknown_category():
    tools.remember_remote([Candidate(place_id="amap-u1", name="某个地方", category="zzz")])
    data = tools.duration_of("amap-u1")
    assert data["minutes"] is None
    assert data["source"] == "unknown"


def test_duration_missing_option():
    with pytest.raises(ToolError) as caught:
        tools.duration_of("nope")
    assert caught.value.kind == "not_found"


def make_state() -> GroupState:
    return GroupState(
        participants=["小明"],
        constraints=[
            Budget(id="c1", severity="hard", evidence="一人一百以内", per_person_max=100)
        ],
    )


def draft(cost: int) -> dict:
    return {
        "participants": ["小明"],
        "slots": [
            {
                "start_min": 900,
                "end_min": 1020,
                "activity": "board_game",
                "place_id": "p001",
                "place_name": "骰子桌游",
                "attrs": {"cost_per_person": cost},
            }
        ],
    }


def test_check_plan_passes():
    tools.set_state(make_state())
    try:
        data = tools.check_plan(draft(45))
    finally:
        tools.clear_state()
    assert data["passed"] is True
    assert data["violations"] == []


def test_check_plan_reports_violation():
    tools.set_state(make_state())
    try:
        data = tools.check_plan(draft(150))
    finally:
        tools.clear_state()
    assert data["passed"] is False
    assert data["violations"]
    assert "超过上限" in data["violations"][0]["detail"]


def test_check_plan_without_state_is_bad_args():
    tools.clear_state()
    with pytest.raises(ToolError) as caught:
        tools.check_plan(draft(45))
    assert caught.value.kind == "bad_args"


def test_check_plan_rejects_malformed_draft():
    tools.set_state(make_state())
    try:
        with pytest.raises(ToolError) as caught:
            tools.check_plan({"slots": "不是列表"})
        assert caught.value.kind == "bad_args"
    finally:
        tools.clear_state()


def test_distance_prefer_measured_wins_over_coords():
    """合并后：travel_time 就是 distance 的 measured 档。"""
    data = tools.distance("p001", "p003", prefer="measured")
    assert data["source"] == "fixture"
    assert data["minutes"] == 8

    alias = tools.travel_time("p001", "p003")
    assert alias["minutes"] == 8
    assert set(alias) == {"from", "to", "minutes"}


def test_distance_rejects_unknown_prefer():
    with pytest.raises(ToolError) as caught:
        tools.distance("p001", "p003", prefer="fastest")
    assert caught.value.kind == "bad_args"
