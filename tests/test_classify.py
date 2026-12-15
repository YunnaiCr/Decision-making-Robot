"""模型分类 + 关键词兜底。"""

import pytest

from group_agent import classify, llm


def fake_complete(items):
    def _complete(system, user, schema, **kwargs):
        return llm.LLMResult(data={"items": items}, tokens=1, ms=1)

    return _complete


@pytest.fixture(autouse=True)
def _clear_cache():
    classify._CACHE.clear()
    yield
    classify._CACHE.clear()


def test_model_classification_is_used():
    """关键词表里没有的“滑雪场”，靠模型也能归成品类。"""
    reply = fake_complete(
        [
            {
                "type": "运动健身;滑雪场",
                "category": "Ski",
                "tags": ["outdoor", "sport", "winter", "extra"],
            }
        ]
    )
    result = classify.classify_types(["运动健身;滑雪场"], complete=reply)

    assert result["运动健身;滑雪场"]["category"] == "ski"  # 统一小写
    assert result["运动健身;滑雪场"]["tags"] == ["outdoor", "sport", "winter"]  # 最多 3 个


def test_falls_back_to_keywords_when_model_fails():
    def boom(system, user, schema, **kwargs):
        raise RuntimeError("没有 key")

    result = classify.classify_types(["餐饮服务;中餐厅;火锅店"], complete=boom)
    assert result["餐饮服务;中餐厅;火锅店"]["category"] == "restaurant"
    assert "hotpot" in result["餐饮服务;中餐厅;火锅店"]["tags"]


def test_unmapped_type_falls_back_to_other():
    def boom(system, user, schema, **kwargs):
        raise RuntimeError("没有 key")

    result = classify.classify_types(["公司企业;写字楼"], complete=boom)
    assert result["公司企业;写字楼"]["category"] == "other"


def test_cache_stops_the_second_call():
    calls = []

    def counting(system, user, schema, **kwargs):
        calls.append(1)
        return llm.LLMResult(
            data={"items": [{"type": "文化场馆;博物馆", "category": "museum", "tags": []}]},
            tokens=1,
            ms=1,
        )

    classify.classify_types(["文化场馆;博物馆"], complete=counting)
    classify.classify_types(["文化场馆;博物馆"], complete=counting)
    assert len(calls) == 1


def test_empty_type_is_skipped():
    assert classify.classify_types(["", "   "]) == {}


def test_model_classification_is_remembered_in_the_store():
    """分类结果写进全局词表；内存缓存清空后靠词表仍不用再问模型。"""
    calls = []

    def counting(system, user, schema, **kwargs):
        calls.append(1)
        return llm.LLMResult(
            data={"items": [{"type": "运动健身;滑雪场", "category": "Ski", "tags": ["outdoor"]}]},
            tokens=1,
            ms=1,
        )

    classify.classify_types(["运动健身;滑雪场"], complete=counting)
    classify._CACHE.clear()

    def boom(system, user, schema, **kwargs):
        raise AssertionError("词表里已有结果，不该再问模型")

    result = classify.classify_types(["运动健身;滑雪场"], complete=boom)
    assert result["运动健身;滑雪场"]["category"] == "ski"
    assert len(calls) == 1


def test_keyword_fallback_is_not_remembered_in_the_store():
    def boom(system, user, schema, **kwargs):
        raise RuntimeError("没有 key")

    classify.classify_types(["公司企业;写字楼"], complete=boom)
    from group_agent import store

    assert store.known_type("公司企业;写字楼") is None
