"""主循环：编排理解、规划、表达三个节点。

约定
- 状态怎么变只发生在这里；节点函数不直接改 state。
- 被打回的理由必须回灌给规划层，否则会重复同一方案。
"""

from datetime import datetime
import json
from typing import Any, Callable

from pydantic import TypeAdapter, ValidationError

from . import llm, privacy, store
from .models import (
    Anchor,
    ActionRequest,
    AnswerDraft,
    Candidate,
    ChatLog,
    Constraint,
    FinalDraft,
    FinalPlan,
    GroupState,
    MemoryDigest,
    MessageOut,
    PersonNote,
    PlannerDecision,
    Preference,
    StateDelta,
    VerificationResult,
)
from .prompts import express as express_prompt
from .prompts import memory as memory_prompt
from .prompts import planning, understanding
from .tools import (
    ToolContext,
    begin_run,
    describe_tools,
    dispatch,
    end_run,
    places_by_id,
)
from .verifier import PRICE_KEY, verify

_CONSTRAINT_ADAPTER = TypeAdapter(Constraint)
_NOTE_ADAPTER = TypeAdapter(PersonNote)


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")

# 超过这么多步还没给出方案，就放弃。
MAX_STEPS = 12
# 方案被连续打回这么多次，判定为无解。
MAX_REJECTIONS = 3
# 直接回答被打回这么多次就收手。它不是方案，不能拿方案的无解阈值去算。
MAX_ANSWER_FAILURES = 3


def format_chat(chat: ChatLog) -> str:
    """编号 + 说话人 + 原文，一行一条。

    这是聊天原文第一次离开进程的地方，先把手号/身份证之类的打码。
    """
    lines = [f"{m.i:02d} {m.who}：{m.text}" for m in chat.messages]
    return privacy.redact("聊天记录：" + chr(10) + chr(10).join(lines))


def describe_candidate(option: Candidate) -> str:
    """一个候选摊成一行。规划层能看到的候选信息就是这里印出来的这些。"""
    parts = [option.place_id, option.name, f"[{option.category}]"]
    if option.price_per_person is not None:
        parts.append(f"人均{option.price_per_person}")
    if option.open_min is not None and option.close_min is not None:
        parts.append(f"可用{option.open_min}-{option.close_min}")
    if option.distance_min is not None:
        parts.append(f"距离{option.distance_min}分")
    if option.score is not None:
        parts.append(f"评分{option.score}")
    if option.tags:
        parts.append("tags=" + json.dumps(option.tags, ensure_ascii=False))
    if option.attrs:
        parts.append("attrs=" + json.dumps(option.attrs, ensure_ascii=False))
    return " ".join(parts)


def format_state(state: GroupState) -> str:
    """把状态摊成文字。这是规划层能看到的全部信息。"""
    lines: list[str] = []
    date_text = state.date or "还没定"
    who_text = "、".join(state.participants) or "还不知道"
    lines.append(f"目标：{state.goal}")
    lines.append(f"日期：{date_text}")
    lines.append(f"参与者：{who_text}")

    lines.append("约束：")
    if state.constraints:
        for c in state.constraints:
            data = c.model_dump(exclude_none=True, exclude_defaults=True)
            lines.append("  - " + json.dumps(data, ensure_ascii=False))
    else:
        lines.append("  （无）")

    if state.person_notes:
        lines.append("关于成员的事实/长期记忆（只是参考，不是本轮要求或已核实事实）：")
        for note in state.person_notes:
            context = f"（场合：{note.context}）" if note.context else ""
            when = f"（记于 {note.saved_at}）" if note.saved_at else ""
            lines.append(f"  - {note.who}：{note.text}{context}{when}")

    lines.append("已经查到的候选：")
    if state.found:
        for group in state.found.values():
            for option in group:
                lines.append("  " + describe_candidate(option))
    else:
        lines.append("  （还没查）")

    lines.append("可当路线端点的锚点（不是候选，只用于出发/停靠）：")
    if state.anchors:
        for anchor_id, anchor in state.anchors.items():
            lines.append(f"  {anchor_id} {anchor.label}")
    else:
        lines.append("  （无）")

    if state.facts:
        lines.append("查到的其他信息（不是候选，但排方案时要用）：")
        for key, value in state.facts.items():
            lines.append(f"  - {key} -> {json.dumps(value, ensure_ascii=False)}")

    if state.tool_failures:
        lines.append("工具失败过（换参数再试，不要重复同样的调用）：")
        for item in state.tool_failures:
            lines.append("  - " + item)

    if state.answer_failures:
        lines.append("直接回答被打回过（补齐原因再答，或者改走 final）：")
        for item in state.answer_failures:
            lines.append("  - " + item)

    if state.rejections:
        lines.append("被打回过的原因（不要重复同样的方案）：")
        for r in state.rejections:
            lines.append("  - " + r)

    if state.unknowns:
        lines.append("还不清楚的事：")
        for u in state.unknowns:
            lines.append("  - " + u)

    # 约束的 evidence 是原话引用，可能带号码；整段出去前统一打码
    return privacy.redact(chr(10).join(lines))


