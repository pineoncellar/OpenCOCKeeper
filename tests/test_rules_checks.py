# -*- coding: utf-8 -*-
"""
@File     :   test_rules_checks.py
@Desc     :   检定内核单测：成功等级边界、难度阈值、技能/属性检定、检定项解析、clamp
@Note     :   成功等级逐边界断言（01/96-100/阈值折半）；属性检定目标 = 属性值本身
"""

import pytest

from src.rules.checks import (
    Difficulty,
    SuccessLevel,
    can_push_check,
    combined_skill_check,
    determine_success_level,
    get_difficulty_threshold,
    opposed_check,
    parse_difficulty,
    select_group_luck_entity,
    skill_check,
    stat_check,
)
from src.rules.stats import (
    SKILL_DEFAULTS,
    CheckTarget,
    clamp_stat,
    normalize_target_name,
    resolve_check_target,
)


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


# ============================================
# 成功等级边界
# ============================================

def test_success_level_critical_on_1():
    assert determine_success_level(60, 1) is SuccessLevel.CRITICAL


def test_success_level_extreme_boundary():
    assert determine_success_level(60, 12) is SuccessLevel.EXTREME  # 60//5
    assert determine_success_level(60, 13) is not SuccessLevel.EXTREME


def test_success_level_hard_boundary():
    assert determine_success_level(60, 30) is SuccessLevel.HARD  # 60//2
    assert determine_success_level(60, 31) is not SuccessLevel.HARD


def test_success_level_regular_boundary():
    assert determine_success_level(60, 60) is SuccessLevel.REGULAR
    assert determine_success_level(60, 61) is not SuccessLevel.REGULAR


def test_success_level_fumble_on_100_always():
    assert determine_success_level(60, 100) is SuccessLevel.FUMBLE
    assert determine_success_level(40, 100) is SuccessLevel.FUMBLE


def test_success_level_fumble_on_96_plus_only_when_basis_below_50():
    # 技能值 < 50 时 96-100 均为大失败
    assert determine_success_level(40, 96) is SuccessLevel.FUMBLE
    assert determine_success_level(40, 99) is SuccessLevel.FUMBLE
    assert determine_success_level(49, 96) is SuccessLevel.FUMBLE
    assert determine_success_level(40, 95) is SuccessLevel.FAILURE
    # 技能值 >= 50 时 96-99 仅为普通失败，100 才是大失败
    assert determine_success_level(50, 96) is SuccessLevel.FAILURE
    assert determine_success_level(60, 96) is SuccessLevel.FAILURE
    assert determine_success_level(60, 95) is SuccessLevel.FAILURE
    assert determine_success_level(60, 100) is SuccessLevel.FUMBLE


def test_success_level_required_threshold_drives_fumble_basis():
    # 60 HARD 阈值 30 < 50；掷 97 → 大失败
    assert determine_success_level(60, 97, required_threshold=30) is SuccessLevel.FUMBLE
    # 60 REGULAR 阈值 60 >= 50；掷 97 → 普通失败
    assert determine_success_level(60, 97, required_threshold=60) is SuccessLevel.FAILURE


def test_success_level_zero_skill_never_critical():
    # skill=0 时 5 不为大成功，且 5>max(1,0//5) 判定走失败（非大失败，5<96）
    assert determine_success_level(0, 5) is SuccessLevel.FAILURE


# ============================================
# 难度阈值
# ============================================

def test_difficulty_threshold_halves():
    assert get_difficulty_threshold(60, Difficulty.REGULAR) == 60
    assert get_difficulty_threshold(60, Difficulty.HARD) == 30
    assert get_difficulty_threshold(60, Difficulty.EXTREME) == 12


def test_difficulty_threshold_floor_at_1():
    assert get_difficulty_threshold(1, Difficulty.HARD) == 1
    assert get_difficulty_threshold(1, Difficulty.EXTREME) == 1


def test_parse_difficulty_accepts_string_and_enum():
    assert parse_difficulty("hard") is Difficulty.HARD
    assert parse_difficulty(Difficulty.EXTREME) is Difficulty.EXTREME
    with pytest.raises(ValueError):
        parse_difficulty("impossible")


