"""联网研究：两家 provider 的形状、错误语义、隐私和预算。

不联网：请求走注入的 transport，或者把 urlopen 换成假的。
"""

import json
import urllib.error

import pytest

from group_agent import research, sources
from group_agent.models import ActionRequest
from group_agent.sources import SourceError
from group_agent.tools import dispatch


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.body


PERPLEXITY = {
    "choices": [{"message": {"content": "可以去室内展馆、桌游店或剧本杀。"}}],
    "citations": ["https://example.com/a", "https://example.com/b"],
    "search_results": [
        {"title": "室内展馆推荐", "url": "https://example.com/a", "date": "2026-12-01"},
        {"title": "重复的来源", "url": "https://example.com/a"},
    ],
}

TAVILY = {
    "answer": "下雨天可以优先考虑室内活动，比如展馆、桌游、剧本杀。",
    "results": [
        {
            "title": "北京室内活动清单",
            "url": "https://example.com/indoor",
            "content": "长" * 400,
        }
    ],
}


def test_missing_key_is_unavailable(monkeypatch):
    monkeypatch.delenv("RESEARCH_API_KEY", raising=False)
    with pytest.raises(SourceError) as caught:
        research.ask("下雨天去哪")
    assert caught.value.kind == "unavailable"


def test_unknown_provider_is_unavailable(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    monkeypatch.setenv("RESEARCH_PROVIDER", "bing")
    with pytest.raises(SourceError) as caught:
        research.ask("下雨天去哪")
    assert caught.value.kind == "unavailable"


def test_perplexity_normalises_answer_and_sources(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    monkeypatch.setenv("RESEARCH_PROVIDER", "perplexity")
    seen = {}

    def transport(url, headers, payload):
        seen["url"] = url
        seen["headers"] = headers
        seen["payload"] = payload
        return PERPLEXITY

    data = research.ask("北京下雨天 8 个人能干嘛", transport=transport)
    assert "/chat/completions" in seen["url"]
    assert seen["payload"]["model"] == "sonar"
    assert seen["headers"]["Authorization"] == "Bearer k"
    assert data["answer"].startswith("可以去室内")
    assert data["citations"] == ["https://example.com/a", "https://example.com/b"]
    # 重复 URL 只留一条
    assert [item["url"] for item in data["sources"]] == ["https://example.com/a"]
    assert data["provider"] == "perplexity"


def test_tavily_normalises_answer_and_sources(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    monkeypatch.setenv("RESEARCH_PROVIDER", "tavily")
    seen = {}

    def transport(url, headers, payload):
        seen["url"] = url
        seen["payload"] = payload
        return TAVILY

    data = research.ask("北京下雨天去哪", limit=3, transport=transport)
    assert seen["url"].endswith("/search")
    assert seen["payload"]["max_results"] == 3
    assert seen["payload"]["include_answer"] is True
    # Tavily 的 key 只走 Authorization，不塞进请求体
    assert "api_key" not in seen["payload"]
    assert data["answer"].startswith("下雨天可以")
    assert data["citations"] == ["https://example.com/indoor"]
    assert len(data["sources"][0]["snippet"]) == research.MAX_SNIPPET_CHARS


def test_empty_answer_is_not_found(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    with pytest.raises(SourceError) as caught:
        research.ask("x", transport=lambda *args: {"answer": ""})
    assert caught.value.kind == "not_found"


def test_question_is_redacted_before_leaving(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    seen = {}

    def transport(url, headers, payload):
        seen["payload"] = payload
        return PERPLEXITY

    research.ask("8 个人 13800138000 下雨天去哪", transport=transport)
    content = seen["payload"]["messages"][-1]["content"]
    assert "13800138000" not in content
    assert "138****8000" in content


def test_html_response_is_upstream(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    monkeypatch.setattr(
        research.urllib.request,
        "urlopen",
        lambda request, timeout: FakeResponse(b"<html>502 Bad Gateway</html>"),
    )
    with pytest.raises(SourceError) as caught:
        research.ask("下雨天去哪")
    assert caught.value.kind == "upstream"


def test_invalid_key_is_unavailable_not_retryable(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "bad")
    monkeypatch.setattr(
        research.urllib.request,
        "urlopen",
        lambda request, timeout: (_ for _ in ()).throw(
            urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)
        ),
    )
    with pytest.raises(SourceError) as caught:
        research.ask("下雨天去哪")
    assert caught.value.kind == "unavailable"
    assert caught.value.retryable is False


def test_rate_limited_is_rate_limit(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    monkeypatch.setattr(
        research.urllib.request,
        "urlopen",
        lambda request, timeout: (_ for _ in ()).throw(
            urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)
        ),
    )
    with pytest.raises(SourceError) as caught:
        research.ask("下雨天去哪")
    assert caught.value.kind == "rate_limit"


def test_research_counts_against_the_run_budget(monkeypatch):
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    calls: list[int] = []

    def fake_urlopen(request, timeout):
        calls.append(1)
        return FakeResponse(json.dumps(PERPLEXITY).encode("utf-8"))

    monkeypatch.setattr(research.urllib.request, "urlopen", fake_urlopen)
    sources.begin_run()
    research.ask("下雨天去哪")
    assert sources.call_count() == 1
    assert len(calls) == 1


def test_tool_reports_unavailable_without_key(monkeypatch):
    monkeypatch.delenv("RESEARCH_API_KEY", raising=False)
    observation = dispatch(ActionRequest(tool="research", arguments={"question": "下雨天去哪"}))
    assert observation.ok is False
    assert observation.error.kind == "unavailable"


def test_tool_rejects_empty_question():
    observation = dispatch(ActionRequest(tool="research", arguments={"question": "  "}))
    assert observation.ok is False
    assert observation.error.kind == "bad_args"


def test_citations_are_capped_at_limit(monkeypatch):
    """引用集合不能无限长：它整段进状态，也整段进提示词。"""
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    data = {
        "choices": [{"message": {"content": "答案。"}}],
        "citations": [f"https://example.com/{i}" for i in range(5)],
        "search_results": [
            {"title": f"页{i}", "url": f"https://example.com/{i}"} for i in range(5)
        ],
    }
    out = research.ask("x", limit=2, transport=lambda *args: data)
    assert out["citations"] == ["https://example.com/0", "https://example.com/1"]
    assert len(out["sources"]) == 2


def test_citation_cap_never_drops_a_shown_source(monkeypatch):
    """cap 之后，模型看到的每一条 source 仍然必须能引用，否则会被护栏误杀。"""
    monkeypatch.setenv("RESEARCH_API_KEY", "k")
    data = {
        "choices": [{"message": {"content": "答案。"}}],
        "citations": [f"https://example.com/{i}" for i in range(5)],
        "search_results": [{"title": "最后一页", "url": "https://example.com/4"}],
    }
    out = research.ask("x", limit=2, transport=lambda *args: data)
    assert len(out["citations"]) == 2
    assert {item["url"] for item in out["sources"]} <= set(out["citations"])
