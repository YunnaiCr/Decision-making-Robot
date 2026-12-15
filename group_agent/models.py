"""所有跨节点的数据类型。只放定义，不放逻辑。

约定
- id 由程序分配（apply_delta 里），模型给的通常是空字符串。
- 字段为 None 表示不知道，不表示没有。
- Slot.attrs 里的键由各活动自己解释，骨架不认识它们。
"""

from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Severity(str, Enum):
    """约束的硬度：hard 违反即否决，soft 只扣分。"""
    HARD = "hard"
    SOFT = "soft"


class ConstraintBase(BaseModel):
    """所有约束共有的五样：编号、硬度、涉及的人、原话、作用域。"""
    model_config = ConfigDict(extra="forbid")

    id: str = ""
    severity: Severity
    who: list[str] = Field(default_factory=list)
    evidence: str
    # run = 只在本次方案有效；long_term = 按群记住、下次还生效（目前只有 preference 会持久化）
    scope: Literal["run", "long_term"] = "run"
    saved_at: str = ""


class Budget(ConstraintBase):
    """预算上限：人均或总价，至少要给一个。"""
    kind: Literal["budget"] = "budget"
    total_max: int | None = Field(default=None, ge=0)
    per_person_max: int | None = Field(default=None, ge=0)
    currency: str = Field(default="CNY", min_length=1)

    @model_validator(mode="after")
    def _need_one_limit(self):
        if self.total_max is None and self.per_person_max is None:
            raise ValueError("budget 至少要有一个上限")
        return self


class Availability(ConstraintBase):
    """who 只在 [free_start_min, free_end_min] 内可用。"""
    kind: Literal["availability"] = "availability"
    free_start_min: int = Field(ge=0, le=1440)
    free_end_min: int = Field(ge=0, le=1440)


class Preference(ConstraintBase):
    """个人好恶：avoid 是忌口/不喜欢的稳定标签（参与校验）；want 只作参考（可为短语或长句）。"""
    kind: Literal["preference"] = "preference"
    avoid: list[str] = Field(default_factory=list)
    want: list[str] = Field(default_factory=list)
    context: str = ""

    @model_validator(mode="after")
    def _need_one_side(self):
        if not self.avoid and not self.want:
            raise ValueError("preference 至少要给 avoid 或 want")
        return self


class Activity(ConstraintBase):
    """方案里必须出现的活动，匹配 Slot.activity。"""
    kind: Literal["activity"] = "activity"
    want: list[str] = Field(min_length=1)


Constraint = Annotated[
    Budget | Preference | Availability | Activity,
    Field(discriminator="kind"),
]


class ErrorInfo(BaseModel):
    """工具失败的类型；retryable 决定要不要重试。"""
    kind: Literal["bad_args", "not_found", "upstream", "timeout", "rate_limit", "internal", "unavailable"]
    message: str
    retryable: bool = False


class ActionRequest(BaseModel):
    """规划给执行的动作：调哪个工具、参数是什么。"""
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    why: str = ""


class Observation(BaseModel):
    """工具执行的结果：成不成，以及拿回来的数据。"""
    ok: bool
    tool: str
    data: Any | None = None
    error: ErrorInfo | None = None


class Slot(BaseModel):
    """一个活动：时间 + 类型 + 地点。"""
    start_min: int = Field(ge=0, le=1440)
    end_min: int = Field(ge=0, le=1440)
    activity: str
    place_id: str | None = None
    place_name: str = ""
    attrs: dict[str, Any] = Field(default_factory=dict)


class FinalDraft(BaseModel):
    """规划给出的方案提案，能不能通过由校验器说。"""
    date: str | None = None
    participants: list[str] = Field(default_factory=list)
    slots: list[Slot] = Field(default_factory=list)


class AnswerDraft(BaseModel):
    """直接回答：给群里的一句话 + 来源。

    只用于“问建议/信息”而不用排行程的请求。正文是给人看的话，
    citations 必须来自本轮 research 拿到的来源，不能自己编 URL。
    """
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1200)
    citations: list[str] = Field(default_factory=list)


class Verdict(BaseModel):
    """单条约束的判定。ok=None 表示无法判定。"""
    constraint_id: str
    ok: bool | None
    detail: str = ""


class VerificationResult(BaseModel):
    """一次校验的汇总：过了没、拦了谁、哪些没法判。"""
    passed: bool
    violations: list[Verdict] = Field(default_factory=list)
    undecided: list[Verdict] = Field(default_factory=list)


class Candidate(BaseModel):
    """工具查回来的一个候选：任何能排进方案的东西（店、票、场地、活动）。

    category 是自由字符串，不做枚举——世界上的事没法穷举。
    各品类独有的属性放 attrs，不要往这里加字段。
    """
    model_config = ConfigDict(extra="forbid")

    place_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    price_per_person: int | None = Field(default=None, ge=0)
    open_min: int | None = Field(default=None, ge=0, le=1440)
    close_min: int | None = Field(default=None, ge=0, le=1440)
    distance_min: int | None = Field(default=None, ge=0)
    score: float | None = Field(default=None, ge=0, le=5)
    attrs: dict[str, Any] = Field(default_factory=dict)


