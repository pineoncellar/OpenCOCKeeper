# -*- coding: utf-8 -*-
"""
@File     :   test_tool_check_and_update_stats.py
@Desc     :   状态更新工具单测：检定/奖惩骰/孤注一掷/暗骰、数值级联、疯狂判定、
             现场救治、安全休整、rule_hints、diff 与异常路径
@Note     :   复用 conftest 的 storage/world_id 隔离；rng 注入确定骰序
"""

import pytest

from src.core.exceptions import (
    ConflictingInputError,
    EmptyUpdateError,
    EntityNotFoundError,
    ItemNotFoundError,
    SkillNotFoundError,
)
from src.tools import check_and_update_stats


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


@pytest.fixture
def entity(storage, world_id):
    return storage.create_entity(
        world_id,
        "player_01",
        "PC",
        "玩家一号",
        hp=10,
        hp_max=12,
        mp=5,
        mp_max=6,
        san=58,
        san_max=70,
        attributes_and_skills={"侦查": 60, "STR": 50},
        inventory=[{"name": "手电筒", "quantity": 1}],
        tags=[],
    )


def _call(storage, entity, **kwargs):
    rng = kwargs.pop("rng", None)
    return check_and_update_stats(
        storage,
        {"world_id": entity["world_id"], "entity_id": entity["id"], **kwargs},
        rng=rng,
    )


def _make(
    storage,
    world_id,
    eid="e1",
    *,
    hp=10,
    hp_max=12,
    mp=5,
    mp_max=6,
    san=58,
    san_max=70,
    san_day_start=None,
    san_day_loss=0,
    skills=None,
    tags=None,
):
    return storage.create_entity(
        world_id,
        eid,
        "PC",
        f"角色{eid}",
        hp=hp,
        hp_max=hp_max,
        mp=mp,
        mp_max=mp_max,
        san=san,
        san_max=san_max,
        san_day_start=san_day_start,
        san_day_loss=san_day_loss,
        attributes_and_skills=skills or {},
        tags=tags or [],
    )


# ============================================
# 段 A：检定
# ============================================

def test_check_only_skill(storage, entity):
    out = _call(storage, entity, skill_or_attribute="侦查", rng=SeqRng([4, 5]))
    check = out["check"]
    assert check["success_level"] == "REGULAR"  # 45 > 30(半值) 且 ≤ 60
    assert check["roll_value"] == 45
    assert check["threshold"] == 60
    assert check["is_success"] is True
    assert check["bonus_penalty_dice"] == 0
    assert "侦查" in out["summary_for_agent"]
    # 未触发级联/救治时字段仍存在且为 None
    assert out["wound_cascade"] is None
    assert out["treatment_result"] is None


def test_check_stat_via_alias(storage, entity):
    # STR=50 属性检定，目标 = 属性值本身；掷 37 成功
    out = _call(storage, entity, skill_or_attribute="力量", rng=SeqRng([3, 7]))
    assert out["check"]["threshold"] == 50
    assert out["check"]["is_success"] is True


def test_stat_check_applies_bonus_dice(storage, entity):
    # STR 50 + 1 奖励骰：基准 (5,0)=50，奖励十位 1 → 取 10
    out = _call(
        storage,
        entity,
        skill_or_attribute="STR",
        bonus_penalty_dice=1,
        rng=SeqRng([5, 0, 1]),
    )
    assert out["check"]["roll_value"] == 10
    assert out["check"]["bonus_penalty_dice"] == 1
    assert out["check"]["is_success"] is True


def test_luck_check_ignores_bonus_penalty_dice(storage, world_id):
    e = _make(storage, world_id, skills={"幸运": 60})
    # 传入 2 奖励骰但幸运不吃奖惩骰，仅消耗 2 颗骰子（基准 52）
    out = _call(
        storage,
        e,
        skill_or_attribute="幸运",
        bonus_penalty_dice=2,
        rng=SeqRng([5, 2]),
    )
    assert out["check"]["roll_value"] == 52
    assert out["check"]["bonus_penalty_dice"] == 0
    assert out["check"]["threshold"] == 60


