# -*- coding: utf-8 -*-
"""
@File     :   test_rules_derived.py
@Desc     :   衍生属性单测：表 1 伤害加值/体格、移动力与年龄修正、HP/MP/SAN 上限
@Note     :   纯函数逐档位断言；覆盖 >204 递进公式与克苏鲁神话对理智上限的联动
"""

from src.rules.derived import (
    calc_damage_bonus_and_build,
    calc_hp_max,
    calc_mov,
    calc_mp_max,
    calc_san_max,
    derive_entity_stats,
)


# ============================================
# 伤害加值与体格（表 1）
# ============================================

def test_damage_bonus_build_fixed_tiers():
    assert calc_damage_bonus_and_build(30, 34) == ("-2", -2)   # 64
    assert calc_damage_bonus_and_build(30, 35) == ("-1", -1)   # 65
    assert calc_damage_bonus_and_build(40, 44) == ("-1", -1)   # 84
    assert calc_damage_bonus_and_build(45, 40) == ("0", 0)     # 85
    assert calc_damage_bonus_and_build(60, 64) == ("0", 0)     # 124
    assert calc_damage_bonus_and_build(65, 60) == ("+1D4", 1)  # 125
    assert calc_damage_bonus_and_build(80, 84) == ("+1D4", 1)  # 164
    assert calc_damage_bonus_and_build(85, 80) == ("+1D6", 2)  # 165
    assert calc_damage_bonus_and_build(100, 104) == ("+1D6", 2)  # 204


def test_damage_bonus_build_progression_above_204():
    assert calc_damage_bonus_and_build(105, 100) == ("+2D6", 3)  # 205
    assert calc_damage_bonus_and_build(140, 144) == ("+2D6", 3)  # 284
    assert calc_damage_bonus_and_build(145, 140) == ("+3D6", 4)  # 285
    assert calc_damage_bonus_and_build(180, 184) == ("+3D6", 4)  # 364
    assert calc_damage_bonus_and_build(185, 180) == ("+4D6", 5)  # 365
    assert calc_damage_bonus_and_build(220, 224) == ("+4D6", 5)  # 444
    assert calc_damage_bonus_and_build(225, 220) == ("+5D6", 6)  # 445
    assert calc_damage_bonus_and_build(260, 264) == ("+5D6", 6)  # 524


# ============================================
# 移动力
# ============================================

def test_mov_base_branches():
    assert calc_mov(40, 40, 60) == 7   # STR/DEX 均小于 SIZ
    assert calc_mov(70, 70, 50) == 9   # STR/DEX 均大于 SIZ
    assert calc_mov(60, 60, 60) == 8   # 对等
    assert calc_mov(70, 40, 60) == 8   # 一高一低


def test_mov_age_modifiers():
    assert calc_mov(40, 40, 60, age=39) == 7
    assert calc_mov(40, 40, 60, age=40) == 6
    assert calc_mov(40, 40, 60, age=50) == 5
    assert calc_mov(40, 40, 60, age=60) == 4
    assert calc_mov(40, 40, 60, age=70) == 3
    assert calc_mov(40, 40, 60, age=80) == 2


def test_mov_age_floor_at_one():
    # 基础 7 最大扣减 5 → 2；确保仍不小于 1
    assert calc_mov(40, 40, 60, age=95) >= 1
    assert calc_mov(70, 70, 50, age=95) == 4


# ============================================
# HP / MP / SAN 上限
# ============================================

def test_hp_max_formula():
    assert calc_hp_max(60, 50) == 11
    assert calc_hp_max(0, 0) == 0


def test_mp_max_formula():
    assert calc_mp_max(70) == 14
    assert calc_mp_max(3) == 1   # 下限 1
    assert calc_mp_max(0) == 1


def test_san_max_formula_and_mythos_link():
    assert calc_san_max() == 99
    assert calc_san_max(0) == 99
    assert calc_san_max(10) == 89
    assert calc_san_max(99) == 0
    assert calc_san_max(150) == 0    # 下限 0
    assert calc_san_max(-5) == 99    # 负值按 0 处理


# ============================================
# 实体衍生汇总
# ============================================

def test_derive_entity_stats_english_codes():
    stats = derive_entity_stats(
        {
            "STR": 70, "CON": 60, "SIZ": 50, "DEX": 70,
            "POW": 70, "EDU": 70, "克苏鲁神话": 10,
        }
    )
    assert stats["hp_max"] == 11
    assert stats["mp_max"] == 14
    assert stats["san_start"] == 70
    assert stats["san_max"] == 89
    assert stats["db"] == "0" and stats["build"] == 0
    assert stats["mov"] == 9


def test_derive_entity_stats_chinese_aliases_and_age():
    stats = derive_entity_stats(
        {
            "力量": 60, "体质": 70, "体型": 50, "敏捷": 65,
            "意志": 70, "教育": 70, "克苏鲁神话": 5,
        },
        age=70,
    )
    assert stats["hp_max"] == 12
    assert stats["mp_max"] == 14
    assert stats["san_start"] == 70
    assert stats["san_max"] == 94
    assert stats["db"] == "0" and stats["build"] == 0
    assert stats["mov"] == 5  # 基础 9，70 岁 -4


def test_derive_entity_stats_san_start_clamped_by_mythos():
    stats = derive_entity_stats({"POW": 70, "克苏鲁神话": 40})
    assert stats["san_max"] == 59
    assert stats["san_start"] == 59
