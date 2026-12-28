# -*- coding: utf-8 -*-
"""
@File     :   test_rules_insanity.py
@Desc     :   理智与疯狂规则内核单测：阈值门禁、INT 成败、总结/即时发作抽表、衍生 HP、
             级联恐惧/躁狂、SC 大失败满损、发作期免疫与不定性/潜伏期再发
@Note     :   纯函数注入 SeqRng 固定骰序；骰序见 resolve_sanity_loss 与 resolve_temporary_insanity 文档
"""

import pytest

from src.rules.insanity import (
    TAG_INDEFINITE_INSANITY,
    TAG_INSANITY_BOUT,
    TAG_INSANITY_UNDERLYING,
    TAG_PERMANENT_INSANITY,
    TAG_TEMPORARY_INSANITY,
    TEMPORARY_INSANITY_LOSS,
    is_bout_immune,
    resolve_sanity_loss,
    resolve_sc_roll,
    resolve_temporary_insanity,
)
from src.rules.insanity_tables import (
    MANIAS,
    PHOBIAS,
    REALTIME_BOUTS,
    SUMMARY_BOUTS,
    pick_realtime_bout,
)


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


# ============================================
# 阈值门禁
# ============================================

def test_below_threshold_not_triggered():
    # san_loss=4 < 5 直接不触发，不消耗骰序
    r = resolve_temporary_insanity(4, 70, 58, 10, rng=SeqRng([]))
    assert r.triggered is False
    assert r.reason == "below_threshold"
    assert r.checks == []


def test_threshold_boundary_exact_five():
    # san_loss=5 == 门槛：需 INT 检定；掷 30 <= 70 通过
    r = resolve_temporary_insanity(
        5, 70, 58, 10, rng=SeqRng([3, 0, 3, 4])
    )
    assert r.triggered is True
    assert r.reason == "int_understood"


def test_threshold_constant_is_five():
    assert TEMPORARY_INSANITY_LOSS == 5


# ============================================
# INT 缺失与 INT 失败（心智保护）
# ============================================

def test_no_int_stat_protection():
    # 实体无 INT：直接视为心智保护生效，不抛异常、不消耗骰序
    r = resolve_temporary_insanity(6, None, 58, 10, rng=SeqRng([]))
    assert r.triggered is False
    assert r.reason == "no_int_stat"
    assert r.to_dict()["triggered"] is False


def test_int_failure_protection():
    # INT 检定失败（70 > 70 目标）：掷 78 失败 -> 心智封闭未发狂
    r = resolve_temporary_insanity(6, 70, 58, 10, rng=SeqRng([7, 8]))
    assert r.triggered is False
    assert r.reason == "int_protection"
    assert len(r.checks) == 1
    assert r.checks[0]["skill_or_attribute"] == "智力"
    assert r.checks[0]["is_success"] is False


# ============================================
# 触发：总结发作抽表与时长
# ============================================

def test_triggered_summary_bout_and_duration():
    # INT 检定成功（30 <= 70），1D10 抽表 = 1（失忆），时长 1D10 = 4
    r = resolve_temporary_insanity(6, 70, 58, 10, rng=SeqRng([3, 0, 1, 4]))
    assert r.triggered is True
    assert r.type == "TEMPORARY"
    assert r.bout_mode == "SUMMARY"
    bout = r.bout_result
    assert bout["table_id"] == 1
    assert bout["name"] == "失忆"
    assert bout["duration_hours"] == 4
    assert bout["hp_halved"] is False
    assert r.hp_loss == 0
    assert len(r.checks) == 2  # 智力检定 + 总结发作
    assert r.checks[1]["kind"] == "bout"
    assert r.checks[1]["success_level_label"] == "抽中：失忆"


def test_table7_has_ten_entries():
    assert len(SUMMARY_BOUTS) == 10


# ============================================
# 遍体鳞伤：衍生 HP 折半
# ============================================

def test_battered_halves_hp():
    # INT 通过（30<=70），抽表 = 3（遍体鳞伤），时长 4；hp 10 -> target 5
    r = resolve_temporary_insanity(6, 70, 58, 10, rng=SeqRng([3, 0, 3, 4]))
    assert r.triggered is True
    assert r.bout_result["name"] == "遍体鳞伤"
    assert r.bout_result["hp_halved"] is True
    assert r.hp_loss == 5


def test_battered_keeps_min_one_hp():
    # hp=1 折半 -> max(1, 0) = 1，hp_loss 0（不产生空变更）
    r = resolve_temporary_insanity(6, 70, 58, 1, rng=SeqRng([3, 0, 3, 2]))
    assert r.hp_loss == 0
    assert r.bout_result["hp_halved"] is True


