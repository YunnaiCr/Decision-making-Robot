"""把外部类型串翻译成内部品类和标签：先问模型，问不到再退回关键词表。

为什么要模型：场所类型是长尾的（滑雪场、攀岩馆、剧本杀……），
关键词表永远少一条，少一条就归成 `other`，后面什么筛选都用不上。
所以默认让模型判断；模型不可用（没配 key、超时、输出不合格式）时，
退回 `adapters` 里那张关键词表，保证最差也能跑。

结果按类型串缓存，一次查询里同一类只问一次。
"""

import json

from pydantic import BaseModel, Field, ValidationError

from . import llm, store
from .adapters import category_of, tags_of, text

MAX_CACHE = 500

# 类型串 -> (category, tags)。进程内缓存，够一次会话用。
_CACHE: dict[str, tuple[str, tuple[str, ...]]] = {}

SYSTEM = "你把场所类型串归类。只输出 JSON。"

RULES = """
输入是一批场所类型串（高德那种分号分隔的中文分类）。给每一项两个字段：
- category：一个英文小写短词，例如 restaurant / movie / park / board_game / ski / museum；
  拿不准就写 other。
- tags：能用于筛选的英文标签，最多 3 个，例如 hotpot、spicy、indoor、outdoor、quiet。
只分类，不要编造地点、价格、营业时间。
输入里没有的类型不要输出。
"""


class _Item(BaseModel):
    type: str = Field(min_length=1)
    category: str = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)


class _Reply(BaseModel):
    items: list[_Item] = Field(default_factory=list)


def _word(value: str, fallback: str = "other") -> str:
    """品类只留安全字符；空的话给兜底值。"""
    cleaned = "".join(ch for ch in value.lower() if ch.isalnum() or ch in "_-").strip("_-")
    return cleaned or fallback


def _ask_model(types: list[str], complete) -> _Reply:
    user = RULES + "\n\n待分类的类型：\n" + "\n".join(f"- {item}" for item in types)
    send = complete or llm.complete_json
    result = send(system=SYSTEM, user=user, schema=_Reply.model_json_schema())
    return _Reply.model_validate(result.data)


def classify_types(types: list[str], complete=None) -> dict[str, dict]:
    """返回 {类型串: {"category": ..., "tags": [...]}}。

    模型失败绝不抛错：拿不到就用关键词表兜底。
    """
    unique = [item for item in dict.fromkeys(types) if item and item.strip()]
    missing = [item for item in unique if item not in _CACHE]
    # 进程内缓存没有，先看全局词表里以前的分类结果，不再重复问模型
    for item in list(missing):
        remembered = store.known_type(item)
        if remembered is not None:
            _CACHE[item] = remembered
            missing.remove(item)

    if missing:
        try:
            reply = _ask_model(missing, complete)
            for entry in reply.items:
                if entry.type in missing:
                    pair = (
                        _word(entry.category),
                        tuple(_word(tag, tag) for tag in entry.tags[:3]),
                    )
                    _CACHE[entry.type] = pair
                    store.record_type(entry.type, pair[0], pair[1])
        except (llm.LLMError, ValidationError, json.JSONDecodeError, OSError, RuntimeError):
            pass  # 兜底：下面逐条退回关键词表；兜底结果不写进全局词表

    result = {}
    for item in unique:
        if item in _CACHE:
            category, tags = _CACHE[item]
        else:
            category, tags = category_of(item), tuple(tags_of(item))
        result[item] = {"category": category, "tags": list(tags)}

    while len(_CACHE) > MAX_CACHE:
        _CACHE.pop(next(iter(_CACHE)))

    return result


def classify_text(type_text: str) -> dict:
    """单条便捷入口，主要给测试和调试用。"""
    return classify_types([type_text]).get(type_text, {"category": "other", "tags": []})
