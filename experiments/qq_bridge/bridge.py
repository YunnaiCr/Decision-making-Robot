"""OneBot protocol, bounded chat buffers and mention-triggered planning."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict, deque
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Awaitable, Callable
import uuid

from group_agent import store


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
LOG = logging.getLogger("qq_bridge")
COMMANDS = {"start": "开始", "add": "补充", "run": "生成", "reset": "清空",
            "stop": "结束", "status": "状态", "help": "帮助", "forget": "忘掉", "organize": "整理"}
MAX_TEXT = 2000
HELP = ("大家正常聊天即可，@我 生成 会参考最近暂存的聊天。\n"
        "@我 开始：从这里开始新的讨论\n@我 清空：清除记录，重新收集\n"
        "@我 结束：清除并暂停记录\n@我 状态：查看记录范围\n"
        "@我 忘掉 关键词：删除相关的长期偏好/人物记忆\n@我 整理：合并重复的长期记忆\n"
        "只暂存启动后收到的文字，不读取群历史；原 /plan 指令仍可使用。")


@dataclass(frozen=True)
class Config:
    token: str
    host: str = "127.0.0.1"
    port: int = 8765
    mode: str = "mock"
    groups: frozenset[str] = frozenset()
    timeout: float = 180.0
    path: str = "/onebot/v11/ws"
    window_minutes: int = 30
    default_area: str = ""
    max_concurrent: int = 2
    tls_cert: str = ""
    tls_key: str = ""
    store_db: str = ""

    def __post_init__(self):
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ValueError("QQ_BRIDGE_TLS_CERT 和 QQ_BRIDGE_TLS_KEY 需要同时配置")
        if self.host not in {"127.0.0.1", "::1", "localhost"} and not (self.tls_cert and self.tls_key):
            raise ValueError("非回环地址必须同时配置 TLS 证书和私钥，或改用反向代理")
        if self.mode not in {"mock", "live"} or not 0 <= self.port <= 65535:
            raise ValueError("mode 必须为 mock/live，端口必须有效")
        if (len(self.token) < 16 or not self.token.isascii() or any(x.isspace() for x in self.token)
                or not 0 < self.timeout <= 600):
            raise ValueError("请先 --init 生成配置；Token 至少16位，超时不超过600秒")
        if any(not item.isdigit() or int(item) <= 0 for item in self.groups):
            raise ValueError("群号必须为正整数，留空则绑定首次收到文字的群")
        if not 1 <= self.window_minutes <= 1440:
            raise ValueError("聊天缓存窗口必须为1-1440分钟")
        if not 1 <= self.max_concurrent <= 16:
            raise ValueError("并发上限必须为1-16")
        if len(self.default_area) > 120 or any(ord(char) < 32 for char in self.default_area):
            raise ValueError("默认搜索范围必须为120字以内的单行文字")
        if len(self.store_db) > 400 or any(ord(char) < 32 for char in self.store_db):
            raise ValueError("词表数据库路径必须为400字以内的单行文字")

    @classmethod
    def load(cls, path: Path = HERE / ".env", mode: str | None = None):
        values = {}
        if path.is_file():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip().strip("\"'")
        values.update({k: v for k, v in os.environ.items() if k.startswith("QQ_BRIDGE_")})
        return cls(token=values.get("QQ_BRIDGE_TOKEN", ""),
                   host=values.get("QQ_BRIDGE_HOST", "127.0.0.1"),
                   port=int(values.get("QQ_BRIDGE_PORT", "8765")),
                   mode=mode or values.get("QQ_BRIDGE_MODE", "mock"),
                   groups=frozenset(x.strip() for x in values.get("QQ_BRIDGE_GROUPS", "").split(",") if x.strip()),
                   timeout=float(values.get("QQ_BRIDGE_TIMEOUT", "180")),
                   window_minutes=int(values.get("QQ_BRIDGE_WINDOW_MINUTES", "30")),
                   default_area=values.get("QQ_BRIDGE_DEFAULT_AREA", "").strip(),
                   max_concurrent=int(values.get("QQ_BRIDGE_MAX_CONCURRENT", "2")),
                   tls_cert=values.get("QQ_BRIDGE_TLS_CERT", "").strip(),
                   tls_key=values.get("QQ_BRIDGE_TLS_KEY", "").strip(),
                   store_db=os.environ.get("GROUP_AGENT_DB", "").strip()
                   or values.get("GROUP_AGENT_DB", "").strip())


def _resolve_store_path(value: str) -> str:
    """词表数据库路径：相对路径按本目录（.env 所在处）解析。"""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (HERE / path).resolve()
    return str(path)


def _member_key(user: str) -> str:
    return hashlib.sha256(user.encode("utf-8")).hexdigest()


def message_text(message) -> str:
    if isinstance(message, list):
        return "".join(item.get("data", {}).get("text", "") for item in message
                       if isinstance(item, dict) and item.get("type") == "text"
                       and isinstance(item.get("data"), dict)
                       and isinstance(item["data"].get("text"), str)).strip()
    if isinstance(message, str):
        text = re.sub(r"\[CQ:[^\]]*\]", "", message)
        for old, new in [("&#91;", "["), ("&#93;", "]"), ("&#44;", ","), ("&amp;", "&")]:
            text = text.replace(old, new)
        return text.strip()
    return ""


def mentions_bot(message, bot: str) -> bool:
    if isinstance(message, list):
        return any(isinstance(item, dict) and item.get("type") == "at"
                   and isinstance(item.get("data"), dict)
                   and str(item["data"].get("qq")) == bot for item in message)
    if isinstance(message, str):
        for match in re.finditer(r"\[CQ:at,([^\]]*)\]", message):
            params = dict(part.split("=", 1) for part in match[1].split(",") if "=" in part)
            if params.get("qq") == bot:
                return True
    return False


@dataclass(frozen=True)
class Event:
    bot: str
    group: str
    user: str
    message_id: str
    text: str
    minute: int
    mentioned: bool = False

    def command(self) -> tuple[str, str]:
        """An empty command is ordinary chat. Only a real mention implies generation."""
        legacy = re.match(r"/plan(?=\s|$)", self.text)
        if not legacy and not self.mentioned:
            return "", self.text
        body = self.text[5:].strip() if legacy else self.text.strip()
        if not legacy and body in {"", "生成方案", "生成计划", "规划", "继续", "继续生成"}:
            return "生成", ""
        parts = (body or "帮助").split(maxsplit=1)
        command = COMMANDS.get(parts[0], parts[0])
        if not legacy and command not in COMMANDS.values():
            return "生成", body
        return command, parts[1] if len(parts) > 1 else ""

    @classmethod
    def parse(cls, data: dict, expected_bot: str):
        if data.get("post_type") != "message" or data.get("message_type") != "group":
            return None
        bot, group, user = (str(data.get(name, "")) for name in ("self_id", "group_id", "user_id"))
        if bot != expected_bot or user == bot or any(not x.isdigit() for x in (bot, group, user)):
            return None
        if data.get("message_id") is None:
            return None
        message_id = str(data["message_id"])
        text = message_text(data.get("message"))
        mentioned = mentions_bot(data.get("message"), bot)
        if not message_id or not (text or mentioned):
            return None
        try:
            when = datetime.fromtimestamp(int(data.get("time", 0)), timezone(timedelta(hours=8)))
        except (ValueError, TypeError, OverflowError, OSError):
            return None
        return cls(bot, group, user, message_id, text, when.hour * 60 + when.minute, mentioned)


class Peer:
    """API calls share the Universal socket with events; replies use echo correlation."""

    def __init__(self, socket):
        self.socket = socket
        self.pending: dict[str, asyncio.Future] = {}

    def receive_response(self, frame: dict) -> bool:
        echo = frame.get("echo")
        future = self.pending.get(echo) if isinstance(echo, str) else None
        if future is None:
            return False
        if not future.done():
            future.set_result(frame)
        return True

    async def send_group(self, group: str, text: str):
        echo = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[echo] = future
        try:
            await self.socket.send(json.dumps({"action": "send_group_msg", "params": {
                "group_id": int(group), "message": [{"type": "text", "data": {"text": text[:3500]}}]},
                "echo": echo}, ensure_ascii=False))
            response = await asyncio.wait_for(future, timeout=10)
            status, code, data = response.get("status"), response.get("retcode"), response.get("data")
            if status != "ok" or code != 0 or not isinstance(data, dict) or not data.get("message_id"):
                LOG.warning("OneBot message acknowledgement invalid; status=%s; retcode=%s",
                            status if status in ("ok", "failed") else "invalid",
                            code if type(code) is int else "invalid")
                raise RuntimeError("OneBot 未确认消息发送成功")
            return data["message_id"]
        finally:
            self.pending.pop(echo, None)

    def close(self):
        for future in self.pending.values():
            future.cancel()


async def run_worker(payload: dict, mode: str, timeout: float) -> dict:
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "experiments.qq_bridge.worker", "--mode", mode,
        cwd=ROOT, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, **kwargs)
    communication = asyncio.create_task(process.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8")))
    try:
        stdout, _ = await asyncio.wait_for(asyncio.shield(communication), timeout)
        if process.returncode:
            LOG.warning("Worker exited unsuccessfully; mode=%s; returncode=%s", mode, process.returncode)
            raise RuntimeError("独立进程失败，请查看本地桥接日志")
        result = json.loads(stdout.decode("utf-8"))
        if not isinstance(result, dict) or not isinstance(result.get("message"), str):
            raise RuntimeError("规划进程返回格式错误")
        return result
    finally:
        if process.returncode is None:
            process.kill()
        try:
            await asyncio.wait_for(asyncio.shield(communication), 5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            communication.cancel()


@dataclass
class Session:
    chat_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    messages: deque[tuple[float, dict]] = field(default_factory=lambda: deque(maxlen=100))
    aliases: dict[str, str] = field(default_factory=dict)
    questions: list[str] = field(default_factory=list)
    task: asyncio.Task | None = None
    omitted: int = 0

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def cancel(self):
        task, self.task = self.task, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def prune(self, now: float, seconds: float):
        while self.messages and self.messages[0][0] < now - seconds:
            self.messages.popleft()
        if not self.messages:
            self.questions.clear()

    def add(self, event: Event, text: str, now: float = 0):
        if len(text) > MAX_TEXT:
            self.omitted += 1
            raise ValueError(f"这条消息超过{MAX_TEXT}字，未纳入讨论记录，请简要重述重要要求。")
        alias = self.aliases.get(event.user)
        if alias is None:
            alias = store.member_alias(event.group, _member_key(event.user)) or f"成员{len(self.aliases) + 1}"
            self.aliases[event.user] = alias
        self.messages.append((now, {"who": alias, "min": event.minute, "text": text}))
        size = sum(len(message["text"]) for _, message in self.messages)
        while size > 12000:
            _, oldest = self.messages.popleft()
            size -= len(oldest["text"])

    @property
    def records(self):
        # Number a fresh snapshot only when needed. Arrival times stay local.
        return [dict(message, i=i) for i, (_, message) in enumerate(self.messages, 1)]

    def payload(self):
        return {"chat": {"chat_id": self.chat_id, "title": "QQ小群活动测试", "messages": self.records},
                "questions": list(self.questions)}


class Router:
    def __init__(self, config: Config, runner: Callable[..., Awaitable[dict]] = run_worker,
                 clock: Callable[[], float] = time.monotonic):
        self.config, self.runner, self.clock = config, runner, clock
        self.sessions = defaultdict(Session)
        self.locks = defaultdict(asyncio.Lock)
        self.seen: OrderedDict[tuple, None] = OrderedDict()
        self.bound: tuple[str, str] | None = None
        self.paused: set[tuple[str, str]] = set()
        self.slots = asyncio.Semaphore(config.max_concurrent)

    def _accept(self, event: Event) -> bool:
        key = (event.bot, event.group)
        groups = self.config.groups
        if not groups and self.bound is None:
            self.bound = key
            LOG.warning("QQ_BRIDGE_GROUPS is empty; bound to the first group that sent text "
                        "(group=%s). Other groups are ignored until restart.", event.group)
        allowed = event.group in groups if groups else key == self.bound
        if not allowed:
            if event.mentioned:
                LOG.warning("Bot mention ignored; reason=%s",
                            "group_not_allowed" if groups else "bound_to_another_group")
            return False
        identifier = (*key, event.message_id)
        if identifier in self.seen:
            return False
        self.seen[identifier] = None
        if len(self.seen) > 2048:
            self.seen.popitem(last=False)
        if event.mentioned:
            LOG.info("Bot mention accepted; mode=%s", self.config.mode)
        return True

    async def handle(self, event: Event, send: Callable[[str, str], Awaitable]):
        if not self._accept(event):
            return
        key = (event.bot, event.group)
        async with self.locks[key]:
            await self._dispatch(key, event, partial(send, event.group))

    async def _dispatch(self, key, event: Event, reply):
        command, text = event.command()
        reset = command in {"开始", "清空"}
        if reset or command == "结束":
            if reset and len(text) > MAX_TEXT:
                return await reply(f"需求超过{MAX_TEXT}字，请缩短后重试。")
            previous = self.sessions.pop(key, None)
            if previous:
                await previous.cancel()
            if command == "结束":
                self.paused.add(key)
                return await reply("记录已清除并暂停；@我 开始 可恢复。")
            self.paused.discard(key)
        elif command == "帮助":
            return await reply(HELP)
        elif command == "忘掉":
            keyword = text.strip()
            if not keyword:
                return await reply("用法：@我 忘掉 <关键词或成员名>")
            removed = store.forget_memories(event.group, keyword)
            return await reply(f"已忘掉 {removed} 条相关长期记忆。" if removed else "没有找到匹配的长期记忆。")
        elif command == "整理":
            await reply("正在整理本群的长期记忆……")
            payload = {"task": "organize", "group_id": event.group,
                       "chat": {"chat_id": "organize", "messages": []}, "questions": []}
            context = {}
            if self.config.store_db:
                context["store_db"] = _resolve_store_path(self.config.store_db)
            if context:
                payload["context"] = context
            try:
                result = await self.runner(payload, self.config.mode, self.config.timeout)
            except Exception as exc:
                LOG.warning("Memory organize failed; error=%s", type(exc).__name__)
                return await reply("整理长期记忆失败，请检查本地桥接日志后重试。")
            return await reply(str(result.get("message", "整理完成。")))
        elif key in self.paused:
            if command:
                await reply("记录已暂停，请先 @我 开始，然后正常讨论。")
            return

        if command and command not in COMMANDS.values():
            return await reply(HELP)
        if command == "补充" and not text:
            return await reply("直接在群里说出需求，然后 @我 生成 即可。")
        session = self.sessions[key]
        now = self.clock()
        window = self.config.window_minutes
        session.prune(now, window * 60)
        if command == "状态":
            status = "正在生成" if session.running else "等待补充" if session.questions else "就绪"
            area = f"默认搜索范围：{self.config.default_area}。" if self.config.default_area else ""
            return await reply(f"模式：{self.config.mode}；最近{window}分钟保留{len(session.messages)}条；状态：{status}。{area}")
        if text:
            try:
                session.add(event, text, now)
            except ValueError as exc:
                if command:  # Ordinary discussion never causes unsolicited replies.
                    await reply(str(exc))
                return
        if not command:
            return
        if reset:
            label = "连通测试，不调用模型" if self.config.mode == "mock" else "真实项目规划"
            return await reply(f"已开始新的讨论记录（{label}）。大家正常聊天，@我 生成 即可。")
        if command == "补充":
            if not (session.questions or session.running):
                return await reply("需求已记录。@我 生成 即可。")
            notice = "需求已记录。正在按补充内容重新生成。"
        else:
            if not session.messages:
                return await reply("暂时没有可用的讨论文字。先正常聊聊活动、城市、预算或时间，再 @我 生成。")
            omitted = f"另有{session.omitted}条超长消息未纳入。" if session.omitted else ""
            notice = f"正在根据最近{window}分钟内保留的{len(session.messages)}条聊天生成。{omitted}"

        await session.cancel()
        await reply(notice)
        payload = session.payload()
        payload["group_id"] = event.group
        context = {}
        if self.config.default_area:
            context["default_search_area"] = self.config.default_area
        if self.config.store_db:
            context["store_db"] = _resolve_store_path(self.config.store_db)
        if context:
            payload["context"] = context
        session.task = asyncio.create_task(self.generate(session, payload, reply))

    async def generate(self, session: Session, payload: dict, reply):
        phase = "worker"
        try:
            async with self.slots:
                result = await self.runner(payload, self.config.mode, self.config.timeout)
            # A cancelled runner may still return. Only the current task may reply.
            if session.task is not asyncio.current_task():
                return
            questions = result.get("questions", [])
            session.questions = [q for q in questions if isinstance(q, str)][:5] if isinstance(questions, list) else []
            text = result["message"]
            if session.questions:
                text += "\n" + "\n".join(session.questions) + "\n大家正常回答后，再 @我 生成 即可继续。"
            phase = "reply"
            await reply(text)
        except Exception as exc:
            if session.task is not asyncio.current_task():
                return
            LOG.warning("Generation failed; mode=%s; phase=%s; error=%s",
                        self.config.mode, phase, type(exc).__name__)
            if phase == "reply":
                message = "结果发送失败，请检查 OneBot 连接和本地桥接日志后重试。"
            elif isinstance(exc, asyncio.TimeoutError):
                label = "连通测试" if self.config.mode == "mock" else "规划"
                message = f"{label}超时，独立进程已停止。可以缩短需求后重新生成。"
            elif self.config.mode == "mock":
                message = "连通测试进程启动或执行失败，请检查本地桥接日志。本次未调用模型或地图接口。"
            else:
                message = "独立规划进程失败，请检查本地桥接日志中的模型或工具错误后重试。"
            try:
                await reply(message)
            except Exception as send_exc:
                LOG.warning("Failure reply could not be sent; mode=%s; error=%s",
                            self.config.mode, type(send_exc).__name__)

    async def disconnect(self, bot: str):
        await self.close(bot)

    async def close(self, bot: str | None = None):
        for (self_id, _), session in list(self.sessions.items()):
            if bot is None or self_id == bot:
                await session.cancel()
