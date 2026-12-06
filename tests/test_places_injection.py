"""候选池注入：运行时默认空，测试与演示靠 use_places / use_travel 注入。"""

from group_agent import tools
from group_agent.models import Candidate


def test_default_pool_is_empty():
    tools.use_places(None)
    assert tools.load_places() == []


def test_use_places_overrides_the_pool():
    tools.use_places([Candidate(place_id="x1", name="测试店", category="restaurant")])
    try:
        assert [place.place_id for place in tools.load_places()] == ["x1"]
    finally:
        tools.use_places(None)


def test_injected_pool_feeds_the_tools():
    tools.use_places([Candidate(place_id="x1", name="测试店", category="restaurant")])
    try:
        assert "x1" in tools.places_by_id()
        assert tools.catalog()["categories"] == {"restaurant": 1}
    finally:
        tools.use_places(None)


def test_travel_table_comes_from_injection():
    tools.use_travel({("a", "b"): 7})
    try:
        assert tools.load_travel() == {("a", "b"): 7}
    finally:
        tools.use_travel(None)
    assert tools.load_travel() == {}