def test_san_check_ignores_bonus_penalty_dice(storage, entity):
    # 理智检定不吃奖惩骰：传 -2 惩罚骰也只消耗 2 颗骰子
    out = _call(
        storage,
        entity,
        skill_or_attribute="理智",
        bonus_penalty_dice=-2,
        rng=SeqRng([3, 0]),
    )
    assert out["check"]["roll_value"] == 30
    assert out["check"]["threshold"] == 58
    assert out["check"]["bonus_penalty_dice"] == 0


def test_san_plus_sc_expression_single_roll(storage, entity):
    # 理智 + SC 表达式：段 A 跳过，仅段 B2 掷一次骰，避免双骰
    out = _call(
        storage,
        entity,
        skill_or_attribute="理智",
        san_sc_expression="1/1d6",
        secret=True,
        rng=SeqRng([3, 0]),
    )
    check = out["check"]
    assert check["kind"] == "san"
    assert check["roll_value"] == 30
    assert check["threshold"] == 58
    assert check["secret"] is True
    assert out["stats_changed"]["san"]["delta"] == -1
    assert out["extra_checks"] is None


def test_push_failed_and_push_success(storage, entity):
    failed = _call(
        storage,
        entity,
        skill_or_attribute="侦查",
        is_pushed=True,
        rng=SeqRng([7, 0]),
    )
    assert failed["check"]["is_pushed"] is True
    assert failed["check"]["push_failed"] is True
    assert failed["check"]["is_success"] is False
    assert "孤注一掷失败" in failed["summary_for_agent"]

    ok = _call(
        storage,
        entity,
        skill_or_attribute="侦查",
        is_pushed=True,
        rng=SeqRng([2, 0]),
    )
    assert ok["check"]["is_pushed"] is True
    assert "push_failed" not in ok["check"]
    assert ok["check"]["is_success"] is True


@pytest.mark.parametrize("name", ["理智", "幸运", "斗殴", "格斗(刀剑)"])
def test_push_forbidden_targets_raise(storage, entity, name):
    with pytest.raises(ValueError):
        _call(
            storage,
            entity,
            skill_or_attribute=name,
            is_pushed=True,
            rng=SeqRng([]),
        )


def test_secret_flag_on_check(storage, entity):
    out = _call(
        storage,
        entity,
        skill_or_attribute="侦查",
        secret=True,
        rng=SeqRng([2, 0]),
    )
    assert out["check"]["secret"] is True


def test_check_hard_difficulty(storage, entity):
    # 侦查 60 困难阈值 30；掷 45 失败
    out = _call(
        storage, entity, skill_or_attribute="侦查", difficulty="hard", rng=SeqRng([4, 5])
    )
    assert out["check"]["threshold"] == 30
    assert out["check"]["is_success"] is False


# ============================================
# 段 B：硬数值、MP 透支与物理级联
# ============================================

def test_numeric_change_and_diff(storage, entity):
    out = _call(storage, entity, hp_change=-3)
    assert out["stats_changed"]["hp"] == {"old": 10, "new": 7, "delta": -3, "requested": -3}
    assert out["state_diff"]["numeric_changes"] == {"player_01.hp": -3}
    assert out["wound_cascade"]["major_wound"] is False


def test_numeric_clamp_applied_delta(storage, entity):
    storage.adjust_stat(entity["world_id"], entity["id"], "hp", -8)  # hp → 2
    out = _call(storage, entity, hp_change=-5)
    assert out["stats_changed"]["hp"]["old"] == 2
    assert out["stats_changed"]["hp"]["new"] == 0
    assert out["stats_changed"]["hp"]["delta"] == -2  # 实际生效量而非请求量
    assert out["state_diff"]["numeric_changes"] == {"player_01.hp": -2}


def test_numeric_high_unbounded_when_max_zero(storage, entity):
    # 决策 D6：hp_max=0 时放行——直接建无上限实体
    e2 = storage.create_entity(
        entity["world_id"], "npc_01", "NPC", "无名", hp=5, hp_max=0
    )
    out = _call(storage, e2, hp_change=5)
    assert out["stats_changed"]["hp"]["new"] == 10  # 无上界不截断


def test_mp_overflow_spills_into_hp_damage(storage, entity):
    out = _call(storage, entity, mp_change=-8)
    assert out["stats_changed"]["mp"] == {"old": 5, "new": 0, "delta": -5, "requested": -8}
    assert out["stats_changed"]["hp"] == {"old": 10, "new": 7, "delta": -3, "requested": -3}
    assert out["state_diff"]["numeric_changes"] == {
        "player_01.mp": -5,
        "player_01.hp": -3,
    }
    assert "MP 透支" in out["summary_for_agent"]