# ============================================
# 技能 / 属性检定
# ============================================

def test_skill_check_regular_success():
    result = skill_check(60, rng=SeqRng([2, 3]))  # 23 ≤ 60
    assert result.is_success
    assert result.threshold == 60
    assert result.roll_value == 23
    assert result.tens_rolls == [2]


def test_skill_check_hard_difficulty_lowers_threshold():
    # 60 HARD 阈值 30；掷 45 → 失败
    result = skill_check(60, difficulty=Difficulty.HARD, rng=SeqRng([4, 5]))
    assert result.threshold == 30
    assert not result.is_success


def test_skill_check_bonus_dice_applied():
    # 60 常规，奖励骰候选 1 → 最终 13 ≤ 60
    result = skill_check(60, bonus=1, rng=SeqRng([5, 3, 1]))
    assert result.roll_value == 13
    assert result.is_success


def test_stat_check_target_is_stat_value_not_x5():
    # 属性 50 → 目标 50（非 250）；掷 37 ≤ 50 成功
    result = stat_check(50, rng=SeqRng([3, 7]))
    assert result.skill_value == 50
    assert result.is_success


# ============================================
# 检定项解析（别名归一）
# ============================================

def test_normalize_aliases():
    assert normalize_target_name("力量") == ("stat", "STR")
    assert normalize_target_name("str") == ("stat", "STR")
    assert normalize_target_name("理智") == ("san", "理智")
    assert normalize_target_name("SAN") == ("san", "理智")
    assert normalize_target_name("侦查") == ("skill", "侦查")
    assert normalize_target_name("幸运") == ("stat", "LUCK")
    assert normalize_target_name("luck") == ("stat", "LUCK")


def test_resolve_skill_from_table():
    skills = {"侦查": 60, "STR": 50, "力量": 55}
    target = resolve_check_target(skills, "侦查")
    assert target == CheckTarget("skill", "侦查", 60)


def test_resolve_stat_abbrev_preferred_then_chinese():
    skills = {"STR": 50, "力量": 55}
    assert resolve_check_target(skills, "力量").value == 50  # 缩写优先
    skills_no_abbrev = {"力量": 55}
    assert resolve_check_target(skills_no_abbrev, "力量").value == 55


def test_resolve_luck_stat():
    # 幸运作为 stat：英文/中文键任一可解析，检定目标 = 幸运值本身
    assert resolve_check_target({"LUCK": 60}, "幸运") == CheckTarget("stat", "LUCK", 60)
    assert resolve_check_target({"幸运": 60}, "幸运") == CheckTarget("stat", "LUCK", 60)


def test_resolve_san_returns_none_value():
    target = resolve_check_target({}, "理智")
    assert target.kind == "san"
    assert target.value is None


def test_resolve_missing_raises_keyerror():
    with pytest.raises(KeyError):
        resolve_check_target({"侦查": 60}, "御剑术")


def test_resolve_skill_fallback_to_default():
    # 卡上未写但技能默认值表有的技能（拉丁文），按默认 1 解析，不报缺
    assert resolve_check_target({}, "拉丁文") == CheckTarget("skill", "拉丁文", 1)
    assert resolve_check_target({"侦查": 60}, "拉丁语").value == 1


def test_resolve_skill_table_value_overrides_default():
    # 卡上明确写了拉丁文则优先卡值，忽略默认值
    assert resolve_check_target({"拉丁文": 40}, "拉丁文").value == 40


def test_resolve_library_skill_default():
    # 图书馆（含'图书馆使用'别名）按 CoC 7th 标准默认 20
    assert resolve_check_target({}, "图书馆").value == 20
    assert resolve_check_target({}, "图书馆使用").value == 20


# ============================================
# clamp 与 applied_delta
# ============================================

def test_clamp_to_low():
    assert clamp_stat(2, -5, high=12) == (-2, 0)


def test_clamp_to_high():
    assert clamp_stat(10, 5, high=12) == (2, 12)


def test_clamp_within_bounds_unchanged():
    assert clamp_stat(5, 3, high=12) == (3, 8)


