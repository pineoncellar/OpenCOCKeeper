# -*- coding: utf-8 -*-
"""
@File     :   test_rules_wounds.py
@Desc     :   伤情与现场救治规则内核单测：伤害级联、MP 透支、濒死检定、急救、医学、精神分析
@Note     :   覆盖重伤奇偶上限边界、净伤等于最大 HP 非即死、窒息归零即死、
             护甲按净伤判重伤、重伤常规 CON 阈值与倒地 Tag、救治与精神分析分支
"""

from src.rules.checks import CheckResult, SuccessLevel
from src.rules.wounds import (
    TAG_DEAD,
    TAG_DYING,
    TAG_MAJOR_WOUND,
    TAG_PRONE,
    TAG_STABILIZED,
    TAG_UNCONSCIOUS,
    resolve_damage_cascade,
    resolve_dying_con_check,
    resolve_first_aid,
    resolve_medicine,
    resolve_mp_overflow,
    resolve_psychoanalysis,
)


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


def _check(level, roll=30, threshold=50, skill=50):
    return CheckResult(level, roll, threshold, skill)


def _cascade(**kw):
    base = dict(hp_old=10, hp_max=10, damage_total=0, armor=0, con=50, rng=None)
    base.update(kw)
    return resolve_damage_cascade(**base)


# ============================================
# 伤害级联：重伤边界与即死
# ============================================

def test_cascade_light_damage_no_tags():
    r = _cascade(damage_total=3)
    assert r["net_damage"] == 3 and r["hp_new"] == 7
    assert r["major_wound"] is False and r["prone"] is False
    assert r["unconscious"] is False and r["dying"] is False
    assert r["dead"] is False and r["tags"] == []
    assert r["con_check"] is None


def test_cascade_odd_hp_max_major_boundary():
    # 状态：hp_max=15 时 7 点净伤不足一半为轻伤，8 点净伤达到一半为重伤
    light = _cascade(hp_old=15, hp_max=15, damage_total=7, con=50)
    assert light["major_wound"] is False and light["prone"] is False
    assert light["tags"] == [] and light["con_check"] is None

    major = _cascade(
        hp_old=15, hp_max=15, damage_total=8, con=50, rng=SeqRng([3, 0])
    )
    assert major["major_wound"] is True and major["prone"] is True
    assert TAG_MAJOR_WOUND in major["tags"] and TAG_PRONE in major["tags"]
    assert major["con_check"] is not None


def test_cascade_even_hp_max_major_boundary():
    # 状态：hp_max=10 时 5 点净伤即达到一半构成重伤
    r = _cascade(hp_old=10, hp_max=10, damage_total=5, con=50, rng=SeqRng([3, 0]))
    assert r["major_wound"] is True and r["prone"] is True
    assert r["hp_new"] == 5
    assert TAG_MAJOR_WOUND in r["tags"] and TAG_PRONE in r["tags"]


def test_cascade_net_equal_hp_max_is_major_not_dead():
    # 状态：净伤恰好等于最大 HP 不触发即死，属于重伤并进入濒死
    r = _cascade(hp_old=10, hp_max=10, damage_total=10, con=50)
    assert r["dead"] is False
    assert r["major_wound"] is True and r["prone"] is True
    assert r["dying"] is True and r["unconscious"] is True
    assert r["hp_new"] == 0
    assert r["tags"] == [
        TAG_MAJOR_WOUND, TAG_PRONE, TAG_DYING, TAG_UNCONSCIOUS,
    ]
    assert r["con_check"] is None


def test_cascade_net_greater_than_hp_max_is_dead():
    # 状态：净伤严格超过最大 HP 触发即死，仅挂死亡 Tag 且 HP 不记负值
    r = _cascade(hp_old=10, hp_max=10, damage_total=11, con=50)
    assert r["dead"] is True
    assert r["hp_new"] == 0
    assert r["major_wound"] is False and r["prone"] is False
    assert r["dying"] is False and r["unconscious"] is False
    assert r["tags"] == [TAG_DEAD]
    assert r["con_check"] is None