# ============================================
# 级联：恐惧症 / 躁狂症 1D100 抽表
# ============================================

def test_phobia_cascade():
    # INT 通过（30<=70），抽表 = 9（恐惧症），1D100 掷 48 按表 9 取条目，时长 2
    r = resolve_temporary_insanity(6, 70, 58, 10, rng=SeqRng([3, 0, 9, 48, 2]))
    assert r.triggered is True
    bout = r.bout_result
    assert bout["name"] == "恐惧症"
    assert bout["extra_kind"] == "恐惧症"
    assert bout["extra_name"] == PHOBIAS[48]
    assert r.hp_loss == 0
    assert len(r.checks) == 3  # 智力 + 总结发作 + 抽取恐惧症
    assert r.checks[2]["kind"] == "extra"
    assert r.checks[2]["roll_value"] == 48


def test_mania_cascade():
    # INT 通过（30<=70），抽表 = 10（躁狂症），1D100 掷 36 按表 10 取条目，时长 3
    r = resolve_temporary_insanity(6, 70, 58, 10, rng=SeqRng([3, 0, 10, 36, 3]))
    assert r.triggered is True
    assert r.bout_result["extra_name"] == MANIAS[36]
    assert r.bout_result["extra_kind"] == "躁狂症"
    assert len(r.checks) == 3
    assert r.checks[2]["roll_value"] == 36


def test_phobia_mania_tables_full():
    assert len(PHOBIAS) == 100
    assert len(MANIAS) == 100


# ============================================
# 序列化契约
# ============================================

def test_to_dict_omits_bout_when_not_triggered():
    r = resolve_temporary_insanity(4, 70, 58, 10, rng=SeqRng([]))
    d = r.to_dict()
    assert "bout_result" not in d
    assert d == {
        "triggered": False,
        "reason": "below_threshold",
        "type": "NONE",
        "bout_mode": "SUMMARY",
        "checks": [],
    }


def test_to_dict_contains_bout_when_triggered():
    r = resolve_temporary_insanity(6, 70, 58, 10, rng=SeqRng([3, 0, 1, 4]))
    d = r.to_dict()
    assert "bout_result" in d
    assert d["bout_result"]["name"] == "失忆"


# ============================================
# 表 7：即时症状完整性与抽表
# ============================================

REALTIME_NAMES = [
    "失忆",
    "假性残疾",
    "暴力倾向",
    "偏执妄想",
    "人际依赖",
    "昏厥",
    "惊慌逃窜",
    "歇斯底里",
    "恐惧症",
    "躁狂症",
]


def test_realtime_bouts_has_ten_entries():
    assert len(REALTIME_BOUTS) == 10
    assert sorted(REALTIME_BOUTS) == list(range(1, 11))
    for key in range(1, 11):
        entry = REALTIME_BOUTS[key]
        assert entry["name"] == REALTIME_NAMES[key - 1]
        assert entry["narrate"].strip()


def test_pick_realtime_bout_uses_d10():
    entry = pick_realtime_bout(rng=SeqRng([7]))
    assert entry["name"] == "惊慌逃窜"


# ============================================
# 理智检定（SC）与大失败满损
# ============================================


def test_sc_roll_success_uses_ok_expression():
    # 理智 58，掷 30 成功，损失取成功档 1
    out = resolve_sc_roll(58, "1/1D6", rng=SeqRng([3, 0]))
    assert out["loss"] == 1
    assert out["expression_used"] == "1"
    assert out["is_fumble_max"] is False
    assert out["involuntary_action"] is False
    block = out["check_block"]
    assert block["skill_or_attribute"] == "理智"
    assert block["roll_value"] == 30
    assert block["threshold"] == 58
    assert block["is_success"] is True
    assert block["bonus_penalty_dice"] == 0
    assert block["kind"] == "san"
    assert block["success_level"] == "REGULAR"
    assert block["success_level_label"] == "常规成功"


def test_sc_roll_failure_rolls_fail_expression():
    # 理智 58，掷 70 失败，损失掷 1D6 = 4
    out = resolve_sc_roll(58, "1/1D6", rng=SeqRng([7, 0, 4]))
    assert out["loss"] == 4
    assert out["expression_used"] == "1D6"
    assert out["is_fumble_max"] is False
    assert out["involuntary_action"] is True
    assert out["check_block"]["is_success"] is False


def test_sc_roll_fumble_max_when_san_below_fifty():
    # 理智 45 < 50，掷 96-100 即大失败，直接取失败档最大值且不掷失败档骰子
    out = resolve_sc_roll(45, "1/1D8", rng=SeqRng([9, 6]))
    assert out["loss"] == 8
    assert out["is_fumble_max"] is True
    assert out["expression_used"] == "1D8"
    assert out["involuntary_action"] is True
    assert out["check"].is_fumble is True
    assert out["check_block"]["success_level"] == "FUMBLE"
    assert out["check_block"]["success_level_label"] == "大失败"


