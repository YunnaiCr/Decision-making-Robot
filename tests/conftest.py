"""全局测试夹具：把 fixtures 里的演示数据注入候选池。

运行时不再读 fixtures，测试靠这里拿数据，用例本身不用改。
远程候选 `_remote` 是模块级全局，同样在用例前后清空，避免互相泄漏。
"""

import pytest

from group_agent import store, tools


@pytest.fixture(autouse=True)
def clean_catalog_store(monkeypatch):
    monkeypatch.delenv(store.ENV_VAR, raising=False)
    store.reset()
    yield
    store.reset()


@pytest.fixture(autouse=True)
def local_places():
    tools.use_places(tools.load_demo_places())
    tools.use_travel(tools.load_demo_travel())
    tools._remote.clear()
    yield
    tools.use_places(None)
    tools.use_travel(None)
    tools._remote.clear()