def test_cascade_armor_reduces_net_and_avoids_death():
    # 状态：护甲吸收后净伤等于最大 HP 非即死，未吸收则净伤超过最大 HP 即死
    armored = _cascade(
        hp_old=10, hp_max=10, damage_total=12, armor=2, con=50
    )
    assert armored["armor_abs"] == 2 and armored["net_damage"] == 10
    assert armored["dead"] is False and armored["dying"] is True

    raw = _cascade(hp_old=10, hp_max=10, damage_total=12, armor=0, con=50)
    assert raw["dead"] is True


# ============================================
# 伤害级联：护甲、CON 检定与 HP 归零
# ============================================

def test_cascade_armor_fully_absorbs_no_major():
    r = _cascade(hp_old=10, hp_max=10, damage_total=6, armor=6, con=50)
    assert r["armor_abs"] == 6 and r["net_damage"] == 0
    assert r["hp_new"] == 10 and r["major_wound"] is False
    assert r["tags"] == [] and r["con_check"] is None


def test_cascade_armor_partial_major_judged_by_net():
    # 状态：hp_max=15 时 10 点伤害被 3 点护甲吸收后净伤 7 不足半血，不判重伤
    light = _cascade(
        hp_old=15, hp_max=15, damage_total=10, armor=3, con=50
    )
    assert light["armor_abs"] == 3 and light["net_damage"] == 7
    assert light["major_wound"] is False and light["tags"] == []

    major = _cascade(
        hp_old=15, hp_max=15, damage_total=10, armor=2, con=50,
        rng=SeqRng([3, 0]),
    )
    assert major["net_damage"] == 8 and major["major_wound"] is True


def test_cascade_major_con_uses_regular_difficulty():
    # 状态：重伤体质检定阈值为完整 CON，30 点常规成功不昏迷
    r = _cascade(
        hp_old=10, hp_max=10, damage_total=5, con=50, rng=SeqRng([3, 0])
    )
    cc = r["con_check"]
    assert cc["threshold"] == 50
    assert cc["success_level"] == SuccessLevel.REGULAR.value
    assert cc["success_level_label"] == "常规成功"
    assert cc["is_success"] is True
    assert r["unconscious"] is False
    assert TAG_UNCONSCIOUS not in r["tags"]


def test_cascade_major_con_fail_unconscious():
    # 状态：60 点大于 CON 50 常规阈值，检定失败陷入昏迷
    r = _cascade(
        hp_old=10, hp_max=10, damage_total=5, con=50, rng=SeqRng([6, 0])
    )
    cc = r["con_check"]
    assert cc["threshold"] == 50
    assert cc["is_success"] is False
    assert cc["success_level_label"] == "失败"
    assert r["unconscious"] is True
    assert TAG_UNCONSCIOUS in r["tags"]


def test_cascade_major_con_missing_skips_check():
    r = _cascade(hp_old=10, hp_max=10, damage_total=5, con=None)
    assert r["major_wound"] is True and r["prone"] is True
    assert r["con_check"] is None and r["unconscious"] is False


def test_cascade_hp_zero_light_unconscious_not_dying():
    # 状态：轻伤归零仅昏迷不濒死
    r = _cascade(hp_old=3, hp_max=10, damage_total=3, con=50)
    assert r["dying"] is False and r["unconscious"] is True
    assert r["tags"] == [TAG_UNCONSCIOUS]


def test_cascade_hp_zero_major_dying():
    # 状态：本次重伤导致归零进入濒死
    r = _cascade(hp_old=4, hp_max=10, damage_total=6, con=50)
    assert r["major_wound"] is True and r["dying"] is True
    assert r["unconscious"] is True
    assert TAG_DYING in r["tags"] and TAG_MAJOR_WOUND in r["tags"]


def test_cascade_hp_zero_already_major_dying():
    # 状态：既往重伤且本次轻伤归零仍进入濒死
    r = _cascade(
        hp_old=3, hp_max=10, damage_total=3, con=50, already_major_wound=True
    )
    assert r["dying"] is True and r["unconscious"] is True
    assert TAG_DYING in r["tags"]


