# -*- coding: utf-8 -*-
"""
@File     :   test_combat_resolve.py
@Desc     :   战斗结算原子工具单测：strike 对抗命中/伤害/贯穿/重伤级联、maneuver 战技检定
@Note     :   走 storage fixture 读实体、不写库——断言焦点在 checks 权威区、state_diff 与摘要
"""

import pytest

from src.storage.diff import empty_diff
from src.tools.combat_resolve import (
    build_combat_resolve_schema,
    combat_resolve,
    parse_combat_resolve,
)


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


def _make(storage, world_id, eid, etype="NPC", hp=12, hp_max=12, skills=None, tags=None):
    """在测试世界建一个实体，返回实体 dict。"""
    base = {
        "斗殴": 70,
        "手枪": 60,
        "闪避": 60,
        "射击(手枪)": 60,
        "STR": 50,
        "DEX": 50,
        "CON": 50,
        "SIZ": 50,
    }
    base.update(skills or {})
    return storage.create_entity(
        world_id, eid, etype, f"角色{eid}",
        hp=hp, hp_max=hp_max, attributes_and_skills=base, tags=tags or [],
    )


# ============================================
# strike：对抗攻击结算
# ============================================

def test_strike_no_defense_hits_with_damage(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 骰序 [5,2] 攻击 52 REGULAR（≤70），[4] 伤害 4 点 → tgt 12->8
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
    }, rng=SeqRng([5, 2, 4]))
    assert r["ok"] and r["damage"]["total"] == 4
    assert r["physical"]["hp_new"] == 8
    assert r["state_diff"]["numeric_changes"] == {"tgt.hp": -4}
    assert r["check"]["success_level"] == "REGULAR"


def test_strike_no_defense_miss(storage, world_id):
    _make(storage, world_id, "atk", etype="PC", skills={"斗殴": 30})
    _make(storage, world_id, "tgt")
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
    }, rng=SeqRng([5, 5]))  # 55 > 30 FAILURE
    assert r["damage"] is None
    assert r["state_diff"]["numeric_changes"] == {}
    assert "未命中" in r["summary_for_agent"]


def test_strike_dodge_succeeds_when_strictly_greater(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 攻击 52 REGULAR，闪避 12 EXTREME（严格大于）→ 成功闪开
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "dodge",
        "damage_expression": "1D6",
    }, rng=SeqRng([5, 2, 1, 2]))
    assert r["outcome"]["defender_evades"] is True
    assert r["outcome"]["attacker_hits"] is False
    assert r["damage"] is None
    # 权威区含攻击与闪避两条检定
    assert len(r["extra_checks"]) == 1
    assert r["extra_checks"][0]["skill_or_attribute"] == "闪避"


def test_strike_dodge_tie_defender_wins(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 攻击 30 HARD、闪避 30 HARD 同档 → CoC 7th 平级防守方胜，攻击被闪开
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "dodge",
        "damage_expression": "1D6",
    }, rng=SeqRng([3, 0, 3, 0]))
    assert r["outcome"]["attacker_hits"] is False
    assert r["outcome"]["defender_evades"] is True
    assert r["damage"] is None
    assert r["state_diff"]["numeric_changes"] == {}


def test_strike_counterattack_tie_attacker_wins(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 反击平局攻击方胜：同档 HARD 时反击不成立，仍被命中
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "counterattack",
        "damage_expression": "1D6",
    }, rng=SeqRng([3, 0, 3, 0, 4]))
    assert r["outcome"]["counter_hits"] is False
    assert r["outcome"]["attacker_hits"] is True


def test_strike_counterattack_success_counters(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt", skills={"斗殴": 99})
    # 攻击 52 REGULAR，防守方 01 CRITICAL（严格大于）→ 反击成立并顶掉攻击
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "counterattack",
        "damage_expression": "1D6",
    }, rng=SeqRng([5, 2, 0, 1]))
    assert r["outcome"]["counter_hits"] is True
    assert r["outcome"]["attacker_hits"] is False