def _source_problem(delta: StateDelta, chat: ChatLog) -> str:
    """约束和人物记忆的 evidence 必须是本轮聊天原话；who 必须是参与者。"""
    texts = [message.text for message in chat.messages]
    participants = set(delta.participants)
    for c in delta.add_constraints:
        if not c.evidence or not any(c.evidence in text for text in texts):
            return f"约束 evidence 不是聊天原话：{c.evidence[:40]}"
        extra = set(c.who) - participants
        if extra:
            return f"约束 who 不在参与者里：{sorted(extra)}"
    for note in delta.person_notes:
        if not any(note.evidence in text for text in texts):
            return f"person_notes evidence 不是聊天原话：{note.evidence[:40]}"
        if note.who not in participants:
            return f"person_notes who 不在参与者里：{note.who}"
    return ""


def extract(chat: ChatLog, *, context: str = "") -> StateDelta:
    """调模型把聊天记录变成 StateDelta。格式不对重试一次。

    context 会插在规则之后、聊天记录之前，供调用方附加额外说明。
    """
    user = understanding.RULES + context + chr(10) + chr(10) + format_chat(chat)
    schema = StateDelta.model_json_schema()
    last_error = ""

    for _ in range(2):
        result = llm.complete_json(system=understanding.SYSTEM, user=user, schema=schema)
        try:
            delta = StateDelta.model_validate(result.data)
        except ValidationError as exc:
            last_error = str(exc)
            continue
        problem = _source_problem(delta, chat)
        if problem:
            last_error = problem
            continue
        return delta

    raise RuntimeError("理解层输出不合格式：" + last_error[:300])


def apply_delta(state: GroupState, delta: StateDelta) -> GroupState:
    """把增量应用到状态上。id 由这里统一分配。"""
    if delta.date:
        state.date = delta.date
    if delta.participants:
        state.participants = list(delta.participants)

    dropped = set(delta.drop_constraints)
    kept = [c for c in state.constraints if c.id not in dropped]

    added: list[Constraint] = []
    for c in delta.add_constraints:
        if not c.id:
            c = c.model_copy(update={"id": f"c{state.next_id}"})
            state.next_id += 1
        added.append(c)

    state.constraints = kept + added
    state.unknowns = list(state.unknowns) + list(delta.unknowns)
    state.person_notes = list(state.person_notes) + list(delta.person_notes)
    return state


def understand(chat: ChatLog, *, context: str = "") -> GroupState:
    """真理解：抽成增量，应用到空状态上。"""
    delta = extract(chat, context=context)
    return apply_delta(GroupState(goal=chat.title, date=chat.date), delta)


_RULES: str | None = None


def planning_rules() -> str:
    """规划层规则只拼一次。工具清单来自工具层，提示词模块本身不认识它。"""
    global _RULES
    if _RULES is None:
        _RULES = planning.build_rules(describe_tools())
    return _RULES


def plan(
    state: GroupState,
    *,
    context: str = "",
    system_extra: str = "",
    rules_text: str | None = None,
) -> PlannerDecision:
    """调模型决定下一步。格式不对重试一次。

    context 插在规则之后、状态之前；system_extra 追加到 system 末尾；
    rules_text 可替换默认的工具清单规则（QQ 桥按白名单裁剪时用）。
    """
    rules = planning_rules() if rules_text is None else rules_text
    user = rules + context + chr(10) + chr(10) + format_state(state)
    schema = PlannerDecision.model_json_schema()
    last_error = ""

    for _ in range(2):
        result = llm.complete_json(system=planning.SYSTEM + system_extra, user=user, schema=schema)
        try:
            return PlannerDecision.model_validate(result.data)
        except ValidationError as exc:
            last_error = str(exc)

    raise RuntimeError("规划层输出不合格式：" + last_error[:300])


