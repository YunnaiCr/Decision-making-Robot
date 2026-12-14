"""工具层的测试：正常、边界、失败，全部离线。

规矩和 test_slice 一样：不联网、不需要 key。
"""

import inspect

import pytest

from group_agent.models import (
    ActionRequest,
    Candidate,
    ChatLog,
    FinalDraft,
    GroupState,
    PlannerDecision,
    Slot,
)
from group_agent import sources, tools
from group_agent.orchestrator import run
from group_agent.tools import (
    TOOLS,
    TOOL_SPECS,
    ToolContext,
    ToolError,
    alternatives,
    catalog,
    check_open,
    describe_tools,
    dispatch,
    estimate_cost,
    filter_options,
    get_option,
    load_places,
    load_travel,
    nearby_options,
    rank_options,
    search_options,
)
from group_agent.verifier import PRICE_KEY


def ids(options: list[Candidate]) -> list[str]:
    return [option.place_id for option in options]


def matching(predicate) -> list[str]:
    """从 fixtures 现算期望值，别把 p001/p002 写死在断言里。"""
    return [option.place_id for option in load_places() if predicate(option)]


# 返回 dict 的工具；其余候选类工具返回 list[Candidate]，measure 是 list[dict]。
DICT_TOOLS = {
    "catalog",
    "check_open",
    "estimate_cost",
    "distance",
    "route",
    "locate",
    "calendar",
    "duration_of",
    "check_plan",
    "weather",
    "research",
    "fetch_page",
}

DRAFT = {
    "participants": ["小明"],
    "slots": [
        {
            "start_min": 900,
            "end_min": 1020,
            "activity": "board_game",
            "place_id": "p001",
            "place_name": "骰子桌游",
            "attrs": {"cost_per_person": 45},
        }
    ],
}

# 每个工具一份能跑通的参数，下面几个“全量”测试都用它。
# 远程工具靠 fake_remote 注入假数据源，仍然离线。
CALLS: dict[str, dict] = {
    "catalog": {},
    "search_options": {"category": "board_game"},
    "get_option": {"option_id": "p001"},
    "filter_options": {"option_ids": ["p001", "p002"], "max_price": 40},
    "rank_options": {"option_ids": ["p001", "p003"], "by": "price"},
    "alternatives": {"option_id": "p001"},
    "nearby_options": {"from_option_id": "p001", "max_travel_min": 10},
    "check_open": {"option_id": "p001", "start_min": 900, "end_min": 1000},
    "estimate_cost": {"option_ids": ["p001", "p003"], "headcount": 3},
    "distance": {"from_option_id": "p001", "to_option_id": "p003"},
    "route": {"from_option_id": "amap-r1", "to_option_id": "amap-r2"},
    "measure": {"from_option_ids": ["amap-r1"], "to_option_id": "amap-r2"},
    "locate": {"name": "测试地点", "city": "北京"},
    "calendar": {},
    "duration_of": {"option_id": "p001"},
    "check_plan": {"draft": DRAFT},
    "search_remote": {"keyword": "影院", "city": "北京"},
    "find_place": {"name": "测试地点", "city": "北京"},
    "weather": {"city": "北京"},
    "research": {"question": "北京下雨天 8 个人能干嘛"},
    "fetch_page": {"url": "https://example.com/indoor"},
}


def _coordinate_candidates() -> list[Candidate]:
    """两个带坐标的候选：route / measure 需要真实的经纬度。"""
    return [
        Candidate(
            place_id="amap-r1",
            name="起点",
            category="sports_center",
            attrs={"location": "116.3975,39.9087", "source": "amap"},
        ),
        Candidate(
            place_id="amap-r2",
            name="终点",
            category="sports_center",
            attrs={"location": "116.3964,39.9928", "source": "amap"},
        ),
    ]


