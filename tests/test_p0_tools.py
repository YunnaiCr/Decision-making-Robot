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
from group_agent.tools import ToolContext, ToolError, dispatch


def test_calendar_starts_today_in_beijing():
    data = tools.calendar(7)
    # 「今天」按北京时间算，和进程本地时区无关
    beijing_today = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))
    ).date()
    assert data["today"] == beijing_today.isoformat()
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
    data = tools.check_plan(draft(45), ToolContext(make_state()))
    assert data["passed"] is True
    assert data["violations"] == []


def test_check_plan_reports_violation():
    data = tools.check_plan(draft(150), ToolContext(make_state()))
    assert data["passed"] is False
    assert data["violations"]
    assert "超过上限" in data["violations"][0]["detail"]


def test_check_plan_without_context_is_bad_args():
    with pytest.raises(ToolError) as caught:
        tools.check_plan(draft(45))
    assert caught.value.kind == "bad_args"


def test_model_cannot_pass_context():
    observation = dispatch(
        ActionRequest(tool="check_plan", arguments={"draft": draft(45), "context": "x"})
    )
    assert observation.ok is False
    assert observation.error.kind == "bad_args"


def test_describe_tools_hides_context():
    assert "context" not in tools.describe_tools()


def test_check_plan_rejects_malformed_draft():
    with pytest.raises(ToolError) as caught:
        tools.check_plan({"slots": "不是列表"}, ToolContext(make_state()))
    assert caught.value.kind == "bad_args"


def test_distance_prefer_measured_wins_over_coords():
    """合并后只有 distance：measured 档先查实测表。"""
    data = tools.distance("p001", "p003", prefer="measured")
    assert data["source"] == "fixture"
    assert data["minutes"] == 8
    assert set(data) == {"from", "to", "distance_km", "minutes", "mode", "source"}
    assert data["mode"] is None


def test_distance_rejects_unknown_prefer():
    with pytest.raises(ToolError) as caught:
        tools.distance("p001", "p003", prefer="fastest")
    assert caught.value.kind == "bad_args"