def test_strike_impale_max_plus_rolled_and_major_wound(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt", hp=20, hp_max=20)
    # 攻击 10 EXTREME（≤14）贯穿：满额 6 + 掷骰 4 = 10；CON 常规 66 > 50 失败 → 昏迷
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
    }, rng=SeqRng([1, 0, 4, 6, 6]))
    dmg = r["damage"]
    assert dmg["impale"] is True and dmg["max_value"] == 6 and dmg["total"] == 10
    phy = r["physical"]
    assert phy["major_wound"] is True and phy["prone"] is True
    assert phy["unconscious"] is True
    diff = r["state_diff"]
    assert diff["numeric_changes"] == {"tgt.hp": -10}
    assert set(diff["tags"]["tgt"]["added"]) == {"重伤", "倒地", "昏迷"}
    # CON 检定进权威区，保留 wounds 生成的中文成功等级标签
    con = [c for c in r["extra_checks"] if c.get("kind") == "con_check_major_wound"]
    assert len(con) == 1 and con[0]["is_success"] is False
    assert con[0]["success_level_label"] == "失败"
    assert con[0]["threshold"] == 50


def test_strike_impale_respects_armor_no_tag_when_zero_net(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 命中 4 点被 4 点护甲全挡 → 无 HP 变更、不判重伤
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
        "target_armor": 4,
    }, rng=SeqRng([5, 2, 4]))
    assert r["physical"]["net_damage"] == 0
    assert r["state_diff"]["numeric_changes"] == {}


# ============================================
# maneuver：战技检定
# ============================================

def test_maneuver_intercept_no_roll(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "maneuver",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "attacker_build": 1, "target_build": 4,
    }, rng=SeqRng([]))
    assert r["build"]["intercept"] is True
    assert r["is_success"] is False
    assert r["extra_checks"] == []


def test_maneuver_penalty_applied_to_check(storage, world_id):
    _make(storage, world_id, "atk", etype="PC", skills={"斗殴": 50})
    _make(storage, world_id, "tgt")
    # 体型劣势 2 惩罚骰：骰序 [5,2,8,9] → 十位候选 5/8/9 取大 → 92 > 50 失败
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "maneuver",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "attacker_build": 1, "target_build": 3,
        "maneuver_kind": "绊摔",
    }, rng=SeqRng([5, 2, 8, 9]))
    assert r["build"]["penalty_dice"] == 2
    assert r["is_success"] is False
    assert r["extra_checks"][0]["bonus_penalty_dice"] == -2


def test_maneuver_success_no_penalty(storage, world_id):
    _make(storage, world_id, "atk", etype="PC", skills={"斗殴": 70})
    _make(storage, world_id, "tgt")
    # 攻击者体格占优无惩罚：掷 23 REGULAR → 成功
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "maneuver",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "attacker_build": 2, "target_build": 1,
        "maneuver_kind": "擒抱",
    }, rng=SeqRng([2, 3]))
    assert r["is_success"] is True
    assert "擒抱命中成功" in r["summary_for_agent"]


# ============================================
# 输入校验与 schema
# ============================================

def test_parse_combat_resolve_requires_fields():
    with pytest.raises(ValueError):
        parse_combat_resolve({"action": "strike", "attacker_id": "a"})
    with pytest.raises(ValueError):
        parse_combat_resolve({"action": "bogus", "world_id": "w",
                              "attacker_id": "a", "target_id": "b"})
    with pytest.raises(ValueError):
        parse_combat_resolve({"action": "strike", "world_id": "w",
                              "attacker_id": "a", "target_id": "b",
                              "defense": "parry"})


def test_build_combat_resolve_schema_shape():
    schema = build_combat_resolve_schema()
    assert "action" in schema["properties"]
    assert "attacker_id" in schema["required"]
    assert schema["properties"]["dry_run"]["type"] == "boolean"
    assert schema["properties"]["override_hp_loss"]["type"] == "integer"


def test_build_combat_resolve_schema_new_fields():
    props = build_combat_resolve_schema()["properties"]
    for key in (
        "attack_kind", "damage_type", "is_counterattack", "malfunction",
        "shots", "surprise", "outnumbered", "defense_bonus_penalty_dice",
    ):
        assert key in props
    assert props["attack_kind"]["enum"] == ["melee", "ranged"]
    assert props["damage_type"]["enum"] == ["impaling", "blunt"]
    assert props["malfunction"]["minimum"] == 1 and props["malfunction"]["maximum"] == 100
    assert props["shots"]["minimum"] == 1 and props["shots"]["maximum"] == 3
    assert "正=奖励，负=惩罚" in props["defense_bonus_penalty_dice"]["description"]


