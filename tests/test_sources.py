"""外部数据源的测试：用抓下来的报文或假 transport，不联网。"""

import json
from pathlib import Path

import pytest

from group_agent import sources
from group_agent.models import ActionRequest
from group_agent.sources import SourceError, amap_places, amap_weather
from group_agent.tools import dispatch

REMOTE = Path(__file__).resolve().parent.parent / "fixtures" / "remote"


def load(name: str) -> dict:
    return json.loads((REMOTE / name).read_text(encoding="utf-8"))


PLACES = load("amap_places.json")
LIVE = load("amap_weather_live.json")
FORECAST = load("amap_weather_forecast.json")


def test_weather_sends_key_and_asks_for_forecast(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "test-key")
    seen = {}

    def transport(url):
        seen["url"] = url
        return LIVE

    fact = amap_weather("北京", transport=transport)
    assert fact["weather"] == "晴"
    assert "key=test-key" in seen["url"]
    # 只要实时就用 base（all 拿不到 lives）
    assert "extensions=base" in seen["url"]


def test_weather_with_date_uses_forecast(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "k")
    seen = {}

    def transport(url):
        seen["url"] = url
        return FORECAST

    fact = amap_weather("北京", date="2026-11-21", transport=transport)
    # 要预报才请求 all
    assert "extensions=all" in seen["url"]
    assert fact["kind"] == "forecast"
    assert fact["date"] == "2026-11-21"
    assert fact["temp_high"] == 6


def test_missing_key_is_unavailable(monkeypatch):
    monkeypatch.delenv("AMAP_KEY", raising=False)
    with pytest.raises(SourceError) as caught:
        amap_weather("北京")
    assert caught.value.kind == "unavailable"


def test_error_status_is_upstream(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "k")
    with pytest.raises(SourceError) as caught:
        amap_weather("北京", transport=lambda url: {"status": "0", "info": "INVALID_USER_KEY"})
    assert caught.value.kind == "upstream"


def test_places_are_translated(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "k")
    options = amap_places("桌游", "北京", transport=lambda url: PLACES)

    assert [option.place_id for option in options] == [
        "amap-b0ffh1x2y3",
        "amap-b0ffh4a5b6",
        "amap-b0ffh7c8d9",
    ]
    assert options[0].category == "board_game"
    assert options[1].price_per_person == 88
    # 没有营业时间的就留 None，不猜
    assert options[1].open_min is None


def test_empty_pois_is_not_found(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "k")
    with pytest.raises(SourceError) as caught:
        amap_places("不存在的地方", "北京", transport=lambda url: {"status": "1", "pois": []})
    assert caught.value.kind == "not_found"


def test_weather_tool_passes_the_date(monkeypatch):
    calls = {}

    def fake(city, date=None):
        calls["city"] = city
        calls["date"] = date
        return {"weather": "小雨"}

    monkeypatch.setattr(sources, "amap_weather", fake)
    observation = dispatch(
        ActionRequest(tool="weather", arguments={"city": "北京", "date": "2026-11-18"})
    )
    assert observation.ok is True
    assert calls == {"city": "北京", "date": "2026-11-18"}


def test_weather_tool_reports_unavailable(monkeypatch):
    """没配 key 时，工具应该明确说“不可用”，而不是悄悄返回假数据。"""
    monkeypatch.delenv("AMAP_KEY", raising=False)
    observation = dispatch(ActionRequest(tool="weather", arguments={"city": "北京"}))
    assert observation.ok is False
    assert observation.error.kind == "unavailable"
    assert "AMAP_KEY" in observation.error.message


# --- 失败分类与重试 -------------------------------------------------------


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.body


def test_html_response_is_upstream_not_bad_args(monkeypatch):
    """网关回限流页 / 维护页（HTML）时，不能读成「模型参数写错了」。"""
    monkeypatch.setenv("AMAP_KEY", "k")
    monkeypatch.setattr(
        sources.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(b"<html><body>429</body></html>"),
    )
    observation = dispatch(ActionRequest(tool="weather", arguments={"city": "北京"}))
    assert observation.ok is False
    assert observation.error.kind == "upstream"
    assert "JSON" in observation.error.message


def test_network_error_is_retried_once(monkeypatch):
    """第一次网络抖动、第二次成功：最终应该 ok，且真的请求了两次。"""
    monkeypatch.setenv("AMAP_KEY", "k")
    calls: list[int] = []

    def flaky(url, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("网络抖了一下")
        return FakeResponse(json.dumps(LIVE).encode("utf-8"))

    monkeypatch.setattr(sources.urllib.request, "urlopen", flaky)
    observation = dispatch(ActionRequest(tool="weather", arguments={"city": "北京"}))
    assert observation.ok is True, observation.error
    assert len(calls) == 2


def test_outbound_budget_returns_rate_limit(monkeypatch):
    """一轮里真正出网的次数有上限，超了报 rate_limit。"""
    monkeypatch.setenv("AMAP_KEY", "k")
    monkeypatch.setattr(
        sources.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(json.dumps(LIVE).encode("utf-8")),
    )
    sources.begin_run()
    for _ in range(sources.MAX_CALLS_PER_RUN):
        sources.amap_weather("北京")
    assert sources.call_count() == sources.MAX_CALLS_PER_RUN

    with pytest.raises(SourceError) as caught:
        sources.amap_weather("北京")
    assert caught.value.kind == "rate_limit"

    # 工具层映射后仍然是 rate_limit
    observation = dispatch(ActionRequest(tool="weather", arguments={"city": "上海"}))
    assert observation.ok is False
    assert observation.error.kind == "rate_limit"
