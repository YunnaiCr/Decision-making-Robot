"""工具记忆与调用统计。"""

from group_agent import tools
from group_agent.models import ActionRequest
from group_agent.tools import dispatch


def counting_tool(monkeypatch):
    calls: list[int] = []

    def tool(**kwargs):
        calls.append(1)
        return []

    monkeypatch.setitem(tools.TOOLS, "counter", tool)
    return calls


def test_same_call_twice_runs_once_inside_a_run(monkeypatch):
    calls = counting_tool(monkeypatch)
    request = ActionRequest(tool="counter", arguments={"kind": "x"})

    tools.begin_run()
    try:
        first = dispatch(request)
        second = dispatch(request)
    finally:
        tools.end_run()

    assert first.ok and second.ok
    assert len(calls) == 1
    stats = tools.call_stats()
    assert stats["calls"] == 2
    assert stats["cached"] == 1


def test_different_arguments_are_not_cached(monkeypatch):
    calls = counting_tool(monkeypatch)

    tools.begin_run()
    try:
        dispatch(ActionRequest(tool="counter", arguments={"kind": "x"}))
        dispatch(ActionRequest(tool="counter", arguments={"kind": "y"}))
    finally:
        tools.end_run()

    assert len(calls) == 2


def test_no_memo_outside_a_run(monkeypatch):
    """直接调 dispatch 时不记忆，免得上一次运行的结果串到下一次。"""
    calls = counting_tool(monkeypatch)
    request = ActionRequest(tool="counter", arguments={"kind": "x"})

    dispatch(request)
    dispatch(request)

    assert len(calls) == 2


def test_begin_run_clears_stats(monkeypatch):
    calls = counting_tool(monkeypatch)

    tools.begin_run()
    try:
        dispatch(ActionRequest(tool="counter", arguments={"kind": "x"}))
        assert tools.call_stats()["calls"] == 1

        tools.begin_run()  # 新的一轮，统计归零
        assert tools.call_stats()["calls"] == 0
    finally:
        tools.end_run()
        tools.end_run()

    assert len(calls) >= 1


def test_errors_are_counted(monkeypatch):
    def boom(**kwargs):
        raise tools.ToolError("bad_args", "参数不对")

    monkeypatch.setitem(tools.TOOLS, "boom", boom)
    tools.begin_run()
    try:
        dispatch(ActionRequest(tool="boom"))
    finally:
        tools.end_run()

    stats = tools.call_stats()
    assert stats["errors"] == 1
    assert stats["calls"] == 1