def test_parse_combat_resolve_new_field_validation():
    base = {"world_id": "w", "action": "strike",
            "attacker_id": "a", "target_id": "b"}
    default = parse_combat_resolve(base)
    assert default.attack_kind == "melee" and default.damage_type == "impaling"
    assert default.shots == 1 and default.malfunction is None
    assert default.is_counterattack is False and default.surprise is False
    assert default.outnumbered is False and default.defense_bonus_penalty_dice == 0
    full = parse_combat_resolve({
        **base, "attack_kind": "ranged", "damage_type": "blunt",
        "malfunction": 96, "shots": 3, "surprise": "true",
        "outnumbered": True, "is_counterattack": 1,
        "defense_bonus_penalty_dice": 2,
    })
    assert full.attack_kind == "ranged" and full.damage_type == "blunt"
    assert full.malfunction == 96 and full.shots == 3
    assert full.surprise is True and full.outnumbered is True
    assert full.is_counterattack is True and full.defense_bonus_penalty_dice == 2
    with pytest.raises(ValueError):
        parse_combat_resolve({**base, "attack_kind": "beam"})
    with pytest.raises(ValueError):
        parse_combat_resolve({**base, "damage_type": "acid"})
    for bad in (0, 101, True, 1.5, "50"):
        with pytest.raises(ValueError):
            parse_combat_resolve({**base, "malfunction": bad})
    for bad in (0, 4, True, "2"):
        with pytest.raises(ValueError):
            parse_combat_resolve({**base, "shots": bad})
    with pytest.raises(ValueError):
        parse_combat_resolve({**base, "defense_bonus_penalty_dice": True})


def test_parse_combat_resolve_dry_run_and_override_validation():
    base = {"world_id": "w", "action": "strike",
            "attacker_id": "a", "target_id": "b"}
    assert parse_combat_resolve(base).dry_run is False
    assert parse_combat_resolve({**base, "dry_run": "true"}).dry_run is True
    assert parse_combat_resolve({**base, "dry_run": "false"}).dry_run is False
    assert parse_combat_resolve({**base, "override_hp_loss": 0}).override_hp_loss == 0
    for bad in (-1, True, False, 1.5, "2"):
        with pytest.raises(ValueError):
            parse_combat_resolve({**base, "override_hp_loss": bad})


def test_strike_dry_run_keeps_empty_diff_and_marks_summary(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
        "dry_run": True,
    }, rng=SeqRng([5, 2, 4]))
    assert r["ok"] is True and r["dry_run"] is True
    assert r["check"]["success_level"] == "REGULAR"
    assert r["outcome"]["attacker_hits"] is True
    assert r["damage"]["total"] == 4
    assert r["physical"]["hp_new"] == 8
    assert r["state_diff"] == {}
    assert "[试算未落账]" in r["summary_for_agent"]


def test_strike_dry_run_major_wound_keeps_con_check_out_of_extra_checks(
    storage, world_id,
):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt", hp=20, hp_max=20)
    # 攻击 10 EXTREME 贯穿：满额 6 + 掷骰 4 = 10 达到 hp_max / 2，理论构成重伤并触发 CON 检定
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
        "dry_run": True,
    }, rng=SeqRng([1, 0, 4, 6, 6]))
    assert r["ok"] is True and r["dry_run"] is True
    assert r["state_diff"] == {}
    assert r["physical"]["major_wound"] is True
    assert r["physical"]["con_check"] is not None
    assert r["physical"]["con_check"]["success_level_label"] == "失败"
    assert r["extra_checks"] == []


def test_strike_override_hp_loss_applied_to_cascade(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 原始伤害 4 被 override 2 覆盖；护甲不再参与实际扣血
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
        "target_armor": 4, "override_hp_loss": 2,
    }, rng=SeqRng([5, 2, 4]))
    assert r["damage"]["total"] == 4
    assert r["damage"]["raw_total"] == 4
    assert r["damage"]["applied_override"] == 2
    assert r["physical"]["armor_abs"] == 0
    assert r["physical"]["net_damage"] == 2
    assert r["physical"]["hp_new"] == 10
    assert r["state_diff"]["numeric_changes"] == {"tgt.hp": -2}
    assert "造成 2 点伤害" in r["summary_for_agent"]


def test_strike_missing_entity_raises(storage, world_id):
    with pytest.raises(Exception):
        combat_resolve(storage, {
            "world_id": world_id, "action": "strike",
            "attacker_id": "ghost", "target_id": "tgt",
            "attack_skill": "斗殴", "damage_expression": "1D6",
        }, rng=SeqRng([5, 2]))