def test_major_wound_con_success_and_fail(storage, world_id):
    e = _make(storage, world_id, skills={"CON": 50})
    ok = _call(storage, e, hp_change=-6, rng=SeqRng([3, 0]))
    assert ok["wound_cascade"]["major_wound"] is True
    assert ok["wound_cascade"]["unconscious"] is False
    assert ok["stats_changed"]["hp"] == {"old": 10, "new": 4, "delta": -6, "requested": -6}
    assert ok["state_diff"]["tags"]["e1"]["added"] == ["重伤", "倒地"]
    assert ok["extra_checks"][0]["kind"] == "con_check_major_wound"

    fail = _call(storage, e, hp_change=-6, rng=SeqRng([8, 0]))
    assert fail["wound_cascade"]["unconscious"] is True
    assert fail["state_diff"]["tags"]["e1"]["added"] == ["重伤", "倒地", "昏迷"]


def test_minor_wound_no_tags_no_con_dice(storage, entity):
    out = _call(storage, entity, hp_change=-3, rng=SeqRng([]))
    assert out["wound_cascade"]["major_wound"] is False
    assert out["wound_cascade"]["con_check"] is None
    assert out["state_diff"]["tags"] == {}


def test_lethal_damage_dead_without_con_dice(storage, entity):
    out = _call(storage, entity, hp_change=-13, rng=SeqRng([]))
    assert out["wound_cascade"]["dead"] is True
    assert out["state_diff"]["tags"]["player_01"]["added"] == ["死亡"]
    assert "当场死亡" in out["summary_for_agent"]


def test_hp_zero_with_prior_major_wound_enters_dying(storage, world_id):
    e = _make(storage, world_id, hp=3, hp_max=20, tags=["重伤"])
    out = _call(storage, e, hp_change=-3)
    assert out["wound_cascade"]["dying"] is True
    assert out["wound_cascade"]["unconscious"] is True
    tags = out["state_diff"]["tags"]["e1"]["added"]
    assert "濒死" in tags and "昏迷" in tags


# ============================================
# SC 表达式与理智/疯狂判定
# ============================================

def test_sc_expression_success_branch(storage, entity):
    # 理智检定成功（30 ≤ 58）→ 取左档 1
    out = _call(storage, entity, san_sc_expression="1/1d3", rng=SeqRng([3, 0]))
    assert out["stats_changed"]["san"] == {"old": 58, "new": 57, "delta": -1, "requested": -1}
    assert out["state_diff"]["numeric_changes"]["player_01.san_day_loss"] == 1


def test_sc_expression_fail_branch_rolls_dice(storage, entity):
    # 理智检定失败（60 > 58）→ 取右档 1d3；骰序：检定(6,0)=60 失败，1d3 掷 2
    out = _call(storage, entity, san_sc_expression="1/1d3", rng=SeqRng([6, 0, 2]))
    assert out["stats_changed"]["san"]["delta"] == -2


def test_sc_failure_sets_involuntary_action_and_hints(storage, entity):
    out = _call(storage, entity, san_sc_expression="0/1", rng=SeqRng([7, 0]))
    assert out["check"]["is_success"] is False
    assert out["rule_hints"]["involuntary_action"] is True
    assert out["rule_hints"]["san_loss_ratio"] == pytest.approx(round(1 / 58, 3))


def test_rule_hints_sanity_threshold(storage, entity):
    # san 58，-6 → 6 < 58//5=11 不命中不定性；实体无 INT → 心智保护未发狂
    out = _call(storage, entity, san_change=-6)
    hints = out["rule_hints"]
    assert "temporary_insanity_hit" not in hints
    assert hints["indefinite_insanity_hit"] is False
    assert hints["san_loss_ratio"] == pytest.approx(round(6 / 58, 3))
    assert out["insanity"]["triggered"] is False
    assert out["insanity"]["reason"] == "no_int_stat"
    assert out["suggested_tags"] is None


