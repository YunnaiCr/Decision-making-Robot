"""持久化：全局词表（跨群共享）+ 按群的长期约束和成员别名。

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
CREATE TABLE IF NOT EXISTS group_constraints (
    group_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (group_id, key)
);
CREATE TABLE IF NOT EXISTS person_notes (
    group_id TEXT NOT NULL,
    note_key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (group_id, note_key)
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL,
    user_key TEXT NOT NULL,
    alias TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (group_id, user_key)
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
        self._constraints: dict[tuple[str, str], str] = {}
        self._notes: dict[tuple[str, str], str] = {}
        self._members: dict[tuple[str, str], str] = {}

    def record(self, type_text: str, category: str, tags: tuple[str, ...]) -> None:
        self._types[type_text] = (category, tags)

    def known(self, type_text: str) -> tuple[str, tuple[str, ...]] | None:
        return self._types.get(type_text)

    def remember_constraint(self, group_id: str, key: str, value: str) -> None:
        self._constraints[(group_id, key)] = value

    def constraints(self, group_id: str) -> list[str]:
        return [value for (group, _), value in sorted(self._constraints.items()) if group == group_id]

    def remember_note(self, group_id: str, key: str, value: str) -> None:
        self._notes[(group_id, key)] = value

    def notes(self, group_id: str) -> list[str]:
        return [value for (group, _), value in sorted(self._notes.items()) if group == group_id]

    def forget(self, group_id: str, keyword: str) -> int:
        removed = 0
        for table in (self._constraints, self._notes):
            for key in [k for k in table if k[0] == group_id and keyword in table[k]]:
                del table[key]
                removed += 1
        return removed

    def clear(self, group_id: str) -> int:
        removed = 0
        for table in (self._constraints, self._notes):
            for key in [k for k in table if k[0] == group_id]:
                del table[key]
                removed += 1
        return removed

    def member(self, group_id: str, user_key: str) -> str | None:
        return self._members.get((group_id, user_key))

    def members(self, group_id: str) -> dict[str, str]:
        return {key: alias for (group, key), alias in self._members.items() if group == group_id}

    def remember_member(self, group_id: str, user_key: str, alias: str) -> None:
        self._members[(group_id, user_key)] = alias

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

    def remember_constraint(self, group_id: str, key: str, value: str) -> None:
        now = time.time()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO group_constraints(group_id, key, value, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(group_id, key) DO UPDATE SET "
                    "value = excluded.value, updated_at = excluded.updated_at",
                    (group_id, key, value, now),
                )

    def constraints(self, group_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT value FROM group_constraints WHERE group_id = ? ORDER BY key", (group_id,)
            ).fetchall()
        return [str(row[0]) for row in rows]

    def remember_note(self, group_id: str, key: str, value: str) -> None:
        now = time.time()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO person_notes(group_id, note_key, value, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(group_id, note_key) DO UPDATE SET "
                    "value = excluded.value, updated_at = excluded.updated_at",
                    (group_id, key, value, now),
                )

    def notes(self, group_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT value FROM person_notes WHERE group_id = ? ORDER BY note_key", (group_id,)
            ).fetchall()
        return [str(row[0]) for row in rows]

    def forget(self, group_id: str, keyword: str) -> int:
        with self._lock:
            with self._conn:
                constraints = self._conn.execute(
                    "DELETE FROM group_constraints WHERE group_id = ? AND instr(value, ?) > 0",
                    (group_id, keyword),
                ).rowcount
                notes = self._conn.execute(
                    "DELETE FROM person_notes WHERE group_id = ? AND instr(value, ?) > 0",
                    (group_id, keyword),
                ).rowcount
        return int(constraints or 0) + int(notes or 0)

    def clear(self, group_id: str) -> int:
        with self._lock:
            with self._conn:
                constraints = self._conn.execute(
                    "DELETE FROM group_constraints WHERE group_id = ?", (group_id,)
                ).rowcount
                notes = self._conn.execute(
                    "DELETE FROM person_notes WHERE group_id = ?", (group_id,)
                ).rowcount
        return int(constraints or 0) + int(notes or 0)

    def member(self, group_id: str, user_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT alias FROM group_members WHERE group_id = ? AND user_key = ?",
                (group_id, user_key),
            ).fetchone()
        return str(row[0]) if row else None

    def members(self, group_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_key, alias FROM group_members WHERE group_id = ?", (group_id,)
            ).fetchall()
        return {key: alias for key, alias in rows}

    def remember_member(self, group_id: str, user_key: str, alias: str) -> None:
        now = time.time()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO group_members(group_id, user_key, alias, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(group_id, user_key) DO UPDATE SET "
                    "alias = excluded.alias, updated_at = excluded.updated_at",
                    (group_id, user_key, alias, now),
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


def remember_constraint(group_id: str, key: str, value: str) -> None:
    """按群记住一份长期约束；group_id 是真实群号，key 是稳定身份（去重用）。"""
    group = group_id.strip() if isinstance(group_id, str) else ""
    clean_key = key.strip() if isinstance(key, str) else ""
    if not group or not clean_key or not isinstance(value, str):
        return
    _current().remember_constraint(group, clean_key, value)


def remembered_constraints(group_id: str) -> list[str]:
    group = group_id.strip() if isinstance(group_id, str) else ""
    if not group:
        return []
    return _current().constraints(group)


def remember_person_note(group_id: str, key: str, value: str) -> None:
    group = group_id.strip() if isinstance(group_id, str) else ""
    clean_key = key.strip() if isinstance(key, str) else ""
    if not group or not clean_key or not isinstance(value, str):
        return
    _current().remember_note(group, clean_key, value)


def remembered_person_notes(group_id: str) -> list[str]:
    group = group_id.strip() if isinstance(group_id, str) else ""
    if not group:
        return []
    return _current().notes(group)


def forget_memories(group_id: str, keyword: str) -> int:
    """按关键词忘掉本群的长期偏好/人物记忆；返回删了几条。"""
    group = group_id.strip() if isinstance(group_id, str) else ""
    word = keyword.strip() if isinstance(keyword, str) else ""
    if not group or not word:
        return 0
    return _current().forget(group, word)


def clear_memories(group_id: str) -> int:
    """清空本群全部长期记忆（整理前用）。"""
    group = group_id.strip() if isinstance(group_id, str) else ""
    if not group:
        return 0
    return _current().clear(group)


def member_alias(group_id: str, user_key: str) -> str:
    """按群分配成员别名：同一个 user_key 永远拿到同一个 成员N。"""
    group = group_id.strip() if isinstance(group_id, str) else ""
    key = user_key.strip() if isinstance(user_key, str) else ""
    if not group or not key:
        return ""
    current = _current()
    existing = current.member(group, key)
    if existing:
        return existing
    used = set(current.members(group).values())
    number = 1
    while f"成员{number}" in used:
        number += 1
    alias = f"成员{number}"
    current.remember_member(group, key, alias)
    return alias
