# -*- coding: utf-8 -*-
"""
@File     :   test_combat.py
@Desc     :   战斗规则内核单测：先攻排序、对抗比较、故障、贯穿/钝击伤害、重伤濒死级联
@Note     :   覆盖决策要点——闪避平级防守方胜、反击平局攻方胜、贯穿满额+加骰、
             钝击极限取满不掷骰、重伤按净伤达到半血判定且护甲全挡不判、HP 归零重伤濒死
"""

import pytest

from src.rules.checks import SuccessLevel
from src.rules.combat import (
    ATTACK_KINDS,
    ATTACK_MELEE,
    ATTACK_RANGED,
    Combatant,
    DAMAGE_BLUNT,
    DAMAGE_IMPALING,
    DAMAGE_TYPES,
    DEFENSE_COUNTERATTACK,
    DEFENSE_DODGE,
    DEFENSE_NONE,
    TAG_DYING,
    TAG_MAJOR_WOUND,
    TAG_PRONE,
    TAG_UNCONSCIOUS,
    check_malfunction,
    compare_success_levels,
    dexterity_order,
    expression_max,
    maneuver_build_penalty,
    opposed_combat,
    resolve_physical_cascade,
    roll_damage_result,
)


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)

    def shuffle(self, items):
        # 状态：随机破局由 rng.shuffle 驱动，测试桩保持原序保证可复现断言
        pass


# ============================================
# DEX 先攻排序
# ============================================

def _cs(entity_id, dex, fight=0, shoot=0, ready=False):
    return Combatant(entity_id, dex, fight, shoot, ready)


def test_initiative_ordered_by_dex_desc():
    order = dexterity_order(
        [_cs("a", 40), _cs("b", 70), _cs("c", 55)], rng=SeqRng([])
    )
    assert [e.entity_id for e in order] == ["b", "c", "a"]


def test_initiative_ready_gun_plus_50():
    # 敏捷 30 的枪手拔枪待击（生效 80）压过敏捷 60 的徒手者
    order = dexterity_order(
        [_cs("slow_gun", 30, ready=True), _cs("fast_unarmed", 60)], rng=SeqRng([])
    )
    assert [e.entity_id for e in order] == ["slow_gun", "fast_unarmed"]
    assert order[0].effective_dex == 80


def test_initiative_tiebreak_by_fight_skill_melee():
    # 近战平局按格斗技能定序：格斗 65 的先于格斗 40
    order = dexterity_order(
        [_cs("a", 50, fight=40), _cs("b", 50, fight=65)], ranged=False, rng=SeqRng([])
    )
    assert [e.entity_id for e in order] == ["b", "a"]


def test_initiative_tiebreak_by_shoot_skill_ranged():
    # 远程平局按射击技能定序
    order = dexterity_order(
        [_cs("a", 50, shoot=40), _cs("b", 50, shoot=65)], ranged=True, rng=SeqRng([])
    )
    assert [e.entity_id for e in order] == ["b", "a"]


def test_initiative_tiebreak_random_when_ties():
    # 生效 DEX 相等、战斗技能也相等时随机破局——只断言成员集合与头名稳定，
    # 不承诺具体随机序列，避免脆弱断言
    order = dexterity_order(
        [_cs("a", 50, fight=50), _cs("b", 50, fight=50), _cs("c", 80)],
        rng=SeqRng([]),
    )
    assert [e.entity_id for e in order][0] == "c"
    assert {e.entity_id for e in order[1:]} == {"a", "b"}


# ============================================
# 对抗成功等级比较
# ============================================

def test_compare_levels_relative():
    assert compare_success_levels(SuccessLevel.EXTREME, SuccessLevel.REGULAR) == 1
    assert compare_success_levels(SuccessLevel.REGULAR, SuccessLevel.REGULAR) == 0
    assert compare_success_levels(SuccessLevel.FAILURE, SuccessLevel.HARD) == -1


