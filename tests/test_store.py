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


def test_remembered_constraints_are_scoped_by_group():
    store.remember_constraint("20002", "k1", '{"kind": "preference"}')
    store.remember_constraint("20003", "k1", '{"kind": "budget"}')
    assert store.remembered_constraints("20002") == ['{"kind": "preference"}']
    assert store.remembered_constraints("20003") == ['{"kind": "budget"}']
    assert store.remembered_constraints("20004") == []


def test_remembered_constraints_persist_in_sqlite(tmp_path):
    db = str(tmp_path / "catalog.db")
    store.configure(db)
    store.remember_constraint("20002", "k1", '{"kind": "preference"}')
    store.reset()
    store.configure(db)
    assert store.remembered_constraints("20002") == ['{"kind": "preference"}']


def test_forget_memories_matches_keyword_and_group():
    store.remember_constraint("20002", "k1", '{"text": "耳朵"}')
    store.remember_person_note("20002", "n1", '{"text": "耳朵不好"}')
    store.remember_constraint("20003", "k2", '{"text": "耳朵"}')
    assert store.forget_memories("20002", "耳朵") == 2
    assert store.remembered_constraints("20002") == []
    assert store.remembered_person_notes("20002") == []
    assert store.remembered_constraints("20003") != []