def render_rejection(result: VerificationResult) -> str:
    """把校验结果拼成一句话，回灌给规划层。"""
    parts = [v.detail for v in result.violations]
    parts += [v.detail for v in result.undecided]
    return "；".join(parts)


def external_sources(state: GroupState) -> tuple[bool, set[str]]:
    """本轮有没有联网事实（research / fetch_page），以及它给过哪些来源 URL。

    fetch_page 也算：读到的页面本身就是证据，允许 answer 引用它。
    """
    found = False
    urls: set[str] = set()
    for key, value in state.facts.items():
        if not isinstance(value, dict):
            continue
        if key.startswith("research "):
            found = True
            for url in value.get("citations") or []:
                if isinstance(url, str) and url:
                    urls.add(url)
        elif key.startswith("fetch_page "):
            found = True
            for field in ("url", "requested_url"):
                url = value.get(field)
                if isinstance(url, str) and url:
                    urls.add(url)
    return found, urls


def answer_problem(state: GroupState, answer: AnswerDraft | None) -> str:
    """直接回答的护栏：先查过、有来源、正文是一段能发群的话。返回空串表示通过。

    answer 不经过校验器，也不经过表达层，所以这里守住三件事：
    本轮必须真的联网查过；必须给出可引用的来源，且引用全在其中；正文得先是
    一段能发群的话（空值、换行、句数）。数字对不对这里不查——answer 没有方案
    那样的事实集可以对照，查了只会误伤「2-3 个建议」这种写法。
    """
    if answer is None:
        return "kind=answer 缺少 answer"
    found, known = external_sources(state)
    if not found:
        return "还没有联网结果，不能直接回答；先调用 research（或 fetch_page）"
    if not known:
        # 有 research 事实但一条来源都没给：等于没有可引用的东西，不能放行
        return "本轮联网结果没有给出可引用的来源，不能直接回答；改用 final 或 ask"
    if not answer.citations:
        return "直接回答必须带 citations，且只能引用 research / fetch_page 给出的来源"
    unknown = [url for url in answer.citations if url not in known]
    if unknown:
        return f"引用了联网结果里没有的来源: {unknown[:3]}"
    return "；".join(
        express_prompt.lint_shape(answer.text, express_prompt.MAX_ANSWER_SENTENCES)
    )


def answer_text(state: GroupState, answer: AnswerDraft) -> str:
    """正文 + 没落到约束里的要求。

    不带这一句，state.unknowns 会在回答里静默消失——表达层那条路就是因为这个
    才把 open_questions 传过去的。模型自己已经提到的就不再补；补进去的换行要压掉，
    否则我们刚查完「不要换行」，自己又加了一个。这一段是我们拼的，出群前先打码。
    """
    text = answer.text
    missing: list[str] = []
    for item in state.unknowns:
        if not item or item in text:
            continue
        cleaned = item.replace("\n", " ").strip()
        if cleaned:
            missing.append(cleaned)
    if not missing:
        return text
    notes = privacy.redact("；".join(missing[:3]))
    return text.rstrip() + "（没确认：" + notes + "）"


def candidates_by_id(state: GroupState) -> dict[str, Candidate]:
    """place_id 到候选的索引，校验器查标签用。"""
    return {
        option.place_id: option
        for group in state.found.values()
        if isinstance(group, list)
        for option in group
    }


