"""抓公开网页并抽成正文。

只做一件事：给一个 URL，回 `{url, title, text, truncated}`。安全边界比功能多，
因为 URL 来自模型/用户，不能当可信输入：

- 只允许 http / https，拒绝带用户名密码的 URL
- 解析域名后检查所有地址，拒绝回环、内网、链路本地、保留、组播地址
- 手动跟重定向，每一跳都重新校验，最多 3 跳
- 只接受 HTML / XHTML / 纯文本，响应最多读 512 KB，超时 10 秒
- HTML 去脚本/样式，抽正文，最多 4000 字
- 同一轮内按 URL 缓存，重复抓取不再出网

已知取舍：域名在“校验时”和“urllib 连接时”各解析一次，理论上存在 DNS rebinding
窗口；要彻底堵住需要把连接钉在已校验的 IP 上，留给后续。
"""

import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any, Callable

from .sources import SourceError, reserve_call

TIMEOUT_S = 10
MAX_BYTES = 512 * 1024
MAX_TEXT_CHARS = 4000
MAX_TITLE_CHARS = 200
MAX_REDIRECTS = 3
MAX_URL_CHARS = 2048
MAX_CACHE = 50

ALLOWED_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}
REDIRECT_CODES = {301, 302, 303, 307, 308}

# url -> 已抓好的结果
_CACHE: dict[str, dict[str, Any]] = {}

# (status, headers, body) -> 打开一次，不跟随重定向
OpenOnce = Callable[[str], tuple[int, dict[str, str], bytes]]


def begin_run() -> None:
    """新一轮对话：清空抓取缓存。"""
    _CACHE.clear()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """让 urllib 把 3xx 当普通响应返回，重定向由我们自己校验。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _validate_url(url: str) -> str:
    """校验 URL 并返回去掉 fragment 的规范形式。不合法抛 bad_args。"""
    url = (url or "").strip()
    if not url:
        raise SourceError("bad_args", "url 不能为空")
    if len(url) > MAX_URL_CHARS:
        raise SourceError("bad_args", f"url 太长（最多 {MAX_URL_CHARS} 字符）")

    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise SourceError("bad_args", "只支持 http / https 地址")
    if not parsed.hostname:
        raise SourceError("bad_args", "url 里没有主机名")
    if parsed.username or parsed.password:
        raise SourceError("bad_args", "url 里不能带用户名或密码")

    host = parsed.hostname
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise SourceError("bad_args", "url 里的端口不合法") from None
    _check_public_host(host, port)

    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")
    )


def _check_public_host(host: str, port: int) -> None:
    """解析域名的所有地址，任何一个落在内网/保留段就拒绝。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise SourceError("not_found", f"域名解析失败: {host}") from None

    addresses = {info[4][0] for info in infos}
    if not addresses:
        raise SourceError("not_found", f"域名解析失败: {host}")

    for raw in addresses:
        try:
            address = ipaddress.ip_address(raw.split("%")[0])
        except ValueError:
            raise SourceError("bad_args", f"无法识别的地址: {raw}") from None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            raise SourceError("bad_args", f"不允许访问内网或保留地址: {host}")


def _open_once(url: str) -> tuple[int, dict[str, str], bytes]:
    """真正发一次 GET，不跟随重定向。"""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "group-agent/1.0 (research)",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        },
        method="GET",
    )
    try:
        with _OPENER.open(request, timeout=TIMEOUT_S) as response:
            status = getattr(response, "status", None) or response.getcode()
            headers = {key.lower(): value for key, value in response.headers.items()}
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in REDIRECT_CODES:
            headers = {key.lower(): value for key, value in (exc.headers or {}).items()}
            exc.close()
            return exc.code, headers, b""
        raise SourceError(
            "upstream", f"页面返回 HTTP {exc.code}", retryable=exc.code >= 500
        ) from None
    except OSError as exc:
        raise SourceError(
            "upstream", f"抓取页面失败: {type(exc).__name__}", retryable=True
        ) from None
    return int(status), headers, body


class _Extractor(HTMLParser):
    """把 HTML 压成纯文本，顺手取 title；脚本/样式整段丢掉。"""

    _BLOCK = {
        "p", "div", "br", "li", "tr", "section", "article", "header", "footer",
        "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote",
    }
    _SKIP = {"script", "style", "noscript", "template", "svg", "canvas"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.parts.append(data)


def _clean(text: str) -> str:
    # HTMLParser 已经解过实体（convert_charrefs=True），这里只做空白规整
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _html_to_text(body: str) -> tuple[str, str]:
    parser = _Extractor()
    parser.feed(body)
    parser.close()
    title = _clean("".join(parser.title_parts))[:MAX_TITLE_CHARS]
    return title, _clean("".join(parser.parts))


def _decode(body: bytes, content_type: str) -> str:
    match = re.search(r"charset=([\w.-]+)", content_type, re.IGNORECASE)
    charset = match.group(1) if match else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _content_type(headers: dict[str, str]) -> str:
    return (headers.get("content-type") or "").split(";")[0].strip().lower()


def fetch(url: str, open_once: OpenOnce | None = None) -> dict[str, Any]:
    """抓一个公开页面。返回 {url, requested_url, title, text, truncated}。

    open_once 只给测试注入；正常路径走 urllib，并计入整轮出网预算。
    """
    requested = _validate_url(url)

    current = requested
    for _ in range(MAX_REDIRECTS + 1):
        # 重定向到已抓过的页面时也走缓存，避免同一页抓两次
        cached = _CACHE.get(current)
        if cached is not None:
            _CACHE[requested] = cached
            return dict(cached)

        if open_once is None:
            reserve_call()
            status, headers, body = _open_once(current)
        else:
            try:
                status, headers, body = open_once(current)
            except SourceError:
                raise
            except (OSError, TimeoutError) as exc:
                raise SourceError(
                    "upstream", f"抓取页面失败: {type(exc).__name__}", retryable=True
                ) from None

        if status in REDIRECT_CODES:
            location = headers.get("location") or headers.get("Location")
            if not location:
                raise SourceError("upstream", "页面重定向但没有 Location")
            current = _validate_url(urllib.parse.urljoin(current, location))
            continue

        if status >= 400:
            raise SourceError(
                "upstream", f"页面返回 HTTP {status}", retryable=status >= 500
            )

        content_type = _content_type(headers)
        if content_type not in ALLOWED_TYPES:
            raise SourceError(
                "bad_args",
                f"只支持 HTML / 纯文本页面，收到 {content_type or '未知类型'}",
            )

        truncated = len(body) > MAX_BYTES
        body = body[:MAX_BYTES]
        decoded = _decode(body, headers.get("content-type") or "")
        if content_type == "text/plain":
            title, text = "", _clean(decoded)
        else:
            title, text = _html_to_text(decoded)
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS]
            truncated = True

        result = {
            "url": current,
            "requested_url": requested,
            "title": title,
            "text": text,
            "truncated": truncated,
        }
        _CACHE[requested] = result
        _CACHE[current] = result
        while len(_CACHE) > MAX_CACHE:
            _CACHE.pop(next(iter(_CACHE)))
        return dict(result)

    raise SourceError("upstream", f"重定向超过 {MAX_REDIRECTS} 次")