def test_first_loss_indefinite_insanity_skips_int(storage, entity):
    # 首笔单次 -12 >= 58//5=11：直接不定性疯狂，跳过 INT 检定，自动挂硬状态 Tag
    e2 = _int_entity(storage, entity)
    out = _call(storage, e2, san_change=-12, rng=SeqRng([3, 4]))
    assert out["insanity"]["triggered"] is True
    assert out["insanity"]["type"] == "INDEFINITE"
    assert out["insanity"]["reason"] == "indefinite_threshold"
    assert out["insanity"]["bout_result"]["name"] == "遍体鳞伤"
    assert out["suggested_tags"] == ["不定性疯狂", "状态:遍体鳞伤"]
    assert set(out["state_diff"]["tags"]["player_02"]["added"]) == {
        "不定性疯狂",
        "疯狂潜伏期",
        "状态:遍体鳞伤",
    }
    # 权威区只有发作抽签，没有智力检定
    assert len(out["extra_checks"]) == 1
    assert out["extra_checks"][0]["kind"] == "bout"


def test_rule_hints_major_wound(storage, entity):
    # hp 10，-6 → 6 >= hp_max/2=6 → 重伤命中；hp 剩 4 未归零
    out = _call(storage, entity, hp_change=-6)
    hints = out["rule_hints"]
    assert hints["major_wound_hit"] is True
    assert hints["hp_zero"] is False


def test_rule_hints_hp_zero(storage, entity):
    out = _call(storage, entity, hp_change=-10)
    assert out["rule_hints"]["hp_zero"] is True


def _int_entity(storage, entity):
    """带 INT 属性的副本实体（原 fixture 无 INT，走心智保护兜底）。"""
    return storage.create_entity(
        entity["world_id"],
        "player_02",
        "PC",
        "有智玩家",
        hp=10,
        hp_max=12,
        mp=5,
        mp_max=6,
        san=58,
        san_max=70,
        attributes_and_skills={"侦查": 60, "INT": 70},
        inventory=[],
        tags=[],
    )


def test_san_loss_triggers_insanity_and_battered_hp(storage, entity):
    # san -6（5 <= 6 < 11）：INT 检定成功（30<=70）→ 抽表 3 遍体鳞伤 → hp 折半 10→5
    e2 = _int_entity(storage, entity)
    out = _call(storage, e2, san_change=-6, rng=SeqRng([3, 0, 3, 4]))
    assert out["insanity"]["triggered"] is True
    assert out["insanity"]["type"] == "TEMPORARY"
    assert out["insanity"]["bout_result"]["name"] == "遍体鳞伤"
    assert out["insanity"]["bout_result"]["duration_hours"] == 4
    assert out["stats_changed"]["san"]["delta"] == -6
    assert out["stats_changed"]["hp"] == {"old": 10, "new": 5, "delta": -5, "requested": -5}
    assert out["suggested_tags"] == ["临时性疯狂", "状态:遍体鳞伤"]
    # 硬状态 Tag 自动进 diff（含阶段 Tag）
    assert set(out["state_diff"]["tags"]["player_02"]["added"]) == {
        "临时性疯狂",
        "疯狂潜伏期",
        "状态:遍体鳞伤",
    }
    # 权威区：智力检定 + 总结发作抽签
    assert len(out["extra_checks"]) == 2
    assert out["extra_checks"][0]["skill_or_attribute"] == "智力"
    assert out["extra_checks"][1]["kind"] == "bout"


def test_san_loss_int_failure_protection(storage, entity):
    # INT 检定失败（78 > 70）→ 心智封闭未发狂，HP 不折半
    e2 = _int_entity(storage, entity)
    out = _call(storage, e2, san_change=-6, rng=SeqRng([7, 8]))
    assert out["insanity"]["triggered"] is False
    assert out["insanity"]["reason"] == "int_protection"
    assert out["suggested_tags"] is None
    assert "hp" not in out["stats_changed"]


def test_san_loss_below_threshold_no_insanity(storage, entity):
    # san -3 < 5 不触发疯狂，不产出额外检定
    out = _call(storage, entity, san_change=-3)
    assert out["insanity"] is None
    assert out["suggested_tags"] is None
    assert out["extra_checks"] is None


