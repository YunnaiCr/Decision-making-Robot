"""Offline bridge tests; no QQ connection or model calls."""

import asyncio
from functools import wraps
import json
import os
import tempfile
import time
from unittest.mock import AsyncMock

import pytest

from experiments.qq_bridge.bridge import Config, Event, Peer, Router, Session, message_text, mentions_bot, run_worker
from experiments.qq_bridge.worker import compute
from group_agent import llm, orchestrator, tools
from group_agent.models import Candidate, GroupState


TOKEN = "test-access-token-not-a-credential"


def event(text, message_id="1", group="20002", user="30003", mentioned=False):
    return Event("10001", group, user, message_id, text, 900, mentioned)


def test_message_formats_and_self_events():
    assert message_text([{"type": "at", "data": {"qq": "10001"}},
                         {"type": "text", "data": {"text": "/plan 帮助"}}]) == "/plan 帮助"
    assert message_text("[CQ:at,qq=10001] /plan 补充 A&amp;B") == "/plan 补充 A&B"
    data = {"post_type": "message", "message_type": "group", "self_id": 10001,
            "group_id": 20002, "user_id": 30003, "message_id": -1, "message": "/plan 帮助"}
    assert Event.parse(data, "10001").message_id == "-1"
    assert Event.parse({**data, "user_id": 10001}, "10001") is None
    assert Event.parse({**data, "message_type": "private"}, "10001") is None
    assert Event.parse(data, "99999") is None


def test_mentions_are_protocol_segments_not_display_names_or_escaped_text():
    assert mentions_bot([{"type": "at", "data": {"qq": "10001"}}], "10001")
    assert mentions_bot("[CQ:at,qq=10001]生成", "10001")
    assert not mentions_bot("&#91;CQ:at,qq=10001&#93;生成", "10001")
    assert not mentions_bot([{"type": "at", "data": {"qq": "all"}}], "10001")
    assert not mentions_bot([{"type": "at", "data": {"qq": "10002"}}], "10001")
    data = {"post_type": "message", "message_type": "group", "self_id": 10001,
            "group_id": 20002, "user_id": 30003, "message_id": 1,
            "message": [{"type": "at", "data": {"qq": "10001"}}]}
    parsed = Event.parse(data, "10001")
    assert parsed.mentioned and parsed.text == ""


