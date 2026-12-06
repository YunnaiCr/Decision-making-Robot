"""把高德的路径规划响应翻成统一结构。

四个接口四套形状：
- driving / walking：`route.paths[0]` 里有 distance（米）和 duration（秒）
- transit：`route.transits[0]`，多个换乘方案，取第一个，带票价和步行距离
- bicycling：**v4** 接口，用 `errcode` 而不是 `status`，数据在 `data.paths[0]`

统一输出：distance_m / duration_s / walk_distance_m / cost / steps
"""

from typing import Any


class RoutePayloadError(ValueError):
    """响应形状不认识——宁可报错，也不要编一个行程出来。"""


def _int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _steps(path: dict[str, Any]) -> int:
    return len(path.get("steps") or [])


def _first(items: Any) -> dict[str, Any] | None:
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0]
    return None


def parse(mode: str, payload: dict[str, Any]) -> dict[str, Any]:
    """按出行方式解析响应，返回统一的 dict。"""
    if mode == "bicycling":
        return _parse_bicycling(payload)
    if mode == "transit":
        return _parse_transit(payload)
    return _parse_path_mode(mode, payload)


def _parse_path_mode(mode: str, payload: dict[str, Any]) -> dict[str, Any]:
    route = payload.get("route") or {}
    path = _first(route.get("paths"))
    if path is None:
        raise RoutePayloadError(f"{mode} 响应里没有 paths")

    distance = _int(path.get("distance"))
    duration = _int(path.get("duration"))
    if distance is None or duration is None:
        raise RoutePayloadError(f"{mode} 响应缺少 distance 或 duration")

    return {
        "mode": mode,
        "distance_m": distance,
        "duration_s": duration,
        "walk_distance_m": distance if mode == "walking" else None,
        "cost": None,
        "steps": _steps(path),
    }


def _parse_transit(payload: dict[str, Any]) -> dict[str, Any]:
    route = payload.get("route") or {}
    transit = _first(route.get("transits"))
    if transit is None:
        raise RoutePayloadError("transit 响应里没有 transits")

    duration = _int(transit.get("duration"))
    distance = _int(transit.get("distance"))
    if duration is None or distance is None:
        raise RoutePayloadError("transit 响应缺少 duration 或 distance")

    return {
        "mode": "transit",
        "distance_m": distance,
        "duration_s": duration,
        "walk_distance_m": _int(transit.get("walking_distance")),
        "cost": _float(transit.get("cost")),
        "steps": len(transit.get("segments") or []),
        "night": str(transit.get("nightflag", "0")) == "1",
    }


def parse_measure(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """距离测量：results[] 里每一项是一个起点到终点的距离。"""
    results = payload.get("results") or []
    if not results:
        raise RoutePayloadError("距离测量响应里没有 results")

    rows = []
    for item in results:
        distance = _int(item.get("distance"))
        if distance is None:
            raise RoutePayloadError("距离测量缺少 distance")
        rows.append(
            {
                "distance_m": distance,
                "duration_s": _int(item.get("duration")),
            }
        )
    return rows


def _parse_bicycling(payload: dict[str, Any]) -> dict[str, Any]:
    if _int(payload.get("errcode"), -1) != 0:
        raise RoutePayloadError(f"骑行接口报错: {payload.get('errmsg')}")

    data = payload.get("data") or {}
    path = _first(data.get("paths"))
    if path is None:
        raise RoutePayloadError("骑行响应里没有 paths")

    distance = _int(path.get("distance"))
    duration = _int(path.get("duration"))
    if distance is None or duration is None:
        raise RoutePayloadError("骑行响应缺少 distance 或 duration")

    return {
        "mode": "bicycling",
        "distance_m": distance,
        "duration_s": duration,
        "walk_distance_m": None,
        "cost": None,
        "steps": _steps(path),
    }