def test_san_loss_phobia_cascade_suggested_tag(storage, entity):
    # INT 成功（30<=70）→ 抽表 9 恐惧症 → 级联 1D100=48 抽中某恐惧症
    from src.rules.insanity_tables import PHOBIAS

    e2 = _int_entity(storage, entity)
    out = _call(storage, e2, san_change=-6, rng=SeqRng([3, 0, 9, 48, 2]))
    bout = out["insanity"]["bout_result"]
    assert bout["name"] == "恐惧症"
    assert bout["extra_name"] == PHOBIAS[48]
    assert out["suggested_tags"] == ["临时性疯狂", f"恐惧症:{PHOBIAS[48]}"]
    # 权威区：智力 + 总结发作 + 级联抽取
    assert len(out["extra_checks"]) == 3
    assert out["extra_checks"][2]["kind"] == "extra"


def test_san_loss_mania_cascade_suggested_tag(storage, entity):
    from src.rules.insanity_tables import MANIAS

    e2 = _int_entity(storage, entity)
    out = _call(storage, e2, san_change=-6, rng=SeqRng([3, 0, 10, 36, 3]))
    assert out["insanity"]["bout_result"]["extra_name"] == MANIAS[36]
    assert out["suggested_tags"] == ["临时性疯狂", f"躁狂症:{MANIAS[36]}"]


def test_sc_expression_loss_triggers_insanity(storage, entity):
    # SC 失败档 1d10 掷 9：理智检定失败（60>58）→ 损失 9 ≥ 5 → 触发疯狂
    e2 = _int_entity(storage, entity)
    out = _call(
        storage, e2, san_sc_expression="0/1d10", rng=SeqRng([6, 0, 9, 3, 0, 1, 4])
    )
    assert out["stats_changed"]["san"]["delta"] == -9
    assert out["insanity"]["triggered"] is True
    assert out["insanity"]["bout_result"]["name"] == "失忆"


def test_indefinite_insanity_with_cumulative_day_loss(storage, world_id):
    # 当日已损失 8，再损失 4 → 累计 12 ≥ 50//5=10 → 不定性疯狂（跳过 INT 检定）
    e = _make(
        storage,
        world_id,
        san=50,
        san_max=70,
        san_day_start=50,
        san_day_loss=8,
        skills={"INT": 70},
    )
    out = _call(storage, e, san_change=-4, rng=SeqRng([3, 4]))
    assert out["insanity"]["triggered"] is True
    assert out["insanity"]["type"] == "INDEFINITE"
    assert out["insanity"]["reason"] == "indefinite_threshold"
    assert out["suggested_tags"] == ["不定性疯狂", "状态:遍体鳞伤"]
    assert out["state_diff"]["numeric_changes"] == {
        "e1.san": -4,
        "e1.san_day_loss": 4,
        "e1.hp": -5,
    }
    assert len(out["extra_checks"]) == 1
    assert out["extra_checks"][0]["kind"] == "bout"


def test_permanent_insanity_on_san_zero(storage, world_id):
    e = _make(storage, world_id, san=5, san_max=70, skills={"INT": 70})
    out = _call(storage, e, san_change=-10, rng=SeqRng([]))
    assert out["stats_changed"]["san"]["new"] == 0
    assert out["insanity"]["triggered"] is True
    assert out["insanity"]["type"] == "PERMANENT"
    assert out["insanity"]["reason"] == "san_zero"
    assert out["suggested_tags"] == ["永久疯狂"]
    assert out["state_diff"]["tags"]["e1"]["added"] == ["永久疯狂"]


def test_bout_immune_blocks_san_loss(storage, world_id):
    e = _make(storage, world_id, tags=["疯狂发作中"])
    out = _call(storage, e, san_change=-12, rng=SeqRng([]))
    assert out["insanity"]["triggered"] is False
    assert out["insanity"]["reason"] == "bout_immune"
    assert out["stats_changed"] is None
    assert out["state_diff"]["numeric_changes"] == {}
    assert "免疫本次理智损失" in out["summary_for_agent"]


def test_underlying_relapse_on_one_point_loss(storage, world_id):
    e = _make(
        storage,
        world_id,
        san=50,
        san_max=70,
        san_day_start=50,
        tags=["疯狂潜伏期"],
        skills={"INT": 70},
    )
    out = _call(storage, e, san_change=-1, rng=SeqRng([3, 4]))
    assert out["insanity"]["triggered"] is True
    assert out["insanity"]["reason"] == "underlying_relapse"
    assert out["suggested_tags"] == ["临时性疯狂", "状态:遍体鳞伤"]
    # 已有潜伏期 Tag 不重复写入，仅新增临时性疯狂与遍体鳞伤
    assert out["state_diff"]["tags"]["e1"]["added"] == ["临时性疯狂", "状态:遍体鳞伤"]