def test_opposed_dodge_defender_wins_on_tie():
    # CoC 7th 闪避平级防守方胜：防守方常规成功但攻击方困难成功 → 攻击方严格更高仍命中
    r = opposed_combat(SuccessLevel.HARD, SuccessLevel.REGULAR, DEFENSE_DODGE)
    assert r["attacker_hits"] is True and r["defender_evades"] is False
    # 防守方极难 > 攻击方常规 → 成功闪开
    r2 = opposed_combat(SuccessLevel.REGULAR, SuccessLevel.EXTREME, DEFENSE_DODGE)
    assert r2["attacker_hits"] is False and r2["defender_evades"] is True
    # 同级平局 → 防守方闪开
    r3 = opposed_combat(SuccessLevel.REGULAR, SuccessLevel.REGULAR, DEFENSE_DODGE)
    assert r3["attacker_hits"] is False and r3["defender_evades"] is True


def test_opposed_counterattack_tie_attacker_wins():
    # 反击平局攻击方胜：同档时反击不成立
    r = opposed_combat(SuccessLevel.HARD, SuccessLevel.HARD, DEFENSE_COUNTERATTACK)
    assert r["attacker_hits"] is True and r["counter_hits"] is False
    # 防守方严格大于才反击命中
    r2 = opposed_combat(
        SuccessLevel.HARD, SuccessLevel.CRITICAL, DEFENSE_COUNTERATTACK
    )
    assert r2["attacker_hits"] is False and r2["counter_hits"] is True


def test_opposed_no_defense_hits_on_success():
    r = opposed_combat(SuccessLevel.REGULAR, SuccessLevel.CRITICAL, DEFENSE_NONE)
    assert r["attacker_hits"] is True


def test_opposed_attacker_failure_misses():
    r = opposed_combat(SuccessLevel.FAILURE, SuccessLevel.REGULAR, DEFENSE_DODGE)
    assert r["attacker_hits"] is False and r["attacker_failed"] is True


def test_opposed_fumble_marked():
    r = opposed_combat(SuccessLevel.FUMBLE, SuccessLevel.CRITICAL, DEFENSE_COUNTERATTACK)
    assert r["attacker_fumbled"] is True and r["attacker_hits"] is False


def test_opposed_counterattack_wins_when_attacker_fails():
    # 攻击失败而防守方成功 → 反击方胜；双方均失败则均未命中
    r = opposed_combat(
        SuccessLevel.FAILURE, SuccessLevel.REGULAR, DEFENSE_COUNTERATTACK
    )
    assert r["counter_hits"] is True and r["attacker_hits"] is False
    r2 = opposed_combat(
        SuccessLevel.FUMBLE, SuccessLevel.EXTREME, DEFENSE_COUNTERATTACK
    )
    assert r2["counter_hits"] is True and r2["attacker_hits"] is False
    r3 = opposed_combat(
        SuccessLevel.FAILURE, SuccessLevel.FAILURE, DEFENSE_COUNTERATTACK
    )
    assert r3["counter_hits"] is False and r3["attacker_hits"] is False


def test_opposed_unknown_defense_raises():
    with pytest.raises(ValueError):
        opposed_combat(SuccessLevel.REGULAR, SuccessLevel.REGULAR, "parry")


def test_check_malfunction_threshold():
    assert check_malfunction(50, 50) is True
    assert check_malfunction(49, 50) is False
    assert check_malfunction(100, None) is False


def test_attack_and_damage_constants():
    assert ATTACK_KINDS == frozenset({ATTACK_MELEE, ATTACK_RANGED})
    assert DAMAGE_TYPES == frozenset({DAMAGE_IMPALING, DAMAGE_BLUNT})


def test_rules_package_exports_new_combat_names():
    import src.rules as rules

    for name in (
        "ATTACK_MELEE", "ATTACK_RANGED", "ATTACK_KINDS",
        "DAMAGE_IMPALING", "DAMAGE_BLUNT", "DAMAGE_TYPES",
        "check_malfunction",
    ):
        assert name in rules.__all__ and hasattr(rules, name)


# ============================================
# 战技体格拦截
# ============================================

def test_maneuver_intercept_when_defender_much_bigger():
    r = maneuver_build_penalty(attacker_build=1, defender_build=4)
    assert r["intercept"] is True and r["penalty_dice"] == 0


