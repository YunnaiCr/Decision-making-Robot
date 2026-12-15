"""忌口判定：命中优先级、未命中一律未核实、判据范围由 pool 决定。"""

from group_agent.models import Candidate, Preference, FinalDraft, Slot
from group_agent.verifier import verify


def shop(place_id: str, name: str, tags: list[str]) -> Candidate:
    return Candidate(place_id=place_id, name=name, category="restaurant", tags=tags)


HOTPOT = shop("amap-hotpot", "蜀香火锅", ["hotpot", "spicy"])
NOODLE = shop("amap-noodle", "阿婆面馆", ["noodle", "chinese"])


def draft_of(place: Candidate) -> FinalDraft:
    return FinalDraft(
        participants=["小明"],
        slots=[Slot(start_min=1080, end_min=1200, activity="dinner",
                    place_id=place.place_id, place_name=place.name)],
    )


def spicy_rule() -> list[Preference]:
    return [Preference(id="c1", severity="hard", evidence="小李不能吃辣", avoid=["spicy"])]


def test_remote_place_with_avoided_tag_is_blocked():
    """池子里一个本地标签都没有时，明确标了 spicy 的店也必须被拦住。"""
    result = verify(spicy_rule(), draft_of(HOTPOT), {HOTPOT.place_id: HOTPOT}, [HOTPOT])
    assert result.passed is False
    assert "spicy" in result.violations[0].detail


def test_no_hit_is_undecided_not_passed():
    """没有命中不等于安全：只能说未核实，不能说通过。"""
    result = verify(spicy_rule(), draft_of(NOODLE), {NOODLE.place_id: NOODLE}, [NOODLE, HOTPOT])
    assert result.passed is True
    assert len(result.undecided) == 1
    assert "未核实" in result.undecided[0].detail


def test_unknown_dimension_says_so():
    """整个池子都没标过这个标签时，理由要说「没有任何候选标注」，而不是「没标」。"""
    rule = [Preference(id="c1", severity="hard", evidence="别点海鲜", avoid=["seafood"])]
    result = verify(rule, draft_of(NOODLE), {NOODLE.place_id: NOODLE}, [NOODLE])
    assert result.passed is True
    assert "没有任何候选标注" in result.undecided[0].detail
