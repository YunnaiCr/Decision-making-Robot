"""每个用例都从干净的词表/别名内存状态开始。"""

import pytest

from group_agent import store


@pytest.fixture(autouse=True)
def clean_agent_store(monkeypatch):
    monkeypatch.delenv(store.ENV_VAR, raising=False)
    store.reset()
    yield
    store.reset()
