"""入口：python -m group_agent fixtures/chats/e01.json

也可以直接喂 QQ 导出的 txt：

    python -m group_agent ~/Downloads/群聊记录.txt

输出一份 JSON：plan 是活动方案，minutes 是纪要和待办。
"""

import json
import sys
from pathlib import Path

from .ingest import load_chat
from .minutes import write_minutes
from . import tools
from .orchestrator import run, understand


def main() -> None:
    demo = "--demo" in sys.argv[1:]
    args = [arg for arg in sys.argv[1:] if arg != "--demo"]
    if not args:
        print("用法: python -m group_agent [--demo] <聊天记录.json|qq导出.txt>")
        raise SystemExit(2)

    if demo:
        # 离线演示：装上 fixtures 里的假候选和实测路程；正常运行不读本地数据。
        tools.use_places(tools.load_demo_places())
        tools.use_travel(tools.load_demo_travel())

    chat = load_chat(Path(args[0]))

    # 理解只跑一次：先拿到整理好的状态，再把它交给主循环复用。
    state = understand(chat)
    plan = run(chat, understand_fn=lambda _: state)

    payload = {"plan": plan.model_dump(mode="json")}
    try:
        payload["minutes"] = write_minutes(chat, plan, state).model_dump(mode="json")
    except Exception as exc:  # 纪要挂了不该让已经算出来的方案出不去
        print(f"纪要生成失败，只输出方案：{exc}", file=sys.stderr)
        payload["minutes"] = None

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"[工具] {json.dumps(tools.call_stats(), ensure_ascii=False)}", file=sys.stderr)


if __name__ == "__main__":
    main()