def test_sc_roll_ninety_six_not_fumble_when_san_at_least_fifty():
    # 理智 58 >= 50，掷 95 仅普通失败，不触发大失败满损
    out = resolve_sc_roll(58, "1/1D6", rng=SeqRng([9, 5, 2]))
    assert out["loss"] == 2
    assert out["is_fumble_max"] is False
    assert out["check"].success_level.value == "FAILURE"


def test_sc_roll_hundred_always_fumble():
    # 理智 58 >= 50，掷 100 仍为大失败，损失取失败档 2D10 最大值 20
    out = resolve_sc_roll(58, "1/2D10", rng=SeqRng([0, 0]))
    assert out["loss"] == 20
    assert out["is_fumble_max"] is True
    assert out["check"].is_fumble is True


def test_sc_roll_requires_slash():
    with pytest.raises(ValueError):
        resolve_sc_roll(58, "1D6", rng=SeqRng([]))


# ============================================
# 发作期免疫与非法模式
# ============================================


def test_is_bout_immune():
    assert is_bout_immune([TAG_INSANITY_BOUT]) is True
    assert is_bout_immune([TAG_INSANITY_UNDERLYING]) is False
    assert is_bout_immune(None) is False
    assert is_bout_immune([]) is False


def test_bout_immune_skips_without_consuming_dice():
    # 发作期间免疫后续理智损失，不消耗骰序、不抽表
    r = resolve_sanity_loss(
        san_loss=12,
        current_san_after=20,
        current_hp=10,
        int_val=70,
        existing_tags=[TAG_INSANITY_BOUT],
        rng=SeqRng([]),
    )
    assert r.triggered is False
    assert r.reason == "bout_immune"
    assert r.checks == []


def test_invalid_bout_mode_raises():
    with pytest.raises(ValueError):
        resolve_sanity_loss(
            san_loss=6, current_san_after=40, current_hp=10, bout_mode="bogus"
        )


# ============================================
# 永久疯狂与不定性疯狂
# ============================================


def test_san_zero_triggers_permanent_insanity():
    # SAN 归 0 即永久疯狂，不抽发作表、不消耗骰序
    r = resolve_sanity_loss(
        san_loss=10,
        current_san_after=0,
        current_hp=10,
        int_val=70,
        rng=SeqRng([]),
    )
    assert r.triggered is True
    assert r.reason == "san_zero"
    assert r.type == "PERMANENT"
    assert r.tags == [TAG_PERMANENT_INSANITY]
    assert r.bout_result is None


def test_indefinite_insanity_skips_int_check():
    # 单日累计损失 10 >= 当日起始 50 的五分之一，跳过 INT 检定直接抽表
    # 骰序仅含抽表 1D10 = 3（遍体鳞伤）与时长 1D10 = 4，无 INT 两骰
    r = resolve_sanity_loss(
        san_loss=4,
        current_san_after=46,
        current_hp=10,
        int_val=70,
        san_day_start=50,
        san_day_loss_after=10,
        rng=SeqRng([3, 4]),
    )
    assert r.triggered is True
    assert r.reason == "indefinite_threshold"
    assert r.type == "INDEFINITE"
    assert r.bout_result["name"] == "遍体鳞伤"
    assert r.bout_result["duration_hours"] == 4
    assert r.hp_loss == 5
    assert len(r.checks) == 1
    assert r.checks[0]["kind"] == "bout"
    assert r.tags == [
        TAG_INDEFINITE_INSANITY,
        TAG_INSANITY_UNDERLYING,
        "状态:遍体鳞伤",
    ]


def test_indefinite_insanity_not_retriggered_when_already_indefinite():
    # 已是不定性疯狂时不再走不定性分支，落到潜伏期再发分支
    r = resolve_sanity_loss(
        san_loss=1,
        current_san_after=46,
        current_hp=10,
        int_val=70,
        san_day_start=50,
        san_day_loss_after=10,
        existing_tags=[TAG_INDEFINITE_INSANITY],
        rng=SeqRng([1, 3]),
    )
    assert r.triggered is True
    assert r.reason == "underlying_relapse"
    assert r.type == "INDEFINITE"


# ============================================
# 疯狂潜伏期：1 点 SAN 损失再发
# ============================================