# ============================================
# 近战新规则：偷袭、围攻、反击限伤、钝击极限
# ============================================

def test_strike_surprise_disables_defense(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 偷袭：即使声明 dodge 也不掷防御骰，直接按无防御结算
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "dodge", "surprise": True,
        "damage_expression": "1D6",
    }, rng=SeqRng([5, 2, 4]))
    assert r["extra_checks"] == []
    assert r["outcome"]["surprise"] is True
    assert r["outcome"]["defense"] == "none"
    assert r["outcome"]["attacker_hits"] is True
    assert r["damage"]["total"] == 4


def test_melee_outnumbered_grants_bonus_die(storage, world_id):
    _make(storage, world_id, "atk", etype="PC", skills={"斗殴": 50})
    _make(storage, world_id, "tgt")
    # 围攻奖励骰：十位候选 8/1 取小 → 12 HARD > 闪避 40 REGULAR → 命中
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "dodge", "outnumbered": True,
        "damage_expression": "1D6",
    }, rng=SeqRng([8, 2, 1, 4, 0, 2]))
    assert r["check"]["bonus_penalty_dice"] == 1
    assert r["outcome"]["attacker_hits"] is True
    assert r["damage"]["total"] == 2


def test_melee_counterattack_damage_capped_to_regular(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 攻击 10 EXTREME，但 is_counterattack 锁定常规 → 伤害只掷 1D6=4（不贯穿到 10）
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
        "is_counterattack": True,
    }, rng=SeqRng([1, 0, 4]))
    assert r["check"]["success_level"] == "EXTREME"
    assert r["damage"]["impale"] is False
    assert r["damage"]["extreme_damage"] is False
    assert r["damage"]["total"] == 4
    assert r["physical"]["hp_new"] == 8


def test_melee_blunt_extreme_takes_max_without_rolling(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt", hp=20, hp_max=20)
    # 钝击极限：攻击 10 EXTREME 直接取满额 1D6=6，不掷伤害骰（骰序仅呷两次）
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "damage_expression": "1D6",
        "damage_type": "blunt",
    }, rng=SeqRng([1, 0]))
    assert r["damage"]["extreme_damage"] is True
    assert r["damage"]["impale"] is False
    assert r["damage"]["damage_type"] == "blunt"
    assert r["damage"]["total"] == 6
    assert r["physical"]["hp_new"] == 14


# ============================================
# 远程火器：禁反击、跃入掩体、卡壳、多发点射
# ============================================

def test_ranged_counterattack_raises(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    with pytest.raises(ValueError, match="远程攻击不可反击"):
        combat_resolve(storage, {
            "world_id": world_id, "action": "strike",
            "attacker_id": "atk", "target_id": "tgt",
            "attack_skill": "手枪", "attack_kind": "ranged",
            "defense": "counterattack", "damage_expression": "1D6",
        }, rng=SeqRng([]))


def test_ranged_dive_for_cover_success_adds_penalty_die(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 闪避 12 EXTREME 跃入掩体成功 → 射击附 1 枚惩罚骰：52/82 取大 82 > 60 未命中
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "attack_kind": "ranged",
        "defense": "dodge", "damage_expression": "1D6",
    }, rng=SeqRng([1, 2, 5, 2, 8]))
    assert r["check"]["bonus_penalty_dice"] == -1
    assert r["outcome"]["attacker_hits"] is False
    assert r["outcome"]["dive_for_cover_succeeded"] is True
    assert r["damage"] is None
    assert "跃入掩体（须放弃下次攻击）" in r["summary_for_agent"]
    assert "闪避" in [c.get("skill_or_attribute") for c in r["extra_checks"]]


def test_ranged_dive_for_cover_failure_no_penalty(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 闪避 88 失败 → 不加惩罚骰，手枪 52 REGULAR 命中，伤害 4
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "attack_kind": "ranged",
        "defense": "dodge", "damage_expression": "1D6",
    }, rng=SeqRng([8, 8, 5, 2, 4]))
    assert r["check"]["bonus_penalty_dice"] == 0
    assert r["outcome"]["dive_for_cover_succeeded"] is False
    assert r["outcome"]["attacker_hits"] is True
    assert r["damage"]["total"] == 4
    assert r["state_diff"]["numeric_changes"] == {"tgt.hp": -4}