@pytest.fixture
def fake_remote(monkeypatch):
    """把远程接口换成假的：形状和真接口一致，但不联网、不要 key。"""
    from group_agent import research as research_api
    from group_agent import sources, webpage

    tools.use_places(tools.load_places() + _coordinate_candidates())
    monkeypatch.setattr(
        webpage,
        "fetch",
        lambda url: {
            "url": url,
            "requested_url": url,
            "title": "室内活动清单",
            "text": "展馆、桌游、剧本杀。",
            "truncated": False,
        },
    )
    monkeypatch.setattr(
        research_api,
        "ask",
        lambda question, limit=5: {
            "answer": "可以去室内展馆、桌游店或剧本杀。",
            "citations": ["https://example.com/indoor"],
            "sources": [
                {
                    "title": "北京室内活动清单",
                    "url": "https://example.com/indoor",
                    "snippet": "展馆、桌游、剧本杀",
                }
            ],
            "provider": "perplexity",
        },
    )
    monkeypatch.setattr(
        sources,
        "amap_route",
        lambda mode, origin, destination, **options: {
            "mode": mode,
            "distance_m": 1000,
            "duration_s": 600,
            "walk_distance_m": None,
            "cost": 12.0,
            "steps": 1,
        },
    )
    monkeypatch.setattr(
        sources,
        "amap_measure",
        lambda origins, destination, measure_type=3: [
            {"origin_id": index, "distance_m": 1000, "duration_s": 600}
            for index in range(len(origins))
        ],
    )
    monkeypatch.setattr(
        sources, "amap_weather", lambda city, date=None: {"weather": "晴", "city": city}
    )
    monkeypatch.setattr(
        sources,
        "amap_places",
        lambda keyword, city, limit=5, classify=None: [
            Candidate(
                place_id="amap-x1",
                name="测试地点",
                category="movie",
                attrs={"location": "116.400,39.900", "source": "amap"},
            )
        ],
    )


# --- catalog：先看看世界有什么 --------------------------------------------


def test_catalog_lists_categories_tags_and_attrs():
    data = catalog()
    assert data["categories"] == {"board_game": 2, "restaurant": 3, "movie": 1, "park": 1}
    assert "movie" in data["tags"]
    assert "outdoor" in data["tags"]
    assert data["attrs"]["noise"] == ["high", "low", "mid"]
    assert data["attrs"]["private_room"] == ["false", "true"]
    assert data["attrs"]["screen"] == ["IMAX"]


# --- search_options ------------------------------------------------------


def test_search_without_category_looks_at_everything():
    assert len(search_options()) == 7


def test_search_by_open_category():
    assert ids(search_options("board_game")) == ["p001", "p002"]
    assert ids(search_options("movie")) == ["p006"]
    assert ids(search_options("park")) == ["p007"]
    # 品类是自由字符串，不认识的返回空表而不是报错
    assert ids(search_options("coding")) == []


def test_search_by_positive_and_avoid_tags():
    assert ids(search_options(tags=["hotpot"])) == ["p004"]
    assert ids(search_options(avoid_tags=["hotpot"])) == ["p001", "p002", "p003", "p005", "p006", "p007"]
    assert ids(search_options(tags=["noodle", "chinese"])) == ["p003", "p005"]


def test_search_by_attrs():
    assert ids(search_options(attrs={"noise": "low"})) == ["p001", "p003"]
    assert ids(search_options(attrs={"private_room": True})) == ["p001", "p004", "p005"]
    assert ids(search_options(attrs={"free": True})) == ["p007"]
    # 没有这个属性键的候选不算命中
    assert ids(search_options(attrs={"unknown_key": "x"})) == []


def test_price_limit_excludes_unknown_price():
    # p007 没有价格，价格上限下不能算它便宜
    assert ids(search_options(max_price=45)) == ["p001", "p002", "p003"]


def test_open_window_must_be_covered_whole():
    # 阿婆面馆 21:00 关门，排到 21:30 就不行；别的都能覆盖这一段
    assert ids(search_options(open_from=1260, open_to=1290)) == [
        "p001", "p002", "p004", "p005", "p006", "p007"
    ]


def test_min_score():
    assert ids(search_options(min_score=4.5)) == ["p001", "p004", "p005", "p006"]


def test_exclude_ids():
    assert ids(search_options("board_game", exclude_ids=["p001"])) == ["p002"]


