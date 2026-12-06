"""地理计算：坐标解析、球面距离、按出行方式折算分钟。"""

import pytest

from group_agent import geo


def test_parse_location():
    assert geo.parse_location("116.310,39.980") == (39.98, 116.31)
    assert geo.parse_location(" 116.31 , 39.98 ") == (39.98, 116.31)
    assert geo.parse_location("116.31") is None
    assert geo.parse_location("[]") is None
    assert geo.parse_location(None) is None
    assert geo.parse_location("200,100") is None  # 越界


def test_haversine_uses_kilometres():
    # 天安门 -> 国家体育场，实际直线约 9 公里
    km = geo.haversine_km((39.9087, 116.3975), (39.9928, 116.3964))
    assert 8 <= km <= 10


def test_minutes_grow_with_slower_modes():
    car = geo.minutes_for(10, "car")
    bike = geo.minutes_for(10, "bike")
    walk = geo.minutes_for(10, "walk")
    assert car < bike < walk


def test_minutes_never_zero():
    assert geo.minutes_for(0.01, "walk") >= 1


def test_unknown_mode():
    with pytest.raises(ValueError):
        geo.minutes_for(1, "plane")
