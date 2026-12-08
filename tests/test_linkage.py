"""网页线索 → 高德候选的联动。

核心约定：
- research / fetch_page 只给线索；
- 要排进方案，必须先用 find_place 落到带 place_id 的高德候选；
- 网页上的营业时间/价格不覆盖高德字段。
"""

import pytest

from group_agent import research as research_api
from group_agent import sources, tools
from group_agent.models import (
    ActionRequest,
    Budget,
    Candidate,
    ChatLog,
    FinalDraft,
    GroupState,
    PlannerDecision,
    Slot,
)
from group_agent.orchestrator import run
from group_agent.tools import ToolError
from group_agent.verifier import PRICE_KEY

CITED = "https://example.com/indoor"
RESEARCH_FACT = {
    "answer": "可以去测试地点；网页说营业到 22:00。",
    "citations": [CITED],
    "sources": [{"title": "室内清单", "url": CITED, "snippet": "测试地点"}],
    "provider": "perplexity",
}


def place(place_id: str, name: str, address: str = "", price: int | None = None) -> Candidate:
    attrs = {"source": "amap"}
    if address:
        attrs["address"] = address
    return Candidate(
        place_id=place_id,
        name=name,
        category="museum",
        price_per_person=price,
        attrs=attrs,
    )


def patch_amap(monkeypatch, *results):
    monkeypatch.setattr(
        sources,
        "amap_places",
        lambda keyword, city, limit=5, classify=None: list(results),
    )


def test_find_place_puts_exact_name_first(monkeypatch):
    patch_amap(
        monkeypatch,
        place("amap-fuzzy", "测试地点分店"),
        place("amap-exact", "测试地点"),
    )
    got = tools.find_place("测试地点", "北京")
    assert [option.place_id for option in got] == ["amap-exact", "amap-fuzzy"]


def test_address_hint_breaks_the_tie(monkeypatch):
    patch_amap(
        monkeypatch,
        place("amap-a", "测试地点", address="A 路 1 号"),
        place("amap-b", "测试地点", address="B 路 2 号"),
    )
    got = tools.find_place("测试地点", "北京", address_hint="B 路")
    assert [option.place_id for option in got] == ["amap-b", "amap-a"]


def test_unrelated_results_are_not_a_match(monkeypatch):
    patch_amap(monkeypatch, place("amap-x", "完全无关的地方"))
    with pytest.raises(ToolError) as caught:
        tools.find_place("测试地点", "北京")
    assert caught.value.kind == "not_found"


def test_find_place_registers_candidates(monkeypatch):
    patch_amap(monkeypatch, place("amap-exact", "测试地点"))
    tools.find_place("测试地点", "北京")
    assert tools.places_by_id()["amap-exact"].name == "测试地点"
    assert tools.get_option("amap-exact")[0].place_id == "amap-exact"


def test_find_place_requires_city(monkeypatch):
    patch_amap(monkeypatch, place("amap-exact", "测试地点"))
    with pytest.raises(ToolError) as caught:
        tools.find_place("测试地点", "  ")
    assert caught.value.kind == "bad_args"


def test_web_hours_do_not_override_missing_amap_hours(monkeypatch):
    """网页说 22:00 不算数；高德没给营业时间，check_open 仍然按不可用处理。"""
    tools.remember_remote([place("amap-no-hours", "测试地点")])
    data = tools.check_open("amap-no-hours", 600, 700)
    assert data["open"] is False
    assert data["window"] is None


def test_web_then_amap_then_final(monkeypatch):
    """完整链路：research 给线索 -> find_place 落高德 -> final 用真实 place_id。"""
    monkeypatch.setattr(
        research_api, "ask", lambda question, limit=5: dict(RESEARCH_FACT)
    )
    patch_amap(monkeypatch, place("amap-x1", "测试地点", price=45))

    state = GroupState(
        participants=["小明", "小王", "小李"],
        constraints=[
            Budget(id="c1", severity="hard", evidence="人均一百以内", per_person_max=100)
        ],
    )
    steps: list[str] = []

    def plan(current):
        if not current.facts:
            steps.append("research")
            return PlannerDecision(
                kind="act",
                action=ActionRequest(
                    tool="research",
                    arguments={"question": "北京下雨天 8 个人能干嘛"},
                ),
            )
        if not current.found:
            steps.append("find_place")
            return PlannerDecision(
                kind="act",
                action=ActionRequest(
                    tool="find_place",
                    arguments={"name": "测试地点", "city": "北京"},
                ),
            )
        steps.append("final")
        return PlannerDecision(
            kind="final",
            draft=FinalDraft(
                participants=["小明", "小王", "小李"],
                slots=[
                    Slot(
                        start_min=900,
                        end_min=1020,
                        activity="museum",
                        place_id="amap-x1",
                        place_name="测试地点",
                        attrs={PRICE_KEY: 45},
                    )
                ],
            ),
        )

    plan_result = run(
        chat=ChatLog(chat_id="linkage"),
        understand_fn=lambda _: state,
        plan_fn=plan,
        express_fn=lambda *args: "就去测试地点",
    )

    assert steps == ["research", "find_place", "final"]
    assert plan_result.status == "ok"
    assert plan_result.total_cost == 135
    found = [option for group in state.found.values() for option in group]
    assert [option.place_id for option in found] == ["amap-x1"]
    # 高德候选带着结构化价格，网页上的 22:00 没有被塞进候选
    assert found[0].price_per_person == 45
    assert found[0].open_min is None


def test_unmatched_results_stay_out_of_the_pool(monkeypatch):
    """没过阈值的结果不进候选池：它只是搜索噪声，不该被 catalog 看见。"""
    patch_amap(monkeypatch, place("amap-ok", "测试地点"), place("amap-noise", "完全无关的地方"))
    tools.find_place("测试地点", "北京")
    index = tools.places_by_id()
    assert "amap-ok" in index
    assert "amap-noise" not in index


def test_short_name_does_not_match_by_substring(monkeypatch):
    """两个字的查询不再靠子串白拿 0.8：撞不上就是 not_found。"""
    patch_amap(monkeypatch, place("amap-x", "完全无关的地方"))
    with pytest.raises(ToolError) as caught:
        tools.find_place("西单", "北京")
    assert caught.value.kind == "not_found"