def test_san_day_start_initialized_when_zero(storage, world_id):
    e = _make(
        storage, world_id, san=40, san_max=70, san_day_start=0, san_day_loss=0
    )
    out = _call(storage, e, san_change=-2)
    assert out["state_diff"]["numeric_changes"] == {
        "e1.san": -2,
        "e1.san_day_start": 40,
        "e1.san_day_loss": 2,
    }
    assert out["insanity"] is None
    assert out["rule_hints"]["indefinite_insanity_hit"] is False


def test_insanity_keeps_diff_rollback_consistent(storage, entity):
    # 疯狂折半 HP、单日累计与硬状态 Tag 全部进 diff（取反可精确还原）
    e2 = _int_entity(storage, entity)
    out = _call(storage, e2, san_change=-6, rng=SeqRng([3, 0, 3, 4]))
    assert out["state_diff"]["numeric_changes"] == {
        "player_02.san": -6,
        "player_02.san_day_loss": 6,
        "player_02.hp": -5,
    }
    assert set(out["state_diff"]["tags"]["player_02"]["added"]) == {
        "临时性疯狂",
        "疯狂潜伏期",
        "状态:遍体鳞伤",
    }


# ============================================
# 段 B4：现场救治
# ============================================

def test_first_aid_stabilizes_dying(storage, world_id):
    e = _make(storage, world_id, hp=0, hp_max=12, skills={"急救": 50}, tags=["濒死", "昏迷"])
    out = _call(storage, e, treatment="first_aid", rng=SeqRng([2, 0]))
    assert out["check"]["skill_or_attribute"] == "急救"
    assert out["stats_changed"]["hp"] == {"old": 0, "new": 1, "delta": 1, "requested": 1}
    assert out["state_diff"]["numeric_changes"] == {"e1.hp": 1}
    assert out["state_diff"]["tags"]["e1"]["added"] == ["已稳定"]
    assert out["treatment_result"]["stabilized"] is True


def test_first_aid_reuses_segment_a_check(storage, world_id):
    e = _make(storage, world_id, hp=10, hp_max=12, skills={"急救": 50})
    # 段 A 已执行检定则复用结果，不再消耗额外骰子
    out = _call(
        storage,
        e,
        skill_or_attribute="急救",
        treatment="first_aid",
        rng=SeqRng([2, 0]),
    )
    assert out["stats_changed"]["hp"]["new"] == 11
    assert out["check"]["skill_or_attribute"] == "急救"


def test_medicine_heals_and_clears_major_wound(storage, world_id):
    e = _make(storage, world_id, hp=5, hp_max=12, skills={"医学": 50}, tags=["重伤"])
    # 医学检定 20 成功 → 1D3 掷 2 → hp 5->7 过半解除重伤
    out = _call(storage, e, treatment="medicine", rng=SeqRng([2, 0, 2]))
    assert out["stats_changed"]["hp"] == {"old": 5, "new": 7, "delta": 2, "requested": 2}
    assert out["state_diff"]["numeric_changes"] == {"e1.hp": 2}
    assert out["state_diff"]["tags"]["e1"]["removed"] == ["重伤"]
    assert out["treatment_result"]["rolled"] == 2


def test_medicine_on_unstabilized_dying_raises(storage, world_id):
    e = _make(storage, world_id, hp=0, hp_max=12, skills={"医学": 50}, tags=["濒死", "昏迷"])
    with pytest.raises(ValueError):
        _call(storage, e, treatment="medicine", rng=SeqRng([2, 0]))


def test_psychoanalysis_fumble_drains_san(storage, world_id):
    e = _make(storage, world_id, san=50, san_max=70, skills={"精神分析": 50}, tags=["疯狂发作中"])
    # 技能 50 掷 100 大失败 → 1D6 掷 4 扣 4 点 SAN
    out = _call(storage, e, treatment="psychoanalysis", rng=SeqRng([0, 0, 4]))
    assert out["check"]["success_level"] == "FUMBLE"
    assert out["stats_changed"]["san"] == {"old": 50, "new": 46, "delta": -4, "requested": -4}
    assert out["state_diff"]["numeric_changes"] == {"e1.san": -4}
    assert out["treatment_result"]["san_delta"] == -4