def test_clamp_no_high_is_unbounded():
    # 决策 D6：high=None / <=0 视为无上界，正向放行不截断
    assert clamp_stat(10, 5, high=None) == (5, 15)
    assert clamp_stat(10, 5, high=0) == (5, 15)


# ============================================
# 难度解耦：不再对阈值二次除法
# ============================================

def test_hard_difficulty_level_matches_required():
    # skill=60 HARD 阈值 30；掷 25 → 达成 HARD，达标且生效 HARD
    result = skill_check(60, difficulty=Difficulty.HARD, rng=SeqRng([2, 5]))
    assert result.threshold == 30
    assert result.roll_value == 25
    assert result.achieved_level is SuccessLevel.HARD
    assert result.success_level is SuccessLevel.HARD
    assert result.is_success is True


def test_hard_difficulty_extreme_roll_stays_extreme():
    # skill=60 HARD 阈值 30；掷 12 → 极难（12<=60//5）高于所需难度，仍成功
    result = skill_check(60, difficulty=Difficulty.HARD, rng=SeqRng([1, 2]))
    assert result.threshold == 30
    assert result.achieved_level is SuccessLevel.EXTREME
    assert result.success_level is SuccessLevel.EXTREME
    assert result.is_success is True


def test_hard_difficulty_regular_achieved_but_failed_required():
    # skill=60 HARD 阈值 30；掷 45 → 达成 REGULAR 但未达 HARD，生效为 FAILURE
    result = skill_check(60, difficulty=Difficulty.HARD, rng=SeqRng([4, 5]))
    assert result.threshold == 30
    assert result.achieved_level is SuccessLevel.REGULAR
    assert result.success_level is SuccessLevel.FAILURE
    assert result.is_success is False


def test_hard_difficulty_fumble_when_threshold_below_50():
    # skill=55 HARD 阈值 27 < 50；掷 97 → 大失败
    result = skill_check(55, difficulty=Difficulty.HARD, rng=SeqRng([9, 7]))
    assert result.threshold == 27
    assert result.success_level is SuccessLevel.FUMBLE
    assert result.is_fumble is True


def test_regular_difficulty_roll_97_not_fumble_when_skill_ge_50():
    # skill=55 REGULAR 阈值 55 >= 50；掷 97 → 普通失败而非大失败
    result = skill_check(55, difficulty=Difficulty.REGULAR, rng=SeqRng([9, 7]))
    assert result.threshold == 55
    assert result.success_level is SuccessLevel.FAILURE
    assert result.is_fumble is False


# ============================================
# 属性检定支持奖惩骰
# ============================================

def test_stat_check_bonus_dice():
    # 属性 50，基准 55（失败）与奖励十位 15（成功）取小 → 15
    result = stat_check(50, bonus=1, rng=SeqRng([5, 5, 1]))
    assert result.roll_value == 15
    assert result.is_success is True


def test_stat_check_penalty_dice():
    # 属性 50，基准 15（成功）与惩罚十位 95（失败）取大 → 95
    result = stat_check(50, penalty=1, rng=SeqRng([1, 5, 9]))
    assert result.roll_value == 95
    assert result.is_success is False


# ============================================
# 完整基础技能默认表与专攻前缀
# ============================================

def test_full_skill_defaults_table():
    assert SKILL_DEFAULTS["聆听"] == 20
    assert SKILL_DEFAULTS["侦查"] == 25
    assert SKILL_DEFAULTS["图书馆使用"] == 20
    assert SKILL_DEFAULTS["斗殴"] == 25
    assert SKILL_DEFAULTS["取悦"] == 15
    assert SKILL_DEFAULTS["恐吓"] == 15
    assert SKILL_DEFAULTS["急救"] == 30
    assert SKILL_DEFAULTS["克苏鲁神话"] == 0
    assert SKILL_DEFAULTS["游泳"] == 20
    assert SKILL_DEFAULTS["投掷"] == 20
    assert SKILL_DEFAULTS["手枪"] == 20
    assert SKILL_DEFAULTS["步枪/霰弹枪"] == 25
    assert SKILL_DEFAULTS["汽车驾驶"] == 20
    assert SKILL_DEFAULTS["锁匠"] == 1
    assert SKILL_DEFAULTS["医学"] == 1
    assert SKILL_DEFAULTS["拉丁文"] == 1
    assert resolve_check_target({}, "聆听").value == 20
    assert resolve_check_target({}, "侦查").value == 25