def test_defense_bonus_penalty_dice_positive_is_bonus(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 正=奖励骰：闪避候选 82/12 取小 12 EXTREME，高于攻击 35 HARD → 闪开
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "dodge",
        "defense_bonus_penalty_dice": 1,
        "damage_expression": "1D6",
    }, rng=SeqRng([3, 5, 8, 2, 1]))
    assert r["outcome"]["defender_evades"] is True
    assert r["outcome"]["attacker_hits"] is False
    def_block = r["extra_checks"][0]
    assert def_block["bonus_penalty_dice"] == 1
    assert def_block["roll_value"] == 12
    assert def_block["success_level"] == "EXTREME"


def test_defense_bonus_penalty_dice_negative_is_penalty(storage, world_id):
    _make(storage, world_id, "atk", etype="PC", skills={"斗殴": 50})
    _make(storage, world_id, "tgt")
    # 负=惩罚骰：闪避候选 12/82 取大 82 FAILURE，挡不住攻击 23 HARD
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "defense": "dodge",
        "defense_bonus_penalty_dice": -1,
        "damage_expression": "1D6",
    }, rng=SeqRng([2, 3, 1, 2, 8, 4]))
    assert r["outcome"]["defender_evades"] is False
    assert r["outcome"]["attacker_hits"] is True
    def_block = r["extra_checks"][0]
    assert def_block["bonus_penalty_dice"] == -1
    assert def_block["roll_value"] == 82
    assert def_block["success_level"] == "FAILURE"
    assert r["damage"]["total"] == 4


def test_ranged_malfunction_jams_shot(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 故障值 50：虽 55 ≤ 手枪 60 仍算命中，但骰点达故障值先判卡壳
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "attack_kind": "ranged",
        "damage_expression": "1D6", "malfunction": 50,
    }, rng=SeqRng([5, 5]))
    assert r["outcome"]["malfunctioned"] is True
    assert r["outcome"]["attacker_hits"] is False
    assert r["damage"] is None
    assert "卡壳" in r["summary_for_agent"]
    assert r["state_diff"]["numeric_changes"] == {}


def test_ranged_multi_shot_hits_and_cumulative_diff(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 3 发点射，每发自动 1 惩罚骰：82 失 → 23 HARD 命中(伤害 4) → 61 失
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "attack_kind": "ranged",
        "damage_expression": "1D6", "shots": 3,
    }, rng=SeqRng([5, 2, 8, 1, 3, 2, 4, 2, 1, 6]))
    assert len(r["shot_results"]) == 3
    assert r["outcome"]["shots"] == 3 and r["outcome"]["hits"] == 1
    assert r["shot_results"][1]["damage"]["total"] == 4
    assert r["damage"]["total"] == 4
    assert r["physical"]["hp_new"] == 8
    assert r["state_diff"]["numeric_changes"] == {"tgt.hp": -4}
    # 第 1 发检定块只在主 check，extra_checks 仅含后续发，不重复播报
    assert r["check"] == r["shot_results"][0]["check"]
    assert r["check"] not in r["extra_checks"]
    assert r["extra_checks"] == [s["check"] for s in r["shot_results"][1:]]
    assert len(r["extra_checks"]) == 2


def test_ranged_multi_shot_malfunction_aborts_remaining(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 第 1 发 35 命中(伤害 3)，第 2 发 82 达故障值 80 卡壳，第 3 发不再掷
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "attack_kind": "ranged",
        "damage_expression": "1D6", "shots": 3, "malfunction": 80,
    }, rng=SeqRng([1, 5, 3, 3, 8, 2, 0]))
    assert len(r["shot_results"]) == 2
    assert r["shot_results"][1]["outcome"]["malfunctioned"] is True
    assert r["outcome"]["malfunctioned"] is True
    assert r["outcome"]["jammed_shot"] == 2
    assert r["damage"]["total"] == 3
    assert r["state_diff"]["numeric_changes"] == {"tgt.hp": -3}
    assert "卡壳" in r["summary_for_agent"]
    assert r["check"] not in r["extra_checks"]
    assert r["extra_checks"] == [s["check"] for s in r["shot_results"][1:]]


def test_ranged_multi_shot_dry_run_keeps_empty_diff(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 两发均 REGULAR 命中：伤害 2 + 3，累计 HP 12→7，但试算不写 diff
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "attack_kind": "ranged",
        "damage_expression": "1D3", "shots": 2, "dry_run": True,
    }, rng=SeqRng([4, 5, 0, 2, 5, 5, 1, 3]))
    assert r["dry_run"] is True
    assert r["state_diff"] == {}
    assert r["damage"]["total"] == 5
    assert r["physical"]["hp_new"] == 7
    assert len(r["shot_results"]) == 2