def test_psychoanalysis_success_removes_episode_tag(storage, world_id):
    e = _make(storage, world_id, san=50, san_max=70, skills={"精神分析": 90}, tags=["疯狂发作中"])
    out = _call(storage, e, treatment="psychoanalysis", rng=SeqRng([2, 0]))
    assert out["stats_changed"] is None
    assert out["state_diff"]["tags"]["e1"]["removed"] == ["疯狂发作中"]
    assert out["treatment_result"]["tags_removed"] == ["疯狂发作中"]


# ============================================
# 段 B5：安全休整重置单日计数
# ============================================

def test_reset_san_day_clears_temporary_and_counters(storage, world_id):
    e = _make(
        storage,
        world_id,
        san=40,
        san_max=70,
        san_day_start=58,
        san_day_loss=18,
        tags=["临时性疯狂", "疯狂潜伏期", "状态:遍体鳞伤"],
    )
    out = _call(storage, e, reset_san_day=True)
    assert out["state_diff"]["numeric_changes"] == {
        "e1.san_day_start": -18,
        "e1.san_day_loss": -18,
    }
    assert out["state_diff"]["tags"]["e1"]["removed"] == ["临时性疯狂", "疯狂潜伏期"]


def test_reset_san_day_indefinite_keeps_indefinite(storage, world_id):
    e = _make(
        storage,
        world_id,
        san=40,
        san_max=70,
        san_day_start=50,
        san_day_loss=10,
        tags=["不定性疯狂", "疯狂发作中", "疯狂潜伏期"],
    )
    out = _call(storage, e, reset_san_day=True)
    assert out["state_diff"]["tags"]["e1"]["removed"] == ["疯狂发作中"]
    assert out["state_diff"]["numeric_changes"] == {
        "e1.san_day_start": -10,
        "e1.san_day_loss": -10,
    }


def test_reset_san_day_permanent_keeps_all_tags(storage, world_id):
    e = _make(
        storage,
        world_id,
        san=40,
        san_max=70,
        san_day_start=50,
        san_day_loss=5,
        tags=["永久疯狂"],
    )
    out = _call(storage, e, reset_san_day=True)
    assert out["state_diff"]["tags"] == {}
    assert out["state_diff"]["numeric_changes"] == {
        "e1.san_day_start": -10,
        "e1.san_day_loss": -5,
    }


def test_reset_san_day_combined_with_san_loss_cancels_day_loss(storage, entity):
    out = _call(
        storage,
        entity,
        san_change=-6,
        reset_san_day=True,
    )
    assert out["state_diff"]["numeric_changes"] == {
        "player_01.san": -6,
        "player_01.san_day_start": -6,
    }
    assert "player_01.san_day_loss" not in out["state_diff"]["numeric_changes"]
    assert out["insanity"]["reason"] == "no_int_stat"


# ============================================
# 段 C：背包
# ============================================

def test_inventory_add_and_remove(storage, entity):
    out = _call(
        storage,
        entity,
        items_to_add=[{"name": "钥匙", "quantity": 1}],
        items_to_remove=["手电筒"],
    )
    assert [i["name"] for i in out["inventory_changed"]["added"]] == ["钥匙"]
    assert out["inventory_changed"]["removed"] == ["手电筒"]
    inv_diff = out["state_diff"]["inventory"]["player_01"]
    assert [i["name"] for i in inv_diff["added"]] == ["钥匙"]
    assert [i["name"] for i in inv_diff["removed"]] == ["手电筒"]


def test_inventory_remove_missing_raises(storage, entity):
    with pytest.raises(ItemNotFoundError):
        _call(storage, entity, items_to_remove=["不存在的东西"])


def test_combined_sections(storage, entity):
    out = _call(
        storage,
        entity,
        skill_or_attribute="侦查",
        hp_change=-6,
        san_change=-6,
        rng=SeqRng([2, 3]),
    )
    assert out["check"]["is_success"] is True
    assert out["stats_changed"]["hp"]["delta"] == -6
    assert out["stats_changed"]["san"]["delta"] == -6
    assert out["state_diff"]["numeric_changes"] == {
        "player_01.hp": -6,
        "player_01.san": -6,
        "player_01.san_day_loss": 6,
    }