def test_maneuver_penalty_when_build_disadvantage():
    r = maneuver_build_penalty(attacker_build=1, defender_build=3)
    assert r["intercept"] is False and r["penalty_dice"] == 2
    r2 = maneuver_build_penalty(attacker_build=2, defender_build=3)
    assert r2["penalty_dice"] == 1


def test_maneuver_no_penalty_on_even_or_advantage():
    r = maneuver_build_penalty(attacker_build=3, defender_build=1)
    assert r["intercept"] is False and r["penalty_dice"] == 0


# ============================================
# 贯穿与伤害结算
# ============================================

def test_expression_max_resolves():
    assert expression_max("1D6") == 6
    assert expression_max("2D6+2") == 14
    assert expression_max("1D6+1D4") == 10
    assert expression_max("1D6-1") == 5
    assert expression_max("5") == 5


def test_expression_max_negative_bonus():
    # 负加成取最大可能值：-1→-1，-1D4 取最小扣减即 -1
    assert expression_max("-1") == -1
    assert expression_max("-2") == -2
    assert expression_max("-1D4") == -1


def test_expression_max_invalid_raises():
    with pytest.raises(ValueError):
        expression_max("abc")


def test_damage_regular_roll():
    r = roll_damage_result("1D6", SuccessLevel.REGULAR, rng=SeqRng([4]))
    assert r.rolled == 4 and r.impale is False and r.total == 4


def test_damage_impale_max_plus_rolled():
    # 极难成功贯穿：满额 6 + 掷骰 4 = 10
    r = roll_damage_result("1D6", SuccessLevel.EXTREME, rng=SeqRng([4]))
    assert r.impale is True and r.total == 10
    r2 = roll_damage_result("1D6", SuccessLevel.CRITICAL, rng=SeqRng([4]))
    assert r2.impale is True and r2.total == 10


def test_damage_hard_success_not_impale():
    r = roll_damage_result("1D8", SuccessLevel.HARD, rng=SeqRng([7]))
    assert r.impale is False and r.total == 7


def test_damage_counterattack_capped_to_regular():
    # 反击锁定常规成功：不贯穿、只掷常规武器骰 + DB 骰
    rng = SeqRng([4, 2])
    r = roll_damage_result(
        "1D6", SuccessLevel.EXTREME, rng=rng,
        damage_bonus="1D4", is_counterattack=True,
    )
    assert r.impale is False and r.extreme_damage is False
    assert r.rolled == 4 and r.bonus_rolled == 2 and r.total == 6
    assert rng._values == []


def test_damage_blunt_extreme_takes_max_without_rolling():
    # 钝击极限伤害=满额武器+DB 上限，不额外掷骰
    r = roll_damage_result(
        "1D6", SuccessLevel.EXTREME, rng=SeqRng([]),
        damage_bonus="+1D4", damage_type=DAMAGE_BLUNT,
    )
    assert r.impale is False and r.extreme_damage is True
    assert r.max_value == 6 and r.bonus_max == 4 and r.total == 10
    assert r.damage_type == DAMAGE_BLUNT and r.rolled == 0


def test_damage_impaling_never_rerolls_bonus():
    # 贯穿=满额武器+DB 上限+额外一次武器掷骰，绝不重复掷 DB
    rng = SeqRng([4, 99])
    r = roll_damage_result(
        "1D6", SuccessLevel.CRITICAL, rng=rng, damage_bonus="1D4",
    )
    assert r.impale is True and r.extreme_damage is True
    assert r.total == 6 + 4 + 4
    assert rng._values == [99]


def test_damage_regular_with_positive_and_negative_bonus():
    r = roll_damage_result(
        "1D6", SuccessLevel.REGULAR, rng=SeqRng([4, 2]),
        damage_bonus="+1D4",
    )
    assert r.total == 6 and r.bonus_rolled == 2 and r.damage_bonus == "1D4"
    r2 = roll_damage_result(
        "1D6", SuccessLevel.REGULAR, rng=SeqRng([4]),
        damage_bonus="-2",
    )
    assert r2.total == 2
    # 负加成使总伤为负时钳位为 0
    r3 = roll_damage_result(
        "1D6", SuccessLevel.REGULAR, rng=SeqRng([1]),
        damage_bonus="-3",
    )
    assert r3.total == 0