# ============================================
# maneuver：目标防御（闪避/反击）对抗
# ============================================

def test_maneuver_defense_dodge_evades(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    # 战技 23 HARD，目标闪避 12 EXTREME 严格更高 → 被闪开
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "maneuver",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "attacker_build": 2, "target_build": 1,
        "maneuver_kind": "擒抱", "defense": "dodge",
    }, rng=SeqRng([2, 3, 1, 2]))
    assert r["is_success"] is False
    assert r["outcome"]["defender_evades"] is True
    assert r["outcome"]["attacker_hits"] is False
    assert "被闪开" in r["summary_for_agent"]
    labels = [c.get("skill_or_attribute") for c in r["extra_checks"]]
    assert "斗殴" in labels and "闪避" in labels


def test_maneuver_defense_counterattack_hits(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt", skills={"斗殴": 99})
    # 战技 43 REGULAR，目标反击 01 CRITICAL 严格更高 → 反客为主
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "maneuver",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "attacker_build": 2, "target_build": 1,
        "maneuver_kind": "缴械", "defense": "counterattack",
    }, rng=SeqRng([4, 3, 0, 1]))
    assert r["is_success"] is False
    assert r["outcome"]["counter_hits"] is True
    assert r["outcome"]["attacker_hits"] is False
    assert "被反击" in r["summary_for_agent"]


def test_maneuver_no_defense_returns_without_outcome(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "maneuver",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "斗殴", "attacker_build": 2, "target_build": 1,
    }, rng=SeqRng([2, 3]))
    assert r["is_success"] is True
    assert "outcome" not in r


# ============================================
# suspend：保存新增攻击参数
# ============================================

def test_suspend_preserves_new_params(storage, world_id):
    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    r = combat_resolve(storage, {
        "world_id": world_id, "action": "suspend",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "damage_expression": "1D6",
        "attack_kind": "ranged", "damage_type": "blunt",
        "malfunction": 90, "shots": 2, "surprise": True, "outnumbered": True,
    }, rng=SeqRng([]))
    sus = r["suspend"]
    assert sus["attack_kind"] == "ranged" and sus["damage_type"] == "blunt"
    assert sus["malfunction"] == 90 and sus["shots"] == 2
    assert sus["surprise"] is True and sus["outnumbered"] is True
    assert r["state_diff"]["numeric_changes"] == {}


def test_infer_attack_kind_ranged_when_omitted_and_respects_explicit_override(
    storage, world_id,
):
    """省略 attack_kind 时按技能名自动推断远程，显式传值始终优先。"""
    base = {
        "world_id": "w", "action": "strike",
        "attacker_id": "a", "target_id": "b",
    }
    for skill in ("射击", "射击(手枪)", "步枪", "投掷"):
        assert parse_combat_resolve({**base, "attack_skill": skill}).attack_kind == "ranged"
    assert parse_combat_resolve({**base, "attack_skill": "斗殴"}).attack_kind == "melee"
    assert parse_combat_resolve({
        **base, "attack_skill": "步枪", "attack_kind": "melee",
    }).attack_kind == "melee"

    _make(storage, world_id, "atk", etype="PC")
    _make(storage, world_id, "tgt")
    sus = combat_resolve(storage, {
        "world_id": world_id, "action": "suspend",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "射击", "damage_expression": "1D10",
    }, rng=SeqRng([]))
    assert sus["suspend"]["attack_kind"] == "ranged"

    with pytest.raises(ValueError, match="远程攻击不可反击"):
        combat_resolve(storage, {
            "world_id": world_id, "action": "strike",
            "attacker_id": "atk", "target_id": "tgt",
            "attack_skill": "手枪", "defense": "counterattack",
            "damage_expression": "1D6",
        }, rng=SeqRng([]))

    dive = combat_resolve(storage, {
        "world_id": world_id, "action": "strike",
        "attacker_id": "atk", "target_id": "tgt",
        "attack_skill": "手枪", "defense": "dodge",
        "damage_expression": "1D6",
    }, rng=SeqRng([1, 2, 5, 2, 8]))
    assert dive["outcome"]["dive_for_cover_succeeded"] is True
    assert dive["outcome"]["attacker_hits"] is False