def test_cascade_hp_zero_already_dying_dying():
    # 状态：既往濒死且本次轻伤归零维持濒死
    r = _cascade(
        hp_old=3, hp_max=10, damage_total=3, con=50, already_dying=True
    )
    assert r["dying"] is True and r["unconscious"] is True
    assert TAG_DYING in r["tags"]


def test_cascade_ignore_major_wound_death_on_zero():
    # 状态：窒息/溺水忽略重伤条件，HP 归零直接判死；未归零则不判死
    r = _cascade(
        hp_old=5, hp_max=10, damage_total=5, con=50,
        ignore_major_wound_for_death=True,
    )
    assert r["dead"] is True and r["tags"] == [TAG_DEAD]
    assert r["dying"] is False and r["major_wound"] is False

    safe = _cascade(
        hp_old=10, hp_max=10, damage_total=5, con=50,
        ignore_major_wound_for_death=True,
    )
    assert safe["hp_new"] == 5 and safe["dead"] is False


# ============================================
# MP 透支结算
# ============================================

def test_mp_overflow_exceeds_current_mp():
    r = resolve_mp_overflow(mp_old=5, mp_max=10, mp_delta=-8)
    assert r["mp_old"] == 5 and r["mp_new"] == 0
    assert r["mp_applied"] == -5 and r["hp_overflow_damage"] == 3


def test_mp_overflow_within_bounds_no_hp_damage():
    r = resolve_mp_overflow(mp_old=5, mp_max=10, mp_delta=-3)
    assert r["mp_new"] == 2 and r["mp_applied"] == -3
    assert r["hp_overflow_damage"] == 0


def test_mp_overflow_exact_zero_no_overflow():
    r = resolve_mp_overflow(mp_old=5, mp_max=10, mp_delta=-5)
    assert r["mp_new"] == 0 and r["mp_applied"] == -5
    assert r["hp_overflow_damage"] == 0


def test_mp_overflow_gain_clamped_to_max():
    r = resolve_mp_overflow(mp_old=5, mp_max=10, mp_delta=10)
    assert r["mp_new"] == 10 and r["mp_applied"] == 5
    assert r["hp_overflow_damage"] == 0


# ============================================
# 濒死体质检定
# ============================================

def test_dying_con_check_missing_con():
    r = resolve_dying_con_check(con=None)
    assert r == {
        "ok": False,
        "check": None,
        "survived": True,
        "died": False,
        "relapsed": False,
    }


def test_dying_con_check_unstabilized_success():
    r = resolve_dying_con_check(con=50, rng=SeqRng([3, 0]))
    assert r["ok"] is True and r["check"]["is_success"] is True
    assert r["check"]["threshold"] == 50
    assert r["survived"] is True and r["died"] is False
    assert r["relapsed"] is False


def test_dying_con_check_unstabilized_fail_dies():
    r = resolve_dying_con_check(con=50, rng=SeqRng([6, 0]))
    assert r["ok"] is True and r["check"]["is_success"] is False
    assert r["survived"] is False and r["died"] is True
    assert r["relapsed"] is False


def test_dying_con_check_stabilized_fail_relapses():
    r = resolve_dying_con_check(
        con=50, stabilized=True, rng=SeqRng([6, 0])
    )
    assert r["ok"] is True and r["check"]["is_success"] is False
    assert r["survived"] is True and r["died"] is False
    assert r["relapsed"] is True


def test_dying_con_check_stabilized_success():
    r = resolve_dying_con_check(
        con=50, stabilized=True, rng=SeqRng([3, 0])
    )
    assert r["ok"] is True and r["check"]["is_success"] is True
    assert r["survived"] is True and r["died"] is False
    assert r["relapsed"] is False


