"""Run with: python -m experiments.qq_bridge --init / --mode mock / --mode live."""

import argparse
import asyncio
import hmac
from http import HTTPStatus
import json
import logging
import os
from pathlib import Path
import secrets
import ssl
import tempfile
from urllib.parse import urlsplit

from .bridge import Config, Event, HERE, Peer, Router, _resolve_store_path

LOG = logging.getLogger("qq_bridge")
MAX_PENDING_JOBS = 64


def ensure_runtime_temp():
    """Check before listening: Windows subprocess pipes need writable temp storage."""
    try:
        with tempfile.TemporaryFile():
            pass
    except OSError:
        fallback = HERE / ".runtime"
        fallback.mkdir(exist_ok=True)
        for name in ("TEMP", "TMP", "TMPDIR"):
            os.environ[name] = str(fallback)
        tempfile.tempdir = None
        with tempfile.TemporaryFile():
            pass
        LOG.warning("System temp directory unavailable; using bridge .runtime directory")


def create_server(config: Config, router: Router):
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed

    tls = None
    if config.tls_cert and config.tls_key:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(config.tls_cert, config.tls_key)
    active = set()

    def handshake(connection, request):
        if urlsplit(request.path).path != config.path:
            return connection.respond(HTTPStatus.NOT_FOUND, "Unknown bridge endpoint\n")
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() not in {"bearer", "token"} or not hmac.compare_digest(token, config.token):
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Invalid access token\n")
        bot = request.headers.get("X-Self-ID", "")
        role = request.headers.get("X-Client-Role", "Universal").lower()
        if not bot.isdigit() or role != "universal":
            return connection.respond(HTTPStatus.BAD_REQUEST, "Use a Universal reverse WS with X-Self-ID\n")

    async def handle(socket):
        bot = socket.request.headers["X-Self-ID"]
        if bot in active:
            await socket.close(code=1008, reason="One connection per bot")
            return
        active.add(bot)
        peer = Peer(socket)
        jobs = set()

        def done(task):
            jobs.discard(task)
            if not task.cancelled() and task.exception():
                LOG.warning("OneBot event handling failed: %s", type(task.exception()).__name__)

        LOG.info("OneBot connected; mode=%s", config.mode)
        try:
            async for raw in socket:
                try:
                    frame = json.loads(raw)
                except (ValueError, TypeError):
                    LOG.warning("Ignored invalid OneBot JSON")
                    continue
                if not isinstance(frame, dict) or peer.receive_response(frame):
                    continue
                event = Event.parse(frame, bot)
                if frame.get("post_type") == "message" and frame.get("message_type") == "group":
                    LOG.info("Group message received; parsed=%s; mentions_bot=%s",
                             event is not None, event.mentioned if event else False)
                if event:
                    if len(jobs) >= MAX_PENDING_JOBS:
                        LOG.warning("Too many pending OneBot events; dropping one")
                        continue
                    # Never wait for API acknowledgements inside the receive loop.
                    task = asyncio.create_task(router.handle(event, peer.send_group))
                    jobs.add(task)
                    task.add_done_callback(done)
        except ConnectionClosed:
            pass
        finally:
            for task in list(jobs):
                task.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            await router.disconnect(bot)
            peer.close()
            active.discard(bot)
            LOG.info("OneBot disconnected; session text remains only in this process")

    return serve(handle, config.host, config.port, process_request=handshake,
                 max_size=65536, max_queue=16, ping_interval=20, ping_timeout=20,
                 close_timeout=5, compression=None, ssl=tls)


async def serve_forever(config):
    if config.store_db:
        from group_agent import store

        store.configure(_resolve_store_path(config.store_db))
    router = Router(config)
    try:
        async with create_server(config, router):
            scheme = "wss" if config.tls_cert else "ws"
            LOG.info("Listening at %s://%s:%s%s", scheme, config.host, config.port, config.path)
            LOG.info("Buffering recent group text in memory; window=%s minutes; planning requires @bot or /plan",
                     config.window_minutes)
            if config.groups:
                LOG.info("Group binding=configured (%d group(s))", len(config.groups))
            else:
                LOG.warning("QQ_BRIDGE_GROUPS is empty: the first group that sends text will be "
                            "bound; set it explicitly to avoid binding an unintended group")
            await asyncio.Future()
    finally:
        await router.close()


def main():
    parser = argparse.ArgumentParser(description="独立 LLBot/OneBot 11 小群测试入口")
    parser.add_argument("--config", type=Path, default=HERE / ".env")
    parser.add_argument("--init", action="store_true", help="生成本目录私有配置，不覆盖已有文件")
    parser.add_argument("--check", action="store_true", help="检查配置，不连接QQ或调用模型")
    parser.add_argument("--mode", choices=["mock", "live"])
    args = parser.parse_args()
    if args.init:
        if args.config.exists():
            print("配置已存在，未覆盖：", args.config)
            return
        args.config.parent.mkdir(parents=True, exist_ok=True)
        content = (HERE / ".env.example").read_text(encoding="utf-8")
        args.config.write_text(content.replace("replace-with-generated-token", secrets.token_urlsafe(32)), encoding="utf-8")
        print("配置已生成：", args.config)
        print("将文件中的 QQ_BRIDGE_TOKEN 填到 LLBot 的反向WS Access Token 中。")
        return
    try:
        config = Config.load(args.config, args.mode)
        if args.check:
            print(f"配置有效：ws://{config.host}:{config.port}{config.path}；mode={config.mode}；窗口={config.window_minutes}分钟；Token不显示")
            if config.default_area:
                print(f"默认搜索范围：{config.default_area}（本次聊天明确指定的地点优先）")
            return
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        ensure_runtime_temp()
        asyncio.run(serve_forever(config))
    except ModuleNotFoundError as exc:
        parser.exit(2, f"缺少依赖 {exc.name}，请安装 experiments/qq_bridge/requirements.txt\n")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"启动失败：{exc}\n")
    except KeyboardInterrupt:
        print("测试入口已停止。")


if __name__ == "__main__":
    main()
