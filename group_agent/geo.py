"""两点之间的距离：有坐标就按坐标算，没坐标就退回实测路程表。

高德给的 `location` 是 "经度,纬度" 字符串（注意顺序），存进 `attrs["location"]`。
坐标能算直线距离，再按出行方式折算成分钟；表里有实测值就优先用实测值。
"""

import math
from typing import Any

# 城市里的大致速度（km/h）。不是导航级精度，够排方案用。
SPEEDS = {"walk": 4.5, "bike": 14.0, "car": 28.0}

EARTH_RADIUS_KM = 6371.0


def parse_location(value: Any) -> tuple[float, float] | None:
    """把 "116.310,39.980" 解析成 (lat, lng)。格式不对返回 None。"""
    text = value if isinstance(value, str) else ""
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != 2:
        return None
    try:
        lng, lat = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
        return None
    return lat, lng


def haversine_km(origin: tuple[float, float], target: tuple[float, float]) -> float:
    """两点间的大圆距离（公里），保留两位小数。"""
    lat1, lon1 = origin
    lat2, lon2 = target
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    h = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return round(2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h)), 2)


def minutes_for(km: float, mode: str = "walk") -> int:
    """距离换算成分钟，向上取整，至少 1 分钟。"""
    if mode not in SPEEDS:
        raise ValueError(f"不认识的出行方式: {mode}")
    return max(1, math.ceil(km / SPEEDS[mode] * 60))