def test_empty_result_is_not_an_error():
    observation = dispatch(ActionRequest(tool="search_options", arguments={"category": "coding"}))
    assert observation.ok is True
    assert observation.data == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"max_price": -1},
        {"max_distance": -1},
        {"min_score": 9},
        {"open_to": 900},
        {"open_from": 900, "open_to": 600},
    ],
)
def test_bad_search_arguments(arguments):
    with pytest.raises(ToolError) as caught:
        search_options(**arguments)
    assert caught.value.kind == "bad_args"


# --- get_option / filter_options -----------------------------------------


def test_get_option_returns_zero_or_one():
    hit = get_option("p006")
    assert ids(hit) == ["p006"]
    assert hit[0].name == "星光影城"
    assert get_option("p999") == []


def test_filter_options_keeps_order_and_dedupes():
    assert ids(filter_options(["p003", "p001"], max_price=50)) == ["p003", "p001"]
    assert ids(filter_options(["p003", "p001"], max_price=40)) == ["p003"]
    assert ids(filter_options(["p001", "p001"])) == ["p001"]


def test_filter_options_by_attrs():
    assert ids(filter_options(["p001", "p004"], attrs={"noise": "low"})) == ["p001"]


def test_filter_options_rejects_unknown_id():
    observation = dispatch(
        ActionRequest(tool="filter_options", arguments={"option_ids": ["p001", "p999"]})
    )
    assert observation.ok is False
    assert observation.error.kind == "not_found"


# --- rank_options --------------------------------------------------------


def test_rank_options():
    assert ids(rank_options(["p001", "p002", "p003"], by="price")) == ["p002", "p003", "p001"]
    assert ids(rank_options(["p002", "p001", "p003"], by="score")) == ["p001", "p003", "p002"]
    assert ids(rank_options(["p007", "p001", "p003"], by="distance")) == ["p003", "p001", "p007"]
    # 缺价格的直接丢掉，和筛选同一套语义
    assert ids(rank_options(["p007", "p001"], by="price")) == ["p001"]


def test_rank_options_bad_key():
    with pytest.raises(ToolError) as caught:
        rank_options(["p001"], by="vibe")
    assert caught.value.kind == "bad_args"


# --- alternatives / nearby_options ---------------------------------------


def test_alternatives_stays_in_category():
    assert ids(alternatives("p001")) == ["p002"]
    assert ids(alternatives("p003")) == ["p004", "p005"]
    # 电影只有一家，换不出别的
    assert ids(alternatives("p006")) == []


def test_alternatives_unknown_origin():
    observation = dispatch(ActionRequest(tool="alternatives", arguments={"option_id": "p999"}))
    assert observation.ok is False
    assert observation.error.kind == "not_found"


def test_nearby_options_sorts_by_travel_time():
    # p001 出发：p003 8、p004 13、p005 15、p006 18、p007 20、p002 30
    assert ids(nearby_options("p001", max_travel_min=15)) == ["p003", "p004", "p005"]
    assert ids(nearby_options("p001", category="movie", max_travel_min=30)) == ["p006"]


def test_nearby_options_unknown_origin():
    observation = dispatch(
        ActionRequest(tool="nearby_options", arguments={"from_option_id": "p999"})
    )
    assert observation.ok is False
    assert observation.error.kind == "not_found"


def test_travel_fixture_covers_every_pair():
    places = load_places()
    table = load_travel()
    for i, here in enumerate(places):
        for there in places[i + 1:]:
            assert (here.place_id, there.place_id) in table


# --- 事实类工具 -----------------------------------------------------------


def test_check_open_answers_three_states():
    inside = check_open("p003", 1200, 1260)
    assert inside["open"] is True
    assert inside["window"] == [600, 1260]

    outside = check_open("p003", 1260, 1290)
    assert outside["open"] is False
    assert "超出" in outside["reason"]

    # 整天可用的地方永远开着
    assert check_open("p007", 0, 1440)["open"] is True


def test_check_open_errors():
    with pytest.raises(ToolError) as caught:
        check_open("p001", 1000, 900)
    assert caught.value.kind == "bad_args"

    observation = dispatch(
        ActionRequest(tool="check_open", arguments={"option_id": "p999", "start_min": 1, "end_min": 2})
    )
    assert observation.error.kind == "not_found"