class Anchor(BaseModel):
    """只当路线端点的地点：没有价格、营业时间、标签，也不进候选池。"""

    model_config = ConfigDict(extra="forbid")

    label: str
    location: str
    source: str = "geocode"


class PersonNote(BaseModel):
    """关于某人的长期事实/特征（不是好恶）：只作参考，不参与校验。"""
    model_config = ConfigDict(extra="forbid")

    who: str = Field(min_length=1)
    text: str = Field(min_length=1)
    context: str = ""
    evidence: str = Field(min_length=1)
    saved_at: str = ""


class PreferenceDigest(BaseModel):
    """整理记忆时模型输出的偏好摘要（合并后的）。"""
    model_config = ConfigDict(extra="forbid")

    who: list[str] = Field(default_factory=list)
    want: list[str] = Field(default_factory=list)
    avoid: list[str] = Field(default_factory=list)
    severity: Severity = "soft"
    context: str = ""
    evidence: str = ""

    @model_validator(mode="after")
    def _need_one_side(self):
        if not self.want and not self.avoid:
            raise ValueError("preference 至少要给 want 或 avoid")
        return self


class PersonNoteDigest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: str = Field(min_length=1)
    text: str = Field(min_length=1)
    context: str = ""
    evidence: str = ""


class MemoryDigest(BaseModel):
    """整理长期记忆时模型输出的合并结果。"""
    model_config = ConfigDict(extra="forbid")

    preferences: list[PreferenceDigest] = Field(default_factory=list)
    person_notes: list[PersonNoteDigest] = Field(default_factory=list)


class GroupState(BaseModel):
    """主循环共享的状态：约束、查到的候选、查到的其他事实、被打回的原因、还没搞清的事。"""
    goal: str = ""
    date: str | None = None
    participants: list[str] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    found: dict[str, list[Candidate]] = Field(default_factory=dict)
    anchors: dict[str, Anchor] = Field(default_factory=dict)
    facts: dict[str, Any] = Field(default_factory=dict)
    unknowns: list[str] = Field(default_factory=list)
    next_id: int = 1
    rejections: list[str] = Field(default_factory=list)
    tool_failures: list[str] = Field(default_factory=list)
    # 直接回答被打回的原因：和方案的 rejections 分开，答不上来不该把方案判成无解
    answer_failures: list[str] = Field(default_factory=list)
    # 人物标签按群隔离：QQ 桥传真实群号，单机调用为空
    group_id: str = ""
    person_notes: list[PersonNote] = Field(default_factory=list)


class FinalPlan(BaseModel):
    """最终输出。status 只能由主循环决定，规划不能自封。

    answered 表示“直接回答了一个开放问题”，此时 slots 通常为空，
    citations 是给用户看的来源。
    """
    status: Literal["ok", "answered", "needs_input", "infeasible"]
    date: str | None = None
    participants: list[str] = Field(default_factory=list)
    slots: list[Slot] = Field(default_factory=list)
    total_cost: int | None = None
    message: str = ""
    questions: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)

class Message(BaseModel):
    """聊天里的一条消息。"""
    model_config = ConfigDict(extra="forbid")

    i: int = Field(ge=1)
    who: str = Field(min_length=1)
    min: int = Field(ge=0)
    text: str


class ChatLog(BaseModel):
    """一整段聊天记录，理解层的输入。"""
    model_config = ConfigDict(extra="forbid")

    chat_id: str
    title: str = ""
    date: str | None = None
    messages: list[Message] = Field(default_factory=list)


class StateDelta(BaseModel):
    """理解层的输出：这次消息让状态改变了什么。"""
    model_config = ConfigDict(extra="forbid")

    date: str | None = None
    participants: list[str] = Field(default_factory=list)
    add_constraints: list[Constraint] = Field(default_factory=list)
    drop_constraints: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    person_notes: list[PersonNote] = Field(default_factory=list)


class PlannerDecision(BaseModel):
    """规划层的输出：下一步做什么。没理由的一律拒绝。"""
    model_config = ConfigDict(extra="forbid")

    kind: Literal["act", "final", "ask", "give_up", "answer"]
    action: ActionRequest | None = None
    draft: FinalDraft | None = None
    answer: AnswerDraft | None = None
    questions: list[str] = Field(default_factory=list)
    reason: str = ""

    @model_validator(mode="after")
    def _check_shape(self):
        if self.kind == "act" and self.action is None:
            raise ValueError("kind=act 必须给 action")
        if self.kind == "final" and self.draft is None:
            raise ValueError("kind=final 必须给 draft")
        if self.kind == "answer" and self.answer is None:
            raise ValueError("kind=answer 必须给 answer")
        if self.kind == "ask" and not self.questions:
            raise ValueError("kind=ask 必须给 questions")
        return self



class MessageOut(BaseModel):
    """表达节点的输出：一句话，只允许改写，不许新增事实。"""
    message: str = Field(min_length=1)
