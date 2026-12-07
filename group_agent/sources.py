"""外部数据源：从别的平台取数据。

现在只接高德（Amap）：天气和 POI（地点）搜索。
这一层只负责「发请求 + 判错」，数据怎么翻译成我们的类型交给 `adapters.py`——
真实世界的字段形状放在一处，测试也只需要对着抓下来的原始报文跑。

三条规矩
- key 从环境变量 `AMAP_KEY` 读，没配就抛 `SourceError("unavailable")`，
  不静默降级成假数据
- 网络请求可以注入 `transport`，测试离线跑，不碰网
- 不做缓存、不做重试：那是调用方（tools）该决定的事

想接别的平台（和风天气、豆瓣、大众点评…）：照着 `amap_weather` 写一个函数，
把响应交给 `adapters` 里对应的翻译函数，再在 `tools.py` 注册一个工具。
注意大多数平台没有公开 API，接之前先确认服务条款。
"""

import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import adapters, routes
from .models import Candidate

AMAP_BASE = "https://restapi.amap.com"
TIMEOUT_S = 10
# 一轮对话最多真的出网几次。个人 key 有日配额，不能由模型随意放大。
MAX_CALLS_PER_RUN = 60

# url -> 解析好的 JSON
Transport = Callable[[str], dict[str, Any]]

_outbound = 0


def begin_run() -> None:
    """新一轮对话开始：出网计数归零。"""
    global _outbound
    _outbound = 0


def call_count() -> int:
    """这一轮真正发出去的 HTTP 请求数（注入 transport 的离线调用不算）。"""
    return _outbound


def reserve_call() -> None:
    """占一次出网额度。真正发请求前调用；超额抛 rate_limit。

    其它数据源（比如联网研究）也走这里，预算才是整轮共享的。
    """
    global _outbound
    if _outbound >= MAX_CALLS_PER_RUN:
        raise SourceError(
            "rate_limit", f"本轮外部请求已达上限 {MAX_CALLS_PER_RUN} 次，换个思路或直接用手上的数据"
        )
    _outbound += 1