def remember(state: GroupState, action: ActionRequest, data: Any) -> None:
    """工具结果写回状态：候选进 found，其他事实进 facts。

    规划层下一轮只看得到状态，不写回就等于白查。
    键带上参数摘要：同一个工具用不同参数查两次，结果不能互相覆盖。
    """
    args = json.dumps(action.arguments, ensure_ascii=False, sort_keys=True)
    if isinstance(data, Candidate):
        data = [data]
    if isinstance(data, list) and all(isinstance(item, Candidate) for item in data):
        # 键带上参数：同一个工具用不同参数查两次，结果各存各的，不会互相覆盖
        key = action.arguments.get("category") or f"{action.tool} {args}".strip()
        old = state.found.get(key, [])
        seen = {option.place_id for option in old}
        state.found[key] = old + [option for option in data if option.place_id not in seen]

        return

    if action.tool == "locate" and isinstance(data, dict) and data.get("anchor_id"):
        state.anchors[str(data["anchor_id"])] = Anchor(
            label=str(data.get("label", "")),
            location=str(data.get("location", "")),
        )
        return

    state.facts[f"{action.tool} {args}".strip()] = data


def plan_facts(state: GroupState, draft: FinalDraft) -> dict:
    """expression 节点能看到的全部事实。多一项都不给。"""
    slots = []
    for s in draft.slots:
        slots.append({
            "activity": s.activity,
            "place": s.place_name,
            "start": f"{s.start_min // 60:02d}:{s.start_min % 60:02d}",
            "end": f"{s.end_min // 60:02d}:{s.end_min % 60:02d}",
            "cost_per_person": s.attrs.get(PRICE_KEY),
        })
    prices = [s.attrs.get(PRICE_KEY) for s in draft.slots]
    per_person = sum(prices) if all(p is not None for p in prices) else None
    total = per_person * len(draft.participants) if per_person is not None else None
    return {
        "date": state.date,
        "participants": draft.participants,
        "slots": slots,
        "per_person": per_person,
        "total_cost": total,
    }


def express(state: GroupState, draft: FinalDraft, result: VerificationResult) -> str:
    """调模型把事实改写成一句话。只改措辞，不许新增。

    写完先过一遍 lint：编了数字就带着问题重试一次，还不行就抛错，
    由 to_final 退回模板。宁可话难听，也不能让编的话出街。
    """
    facts = plan_facts(state, draft)
    facts["unverified"] = [v.detail for v in result.undecided]
    # 群里提过、但没有对应约束类型的要求只活在 unknowns 里。
    # 不传过去，表达层根本不知道有这回事，最终消息里必然消失。
    facts["open_questions"] = list(state.unknowns)
    head = express_prompt.RULES + chr(10) + chr(10) + json.dumps(facts, ensure_ascii=False, indent=2)
    schema = MessageOut.model_json_schema()
    problems: list[str] = []

    for _ in range(2):
        user = head
        if problems:
            user += chr(10) + chr(10) + "上一版有这些问题，改掉："
            user += chr(10) + chr(10).join("- " + p for p in problems)
        result_llm = llm.complete_json(
            system=express_prompt.SYSTEM, user=user, schema=schema
        )
        message = MessageOut.model_validate(result_llm.data).message
        problems = express_prompt.lint_message(facts, message)
        if not problems:
            return message

    raise RuntimeError("表达层没过检查：" + "；".join(problems))


def template_message(state: GroupState, draft: FinalDraft, result: VerificationResult) -> str:
    """兜底：模型挂了就用这个，保证方案能出得去。"""
    when = []
    for s in draft.slots:
        when.append(f"{s.start_min // 60:02d}:{s.start_min % 60:02d} 去 {s.place_name}")
    if state.date:
        head = f"那就定在 {state.date}："
    else:
        head = "具体哪天还没定，暂定这样："

    prices = [s.attrs.get(PRICE_KEY) for s in draft.slots]
    if all(p is not None for p in prices):
        per_person = sum(prices)
        total = per_person * len(draft.participants)
        tail = f"。{len(draft.participants)} 个人，人均约 {per_person} 元，总共 {total} 元左右。"
    else:
        tail = f"。{len(draft.participants)} 个人。"

    message = head + "，然后 ".join(when) + tail
    if result.undecided:
        notes = "；".join(v.detail for v in result.undecided)
        message += f"（还没核实：{notes}）"
    return message


