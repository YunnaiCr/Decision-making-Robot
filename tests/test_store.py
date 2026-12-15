"""全局词表：分类器见过的东西累积起来；默认只在内存里。"""

from group_agent import classify, llm, store, tools


def test_memory_store_records_and_builds_vocabulary():
    store.record_type("运动健身;滑雪场", "Ski", ["outdoor", "sport", "outdoor"])
    assert store.known_type("运动健身;滑雪场") == ("ski", ("outdoor", "sport"))
    data = store.vocabulary()
    assert data["categories"] == ["ski"]
    assert data["tags"] == ["outdoor", "sport"]
    assert data["category_tags"] == {"ski": ["outdoor", "sport"]}


def test_sqlite_store_survives_reopen(tmp_path):
    db = str(tmp_path / "catalog.db")
    store.configure(db)
    store.record_type("文化场馆;博物馆", "museum", ["indoor"])
    store.reset()
    store.configure(db)
    assert store.known_type("文化场馆;博物馆") == ("museum", ("indoor",))
    assert store.vocabulary()["categories"] == ["museum"]
    assert store.vocabulary()["category_tags"] == {"museum": ["indoor"]}


def test_catalog_exposes_the_global_vocabulary():
    store.record_type("运动健身;滑雪场", "ski", ["outdoor"])
    data = tools.catalog()
    assert data["vocabulary"]["categories"] == ["ski"]
    assert data["vocabulary"]["tags"] == ["outdoor"]
    assert data["vocabulary"]["category_tags"] == {"ski": ["outdoor"]}


def test_model_classification_feeds_the_catalog():
    def reply(system, user, schema, **kwargs):
        return llm.LLMResult(
            data={"items": [{"type": "文化场馆;博物馆", "category": "museum", "tags": ["indoor"]}]},
            tokens=1,
            ms=1,
        )

    classify._CACHE.clear()
    classify.classify_types(["文化场馆;博物馆"], complete=reply)
    assert store.known_type("文化场馆;博物馆") == ("museum", ("indoor",))
    assert tools.catalog()["vocabulary"]["categories"] == ["museum"]


def test_person_tags_are_scoped_by_group():
    store.record_person_tag("20002", "成员1", "peanut", "diet", "我不吃花生")
    store.record_person_tag("20003", "成员1", "spicy", "diet", "我不吃辣")
    assert [row["tag"] for row in store.person_tags("20002")] == ["peanut"]
    assert [row["tag"] for row in store.person_tags("20003")] == ["spicy"]
    assert store.person_tags("20004") == []


def test_person_tags_persist_in_sqlite(tmp_path):
    db = str(tmp_path / "catalog.db")
    store.configure(db)
    store.record_person_tag("20002", "成员1", "peanut", "diet", "我不吃花生")
    store.reset()
    store.configure(db)
    rows = store.person_tags("20002")
    assert [(row["who"], row["tag"]) for row in rows] == [("成员1", "peanut")]


def test_member_aliases_are_scoped_by_group_and_persisted(tmp_path):
    db = str(tmp_path / "catalog.db")
    store.configure(db)
    assert store.member_alias("20002", "u1") == "成员1"
    assert store.member_alias("20002", "u2") == "成员2"
    assert store.member_alias("20002", "u1") == "成员1"
    assert store.member_alias("20003", "u1") == "成员1"
    store.reset()
    store.configure(db)
    assert store.member_alias("20002", "u2") == "成员2"
    assert store.member_alias("20002", "u3") == "成员3"