class SourceError(Exception):
    """外部数据源失败。kind 和 ErrorInfo 的取值保持一致。

    retryable 表示换个时机再发一次可能成功（网络抖动、网关临时故障）。
    tools 映射成 ToolError 时会透传，dispatch 才有机会重试。
    """

    def __init__(self, kind: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retryable = retryable


def _key(explicit: str | None = None) -> str:
    key = (explicit or os.environ.get("AMAP_KEY", "")).strip()
    if not key:
        raise SourceError("unavailable", "没配 AMAP_KEY，外部数据源不可用")
    return key


_KEY_IN_QUERY = re.compile(r"(key=)[^&\s]+")


def _redact(text: str) -> str:
    """把 URL 里的 key 打码。

    报错信息会进日志，也会被 dispatch 拼进状态、回灌给模型——
    这两条路都不该带 key。
    """
    return _KEY_IN_QUERY.sub(r"\1***", text)


def _fetch(url: str, transport: Transport | None = None) -> dict[str, Any]:
    if transport is not None:
        return transport(url)

    reserve_call()

    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as response:
            body = response.read()
    except OSError as exc:
        # 不要链上原始异常：HTTPError 的 traceback 里带着完整 URL（含 key）
        raise SourceError(
            "upstream", f"请求高德失败: {_redact(str(exc))}", retryable=True
        ) from None
    try:
        return json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        # 网关限流页、维护页都是 HTML：这是上游坏了，不是模型参数写错
        raise SourceError("upstream", f"响应不是 JSON: {_redact(str(exc))}") from None


def _check(data: dict[str, Any]) -> None:
    """高德用 status=1 表示成功，其余都是错误。"""
    if str(data.get("status")) != "1":
        info = data.get("info") or "未知错误"
        code = data.get("infocode") or ""
        raise SourceError("upstream", f"高德返回错误: {info} {code}".strip())


def amap_weather(
    city: str,
    date: str | None = None,
    key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """查天气。不给 date 返回实时；给了就只认预报里那一天（覆盖不到会说查不到）。

    city 可以是城市名或 adcode。
    """
    if not city.strip():
        raise SourceError("bad_args", "city 不能是空的")

    # 高德的分水岭：base 只给实时，all 只给预报。要哪个就请求哪个，别指望一次拿全。
    extensions = "all" if date else "base"
    query = urllib.parse.urlencode({"city": city, "key": _key(key), "extensions": extensions})
    data = _fetch(f"{AMAP_BASE}/v3/weather/weatherInfo?{query}", transport)
    _check(data)
    return adapters.amap_weather_fact(data, date)


ROUTE_MODES = ("driving", "walking", "transit", "bicycling")

# 工具层用 walk / car / bike 这套词，高德接口用 walking / driving / bicycling。
# 两套词都认，但对外只报规范化之后的名字。
MODE_ALIASES = {
    "walk": "walking",
    "car": "driving",
    "taxi": "driving",
    "bike": "bicycling",
    "bus": "transit",
}

# 每个方式允许的额外参数。未知键直接报错，别让 citys= 这种拼写错误
# 拖到最后报一个看不懂的「公交需要 city」。
_OPTION_KEYS = {
    "driving": {"strategy", "waypoints"},
    "transit": {"city", "cityd", "strategy", "date", "time"},
    "walking": set(),
    "bicycling": set(),
}


def normalize_mode(mode: str) -> str:
    """把 walk / car / bike 这类口语写法收敛成接口用的规范名。"""
    return MODE_ALIASES.get(mode, mode)


def amap_route(
    mode: str,
    origin: str,
    destination: str,
    key: str | None = None,
    transport: Transport | None = None,
    **options: Any,
) -> dict[str, Any]:
    """路径规划。origin / destination 都是 "经度,纬度" 字符串。

    options 按方式取用：
    - driving: strategy、waypoints（"lng,lat;lng,lat"）
    - transit: city（必填）、cityd、strategy、date、time
    - walking / bicycling: 无

    其它键一律按参数错误处理。
    """
    mode = normalize_mode(mode)
    if mode not in ROUTE_MODES:
        raise SourceError("bad_args", f"mode 只能是 {' / '.join(ROUTE_MODES)}")

    unknown = set(options) - _OPTION_KEYS[mode]
    if unknown:
        allowed = "、".join(sorted(_OPTION_KEYS[mode])) or "没有额外参数"
        raise SourceError(
            "bad_args",
            f"{mode} 不支持这些参数: {', '.join(sorted(unknown))}（可用: {allowed}）",
        )

    params: dict[str, Any] = {"origin": origin, "destination": destination, "key": _key(key)}

    if mode == "bicycling":
        path = "/v4/direction/bicycling"
    elif mode == "transit":
        if not options.get("city"):
            raise SourceError("bad_args", "公交路径规划需要 city")
        path = "/v3/direction/transit/integrated"
        params["city"] = options["city"]
        params["cityd"] = options.get("cityd") or options["city"]
        params["strategy"] = options.get("strategy", 0)
        for name in ("date", "time"):
            if options.get(name):
                params[name] = options[name]
    elif mode == "walking":
        path = "/v3/direction/walking"
    else:
        path = "/v3/direction/driving"
        params["strategy"] = options.get("strategy", 0)
        if options.get("waypoints"):
            params["waypoints"] = options["waypoints"]

    url = f"{AMAP_BASE}{path}?{urllib.parse.urlencode(params)}"
    data = _fetch(url, transport)

    # v4 用 errcode/errmsg，v3 用 status/info
    if mode != "bicycling":
        _check(data)

    try:
        return routes.parse(mode, data)
    except routes.RoutePayloadError as exc:
        raise SourceError("upstream", str(exc)) from exc


def amap_measure(
    origins: list[str],
    destination: str,
    measure_type: int = 3,
    key: str | None = None,
    transport: Transport | None = None,
) -> list[dict[str, Any]]:
    """距离测量：一个终点、多个起点。measure_type 0=直线 1=驾车 3=步行（默认步行）。"""
    if not origins:
        raise SourceError("bad_args", "origins 不能是空的")
    if measure_type not in (0, 1, 3):
        raise SourceError("bad_args", "measure_type 只能是 0 / 1 / 3")

    params = {
        "origins": "|".join(origins),
        "destination": destination,
        "type": measure_type,
        "key": _key(key),
    }
    url = f"{AMAP_BASE}/v3/distance?{urllib.parse.urlencode(params)}"
    data = _fetch(url, transport)
    _check(data)

    try:
        return routes.parse_measure(data)
    except routes.RoutePayloadError as exc:
        raise SourceError("upstream", str(exc)) from exc


def amap_places(
    keyword: str,
    city: str,
    key: str | None = None,
    transport: Transport | None = None,
    limit: int = 5,
    classify=None,
) -> list[Candidate]:
    """按关键词查地点，翻译成 Candidate。

    高德不保证给营业时间和价格，缺了就留 None —— 筛选时会被当作「不满足」。
    """
    if not keyword.strip():
        raise SourceError("bad_args", "keyword 不能是空的")
    # 高德单页最多 25 条，多的也要挡住，别让它变成配额放大器
    limit = max(1, min(int(limit), 25))

    query = urllib.parse.urlencode(
        {"keywords": keyword, "city": city, "key": _key(key), "offset": limit, "page": 1}
    )
    data = _fetch(f"{AMAP_BASE}/v3/place/text?{query}", transport)
    _check(data)

    pois = data.get("pois") or []
    if not pois:
        raise SourceError("not_found", f"在 {city} 查不到「{keyword}」")

    # 类型串先交给分类器（有模型用模型，没有就退回关键词表），再翻译成 Candidate
    mapping = {}
    if classify is not None:
        mapping = classify([adapters.text(poi.get("type")) for poi in pois])

    options = [
        option
        for poi in pois
        if (
            option := adapters.amap_poi(
                poi, mapping.get(adapters.text(poi.get("type")))
            )
        )
        is not None
    ]
    if not options:
        raise SourceError("not_found", f"在 {city} 查到的「{keyword}」都缺名字或编号")
    return options[:limit]