def test_dying_con_check_reuses_given_result_without_rng():
    # 传入已有检定结果时直接复用，不重新掷骰（即使 con 为空也能判定）
    failed = _check(SuccessLevel.FAILURE, roll=60, threshold=50, skill=50)
    died = resolve_dying_con_check(
        con=None, check_result=failed, rng=SeqRng([])
    )
    assert died["ok"] is True and died["died"] is True
    assert died["check"]["roll_value"] == 60
    assert died["check"]["kind"] == "con_check_dying"
    relapsed = resolve_dying_con_check(
        con=50, stabilized=True, check_result=failed, rng=SeqRng([])
    )
    assert relapsed["ok"] is True and relapsed["relapsed"] is True
    assert relapsed["check"]["kind"] == "con_check_stabilized"


# ============================================
# 急救结算
# ============================================

def test_first_aid_failure_no_change():
    r = resolve_first_aid(
        hp_old=8, hp_max=12, tags=["昏迷"], check_result=_check(SuccessLevel.FAILURE),
    )
    assert r["ok"] is True and r["applied"] is False
    assert r["healed"] == 0 and r["hp_new"] == 8
    assert r["tags_added"] == [] and r["tags_removed"] == []
    assert r["stabilized"] is False and r["note"] == "急救未成功"


def test_first_aid_success_on_dying_stabilizes_and_grants_temp_hp():
    r = resolve_first_aid(
        hp_old=0, hp_max=12, tags=[TAG_DYING, TAG_PRONE, TAG_UNCONSCIOUS],
        check_result=_check(SuccessLevel.REGULAR),
    )
    assert r["ok"] is True and r["applied"] is True
    assert r["healed"] == 1 and r["hp_new"] == 1
    assert r["tags_added"] == [TAG_STABILIZED]
    assert r["tags_removed"] == []
    assert r["stabilized"] is True


def test_first_aid_success_on_dying_already_stabilized_no_duplicate_tag():
    r = resolve_first_aid(
        hp_old=1, hp_max=12, tags=[TAG_DYING, TAG_STABILIZED],
        check_result=_check(SuccessLevel.REGULAR),
    )
    assert r["tags_added"] == [] and r["stabilized"] is True
    assert r["hp_new"] == 2


def test_first_aid_success_on_light_wound_heals_one_and_clears_unconscious():
    r = resolve_first_aid(
        hp_old=5, hp_max=12, tags=[TAG_UNCONSCIOUS],
        check_result=_check(SuccessLevel.REGULAR),
    )
    assert r["applied"] is True and r["healed"] == 1
    assert r["hp_new"] == 6
    assert r["tags_removed"] == [TAG_UNCONSCIOUS]
    assert r["tags_added"] == [] and r["stabilized"] is False


def test_first_aid_success_without_unconscious_has_no_tag_removal():
    r = resolve_first_aid(
        hp_old=5, hp_max=12, tags=[TAG_MAJOR_WOUND],
        check_result=_check(SuccessLevel.REGULAR),
    )
    assert r["hp_new"] == 6 and r["tags_removed"] == []
    assert r["tags_added"] == [] and r["stabilized"] is False


def test_first_aid_success_clamped_at_hp_max():
    r = resolve_first_aid(
        hp_old=12, hp_max=12, tags=[],
        check_result=_check(SuccessLevel.REGULAR),
    )
    assert r["applied"] is True and r["healed"] == 0 and r["hp_new"] == 12


# ============================================
# 医学结算
# ============================================

def test_medicine_blocks_dying_without_stabilized():
    r = resolve_medicine(
        hp_old=0, hp_max=12, tags=[TAG_DYING],
        check_result=_check(SuccessLevel.REGULAR), rng=SeqRng([]),
    )
    assert r["ok"] is False and r["applied"] is False
    assert r["healed"] == 0 and r["hp_new"] == 0
    assert r["tags_added"] == [] and r["tags_removed"] == []
    assert r["error"] == "濒死角色必须先经急救稳定伤势，才能接受医学治疗"


def test_medicine_failure_no_change():
    r = resolve_medicine(
        hp_old=3, hp_max=10, tags=[TAG_MAJOR_WOUND],
        check_result=_check(SuccessLevel.FAILURE), rng=SeqRng([]),
    )
    assert r["ok"] is True and r["applied"] is False
    assert r["healed"] == 0 and r["hp_new"] == 3
    assert r["tags_removed"] == []