def to_final(
    state: GroupState,
    draft: FinalDraft,
    result: VerificationResult,
    express_fn: Callable[[GroupState, FinalDraft, VerificationResult], str] | None = None,
) -> FinalPlan:
    """措辞交给表达节点；它失败就用模板兜底，绝不让方案因为措辞出不去。"""
    fallback = template_message(state, draft, result)
    writer = express_fn or express
    try:
        message = writer(state, draft, result)
    except (llm.LLMError, RuntimeError, ValidationError, KeyError):
        message = fallback

    facts = plan_facts(state, draft)
    return FinalPlan(
        status="ok",
        date=state.date,
        participants=draft.participants,
        slots=draft.slots,
        total_cost=facts["total_cost"],
        message=message,
    )


def constraint_key(c: Constraint) -> str:
    """同一份约束的稳定身份：忽略运行内 id、原话和作用域。"""
    data = c.model_dump(exclude={"id", "evidence", "scope", "saved_at"}, exclude_none=True)
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def load_remembered_constraints(state: GroupState) -> None:
    """把本群以前记住的长期偏好加载进本轮约束；本轮已经说了的以本轮为准。"""
    if not state.group_id:
        return
    present = {constraint_key(c) for c in state.constraints}
    for raw in store.remembered_constraints(state.group_id):
        try:
            c = _CONSTRAINT_ADAPTER.validate_python(json.loads(raw))
        except (ValueError, ValidationError):
            continue
        key = constraint_key(c)
        if key in present:
            continue
        c = c.model_copy(update={"id": f"c{state.next_id}", "scope": "long_term"})
        state.next_id += 1
        state.constraints.append(c)
        present.add(key)


def remember_long_term_constraints(state: GroupState) -> None:
    """只持久化明确标成长期、且属于 preference 的约束。"""
    if not state.group_id:
        return
    for index, c in enumerate(state.constraints):
        if c.scope != "long_term" or c.kind != "preference":
            continue
        if not c.saved_at:
            c = c.model_copy(update={"saved_at": _now_text()})
            state.constraints[index] = c
        raw = json.dumps(c.model_dump(exclude={"id"}, exclude_none=True), ensure_ascii=False)
        store.remember_constraint(state.group_id, constraint_key(c), raw)


def consolidate_memories(group_id: str) -> str:
    """把本群长期偏好和人物事实交给模型合并；失败时保持原样。"""
    if not group_id:
        return "需要群号才能整理长期记忆。"
    preferences = []
    for raw in store.remembered_constraints(group_id):
        try:
            c = _CONSTRAINT_ADAPTER.validate_python(json.loads(raw))
        except (ValueError, ValidationError):
            continue
        if c.kind == "preference":
            preferences.append(c.model_dump(exclude={"id", "saved_at"}, exclude_none=True))
    notes = []
    for raw in store.remembered_person_notes(group_id):
        try:
            note = _NOTE_ADAPTER.validate_python(json.loads(raw))
        except (ValueError, ValidationError):
            continue
        notes.append(note.model_dump(exclude={"saved_at"}, exclude_none=True))
    if not preferences and not notes:
        return "本群没有需要整理的长期记忆。"
    user = memory_prompt.RULES + "\n\n" + json.dumps(
        {"preferences": preferences, "person_notes": notes}, ensure_ascii=False, indent=2)
    try:
        result = llm.complete_json(system=memory_prompt.SYSTEM, user=user,
                                   schema=MemoryDigest.model_json_schema())
        digest = MemoryDigest.model_validate(result.data)
    except (llm.LLMError, ValidationError):
        return "整理失败：组织记忆的模型输出不可用，原记录保留。"
    store.clear_memories(group_id)
    now = _now_text()
    for p in digest.preferences:
        pref = Preference(
            who=list(p.who), want=list(p.want), avoid=list(p.avoid), severity=p.severity,
            context=p.context, evidence=p.evidence, scope="long_term", saved_at=now,
        )
        store.remember_constraint(group_id, constraint_key(pref),
                                  json.dumps(pref.model_dump(exclude={"id"}, exclude_none=True), ensure_ascii=False))
    for n in digest.person_notes:
        note = PersonNote(who=n.who, text=n.text, context=n.context,
                          evidence=n.evidence or n.text, saved_at=now)
        store.remember_person_note(group_id, note_key(note), note.model_dump_json(exclude_none=True))
    return (f"已整理长期记忆：偏好 {len(digest.preferences)} 条、人物事实 {len(digest.person_notes)} 条"
            f"（原来 {len(preferences)} 条偏好、{len(notes)} 条事实）。")


