"""Validate live QQ proposals against this run's AMap candidates and route facts."""

from group_agent.sources import normalize_mode

# Keep the original candidate-only menu available to callers that do not support routes.
ALLOWED = {"search_remote", "weather", "get_option", "filter_options", "rank_options", "check_open", "estimate_cost"}
LIVE_TOOLS = ALLOWED | {"locate", "route", "measure"}
MODES = {"walking": "步行", "bicycling": "骑行", "transit": "公交", "driving": "驾车"}


class GateError(ValueError):
    def __init__(self, code, message, question=None):
        super().__init__(message)
        self.code = code
        self.question = question


def check_action(action, remote, anchors):
    if action.tool not in LIVE_TOOLS:
        raise GateError("tool_unavailable", "本次测试仅使用真实接口，不使用本地示例地点或示例路程。")
    args = action.arguments
    endpoints = remote.keys() | anchors.keys()
    for key in ("option_id", "option_ids", "from_option_id", "from_option_ids", "to_option_id", "waypoint_ids"):
        if key not in args or (key == "waypoint_ids" and args[key] is None):
            continue
        allowed = endpoints if key.startswith(("from_", "to_", "waypoint_")) else remote
        ids = args[key] if key.endswith("_ids") else [args[key]]
        if (not isinstance(ids, list) or (not ids and key != "waypoint_ids")
                or any(not isinstance(item, str) or item not in allowed for item in ids)):
            raise GateError("unknown_id", "只能使用本轮查到的地点，路线端点还可使用本轮登记的地标。")


def _leg(state, start, slot, index):
    """A distance estimate or a route in the opposite direction cannot justify a transfer."""
    supplied = slot.attrs.get("arrival_mode")
    mode = normalize_mode(supplied) if isinstance(supplied, str) else None
    routes = {}
    for key, fact in state.facts.items():
        if not key.startswith("route ") or not isinstance(fact, dict):
            continue
        if fact.get("source") != "amap" or fact.get("from") != start or fact.get("to") != slot.place_id:
            continue
        minutes = fact.get("minutes")
        travel = fact.get("mode")
        if type(minutes) is int and minutes > 0 and travel in MODES:
            routes[travel] = minutes
    if supplied is None and len(routes) == 1:
        mode = next(iter(routes))
    if mode not in routes:
        raise GateError("missing_route", f"前往第{index}站的出行方式或预计耗时还没核实。",
                        "这段路希望怎么走，还是换一个更近的地点？")
    return MODES[mode], routes[mode]


def check_draft(state, draft, remote):
    if draft.participants != state.participants or draft.date != state.date:
        raise GateError("participants_or_date", "方案的参与者或日期与当前会话不一致，请先确认。")
    if not draft.slots:
        raise GateError("empty", "还没有可安排的活动地点。", "想先安排什么活动？")

    legs = []
    previous = None
    for index, slot in enumerate(draft.slots, 1):
        place = remote.get(slot.place_id)
        if not place or slot.place_name != place.name:
            raise GateError("unknown_place", f"第{index}站没有匹配本轮查到的门店，无法确认。")
        price = slot.attrs.get("cost_per_person")
        if price != place.price_per_person or (price is not None and type(price) is not int):
            raise GateError("price", f"第{index}站的费用与接口资料不一致，请先确认费用。")
        if place.open_min is None or place.close_min is None:
            raise GateError("missing_hours", f"可先考虑{place.name}，但接口没有可用营业时段，尚不能确认该安排能执行。")
        if not place.open_min <= slot.start_min < slot.end_min <= place.close_min:
            raise GateError("hours", f"{place.name}的已有营业窗口不能覆盖提议时段，请调整或确认。")
        if previous:
            if slot.start_min < previous.end_min:
                raise GateError("overlap", "两项活动的时间有重叠。", "可以调整后一个活动的时间吗？")
            start = previous.place_id
        else:
            start = slot.attrs.get("origin_id")
            if start is None and len(state.anchors) == 1:
                start = next(iter(state.anchors))
            if (start is not None or state.anchors) and (not isinstance(start, str) or start not in state.anchors):
                raise GateError("unknown_origin", "还没能确定这次的出发地。", "请确认从哪个地标出发？")
        if start and start != slot.place_id:
            mode, minutes = _leg(state, start, slot, index)
            if previous and previous.end_min + minutes > slot.start_min:
                raise GateError("short_transfer", f"去第{index}站预计{mode}约{minutes}分钟，活动间隔不够。",
                                "可以推迟开始时间或换个近一点的地点吗？")
            source = f"第{index - 1}站" if previous else "出发地"
            legs.append(f"{source}到第{index}站{mode}约{minutes}分钟")
        previous = slot
    return legs