def test_estimate_cost():
    data = estimate_cost(["p001", "p003"], headcount=3)
    assert data["per_person"] == 83
    assert data["total"] == 249
    assert data["missing"] == []

    # 有未知价就不给总数，把缺的列出来
    missing = estimate_cost(["p001", "p007"], headcount=3)
    assert missing["total"] is None
    assert missing["missing"] == ["p007"]


def test_estimate_cost_rejects_bad_headcount():
    with pytest.raises(ToolError) as caught:
        estimate_cost(["p001"], headcount=0)
    assert caught.value.kind == "bad_args"


# --- dispatch / 注册表 ----------------------------------------------------


def test_unknown_tool_is_bad_args():
    observation = dispatch(ActionRequest(tool="no_such_tool"))
    assert observation.ok is False
    assert observation.error.kind == "bad_args"


def test_wrong_argument_name_is_bad_args():
    observation = dispatch(ActionRequest(tool="search_options", arguments={"type": "board_game"}))
    assert observation.ok is False
    assert observation.error.kind == "bad_args"
    assert "参数不对" in observation.error.message


def test_unexpected_exception_is_internal(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("炸了")

    monkeypatch.setitem(TOOLS, "boom", boom)
    observation = dispatch(ActionRequest(tool="boom"))
    assert observation.ok is False
    assert observation.error.kind == "internal"


def test_os_error_is_retryable(monkeypatch):
    def io_fail(**kwargs):
        raise OSError("读不到")

    monkeypatch.setitem(TOOLS, "io_fail", io_fail)
    observation = dispatch(ActionRequest(tool="io_fail"))
    assert observation.ok is False
    assert observation.error.kind == "upstream"
    assert observation.error.retryable is True


def test_tool_returning_none_is_not_found(monkeypatch):
    monkeypatch.setitem(TOOLS, "nothing", lambda **kwargs: None)
    observation = dispatch(ActionRequest(tool="nothing"))
    assert observation.error.kind == "not_found"


def test_every_tool_has_a_spec():
    assert {spec.name for spec in TOOL_SPECS} == set(TOOLS)


def test_describe_tools_matches_real_signatures():
    text = describe_tools()
    for spec in TOOL_SPECS:
        assert spec.name in text
        params = inspect.signature(TOOLS[spec.name]).parameters
        for name, param in params.items():
            if name == "context":
                # 运行上下文由 dispatch 注入，不该出现在给模型看的清单里
                assert "context" not in text
                continue
            assert name in text
            if param.default is not inspect.Parameter.empty:
                assert f"{name}={param.default!r}" in text


def test_route_modes_is_defined_once():
    """T18：词表只在 sources 定义，tools 直接引用，别维护两份。"""
    assert tools.ROUTE_MODES is sources.ROUTE_MODES


def test_nearby_description_says_walking():
    """T9：默认步行后半径口径变了，工具说明里要能读到「步行」。"""
    assert "步行" in describe_tools()


def test_describe_tools_can_be_limited_to_some_names():
    text = describe_tools(only={"route", "measure"})
    assert "route(" in text and "measure(" in text
    assert "catalog" not in text


def test_describe_tools_rejects_unknown_names():
    with pytest.raises(ValueError):
        describe_tools(only={"no_such_tool"})


def test_remote_tools_go_through_dispatch_when_patched(monkeypatch):
    """真接口要 key，这里把 sources 换成假的，验证工具的接线和形状。"""
    from group_agent import sources

    monkeypatch.setattr(sources, "amap_weather", lambda city, date=None: {"city": city, "weather": "晴"})
    monkeypatch.setattr(
        sources,
        "amap_places",
        lambda keyword, city, limit=5, classify=None: [
            Candidate(place_id="amap-x1", name="测试影院", category="movie", tags=["movie"])
        ],
    )

    weather_obs = dispatch(ActionRequest(tool="weather", arguments={"city": "北京"}))
    assert weather_obs.ok is True
    assert weather_obs.data["weather"] == "晴"

    remote_obs = dispatch(ActionRequest(tool="search_remote", arguments={"keyword": "影院", "city": "北京"}))
    assert remote_obs.ok is True
    assert ids(remote_obs.data) == ["amap-x1"]


# --- 形状契约 + 主循环兼容 ------------------------------------------------


def test_call_table_covers_every_tool():
    """新增 / 删除工具时，这条会提醒补形状契约。"""
    assert sorted(CALLS) == sorted(TOOLS)


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_every_tool_returns_the_right_shape(tool, fake_remote):
    observation = dispatch(
        ActionRequest(tool=tool, arguments=CALLS[tool]),
        ToolContext(GroupState(participants=["小明"])),
    )
    assert observation.ok is True, observation.error
    if tool in DICT_TOOLS:
        assert isinstance(observation.data, dict)
    elif tool == "measure":
        assert isinstance(observation.data, list)
        assert all(isinstance(row, dict) for row in observation.data)
    else:
        assert isinstance(observation.data, list)
        assert all(isinstance(option, Candidate) for option in observation.data)


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_loop_survives_every_tool(tool, fake_remote):
    """候选进 found、事实进 facts，主循环都要能走完。"""
    steps: list[int] = []

    def fake_plan(state: GroupState) -> PlannerDecision:
        steps.append(1)
        if len(steps) == 1:
            return PlannerDecision(
                kind="act",
                action=ActionRequest(tool=tool, arguments=CALLS[tool]),
            )
        return PlannerDecision(
            kind="final",
            draft=FinalDraft(
                participants=["小明"],
                slots=[
                    Slot(
                        start_min=900,
                        end_min=1050,
                        activity="board_game",
                        place_id="p001",
                        place_name="骰子桌游",
                        attrs={PRICE_KEY: 45},
                    )
                ],
            ),
        )

    plan = run(
        ChatLog(chat_id="t1"),
        understand_fn=lambda chat: GroupState(participants=["小明"]),
        plan_fn=fake_plan,
        express_fn=lambda state, draft, result: "好",
    )

    assert plan.status == "ok"
    assert len(steps) == 2


def test_check_open_without_window_is_unavailable(monkeypatch):
    """缺时间数据按不可用处理，和筛选保持同一套语义。"""
    from group_agent import tools

    blank = Candidate(place_id="x1", name="没写营业时间", category="other")
    monkeypatch.setattr(tools, "places_by_id", lambda: {"x1": blank})

    data = tools.check_open("x1", 600, 700)
    assert data["open"] is False
    assert data["window"] is None
    assert "不可用" in data["reason"]


def test_retryable_tool_error_is_retried_once(monkeypatch):
    calls: list[int] = []

    def flaky(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ToolError("upstream", "抖了一下", retryable=True)
        return []

    monkeypatch.setitem(TOOLS, "flaky", flaky)
    observation = dispatch(ActionRequest(tool="flaky"))
    assert observation.ok is True
    assert len(calls) == 2


def test_non_retryable_error_is_not_retried(monkeypatch):
    calls: list[int] = []

    def strict(**kwargs):
        calls.append(1)
        raise ToolError("bad_args", "参数不对")

    monkeypatch.setitem(TOOLS, "strict", strict)
    observation = dispatch(ActionRequest(tool="strict"))
    assert observation.error.kind == "bad_args"
    assert len(calls) == 1


def test_io_error_is_retried_then_reported(monkeypatch):
    calls: list[int] = []

    def io_fail(**kwargs):
        calls.append(1)
        raise OSError("读不到")

    monkeypatch.setitem(TOOLS, "io_fail_twice", io_fail)
    observation = dispatch(ActionRequest(tool="io_fail_twice"))
    assert observation.error.kind == "upstream"
    assert observation.error.retryable is True
    assert len(calls) == 2


def test_expectations_can_be_derived_from_fixtures():
    """同样的过滤条件，期望值现算：加一个候选不用回来改断言。"""
    assert ids(search_options("board_game")) == matching(lambda p: p.category == "board_game")
    assert ids(search_options("restaurant", max_price=40)) == matching(
        lambda p: p.category == "restaurant"
        and p.price_per_person is not None
        and p.price_per_person <= 40
    )
    assert ids(search_options(avoid_tags=["hotpot"])) == matching(
        lambda p: "hotpot" not in p.tags
    )