def test_skill_defaults_with_specialty_prefix():
    assert resolve_check_target({}, "科学(生物学)").value == 1
    assert resolve_check_target({}, "艺术和手艺(绘画)").value == 5
    assert resolve_check_target({}, "技艺(绘画)").value == 5
    assert resolve_check_target({}, "语言(法语)").value == 1
    assert resolve_check_target({}, "生存(沙漠)").value == 10
    assert resolve_check_target({}, "操纵(机械)").value == 1
    assert resolve_check_target({}, "学识(神秘学)").value == 1


# ============================================
# 双向别名解析与动态技能
# ============================================

def test_resolve_alias_bidirectional_from_card():
    # 卡上存 图书馆利用: 65，查询标准名或另一别名能命中 65 而非回落默认 20
    card = {"图书馆利用": 65}
    assert resolve_check_target(card, "图书馆使用").value == 65
    assert resolve_check_target(card, "图书馆").value == 65
    # 卡上存全角括号变体，查询半角/标准名命中
    card2 = {"格斗（斗殴）": 70}
    assert resolve_check_target(card2, "斗殴").value == 70
    assert resolve_check_target(card2, "格斗(斗殴)").value == 70
    # 反向：卡上存标准名，查询别名
    assert resolve_check_target({"侦查": 55}, "侦察").value == 55
    assert resolve_check_target({"取悦": 40}, "魅惑").value == 40
    assert resolve_check_target({"锁匠": 30}, "撬锁").value == 30
    assert resolve_check_target({"动物驯养": 45}, "驯兽").value == 45
    assert resolve_check_target({"拉丁文": 35}, "拉丁语").value == 35
    assert resolve_check_target({"母语": 80}, "语言(母语)").value == 80
    assert resolve_check_target({"汽车驾驶": 30}, "驾车").value == 30
    assert resolve_check_target({"刀剑": 50}, "剑术").value == 50


def test_resolve_dynamic_dodge_and_native_language():
    assert resolve_check_target({"DEX": 60}, "闪避").value == 30
    assert resolve_check_target({"敏捷": 65}, "闪避").value == 32
    assert resolve_check_target({"EDU": 70}, "母语").value == 70
    assert resolve_check_target({"教育": 75}, "语言(母语)").value == 75
    # 卡上显式写了闪避则优先卡值
    assert resolve_check_target({"闪避": 50, "DEX": 60}, "闪避").value == 50
    with pytest.raises(KeyError):
        resolve_check_target({}, "闪避")


# ============================================
# 对抗检定
# ============================================

def test_opposed_both_fail_no_winner():
    r = opposed_check(
        30, 30,
        a_difficulty=Difficulty.HARD, b_difficulty=Difficulty.HARD,
        rng=SeqRng([9, 0, 9, 0]),
    )
    assert r.winner == "none"
    assert r.tiebreak == ""


def test_opposed_higher_level_wins():
    # 双方均掷 10：60 为极难（10<=12），40 为困难（10<=20）→ a 胜
    r = opposed_check(60, 40, rng=SeqRng([1, 0, 1, 0]))
    assert r.winner == "a"
    assert r.tiebreak == "level"
    assert r.a_check.success_level is SuccessLevel.EXTREME
    assert r.b_check.success_level is SuccessLevel.HARD


def test_opposed_same_level_higher_skill_value_wins():
    # 双方均达成 REGULAR；a 原值 60 > b 原值 50 → a 胜
    r = opposed_check(60, 50, rng=SeqRng([5, 5, 4, 0]))
    assert r.a_check.success_level is SuccessLevel.REGULAR
    assert r.b_check.success_level is SuccessLevel.REGULAR
    assert r.winner == "a"
    assert r.tiebreak == "skill_value"


def test_opposed_reroll_lower_wins():
    # 技能值相同且同级 → 各掷 1D100，a 掷 10 < b 掷 50
    r = opposed_check(60, 60, rng=SeqRng([3, 0, 3, 0, 1, 0, 5, 0]))
    assert r.reroll_a == 10 and r.reroll_b == 50
    assert r.winner == "a"
    assert r.tiebreak == "reroll"


