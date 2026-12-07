"""抓页面：SSRF、重定向、大小/类型限制、正文抽取和缓存。

全部离线：DNS 用假解析，HTTP 用注入的 open_once。
"""

import ipaddress
import socket

import pytest

from group_agent import sources, webpage
from group_agent.models import ActionRequest
from group_agent.sources import SourceError
from group_agent.tools import dispatch

HTML = (
    "<html><head><title>室内活动清单</title>"
    "<style>body{color:red}</style><script>alert(1)</script></head>"
    "<body><h1>展馆 &amp; 桌游</h1><p>下雨天可以去：</p><ul><li>展馆</li><li>桌游</li></ul>"
    "</body></html>"
)


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    """把 example.com 解析成公网 IP；IP 字面量仍走真实解析（不会出网）。"""
    webpage._CACHE.clear()
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(webpage.socket, "getaddrinfo", fake)
    yield
    webpage._CACHE.clear()


def opener(*responses):
    calls: list[str] = []
    queue = list(responses)

    def open_once(url):
        calls.append(url)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return open_once, calls


def response(status=200, content_type="text/html; charset=utf-8", body=HTML.encode("utf-8"), **headers):
    return status, {"content-type": content_type, **headers}, body


def test_rejects_non_http_scheme():
    with pytest.raises(SourceError) as caught:
        webpage.fetch("file:///etc/passwd")
    assert caught.value.kind == "bad_args"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "http://0.0.0.0/",
    ],
)
def test_rejects_private_and_reserved_addresses(url):
    with pytest.raises(SourceError) as caught:
        webpage.fetch(url)
    assert caught.value.kind == "bad_args"
    assert "内网" in caught.value.message or "保留" in caught.value.message


def test_rejects_credentials_in_url():
    with pytest.raises(SourceError) as caught:
        webpage.fetch("http://user:pass@example.com/")
    assert caught.value.kind == "bad_args"


def test_extracts_title_and_text_without_scripts():
    open_once, _ = opener(response())
    data = webpage.fetch("http://example.com/indoor", open_once=open_once)
    assert data["title"] == "室内活动清单"
    assert "展馆 & 桌游" in data["text"]
    assert "alert(1)" not in data["text"]
    assert "color:red" not in data["text"]
    assert data["truncated"] is False


def test_truncates_long_text():
    body = ("<p>" + "长" * 5000 + "</p>").encode("utf-8")
    open_once, _ = opener(response(body=body))
    data = webpage.fetch("http://example.com/long", open_once=open_once)
    assert len(data["text"]) <= webpage.MAX_TEXT_CHARS
    assert data["truncated"] is True


def test_truncates_huge_body():
    body = b"<p>" + b"x" * (webpage.MAX_BYTES + 100) + b"</p>"
    open_once, _ = opener(response(body=body))
    data = webpage.fetch("http://example.com/huge", open_once=open_once)
    assert data["truncated"] is True


def test_rejects_non_text_content_type():
    open_once, _ = opener(response(content_type="application/pdf"))
    with pytest.raises(SourceError) as caught:
        webpage.fetch("http://example.com/file.pdf", open_once=open_once)
    assert caught.value.kind == "bad_args"
    assert "HTML" in caught.value.message


def test_redirect_to_private_is_rejected():
    open_once, calls = opener(
        (302, {"location": "http://127.0.0.1/secret"}, b""),
    )
    with pytest.raises(SourceError) as caught:
        webpage.fetch("http://example.com/go", open_once=open_once)
    assert caught.value.kind == "bad_args"
    assert calls == ["http://example.com/go"]


def test_redirect_chain_is_limited():
    open_once, calls = opener(
        (302, {"location": "http://example.com/again"}, b""),
    )
    with pytest.raises(SourceError) as caught:
        webpage.fetch("http://example.com/start", open_once=open_once)
    assert caught.value.kind == "upstream"
    assert "重定向" in caught.value.message
    assert len(calls) == webpage.MAX_REDIRECTS + 1


def test_follows_public_redirect():
    open_once, calls = opener(
        (302, {"location": "/final"}, b""),
        response(),
    )
    data = webpage.fetch("http://example.com/start", open_once=open_once)
    assert data["url"] == "http://example.com/final"
    assert calls == ["http://example.com/start", "http://example.com/final"]


def test_cache_avoids_second_fetch():
    open_once, calls = opener(response())
    first = webpage.fetch("http://example.com/indoor", open_once=open_once)
    second = webpage.fetch("http://example.com/indoor", open_once=open_once)
    assert first == second
    assert len(calls) == 1


def test_begin_run_clears_cache():
    open_once, calls = opener(response())
    webpage.fetch("http://example.com/indoor", open_once=open_once)
    webpage.begin_run()
    webpage.fetch("http://example.com/indoor", open_once=open_once)
    assert len(calls) == 2


def test_http_error_is_upstream():
    open_once, _ = opener((404, {}, b""))
    with pytest.raises(SourceError) as caught:
        webpage.fetch("http://example.com/missing", open_once=open_once)
    assert caught.value.kind == "upstream"


def test_timeout_is_retryable():
    def open_once(url):
        raise TimeoutError("慢了")

    with pytest.raises(SourceError) as caught:
        webpage.fetch("http://example.com/slow", open_once=open_once)
    assert caught.value.kind == "upstream"
    assert caught.value.retryable is True


def test_fetch_counts_against_budget(monkeypatch):
    sources.begin_run()
    monkeypatch.setattr(webpage, "_open_once", lambda url: response())
    webpage.fetch("http://example.com/indoor")
    assert sources.call_count() == 1


def test_tool_fetch_page_maps_errors(monkeypatch):
    monkeypatch.setattr(
        webpage,
        "fetch",
        lambda url: {
            "url": url,
            "requested_url": url,
            "title": "标题",
            "text": "正文",
            "truncated": False,
        },
    )
    observation = dispatch(
        ActionRequest(tool="fetch_page", arguments={"url": "https://example.com/x"})
    )
    assert observation.ok is True
    assert observation.data["text"] == "正文"


def test_tool_rejects_private_url():
    observation = dispatch(
        ActionRequest(tool="fetch_page", arguments={"url": "http://127.0.0.1/"})
    )
    assert observation.ok is False
    assert observation.error.kind == "bad_args"