def test_medicine_success_on_stabilized_dying_clears_tags():
    r = resolve_medicine(
        hp_old=1, hp_max=12,
        tags=[TAG_DYING, TAG_STABILIZED, TAG_UNCONSCIOUS],
        check_result=_check(SuccessLevel.REGULAR), rng=SeqRng([2]),
    )
    assert r["ok"] is True and r["applied"] is True
    assert r["rolled"] == 2 and r["healed"] == 2 and r["hp_new"] == 3
    assert r["tags_removed"] == [TAG_DYING, TAG_STABILIZED, TAG_UNCONSCIOUS]


def test_medicine_success_on_major_wound_clears_above_half():
    # 状态：hp_max=10 时回复到 6 超过半血，解除重伤 Tag
    r = resolve_medicine(
        hp_old=3, hp_max=10, tags=[TAG_MAJOR_WOUND],
        check_result=_check(SuccessLevel.REGULAR), rng=SeqRng([3]),
    )
    assert r["hp_new"] == 6 and TAG_MAJOR_WOUND in r["tags_removed"]

    # 状态：hp_max=15 时回复到 7 未超过半血，保留重伤 Tag
    keep = resolve_medicine(
        hp_old=5, hp_max=15, tags=[TAG_MAJOR_WOUND],
        check_result=_check(SuccessLevel.REGULAR), rng=SeqRng([2]),
    )
    assert keep["hp_new"] == 7 and TAG_MAJOR_WOUND not in keep["tags_removed"]


def test_medicine_success_clamped_at_hp_max():
    r = resolve_medicine(
        hp_old=10, hp_max=10, tags=[],
        check_result=_check(SuccessLevel.REGULAR), rng=SeqRng([3]),
    )
    assert r["rolled"] == 3 and r["healed"] == 0 and r["hp_new"] == 10


# ============================================
# 精神分析结算
# ============================================

def test_psychoanalysis_fumble_loses_san():
    r = resolve_psychoanalysis(
        san_old=50, san_max=99, tags=["疯狂发作中"],
        check_result=_check(SuccessLevel.FUMBLE), rng=SeqRng([4]),
    )
    assert r["san_delta"] == -4 and r["san_new"] == 46
    assert r["tags_removed"] == []
    assert "大失败" in r["note"] and "理智" in r["note"]


def test_psychoanalysis_fumble_san_clamped_at_zero():
    r = resolve_psychoanalysis(
        san_old=2, san_max=99, tags=[],
        check_result=_check(SuccessLevel.FUMBLE), rng=SeqRng([5]),
    )
    assert r["san_delta"] == -2 and r["san_new"] == 0


def test_psychoanalysis_success_removes_episode_tag_without_restore():
    r = resolve_psychoanalysis(
        san_old=50, san_max=99, tags=["疯狂发作中"],
        check_result=_check(SuccessLevel.REGULAR), restore_san=False,
        rng=SeqRng([]),
    )
    assert r["san_delta"] == 0 and r["san_new"] == 50
    assert r["tags_removed"] == ["疯狂发作中"]


def test_psychoanalysis_success_restores_san():
    r = resolve_psychoanalysis(
        san_old=50, san_max=51, tags=[],
        check_result=_check(SuccessLevel.REGULAR), restore_san=True,
        rng=SeqRng([3]),
    )
    assert r["rolled"] == 3 and r["san_delta"] == 1 and r["san_new"] == 51
    assert r["tags_removed"] == []


def test_psychoanalysis_regular_failure_no_change():
    r = resolve_psychoanalysis(
        san_old=50, san_max=99, tags=["疯狂发作中"],
        check_result=_check(SuccessLevel.FAILURE), restore_san=True,
        rng=SeqRng([]),
    )
    assert r["san_delta"] == 0 and r["san_new"] == 50
    assert r["tags_removed"] == []