def test_damage_blunt_extreme_negative_bonus_clamped():
    r = roll_damage_result(
        "1D6", SuccessLevel.EXTREME, rng=SeqRng([]),
        damage_bonus="-1D4", damage_type=DAMAGE_BLUNT,
    )
    assert r.bonus_max == -1 and r.total == 5


# ============================================
# 重伤与濒死级联
# ============================================

def _cascade(**kw):
    base = dict(hp_old=10, hp_max=10, armor=0, damage_total=0, con=50, rng=None)
    base.update(kw)
    return resolve_physical_cascade(**base)


def test_cascade_no_damage_no_tags():
    r = _cascade(damage_total=2)
    assert r["net_damage"] == 2 and r["major_wound"] is False
    assert r["hp_new"] == 8 and r["tags"] == []


def test_cascade_major_wound_con_fail_unconscious():
    # 骰点 6 >= 半血 5，CON 常规检定失败 → 重伤倒地 + 昏迷；骰序 [6, 6] = 66 > 50
    r = _cascade(damage_total=6, rng=SeqRng([6, 6]))
    assert r["major_wound"] is True and r["unconscious"] is True
    assert r["prone"] is True
    assert TAG_MAJOR_WOUND in r["tags"] and TAG_UNCONSCIOUS in r["tags"]
    assert TAG_PRONE in r["tags"]
    assert r["con_check"]["threshold"] == 50
    assert r["con_check"]["success_level_label"] == "失败"


def test_cascade_major_wound_con_success_stays_awake():
    # CON 常规成功（25 <= 50）→ 重伤倒地但不昏迷；骰序 [2, 5] = 25
    r = _cascade(damage_total=6, rng=SeqRng([2, 5]))
    assert r["major_wound"] is True and r["unconscious"] is False
    assert r["prone"] is True
    assert TAG_MAJOR_WOUND in r["tags"] and TAG_UNCONSCIOUS not in r["tags"]
    assert TAG_PRONE in r["tags"]
    assert r["con_check"]["threshold"] == 50


def test_cascade_hp_zero_without_major_unconscious():
    # hp 3 吃 3 点（< 半血 5 不构成重伤）→ 归零但只昏迷不濒死
    r = _cascade(hp_old=3, hp_max=10, damage_total=3)
    assert r["dying"] is False and r["unconscious"] is True
    assert TAG_UNCONSCIOUS in r["tags"] and TAG_DYING not in r["tags"]


def test_cascade_hp_zero_with_major_dying():
    # 重伤（6 >= 5）且 hp 归零 → 濒死
    r = _cascade(hp_old=4, hp_max=10, damage_total=6)
    assert r["dying"] is True
    assert TAG_DYING in r["tags"] and TAG_MAJOR_WOUND in r["tags"]


def test_cascade_hp_zero_with_previous_major_dying():
    # 此前已受重伤（already_major_wound）+ 本次 hp 归零（伤害不足半血）→ 濒死
    r = _cascade(
        hp_old=3, hp_max=10, damage_total=3, already_major_wound=True,
    )
    assert r["dying"] is True


def test_cascade_armor_fully_absorbs_no_major():
    # 护甲吞噬全部伤害（净伤 0）→ 不判重伤、无 Tag
    r = _cascade(hp_old=10, hp_max=10, damage_total=6, armor=6)
    assert r["net_damage"] == 0 and r["major_wound"] is False and r["tags"] == []


def test_cascade_armor_partial_reduces_hp():
    # 状态：6 点伤害被 4 点护甲吸收后净伤 2 不足半血 5，不判重伤也无 Tag
    r = _cascade(hp_old=10, hp_max=10, damage_total=6, armor=4)
    assert r["armor_abs"] == 4 and r["net_damage"] == 2
    assert r["hp_new"] == 8
    assert r["major_wound"] is False and r["tags"] == []