def test_underlying_relapse_with_one_san_loss():
    # 潜伏期内仅损失 1 点 SAN 也直接抽表（骰序 抽表 1D10=1 失忆 + 时长 1D10=3），无 INT/门槛
    r = resolve_sanity_loss(
        san_loss=1,
        current_san_after=57,
        current_hp=10,
        int_val=70,
        existing_tags=[TAG_INSANITY_UNDERLYING],
        rng=SeqRng([1, 3]),
    )
    assert r.triggered is True
    assert r.reason == "underlying_relapse"
    assert r.type == "TEMPORARY"
    assert r.bout_result["name"] == "失忆"
    assert r.bout_result["duration_hours"] == 3
    assert len(r.checks) == 1
    assert r.checks[0]["kind"] == "bout"
    assert r.tags == [TAG_TEMPORARY_INSANITY, TAG_INSANITY_UNDERLYING]


def test_temporary_tag_does_not_gate_underlying_relapse():
    # 已挂临时性疯狂也视为处于潜伏期，同样跳过 INT 检定
    r = resolve_sanity_loss(
        san_loss=1,
        current_san_after=57,
        current_hp=10,
        existing_tags=[TAG_TEMPORARY_INSANITY],
        rng=SeqRng([8, 2]),
    )
    assert r.triggered is True
    assert r.reason == "underlying_relapse"
    assert r.bout_result["name"] == "惊慌逃窜"
    assert r.type == "TEMPORARY"


# ============================================
# 即时发作（表 7）与阶段 Tag
# ============================================

def test_realtime_bout_with_duration_rounds():
    # INT 通过（30<=70），1D10 抽表 7 = 6（昏厥），持续 1D10 轮 = 5
    r = resolve_sanity_loss(
        san_loss=6,
        current_san_after=52,
        current_hp=10,
        int_val=70,
        bout_mode="realtime",
        rng=SeqRng([3, 0, 6, 5]),
    )
    assert r.triggered is True
    assert r.bout_mode == "REALTIME"
    assert r.bout_result["name"] == "昏厥"
    assert r.bout_result["duration_rounds"] == 5
    assert "duration_hours" not in r.bout_result
    assert len(r.checks) == 2
    assert r.checks[1]["skill_or_attribute"] == "即时发作"
    assert r.checks[1]["duration_rounds"] == 5
    assert r.tags == [
        TAG_TEMPORARY_INSANITY,
        TAG_INSANITY_BOUT,
        TAG_INSANITY_UNDERLYING,
    ]


def test_realtime_bout_phobia_cascade():
    # 即时发作抽中恐惧症并级联 1D100 查表 9
    r = resolve_sanity_loss(
        san_loss=6,
        current_san_after=52,
        current_hp=10,
        int_val=70,
        bout_mode="REALTIME",
        rng=SeqRng([3, 0, 9, 48, 2]),
    )
    assert r.bout_result["extra_kind"] == "恐惧症"
    assert r.bout_result["extra_name"] == PHOBIAS[48]
    assert r.bout_result["duration_rounds"] == 2
    assert len(r.checks) == 3
    assert r.checks[2]["kind"] == "extra"
    assert r.checks[2]["roll_value"] == 48
    assert f"恐惧症:{PHOBIAS[48]}" in r.tags


def test_realtime_bout_mania_cascade():
    r = resolve_sanity_loss(
        san_loss=6,
        current_san_after=52,
        current_hp=10,
        int_val=70,
        bout_mode="REALTIME",
        rng=SeqRng([3, 0, 10, 36, 3]),
    )
    assert r.bout_result["extra_kind"] == "躁狂症"
    assert r.bout_result["extra_name"] == MANIAS[36]
    assert r.bout_result["duration_rounds"] == 3
    assert f"躁狂症:{MANIAS[36]}" in r.tags


def test_summary_mode_tags_underlying_only():
    # 总结发作断片跳过发作期，挂类型 Tag 与疯狂潜伏期
    r = resolve_sanity_loss(
        san_loss=6,
        current_san_after=52,
        current_hp=10,
        int_val=70,
        rng=SeqRng([3, 0, 1, 4]),
    )
    assert r.triggered is True
    assert r.type == "TEMPORARY"
    assert r.bout_mode == "SUMMARY"
    assert r.tags == [TAG_TEMPORARY_INSANITY, TAG_INSANITY_UNDERLYING]
    assert TAG_INSANITY_BOUT not in r.tags


def test_to_dict_stays_backward_compatible_without_tags():
    # 旧契约：to_dict 不暴露 tags，键集合与既有版本一致
    r = resolve_sanity_loss(
        san_loss=6,
        current_san_after=52,
        current_hp=10,
        int_val=70,
        rng=SeqRng([3, 0, 1, 4]),
    )
    assert "tags" not in r.to_dict()
    assert set(r.to_dict()) == {
        "triggered",
        "reason",
        "type",
        "bout_mode",
        "checks",
        "bout_result",
    }
    assert r.tags  # 硬状态仍挂在 dataclass 自身