def note_key(note: PersonNote) -> str:
    data = note.model_dump(exclude={"evidence", "saved_at"}, exclude_none=True)
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def load_remembered_person_notes(state: GroupState) -> None:
    if not state.group_id:
        return
    present = {note_key(n) for n in state.person_notes}
    for raw in store.remembered_person_notes(state.group_id):
        try:
            note = _NOTE_ADAPTER.validate_python(json.loads(raw))
        except (ValueError, ValidationError):
            continue
        key = note_key(note)
        if key in present:
            continue
        state.person_notes.append(note)
        present.add(key)


def remember_person_notes(state: GroupState) -> None:
    if not state.group_id:
        return
    for index, note in enumerate(state.person_notes):
        if not note.saved_at:
            note = note.model_copy(update={"saved_at": _now_text()})
            state.person_notes[index] = note
        store.remember_person_note(state.group_id, note_key(note), note.model_dump_json(exclude_none=True))


def _run(
    chat: ChatLog,
    understand_fn: Callable[[ChatLog], GroupState] | None = None,
    plan_fn: Callable[[GroupState], PlannerDecision] | None = None,
    express_fn: Callable[[GroupState, FinalDraft, VerificationResult], str] | None = None,
    *,
    group_id: str | None = None,
) -> FinalPlan:
    """三个节点默认都用真模型；测试可以各塞一个假的进来。"""
    state = (understand_fn or understand)(chat)
    state.group_id = group_id or ""
    load_remembered_constraints(state)
    remember_long_term_constraints(state)
    load_remembered_person_notes(state)
    remember_person_notes(state)
    context = ToolContext(state)
    decide = plan_fn or plan

    for _ in range(MAX_STEPS):
        if len(state.rejections) >= MAX_REJECTIONS:
            return FinalPlan(status="infeasible", message="试了几次都不满足条件")

        decision = decide(state)

        if decision.kind == "give_up":
            return FinalPlan(status="infeasible", message=decision.reason or "没有可行方案")

        if decision.kind == "ask":
            return FinalPlan(
                status="needs_input",
                message=decision.reason or "还差一点信息",
                questions=decision.questions,
            )

        if decision.kind == "answer":
            problem = answer_problem(state, decision.answer)
            if problem:
                # 回答被打回不等于方案无解：单独记，不占用 rejections 的次数，
                # 否则三次之后会返回「试了几次都不满足条件」这句误导人的结论。
                state.answer_failures.append(problem)
                if len(state.answer_failures) >= MAX_ANSWER_FAILURES:
                    return FinalPlan(
                        status="infeasible",
                        message=f"直接回答没通过检查：{problem}",
                    )
                continue
            return FinalPlan(
                status="answered",
                date=state.date,
                participants=list(state.participants),
                message=answer_text(state, decision.answer),
                citations=list(decision.answer.citations),
            )

        if decision.kind == "final":
            result = verify(
                state.constraints, decision.draft, candidates_by_id(state), places_by_id().values()
            )
            if result.passed:
                return to_final(state, decision.draft, result, express_fn)
            state.rejections.append(render_rejection(result))
            continue

        observation = dispatch(decision.action, context)
        if not observation.ok:
            # 工具失败不等于方案被否：单独记一条，不消耗 MAX_REJECTIONS 的次数。
            # 否则网络抖三次，系统就会说“这事办不到”。
            state.tool_failures.append(
                f"{observation.tool} 失败({observation.error.kind})：{observation.error.message}"
            )
            continue
        remember(state, decision.action, observation.data)

    raise RuntimeError(f"超过 {MAX_STEPS} 步还没出方案")


def run(
    chat: ChatLog,
    understand_fn: Callable[[ChatLog], GroupState] | None = None,
    plan_fn: Callable[[GroupState], PlannerDecision] | None = None,
    express_fn: Callable[[GroupState, FinalDraft, VerificationResult], str] | None = None,
    *,
    group_id: str | None = None,
) -> FinalPlan:
    """对外入口：整轮期间启用工具记忆，结束就关掉。"""
    begin_run()
    try:
        return _run(chat, understand_fn, plan_fn, express_fn, group_id=group_id)
    finally:
        end_run()
