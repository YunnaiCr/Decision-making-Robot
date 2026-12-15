"""校验：只跑纯函数，不调大模型。"""

from collections.abc import Iterable

from .models import (
    Activity,
    Availability,
    Budget,
    Candidate,
    Constraint,
    FinalDraft,
    Preference,
    VerificationResult,
    Verdict,
)

# slot.attrs 里放每人费用的键名。
PRICE_KEY = "cost_per_person"


def check_budget(c: Budget, draft: FinalDraft, places: dict[str, Candidate]) -> Verdict:
    """预算：从 attrs 里取每人费用。取不到返回 None（无法判定）。"""
    if not draft.slots:
        return Verdict(constraint_id=c.id, ok=None, detail="还没有方案")

    per_person = 0
    for slot in draft.slots:
        price = slot.attrs.get(PRICE_KEY)
        if price is None:
            where = slot.place_name or slot.place_id or "某个活动"
            return Verdict(constraint_id=c.id, ok=None, detail=f"{where} 没有价格")
        per_person += price

    headcount = max(len(draft.participants), 1)
    total = per_person * headcount

    if c.per_person_max is not None and per_person > c.per_person_max:
        return Verdict(
            constraint_id=c.id,
            ok=False,
            detail=f"人均 {per_person} 超过上限 {c.per_person_max}（{headcount} 人）",
        )
    if c.total_max is not None and total > c.total_max:
        return Verdict(
            constraint_id=c.id,
            ok=False,
            detail=f"总价 {total} 超过上限 {c.total_max}",
        )
    return Verdict(
        constraint_id=c.id,
        ok=True,
        detail=f"人均 {per_person}，总价 {total}（{headcount} 人）",
    )


def check_preference(
    c: Preference,
    draft: FinalDraft,
    places: dict[str, Candidate],
    pool_tags: set[str],
) -> Verdict:
    """偏好：只有 avoid 参与校验（先看命中，再谈有没有这个维度的数据）；want 只作参考。

    顺序很重要：命中就是命中，跟认不认得这个标签无关。否则把本地数据撤掉之后，
    一家明确标了 spicy 的远程店会因为「没有任何候选标过 spicy」被直接放过。

    没命中也不等于安全：拿不到成分证据就只能说未核实，所以结尾返回 None。
    """
    if not c.avoid:
        return Verdict(constraint_id=c.id, ok=True, detail="偏好只作参考")
    for slot in draft.slots:
        if slot.place_id is None:
            return Verdict(constraint_id=c.id, ok=None, detail="这个活动没有 place_id")
        place = places.get(slot.place_id)
        if place is None:
            return Verdict(constraint_id=c.id, ok=None, detail=f"缺 {slot.place_id} 的资料")
        hit = set(c.avoid) & set(place.tags)
        if hit:
            return Verdict(constraint_id=c.id, ok=False, detail=f"{place.name} 命中 {sorted(hit)}")

    unknown = sorted(set(c.avoid) - pool_tags)
    if unknown:
        return Verdict(
            constraint_id=c.id,
            ok=None,
            detail="没有任何候选标注 " + "/".join(unknown) + "，没法判定",
        )
    return Verdict(constraint_id=c.id, ok=None, detail="候选没有提供成分资料，未核实")


def check_availability(c: Availability, draft: FinalDraft, places: dict[str, Candidate]) -> Verdict:
    """时间窗：所有安排都必须落在空闲区间内。和参与者无关时直接通过。"""
    named = set(c.who)
    if named and not (named & set(draft.participants)):
        return Verdict(constraint_id=c.id, ok=True, detail="这条约束和当前参与者无关")

    for slot in draft.slots:
        if slot.start_min < c.free_start_min or slot.end_min > c.free_end_min:
            where = slot.place_name or slot.activity
            return Verdict(
                constraint_id=c.id,
                ok=False,
                detail=f"{where} 超出 {c.free_start_min}-{c.free_end_min} 的空闲区间",
            )
    return Verdict(constraint_id=c.id, ok=True)


def check_activity(c: Activity, draft: FinalDraft, places: dict[str, Candidate]) -> Verdict:
    """方案里必须出现的活动，缺一个就打回。"""
    if not draft.slots:
        return Verdict(constraint_id=c.id, ok=None, detail="还没有方案")
    have = {s.activity for s in draft.slots}
    missing = [w for w in c.want if w not in have]
    if missing:
        return Verdict(
            constraint_id=c.id,
            ok=False,
            detail=f"方案里缺少 {missing}，现在只有 {sorted(have)}",
        )
    return Verdict(constraint_id=c.id, ok=True)


# 约束种类 -> 检查函数。加一种约束就在这里注册。
CHECKERS = {
    "budget": check_budget,
    "preference": check_preference,
    "activity": check_activity,
    "availability": check_availability,
}


def verify(
    constraints: list[Constraint],
    draft: FinalDraft,
    places: dict[str, Candidate],
    pool: Iterable[Candidate],
) -> VerificationResult:
    """只查硬约束。软约束不进这里。

    pool 是判据范围：本次运行能看到的全部候选（注入的池 + 已登记的远程）。
    调用方传整个池，别只传这个方案用到的几个——否则「别吃火锅」会因为这次
    没查到火锅店而被判成「我们没有这个维度的数据」。
    """
    pool_tags = {tag for place in pool for tag in place.tags}
    violations: list[Verdict] = []
    undecided: list[Verdict] = []

    for c in constraints:
        if c.severity != "hard":
            continue
        checker = CHECKERS.get(c.kind)
        if checker is None:
            continue
        if c.kind == "preference":
            verdict = check_preference(c, draft, places, pool_tags)
        else:
            verdict = checker(c, draft, places)
        if verdict.ok is False:
            violations.append(verdict)
        elif verdict.ok is None:
            undecided.append(verdict)

    return VerificationResult(
        passed=not violations,
        violations=violations,
        undecided=undecided,
    )
