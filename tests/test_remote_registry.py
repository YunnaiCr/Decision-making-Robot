"""远程查回来的候选，后面的工具都要能继续用。"""

from group_agent import sources, tools
from group_agent.classify import _CACHE
from group_agent.models import ActionRequest, Candidate
from group_agent.tools import dispatch


def make_remote() -> Candidate:
    return Candidate(
        place_id="amap-x1",
        name="南山滑雪场",
        category="ski",
        tags=["outdoor", "winter"],
        price_per_person=120,
        open_min=540,
        close_min=1260,
    )


def register(monkeypatch):
    _CACHE.clear()
    monkeypatch.setattr(sources, "amap_places", lambda *args, **kwargs: [make_remote()])
    found = tools.search_remote("滑雪场", "北京")
    assert [option.place_id for option in found] == ["amap-x1"]
    return found


def test_rank_works_on_remote_results(monkeypatch):
    register(monkeypatch)
    ranked = tools.rank_options(["amap-x1"], by="price")
    assert [option.place_id for option in ranked] == ["amap-x1"]


def test_filter_works_on_remote_results(monkeypatch):
    register(monkeypatch)
    assert tools.filter_options(["amap-x1"], max_price=200)
    assert tools.filter_options(["amap-x1"], max_price=100) == []


def test_estimate_cost_works_on_remote_results(monkeypatch):
    register(monkeypatch)
    data = tools.estimate_cost(["amap-x1"], headcount=2)
    assert data["per_person"] == 120
    assert data["total"] == 240


def test_get_option_finds_remote_results(monkeypatch):
    register(monkeypatch)
    assert tools.get_option("amap-x1")[0].name == "南山滑雪场"


def test_check_open_works_on_remote_results(monkeypatch):
    register(monkeypatch)
    assert tools.check_open("amap-x1", 600, 700)["open"] is True


def test_bad_limit_reports_bad_args_not_internal():
    """模型把数量写成“五条”，要告诉它参数错，而不是“内部错误”。"""
    observation = dispatch(
        ActionRequest(
            tool="search_remote",
            arguments={"keyword": "滑雪场", "city": "北京", "limit": "五条"},
        )
    )
    assert observation.ok is False
    assert observation.error.kind == "bad_args"
    assert "limit" in observation.error.message


def test_value_error_from_a_tool_is_bad_args(monkeypatch):
    def clumsy(**kwargs):
        return int("五条")

    monkeypatch.setitem(tools.TOOLS, "clumsy", clumsy)
    observation = dispatch(ActionRequest(tool="clumsy"))
    assert observation.error.kind == "bad_args"


def test_remote_pool_is_cleared_between_runs():
    """上一轮查到的远程候选，不该出现在下一轮的索引里。"""
    tools.begin_run()
    tools.remember_remote([make_remote()])
    assert "amap-x1" in tools.places_by_id()
    tools.end_run()

    tools.begin_run()
    try:
        assert "amap-x1" not in tools.places_by_id()
    finally:
        tools.end_run()