def test_config_is_separate_and_loopback_only(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("QQ_BRIDGE_"):
            monkeypatch.delenv(key)
    config = tmp_path / ".env"
    config.write_text(f"QQ_BRIDGE_TOKEN={TOKEN}\nQQ_BRIDGE_GROUPS=20002,20003\nQQ_BRIDGE_DEFAULT_AREA=北京市海淀区\n", encoding="utf-8")
    assert Config.load(config).groups == frozenset({"20002", "20003"})
    assert Config.load(config).default_area == "北京市海淀区"
    assert Config.load(config, "live").mode == "live"
    with pytest.raises(ValueError):
        Config(token=TOKEN, host="0.0.0.0")
    with pytest.raises(ValueError):
        Config(token="short")


def test_session_payload_uses_aliases_and_preserves_user_words():
    session = Session()
    session.add(event("ignored"), "人均一百以内")
    session.add(event("ignored", user="30004"), "下午三点后")
    payload = session.payload()
    assert [m["who"] for m in payload["chat"]["messages"]] == ["成员1", "成员2"]
    assert payload["chat"]["messages"][0]["text"] == "人均一百以内"
    assert set(payload["chat"]["messages"][0]) == {"i", "who", "min", "text"}
    assert payload["chat"]["chat_id"] not in {"10001", "20002", "30003"}


def async_test(test):
    """Run async scenarios with plain pytest, including in the main project's CI."""
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return run


class GroupChat:
    """Drive the real router with fake OneBot replies and a controllable worker."""

    def __init__(self, *, runner=None, clock=time.monotonic, **options):
        self.worker = AsyncMock(side_effect=runner, return_value={"message": "方案"})
        self.send = AsyncMock()
        self.router = Router(Config(token=TOKEN, **options), self.worker, clock)
        self.sequence = 0

    @property
    def session(self):
        return self.router.sessions.get(("10001", "20002"))

    def payload(self, index=0):
        return self.worker.await_args_list[index].args[0]

    async def post(self, text, *, message_id=None, **options):
        self.sequence += 1
        await self.router.handle(event(text, message_id or str(self.sequence), **options), self.send)

    async def generate(self, command="生成", **options):
        await self.post(command, mentioned=True, **options)
        await self.session.task


@async_test
async def test_auto_bind_silent_collection_and_dedup(caplog):
    chat = GroupChat()
    await chat.post("普通聊天")
    assert chat.router.bound == ("10001", "20002")
    for _ in range(2):
        await chat.post("周六在北京聚会", message_id="duplicate")
    await chat.post("其他群的聊天", group="20003")
    await chat.post("private-other-group-body", group="20003", mentioned=True)
    chat.send.assert_not_awaited()
    assert len(chat.router.sessions) == 1 and len(chat.session.records) == 2
    assert "reason=bound_to_another_group" in caplog.text
    assert "private-other-group-body" not in caplog.text and "20003" not in caplog.text


@async_test
async def test_explicit_group_ignores_old_group_and_accepts_new_group_mentions():
    chat = GroupChat(groups=frozenset({"20003"}))
    await chat.post("old group activity")
    await chat.post("new activity", group="20003")
    await chat.post("new budget", group="20003")
    await chat.post("生成", group="20003", mentioned=True)
    assert list(chat.router.sessions) == [("10001", "20003")]
    await chat.router.sessions[("10001", "20003")].task
    assert [m["text"] for m in chat.payload()["chat"]["messages"]] == ["new activity", "new budget"]
    chat.send.assert_awaited_with("20003", "方案")


@async_test
async def test_normal_chat_then_mention_generates_without_counting_the_trigger_sender():
    chat = GroupChat()
    await chat.post("周六在北京聚会")
    await chat.post("人均一百以内", user="30004")
    chat.worker.assert_not_awaited()
    chat.send.assert_not_awaited()
    await chat.generate(user="30005")
    chat.worker.assert_awaited_once()
    messages = chat.payload()["chat"]["messages"]
    assert [m["text"] for m in messages] == ["周六在北京聚会", "人均一百以内"]
    assert [m["who"] for m in messages] == ["成员1", "成员2"]
    assert "30005" not in chat.session.aliases


@async_test
async def test_default_area_is_separate_context_not_an_extra_participant_or_chat_record():
    chat = GroupChat(default_area="北京市海淀区")
    await chat.post("晚上吃火锅")
    await chat.generate()
    assert chat.payload()["context"] == {"default_search_area": "北京市海淀区"}
    assert [(m["who"], m["text"]) for m in chat.payload()["chat"]["messages"]] == [("成员1", "晚上吃火锅")]
    await chat.post("状态", mentioned=True)
    assert "默认搜索范围：北京市海淀区" in chat.send.await_args.args[1]


@pytest.mark.parametrize("legacy", [False, True], ids=["mention", "plan"])
@async_test
async def test_follow_up_keeps_questions_separate_from_chat(legacy):
    chat = GroupChat(runner=[{"message": "还缺城市", "questions": ["哪个城市？"]}, {"message": "收到补充"}])
    await chat.post("/plan 开始 聚会" if legacy else "聚会")
    if legacy:
        await chat.post("/plan 生成")
        await chat.session.task
    else:
        await chat.generate()
    assert "哪个城市？" in chat.send.await_args.args[1]
    if legacy:
        await chat.post("/plan 补充 北京", user="30004")
        await chat.session.task
    else:
        await chat.post("北京", user="30004")
        chat.worker.assert_awaited_once()
        await chat.generate("继续")
    assert chat.payload(1)["questions"] == ["哪个城市？"]
    messages = chat.payload(1)["chat"]["messages"]
    assert [(m["who"], m["text"]) for m in messages] == [("成员1", "聚会"), ("成员2", "北京")]
    assert not chat.session.questions


@async_test
async def test_chat_during_generation_does_not_cancel_or_change_the_requested_snapshot():
    started, release = asyncio.Event(), asyncio.Event()

    async def runner(*args):
        started.set()
        await release.wait()
        return {"message": "按触发时的讨论生成"}

    chat = GroupChat(runner=runner)
    await chat.post("北京聚会")
    await chat.post("生成", mentioned=True)
    await started.wait()
    task = chat.session.task
    await chat.post("之后补充的聊天")
    assert not task.done()
    assert [m["text"] for m in chat.payload()["chat"]["messages"]] == ["北京聚会"]
    release.set()
    await task
    chat.send.assert_awaited_with("20002", "按触发时的讨论生成")
    assert len(chat.session.records) == 2


@async_test
async def test_rolling_time_window_and_buffer_limit():
    now = 0
    chat = GroupChat(window_minutes=1, clock=lambda: now)
    await chat.post("上一轮的旧讨论")
    now = 61
    await chat.post("新的讨论")
    assert [m["text"] for m in chat.session.records] == ["新的讨论"]
    for index in range(105):
        await chat.post(f"需求{index}")
    rows = chat.session.records
    assert len(rows) == 100 and rows[0]["text"] == "需求5"
    assert rows[0]["i"] == 1 and rows[-1]["i"] == 100
    chat.send.assert_not_awaited()


@async_test
async def test_second_mention_replaces_a_running_request_with_the_latest_chat():
    started = asyncio.Event()

    async def runner(*args):
        if started.is_set():
            return {"message": "新结果"}
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return {"message": "旧结果"}

    chat = GroupChat(runner=runner)
    await chat.post("北京聚会")
    await chat.post("生成", mentioned=True)
    await started.wait()
    await chat.post("人均一百以内")
    await chat.generate()
    assert all(call.args[1] != "旧结果" for call in chat.send.await_args_list)
    chat.send.assert_awaited_with("20002", "新结果")
    assert [m["text"] for m in chat.payload(1)["chat"]["messages"]] == ["北京聚会", "人均一百以内"]


@async_test
async def test_mention_end_pauses_capture_and_start_resumes():
    chat = GroupChat()
    await chat.post("旧讨论")
    await chat.post("结束", mentioned=True)
    await chat.post("暂停后的聊天")
    assert not chat.router.sessions
    await chat.post("开始", mentioned=True)
    await chat.post("新讨论")
    assert [m["text"] for m in chat.session.records] == ["新讨论"]


@async_test
async def test_reset_cancels_generation_and_discards_old_result():
    started = asyncio.Event()

    async def runner(*args):
        started.set()
        await asyncio.Future()

    chat = GroupChat(runner=runner)
    await chat.post("/plan 开始 聚会")
    await chat.post("/plan 生成")
    await started.wait()
    old = chat.session.task
    await chat.post("/plan 清空")
    assert old.cancelled()
    assert chat.session.records == [] and chat.session.task is None


def test_mock_worker_is_an_actual_separate_process():
    payload = {"chat": {"chat_id": "synthetic", "messages": [{"text": "活动需求"}]}, "questions": [],
               "context": {"default_search_area": "北京市海淀区"}}
    result = asyncio.run(run_worker(payload, "mock", 10))
    assert "[连通测试]" in result["message"] and "1条" in result["message"]


def test_unusable_system_temp_falls_back_and_worker_can_start(tmp_path, monkeypatch):
    from experiments.qq_bridge import __main__ as entry

    monkeypatch.setattr(entry, "HERE", tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing-system-temp"))
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(tmp_path / "missing-system-temp"))
    entry.ensure_runtime_temp()
    assert tempfile.gettempdir() == str(tmp_path / ".runtime")
    result = asyncio.run(run_worker({"chat": {"messages": [{"text": "活动"}]}}, "mock", 10))
    assert "[连通测试]" in result["message"] and "1条" in result["message"]


@pytest.mark.parametrize("phase,mode,error_type,expected", [
    ("worker", "mock", RuntimeError, "连通测试进程"),
    ("worker", "live", RuntimeError, "独立规划进程"),
    ("worker", "mock", asyncio.TimeoutError, "连通测试超时"),
    ("reply", "mock", RuntimeError, "OneBot"),
])
@async_test
async def test_failure_reports_the_stage_without_logging_sensitive_details(caplog, phase, mode, error_type, expected):
    sensitive = "private-error-detail-do-not-log"
    chat = GroupChat(mode=mode)
    if phase == "worker":
        chat.worker.side_effect = error_type(sensitive)
    else:
        chat.send.side_effect = [None, error_type(sensitive), None]
    await chat.post("private-chat-body")
    await chat.generate()
    message = chat.send.await_args.args[1]
    assert expected in message
    assert f"phase={phase}" in caplog.text and f"mode={mode}" in caplog.text
    assert sensitive not in caplog.text and "private-chat-body" not in caplog.text and TOKEN not in caplog.text
    if mode == "mock" and phase == "worker" and error_type is RuntimeError:
        assert "未调用模型或地图" in message


@async_test
async def test_failed_error_reply_does_not_escape_generation_task(caplog):
    chat = GroupChat(runner=RuntimeError("private-worker-detail"))
    chat.send.side_effect = [None, RuntimeError("private-send-detail")]
    await chat.post("活动")
    await chat.generate()
    assert "Failure reply could not be sent" in caplog.text
    assert "private-worker-detail" not in caplog.text and "private-send-detail" not in caplog.text


@async_test
async def test_timeout_kills_the_worker(monkeypatch):
    finished = asyncio.Event()

    class Process:
        returncode = None

        async def communicate(self, data):
            await finished.wait()
            return b"{}", b""

        def kill(self):
            self.returncode = -1
            finished.set()

    process = Process()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(asyncio.TimeoutError):
        await run_worker({}, "mock", 0.01)
    assert process.returncode == -1 and finished.is_set()


@pytest.mark.parametrize("response", [
    {"status": "failed", "retcode": 100, "data": None},
    {"status": "ok", "retcode": 0, "data": {}},
])
@async_test
async def test_api_failure_is_not_reported_as_sent(response, caplog):
    class Socket:
        async def send(self, raw):
            peer.receive_response({**response, "echo": json.loads(raw)["echo"], "message": "private-api-error-detail"})

    peer = Peer(Socket())
    with pytest.raises(RuntimeError):
        await peer.send_group("20002", "测试回复")
    assert peer.pending == {}
    assert "OneBot message acknowledgement invalid" in caplog.text
    assert "private-api-error-detail" not in caplog.text


def live_payload(text):
    return {"chat": {"chat_id": "synthetic", "messages": [
        {"i": 1, "who": "成员1", "min": 900, "text": text}]}}


def mock_model(monkeypatch, *decisions):
    seen = {}
    steps = iter(decisions)

    def complete(**kwargs):
        title = kwargs["schema"]["title"]
        seen[title] = kwargs["user"]
        return llm.LLMResult(data=next(steps), tokens=0, ms=0)

    monkeypatch.setattr(llm, "complete_json", complete)
    return seen


@pytest.mark.parametrize("decision", [
    {"kind": "act", "action": {"tool": "search_options", "arguments": {}}},
    {"kind": "act", "action": {"tool": "get_option", "arguments": {"option_id": "p001"}}},
    {"kind": "final", "draft": {"participants": ["成员1"], "slots": [
        {"activity": "dinner", "place_id": "p001", "place_name": "示例店", "start_min": 900, "end_min": 960}]}},
])
def test_live_gate_blocks_fixture_tools_and_fabricated_places(monkeypatch, decision):
    monkeypatch.setattr(orchestrator, "understand", lambda chat: GroupState(participants=["成员1"]))
    mock_model(monkeypatch, decision)
    monkeypatch.setattr(orchestrator, "dispatch", lambda *args: pytest.fail("Blocked tools must not execute"))
    result = compute({"chat": {"chat_id": "synthetic", "messages": []}, "questions": []}, "live")
    assert result["status"] == "needs_input" and result["questions"]


@pytest.fixture
def place():
    return Candidate(place_id="amap-test-live", name="虚构接口样例", category="pottery",
                     price_per_person=80, open_min=600, close_min=1260, attrs={"source": "amap"})


def final_decision(place, price=80, participants=None):
    return {"kind": "final", "draft": {"participants": participants or ["成员1"], "slots": [
        {"activity": "pottery", "place_id": place.place_id, "place_name": place.name,
         "start_min": 900, "end_min": 960, "attrs": {"cost_per_person": price}}]}}


@pytest.mark.parametrize("price,open_min,participants", [
    (1, 600, ["成员1"]), (80, None, ["成员1"]), (80, 600, ["编造的参与者"]),
])
def test_live_gate_keeps_quote_hours_and_participants_grounded(monkeypatch, place, price, open_min, participants):
    place.open_min = open_min
    state = GroupState(participants=["成员1"], found={"remote": [place]})
    monkeypatch.setattr(orchestrator, "understand", lambda chat: state)
    mock_model(monkeypatch, final_decision(place, price, participants))
    result = compute(live_payload("北京陶艺"), "live")
    assert result["status"] == "needs_input" and result["questions"]


def test_live_mode_calls_existing_project_with_only_remote_candidates(monkeypatch, place):
    monkeypatch.setattr(orchestrator, "understand", lambda chat: GroupState(participants=["成员1"]))
    queried = []

    def source(keyword, city, **kwargs):
        queried.append((keyword, city))
        return [place]

    monkeypatch.setattr(tools.sources, "amap_places", source)
    search = {"kind": "act", "action": {"tool": "search_remote", "arguments": {"keyword": "陶艺", "city": "北京"}}}
    seen = mock_model(monkeypatch, search, final_decision(place), {"message": "临时建议体验陶艺，人均80元。"})
    result = compute(live_payload("北京陶艺"), "live")
    assert "成员1：北京陶艺" in seen["PlannerDecision"]
    assert result["status"] == "ok" and "80" in result["message"]
    assert queried == [("陶艺", "北京")]


def test_live_planner_retries_a_malformed_decision(monkeypatch):
    monkeypatch.setattr(orchestrator, "understand", lambda chat: GroupState(participants=["成员1"]))
    mock_model(monkeypatch, {"kind": "not-a-kind"},
               {"kind": "ask", "reason": "请确认日期", "questions": ["具体哪天？"]})
    result = compute(live_payload("北京陶艺"), "live")
    assert result["status"] == "needs_input"
    assert result["questions"] == ["具体哪天？"]


@pytest.mark.parametrize("text,context", [
    ("北京", {"questions": ["哪个城市？"]}),
    ("晚上吃火锅", {"context": {"default_search_area": "北京市海淀区"}}),
    ("今晚改去上海静安区吃火锅", {"context": {"default_search_area": "北京市海淀区"}}),
])
def test_live_context_reaches_language_nodes_without_adding_chat_messages(monkeypatch, text, context):
    seen = mock_model(monkeypatch, {"participants": ["成员1"], "unknowns": []},
                      {"kind": "ask", "reason": "请确认日期", "questions": ["具体哪天？"]})
    payload = {**live_payload(text), **context}
    result = compute(payload, "live")
    assert len(payload["chat"]["messages"]) == 1
    assert result["questions"] == ["具体哪天？"]
    for title in ("StateDelta", "PlannerDecision"):
        assert f"成员1：{text}" in seen[title]
        if "context" in payload:
            assert "default_search_area" in seen[title] and "北京市海淀区" in seen[title]
            assert "本次明确提出的其他区域或城市优先" in seen[title]
            assert "不是群友发言、用户当前位置、硬约束" in seen[title]
    if "questions" in payload:
        assert "哪个城市？" in seen["StateDelta"]


@async_test
async def test_universal_websocket_roundtrip():
    client = pytest.importorskip("websockets.asyncio.client")
    from experiments.qq_bridge.__main__ import create_server

    config = Config(token=TOKEN, port=0)
    router = Router(config)
    async with create_server(config, router) as server:
        port = server.sockets[0].getsockname()[1]
        headers = {"Authorization": "Bearer " + TOKEN, "X-Self-ID": "10001", "X-Client-Role": "Universal"}
        async with client.connect(f"ws://127.0.0.1:{port}{config.path}", additional_headers=headers) as socket:
            async def incoming(text, message_id, mention=False):
                segments = [{"type": "at", "data": {"qq": "10001"}}] if mention else []
                segments.append({"type": "text", "data": {"text": text}})
                await socket.send(json.dumps({"post_type": "message", "message_type": "group", "time": 0,
                    "self_id": 10001, "group_id": 20002, "user_id": 30003, "message_id": message_id,
                    "message": segments}))
            async def outgoing():
                request = json.loads(await asyncio.wait_for(socket.recv(), 10))
                assert request["action"] == "send_group_msg"
                assert request["params"]["group_id"] == 20002
                assert request["params"]["message"][0]["type"] == "text"
                await socket.send(json.dumps({"status": "ok", "retcode": 0,
                    "data": {"message_id": 10}, "echo": request["echo"]}))
                return request["params"]["message"][0]["data"]["text"]
            await incoming("北京聚会", 1)
            await incoming("人均一百以内", 2)
            await incoming("生成", 3, mention=True)
            assert "2条聊天" in await outgoing()
            assert "[连通测试]" in await outgoing()
    await router.close()


@async_test
async def test_invalid_token_is_rejected_before_events():
    client = pytest.importorskip("websockets.asyncio.client")
    from websockets.exceptions import InvalidStatus
    from experiments.qq_bridge.__main__ import create_server

    config = Config(token=TOKEN, port=0)
    router = Router(config)
    async with create_server(config, router) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(InvalidStatus) as exc:
            async with client.connect(f"ws://127.0.0.1:{port}{config.path}",
                                      additional_headers={"Authorization": "Bearer wrong"}):
                pass
        assert exc.value.response.status_code == 401
    assert router.sessions == {}
    await router.close()


def test_config_bounds_concurrency():
    with pytest.raises(ValueError):
        Config(token=TOKEN, max_concurrent=0)
    with pytest.raises(ValueError):
        Config(token=TOKEN, max_concurrent=99)


@async_test
async def test_generation_slots_limit_concurrency_across_groups():
    active = 0
    peak = 0
    gate = asyncio.Event()

    async def runner(payload, mode, timeout):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await gate.wait()
        active -= 1
        return {"message": "方案"}

    router = Router(Config(token=TOKEN, groups=frozenset({"20002", "20003"}), max_concurrent=1), runner)
    send = AsyncMock()
    await router.handle(event("活动", message_id="a1", group="20002"), send)
    await router.handle(event("活动", message_id="b1", group="20003"), send)
    await router.handle(event("生成", message_id="a2", group="20002", mentioned=True), send)
    await router.handle(event("生成", message_id="b2", group="20003", mentioned=True), send)
    for _ in range(100):
        await asyncio.sleep(0.01)
        tasks = [session.task for session in router.sessions.values() if session.task]
        if len(tasks) == 2:
            break
    assert active == 1 and peak == 1
    gate.set()
    await asyncio.gather(*tasks)
    assert peak == 1


def test_config_allows_a_public_host_only_with_both_tls_files():
    with pytest.raises(ValueError):
        Config(token=TOKEN, host="0.0.0.0", tls_cert="cert.pem")
    with pytest.raises(ValueError):
        Config(token=TOKEN, host="0.0.0.0", tls_key="key.pem")
    config = Config(token=TOKEN, host="0.0.0.0", tls_cert="cert.pem", tls_key="key.pem")
    assert config.tls_cert == "cert.pem" and config.tls_key == "key.pem"


def test_config_reads_the_catalog_db_from_its_env_file(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("QQ_BRIDGE_") or key == "GROUP_AGENT_DB":
            monkeypatch.delenv(key)
    config = tmp_path / ".env"
    config.write_text(f"QQ_BRIDGE_TOKEN={TOKEN}\nGROUP_AGENT_DB=/tmp/catalog.db\n", encoding="utf-8")
    assert Config.load(config).store_db == "/tmp/catalog.db"


@async_test
async def test_catalog_db_path_reaches_the_worker_payload(tmp_path):
    db = str(tmp_path / "catalog.db")
    chat = GroupChat(store_db=db)
    await chat.post("周六聚会")
    await chat.generate()
    assert chat.payload()["context"]["store_db"] == db


def test_worker_exports_group_agent_db_from_context(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "understand", lambda chat: GroupState())
    mock_model(monkeypatch, {"kind": "ask", "reason": "确认日期", "questions": ["哪天？"]})
    db = str(tmp_path / "catalog.db")
    monkeypatch.delenv("GROUP_AGENT_DB", raising=False)
    compute({**live_payload("北京陶艺"), "context": {"store_db": db}}, "live")
    assert os.environ["GROUP_AGENT_DB"] == db


@async_test
async def test_payload_carries_the_group_id():
    chat = GroupChat()
    await chat.post("周六聚会")
    await chat.generate()
    assert chat.payload()["group_id"] == "20002"


def test_worker_passes_group_id_to_the_orchestrator(monkeypatch):
    from group_agent.models import FinalPlan

    seen = {}

    def fake_run(chat, understand_fn=None, plan_fn=None, express_fn=None, *, group_id=None):
        seen["group_id"] = group_id
        return FinalPlan(status="needs_input", message="先确认", questions=[])

    monkeypatch.setattr(orchestrator, "run", fake_run)
    compute({**live_payload("北京陶艺"), "group_id": "20002"}, "live")
    assert seen["group_id"] == "20002"


@async_test
async def test_aliases_are_stable_across_sessions_in_the_same_group():
    first = Session()
    first.add(event("first", user="30003"), "first")
    second = Session()
    second.add(event("second", user="30004"), "second")
    third = Session()
    third.add(event("third", user="30004"), "third")
    assert first.aliases["30003"] == "成员1"
    assert second.aliases["30004"] == "成员2"
    assert third.aliases["30004"] == "成员2"


@async_test
async def test_forget_command_removes_long_term_memories():
    from group_agent import store

    store.remember_constraint("20002", "k", '{"text": "耳朵"}')
    chat = GroupChat()
    await chat.post("忘掉 耳朵", mentioned=True)
    assert store.remembered_constraints("20002") == []
    assert "忘掉" in chat.send.await_args.args[1]


@async_test
async def test_organize_command_tasks_the_worker():
    chat = GroupChat()
    await chat.post("整理", mentioned=True)
    payload = chat.worker.await_args.args[0]
    assert payload["task"] == "organize" and payload["group_id"] == "20002"
    assert chat.send.await_args.args[1] == "方案"