# ============================================
# 异常路径
# ============================================

def test_empty_update_raises(storage, entity):
    with pytest.raises(EmptyUpdateError):
        _call(storage, entity)


def test_unknown_skill_raises(storage, entity):
    with pytest.raises(SkillNotFoundError):
        _call(storage, entity, skill_or_attribute="御剑术")


def test_sc_conflict_raises(storage, entity):
    with pytest.raises(ConflictingInputError):
        _call(storage, entity, san_change=-1, san_sc_expression="1/1d3")


def test_invalid_bout_mode_raises(storage, entity):
    with pytest.raises(ValueError):
        _call(storage, entity, san_change=-1, bout_mode="bogus")


def test_invalid_treatment_raises(storage, entity):
    with pytest.raises(ValueError):
        _call(storage, entity, treatment="surgery")


def test_treatment_first_aid_with_hp_change_raises(storage, entity):
    with pytest.raises(ConflictingInputError):
        _call(storage, entity, treatment="first_aid", hp_change=1)


def test_treatment_medicine_with_hp_change_raises(storage, entity):
    with pytest.raises(ConflictingInputError):
        _call(storage, entity, treatment="medicine", hp_change=2)


def test_treatment_psychoanalysis_with_san_change_raises(storage, entity):
    with pytest.raises(ConflictingInputError):
        _call(storage, entity, treatment="psychoanalysis", san_change=1)


# ============================================
# 濒死体质检定自动落硬状态
# ============================================

def test_dying_con_fail_auto_marks_dead(storage, world_id):
    e = _make(
        storage, world_id, hp=0, hp_max=12, skills={"CON": 50}, tags=["濒死", "昏迷"]
    )
    # 体质 50 掷 60 失败 → 自动追加死亡标签与 dead 提示
    out = _call(storage, e, skill_or_attribute="体质", rng=SeqRng([6, 0]))
    assert out["state_diff"]["tags"]["e1"]["added"] == ["死亡"]
    assert out["rule_hints"]["dead"] is True
    assert "濒死体质检定失败，角色死亡" in out["summary_for_agent"]


def test_dying_con_success_stays_alive(storage, world_id):
    e = _make(
        storage, world_id, hp=0, hp_max=12, skills={"CON": 50}, tags=["濒死", "昏迷"]
    )
    out = _call(storage, e, skill_or_attribute="体质", rng=SeqRng([3, 0]))
    added = out["state_diff"]["tags"].get("e1", {}).get("added", [])
    assert "死亡" not in added
    assert not (out["rule_hints"] or {}).get("dead")
    assert "濒死体质检定通过，暂保性命" in out["summary_for_agent"]


def test_stabilized_con_fail_relapses_and_drops_hp(storage, world_id):
    e = _make(
        storage,
        world_id,
        hp=1,
        hp_max=12,
        skills={"CON": 50},
        tags=["濒死", "已稳定", "昏迷"],
    )
    out = _call(storage, e, skill_or_attribute="体质", rng=SeqRng([6, 0]))
    assert out["state_diff"]["tags"]["e1"]["removed"] == ["已稳定"]
    assert out["state_diff"]["numeric_changes"]["e1.hp"] == -1
    assert out["stats_changed"]["hp"]["new"] == 0
    assert out["rule_hints"]["dying_relapsed"] is True
    assert "稳定期体质检定失败，伤势恶化退回濒死" in out["summary_for_agent"]


def test_missing_entity_raises(storage, world_id):
    with pytest.raises(EntityNotFoundError):
        check_and_update_stats(
            storage,
            {"world_id": world_id, "entity_id": "ghost_99", "hp_change": -1},
        )


def test_tool_never_writes_db(storage, entity):
    # 纯计算契约：调用后库内数值与背包均未变（写库只走协调器）
    _call(storage, entity, hp_change=-3, items_to_add=[{"name": "钥匙"}], rng=SeqRng([2, 3]))
    fresh = storage.get_entity(entity["world_id"], entity["id"])
    assert fresh["hp"] == 10
    assert fresh["inventory"] == [{"name": "手电筒", "quantity": 1}]
