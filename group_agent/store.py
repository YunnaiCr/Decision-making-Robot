"""全局词表：分类器见过的品类和标签，可持久化到 SQLite，跨群共享。

运行时默认是内存实现（测试不碰文件）；设置 GROUP_AGENT_DB 后落盘。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

ENV_VAR = "GROUP_AGENT_DB"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_types (
    type_text TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    tags TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_categories (
    category TEXT PRIMARY KEY,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_tags (
    tag TEXT PRIMARY KEY,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_category_tags (
    category TEXT NOT NULL,
    tag TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (category, tag)
);
"""


def _clean(value: Any) -> str:
    """品类/标签：只留字母数字（含中文）和 _-，转小写。"""
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value.strip().lower() if ch.isalnum() or ch in "_-").strip("_-")


def _clean_tags(tags: Iterable[Any] | str | None) -> tuple[str, ...]:
    if isinstance(tags, str):
        tags = [tags]
    result: list[str] = []
    for tag in tags or ():
        cleaned = _clean(tag)
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return tuple(result)


class _MemoryStore:
    def __init__(self) -> None:
        self._types: dict[str, tuple[str, tuple[str, ...]]] = {}

    def record(self, type_text: str, category: str, tags: tuple[str, ...]) -> None:
        self._types[type_text] = (category, tags)

    def known(self, type_text: str) -> tuple[str, tuple[str, ...]] | None:
        return self._types.get(type_text)

    def vocabulary(self) -> dict[str, Any]:
        categories: set[str] = set()
        tags: set[str] = set()
        by_category: dict[str, set[str]] = {}
        for category, values in self._types.values():
            if not category:
                continue
            categories.add(category)
            by_category.setdefault(category, set()).update(values)
            tags.update(values)
        return {
            "categories": sorted(categories),
            "tags": sorted(tags),
            "category_tags": {name: sorted(by_category[name]) for name in sorted(by_category)},
        }

    def close(self) -> None:
        pass


class _SqliteStore:
    """SQLite 单文件。桥和 worker 是跨进程的，所以用 WAL + busy_timeout。"""

    def __init__(self, path: str) -> None:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(target), check_same_thread=False, timeout=5)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def record(self, type_text: str, category: str, tags: tuple[str, ...]) -> None:
        now = time.time()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO catalog_types(type_text, category, tags, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (type_text, category, json.dumps(list(tags), ensure_ascii=False), now),
                )
                self._conn.execute(
                    "INSERT INTO catalog_categories(category, updated_at) VALUES (?, ?) "
                    "ON CONFLICT(category) DO UPDATE SET updated_at = excluded.updated_at",
                    (category, now),
                )
                for tag in tags:
                    self._conn.execute(
                        "INSERT INTO catalog_tags(tag, updated_at) VALUES (?, ?) "
                        "ON CONFLICT(tag) DO UPDATE SET updated_at = excluded.updated_at",
                        (tag, now),
                    )
                    self._conn.execute(
                        "INSERT OR IGNORE INTO catalog_category_tags(category, tag, updated_at) "
                        "VALUES (?, ?, ?)",
                        (category, tag, now),
                    )

    def known(self, type_text: str) -> tuple[str, tuple[str, ...]] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT category, tags FROM catalog_types WHERE type_text = ?", (type_text,)
            ).fetchone()
        if row is None:
            return None
        try:
            tags = tuple(str(tag) for tag in json.loads(row[1]))
        except (TypeError, ValueError):
            tags = ()
        return str(row[0]), tags

    def vocabulary(self) -> dict[str, Any]:
        with self._lock:
            categories = [row[0] for row in self._conn.execute(
                "SELECT category FROM catalog_categories ORDER BY category")]
            tags = [row[0] for row in self._conn.execute(
                "SELECT tag FROM catalog_tags ORDER BY tag")]
            rows = self._conn.execute(
                "SELECT category, tag FROM catalog_category_tags ORDER BY category, tag").fetchall()
        by_category: dict[str, list[str]] = {}
        for category, tag in rows:
            by_category.setdefault(category, []).append(tag)
        return {"categories": categories, "tags": tags, "category_tags": by_category}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_store = None


def configure(path: str | None = None) -> None:
    """明确指定存储：None 用内存（测试/未配置）。"""
    global _store
    if _store is not None:
        _store.close()
    _store = _SqliteStore(path) if path else _MemoryStore()


def reset() -> None:
    """关掉当前存储并回到未配置状态（下次使用会重新读环境变量）。"""
    global _store
    if _store is not None:
        _store.close()
        _store = None


close = reset


def _current():
    global _store
    if _store is None:
        path = os.environ.get(ENV_VAR, "").strip()
        _store = _SqliteStore(path) if path else _MemoryStore()
    return _store


def known_type(type_text: str) -> tuple[str, tuple[str, ...]] | None:
    key = type_text.strip() if isinstance(type_text, str) else ""
    if not key:
        return None
    return _current().known(key)


def record_type(type_text: str, category: Any, tags: Any = ()) -> None:
    key = type_text.strip() if isinstance(type_text, str) else ""
    if not key:
        return
    _current().record(key, _clean(category) or "other", _clean_tags(tags))


def vocabulary() -> dict[str, Any]:
    return _current().vocabulary()
