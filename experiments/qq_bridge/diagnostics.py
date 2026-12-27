"""Per-generation diagnostics. Only write counts, timings and fixed labels, never free text."""

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import re
import time
import uuid


class Trace:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.started = time.monotonic()
        self.step = 0
        self.pending = None

    @classmethod
    def local(cls):
        name = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12] + ".jsonl"
        return cls(Path(__file__).resolve().parent / ".runtime" / "decisions" / name)

    def emit(self, event, **fields):
        if self.path is None:
            return
        row = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
               "elapsed_ms": round((time.monotonic() - self.started) * 1000),
               "step": self.step, "event": event, **fields}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Close each record immediately. The parent may terminate this worker on timeout.
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            self.path = None  # An unavailable log directory must not block a group reply.

    @contextmanager
    def stage(self, name):
        self.emit(name + "_start")
        started = time.monotonic()
        fields = {}
        try:
            yield fields
        except Exception as exc:
            fields["error"] = type(exc).__name__
            raise
        finally:
            self.emit(name + "_end", ms=round((time.monotonic() - started) * 1000), **fields)

    def start_tool(self, action, stats):
        # Called only after the bridge has checked the tool name and endpoint IDs.
        self.pending = action, stats
        fields = {}
        if action.tool in {"route", "measure"}:
            mode = action.arguments.get("mode", "walking")
            if isinstance(mode, str) and mode in {"walking", "driving", "bicycling", "transit",
                                                "walk", "car", "bike", "bus", "taxi", "line", "straight"}:
                fields["mode"] = mode
        self.emit("tool_start", tool=action.tool, **fields)

    def finish_tool(self, stats, state):
        # The core dispatches exactly one tool between two planner callbacks.
        if self.pending is None:
            return
        action, before = self.pending
        tool = action.tool
        self.pending = None
        if stats["calls"] == before["calls"]:
            self.emit("tool_interrupted", tool=tool)
            return
        ok = stats["errors"] == before["errors"]
        fields = {}
        if not ok and state.tool_failures:
            kind = re.search(r"失败\((bad_args|not_found|upstream|timeout|rate_limit|internal|unavailable)\)",
                             state.tool_failures[-1])
            if kind:
                fields["error"] = kind[1]
        if ok and tool in {"measure", "route"}:
            key = tool + " " + json.dumps(action.arguments, ensure_ascii=False, sort_keys=True)
            fact = state.facts.get(key)
            if isinstance(fact, dict) and type(fact.get("minutes")) is int:
                fields["travel_min"] = fact["minutes"]
            elif isinstance(fact, list):
                fields["results"] = len(fact)
        self.emit("tool_end", tool=tool, ms=stats["ms"] - before["ms"],
                  ok=ok, cached=stats["cached"] > before["cached"],
                  outbound=stats["outbound"] - before["outbound"],
                  candidates=len({c.place_id for batch in state.found.values() for c in batch}),
                  anchors=len(state.anchors), **fields)