def test_opposed_reroll_stalemate():
    r = opposed_check(60, 60, rng=SeqRng([3, 0, 3, 0, 2, 0, 2, 0]))
    assert r.reroll_a == 20 and r.reroll_b == 20
    assert r.winner == "tie"
    assert r.tiebreak == "stalemate"


def test_opposed_no_reroll_stalemate():
    r = opposed_check(60, 60, allow_reroll=False, rng=SeqRng([3, 0, 3, 0]))
    assert r.winner == "tie"
    assert r.tiebreak == "stalemate"
    assert r.reroll_a is None and r.reroll_b is None


# ============================================
# 组合技能检定
# ============================================

def test_combined_check_all_mode_success():
    # 只掷一次：15 <= 60 且 15 <= 20 → 全成功
    r = combined_skill_check(
        [("侦查", 60), ("聆听", 20)], mode="all", rng=SeqRng([1, 5])
    )
    assert r.roll_value == 15
    assert len(r.entries) == 2
    assert all(e["is_success"] for e in r.entries)
    assert r.entries[0]["success_level"] is SuccessLevel.HARD
    assert r.is_success is True


def test_combined_check_all_vs_any_differ():
    # 掷 30：侦查 60 成功，聆听 20 失败
    r_all = combined_skill_check(
        [("侦查", 60), ("聆听", 20)], mode="all", rng=SeqRng([3, 0])
    )
    assert r_all.is_success is False
    assert r_all.entries[0]["is_success"] is True
    assert r_all.entries[1]["is_success"] is False
    r_any = combined_skill_check(
        [("侦查", 60), ("聆听", 20)], mode="any", rng=SeqRng([3, 0])
    )
    assert r_any.is_success is True


def test_combined_check_invalid_mode_raises():
    with pytest.raises(ValueError):
        combined_skill_check([("侦查", 60)], mode="some", rng=SeqRng([1, 0]))


# ============================================
# 孤注一掷守卫
# ============================================

def test_can_push_rejects_san_and_luck():
    assert can_push_check("san", "理智")[0] is False
    assert can_push_check("skill", "LUCK")[0] is False
    assert can_push_check("stat", "幸运")[0] is False


def test_can_push_rejects_combat_skills():
    for name in ("斗殴", "格斗", "闪避", "手枪", "步枪", "刀剑", "斧", "投掷"):
        allowed, reason = can_push_check("skill", name)
        assert allowed is False
        assert reason
    assert can_push_check("skill", "格斗(刀剑)")[0] is False
    assert can_push_check("skill", "射击(手枪)")[0] is False
    assert can_push_check("skill", "射击（步枪/霰弹枪）")[0] is False
    assert can_push_check("skill", "剑")[0] is False


def test_can_push_rejects_after_fumble():
    allowed, reason = can_push_check(
        "skill", "侦查", prev_level=SuccessLevel.FUMBLE
    )
    assert allowed is False
    assert reason


def test_can_push_allows_normal_skill_and_stat():
    assert can_push_check("skill", "侦查")[0] is True
    assert can_push_check("skill", "图书馆使用")[0] is True
    assert can_push_check("stat", "STR")[0] is True
    assert can_push_check(
        "skill", "侦查", prev_level=SuccessLevel.REGULAR
    )[0] is True


# ============================================
# 群体幸运选人
# ============================================

def test_select_group_luck_entity_min_luck():
    entities = [
        {"id": "a", "attributes_and_skills": {"LUCK": 60}},
        {"id": "b", "attributes_and_skills": {"幸运": 35}},
        {"id": "c", "attributes_and_skills": {}},
    ]
    chosen = select_group_luck_entity(entities)
    assert chosen["id"] == "b"


def test_select_group_luck_entity_none_when_no_valid():
    assert select_group_luck_entity([]) is None
    assert select_group_luck_entity(
        [
            {"id": "a", "attributes_and_skills": {}},
            {"id": "b", "attributes_and_skills": {"LUCK": "abc"}},
        ]
    ) is None
