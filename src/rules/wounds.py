# -*- coding: utf-8 -*-
"""
@File     :   wounds.py
@Desc     :   伤情与现场救治规则内核（纯函数）：伤害级联（护甲/重伤/即死/濒死/昏迷）、
             MP 透支溢出伤害、濒死体质检定、急救、医学与精神分析
@Note     :   零 IO，全部支持注入 rng 保证可复现测试；伤害阈值与濒死判定严格遵循
             CoC 7th《守秘人规则书》伤害和治疗、魔法值章节；不 import storage/llm
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .checks import (
    SUCCESS_LEVEL_LABEL,
    CheckResult,
    Difficulty,
    stat_check,
)
from .dice import roll_ndn
from .stats import clamp_stat

# 物理伤情硬状态 Tag（持久伤情保留在实体上，供后续救治与剧情使用）
TAG_MAJOR_WOUND = "重伤"
TAG_PRONE = "倒地"
TAG_UNCONSCIOUS = "昏迷"
TAG_DYING = "濒死"
TAG_STABILIZED = "已稳定"
TAG_DEAD = "死亡"

# 精神分析可安抚的即时状态 Tag
TAG_INSANITY_EPISODE = "疯狂发作中"


def _con_check_block(result: CheckResult, kind: str) -> Dict[str, Any]:
    """把一次体质检定结果转成权威 CON 检定块（含中文成功等级标签）。"""
    return {
        "kind": kind,
        "skill_or_attribute": "体质",
        "target": "体质",
        "roll_value": result.roll_value,
        "threshold": result.threshold,
        "success_level": result.success_level.value,
        "success_level_label": SUCCESS_LEVEL_LABEL[result.success_level],
        "is_success": result.is_success,
    }


def resolve_damage_cascade(
    *,
    hp_old: int,
    hp_max: int,
    damage_total: int,
    armor: int = 0,
    con: Optional[int] = None,
    rng: Optional[object] = None,
    already_major_wound: bool = False,
    already_dying: bool = False,
    ignore_major_wound_for_death: bool = False,
) -> Dict[str, Any]:
    """一次伤害的完整物理级联：护甲吸收 → HP 扣减 → 即死/重伤 → CON 检定 → 濒死分叉。

    即死条件为净伤严格大于最大 HP；净伤等于最大 HP 属于重伤而非即死。
    重伤条件为净伤达到最大 HP 的一半（含等于），重伤立即倒地。
    重伤且 HP 未归零时执行常规体质检定，失败则昏迷。
    HP 归零时若构成重伤或此前已重伤/濒死则进入濒死，否则仅轻伤昏迷。
    """
    raw = max(0, int(damage_total))
    armor_abs = min(max(0, int(armor)), raw)
    net = raw - armor_abs
    applied, hp_new = clamp_stat(int(hp_old), -net, low=0, high=hp_max)

    # 状态：即死先于重伤判定，仅在净伤严格超过最大 HP 时成立
    dead = bool(hp_max > 0 and net > hp_max)
    # 状态：窒息/溺水等特殊伤害忽略重伤条件，归零即死亡
    if ignore_major_wound_for_death and net > 0 and hp_new <= 0:
        dead = True

    major_wound = (
        (not dead) and net > 0 and hp_max > 0 and (net >= hp_max / 2)
    )
    prone = bool(major_wound)

    con_check: Optional[Dict[str, Any]] = None
    unconscious = False
    if major_wound and hp_new > 0 and con is not None:
        result = stat_check(int(con), Difficulty.REGULAR, rng=rng)
        con_check = _con_check_block(result, "con_check_major_wound")
        if not result.is_success:
            unconscious = True

    # 状态：HP 归零分叉——重伤或既有重伤/濒死进入濒死，否则仅轻伤昏迷
    dying = False
    if (not dead) and hp_new <= 0:
        if major_wound or already_major_wound or already_dying:
            dying = True
            unconscious = True
        else:
            unconscious = True
            dying = False

    # 状态：死亡只挂死亡 Tag，其余按重伤/倒地/濒死/昏迷次序追加
    tags: List[str] = []
    if dead:
        tags.append(TAG_DEAD)
    else:
        if major_wound:
            tags.append(TAG_MAJOR_WOUND)
        if prone:
            tags.append(TAG_PRONE)
        if dying:
            tags.append(TAG_DYING)
        if unconscious or dying:
            tags.append(TAG_UNCONSCIOUS)

    return {
        "armor_abs": armor_abs,
        "net_damage": net,
        "hp_old": int(hp_old),
        "hp_new": hp_new,
        "hp_applied": applied,
        "major_wound": major_wound,
        "prone": prone,
        "unconscious": unconscious,
        "dying": dying,
        "dead": dead,
        "tags": tags,
        "con_check": con_check,
    }


def resolve_mp_overflow(
    *, mp_old: int, mp_max: int, mp_delta: int
) -> Dict[str, Any]:
    """魔法值变更结算：MP 不足部分溢出为 HP 伤害（CoC 7th 魔法值透支）。"""
    old = int(mp_old)
    delta = int(mp_delta)
    if delta < 0 and (old + delta) < 0:
        mp_applied = -old
        mp_new = 0
        hp_overflow_damage = abs(old + delta)
    else:
        mp_applied, mp_new = clamp_stat(old, delta, low=0, high=mp_max)
        hp_overflow_damage = 0
    return {
        "mp_old": old,
        "mp_new": mp_new,
        "mp_applied": mp_applied,
        "hp_overflow_damage": hp_overflow_damage,
    }


def resolve_dying_con_check(
    *,
    con: Optional[int],
    stabilized: bool = False,
    rng: Optional[object] = None,
    check_result: Optional[CheckResult] = None,
) -> Dict[str, Any]:
    """濒死体质检定：濒死者每轮、已稳定濒死者每小时掷常规 CON 检定。

    未稳定者失败即死亡；已稳定者失败仅失去临时 HP 退回濒死（复发）。
    传入 check_result 时直接复用已有检定结果，不重新掷骰。
    """
    result = check_result
    if result is None:
        if con is None:
            return {
                "ok": False,
                "check": None,
                "survived": True,
                "died": False,
                "relapsed": False,
            }
        result = stat_check(int(con), Difficulty.REGULAR, rng=rng)
    kind = (
        "con_check_stabilized" if stabilized else "con_check_dying"
    )
    check = _con_check_block(result, kind)
    survived = True
    died = False
    relapsed = False
    if not result.is_success:
        if stabilized:
            relapsed = True
            survived = True
        else:
            died = True
            survived = False
    return {
        "ok": True,
        "check": check,
        "survived": survived,
        "died": died,
        "relapsed": relapsed,
    }


def resolve_first_aid(
    *,
    hp_old: int,
    hp_max: int,
    tags: List[str],
    check_result: CheckResult,
) -> Dict[str, Any]:
    """急救结算：濒死者稳定伤势并获 1 点临时 HP，其余目标回复 1 点 HP。"""
    tag_list = list(tags or [])
    old = int(hp_old)
    if not check_result.is_success:
        return {
            "ok": True,
            "applied": False,
            "healed": 0,
            "hp_new": old,
            "tags_added": [],
            "tags_removed": [],
            "stabilized": False,
            "note": "急救未成功",
        }
    applied, hp_new = clamp_stat(old, 1, low=0, high=hp_max)
    if TAG_DYING in tag_list:
        tags_added = [] if TAG_STABILIZED in tag_list else [TAG_STABILIZED]
        return {
            "ok": True,
            "applied": True,
            "healed": applied,
            "hp_new": hp_new,
            "tags_added": tags_added,
            "tags_removed": [],
            "stabilized": True,
            "note": "急救成功，稳定濒死伤势",
        }
    # 状态：非濒死者急救回复 1 点 HP，并可使昏迷者恢复意识
    tags_removed = [TAG_UNCONSCIOUS] if TAG_UNCONSCIOUS in tag_list else []
    return {
        "ok": True,
        "applied": True,
        "healed": applied,
        "hp_new": hp_new,
        "tags_added": [],
        "tags_removed": tags_removed,
        "stabilized": False,
        "note": "急救成功，回复 1 点生命值",
    }


def resolve_medicine(
    *,
    hp_old: int,
    hp_max: int,
    tags: List[str],
    check_result: CheckResult,
    rng: Optional[object] = None,
) -> Dict[str, Any]:
    """医学结算：濒死须先经急救稳定；成功回复 1D3 HP 并清除对应伤情 Tag。"""
    tag_list = list(tags or [])
    old = int(hp_old)
    if TAG_DYING in tag_list and TAG_STABILIZED not in tag_list:
        return {
            "ok": False,
            "applied": False,
            "healed": 0,
            "hp_new": old,
            "tags_added": [],
            "tags_removed": [],
            "error": "濒死角色必须先经急救稳定伤势，才能接受医学治疗",
        }
    if not check_result.is_success:
        return {
            "ok": True,
            "applied": False,
            "healed": 0,
            "hp_new": old,
            "tags_added": [],
            "tags_removed": [],
            "rolled": 0,
        }
    rolled = roll_ndn(1, 3, rng)[0]
    applied, hp_new = clamp_stat(old, rolled, low=0, high=hp_max)
    tags_removed: List[str] = []

    # 状态：已稳定的濒死者经医学治疗移除濒死与已稳定，恢复知觉则一并移除昏迷
    if TAG_DYING in tag_list:
        tags_removed.append(TAG_DYING)
        if TAG_STABILIZED in tag_list:
            tags_removed.append(TAG_STABILIZED)
        if hp_new > 0 and TAG_UNCONSCIOUS in tag_list:
            tags_removed.append(TAG_UNCONSCIOUS)
    # 状态：重伤在 HP 回复过半后解除
    if (
        TAG_MAJOR_WOUND in tag_list
        and hp_max > 0
        and hp_new > hp_max / 2
    ):
        tags_removed.append(TAG_MAJOR_WOUND)
    return {
        "ok": True,
        "applied": True,
        "rolled": rolled,
        "healed": applied,
        "hp_new": hp_new,
        "tags_added": [],
        "tags_removed": tags_removed,
    }


def resolve_psychoanalysis(
    *,
    san_old: int,
    san_max: int,
    tags: List[str],
    check_result: CheckResult,
    restore_san: bool = False,
    rng: Optional[object] = None,
) -> Dict[str, Any]:
    """精神分析结算：大失败扣 1D6 SAN，成功可中止疯狂发作并按需回复 1D3 SAN。"""
    tag_list = list(tags or [])
    old = int(san_old)
    if check_result.is_fumble:
        loss = roll_ndn(1, 6, rng)[0]
        applied, san_new = clamp_stat(old, -loss, low=0, high=san_max)
        return {
            "ok": True,
            "applied": False,
            "san_delta": applied,
            "san_new": san_new,
            "tags_removed": [],
            "rolled": loss,
            "note": "精神分析大失败导致理智受损",
        }
    if not check_result.is_success:
        return {
            "ok": True,
            "applied": False,
            "san_delta": 0,
            "san_new": old,
            "tags_removed": [],
            "rolled": 0,
            "note": "精神分析未成功",
        }
    tags_removed: List[str] = []
    if TAG_INSANITY_EPISODE in tag_list:
        tags_removed.append(TAG_INSANITY_EPISODE)
    san_delta = 0
    san_new = old
    rolled = 0
    if restore_san:
        rolled = roll_ndn(1, 3, rng)[0]
        san_delta, san_new = clamp_stat(old, rolled, low=0, high=san_max)
    return {
        "ok": True,
        "applied": True,
        "san_delta": san_delta,
        "san_new": san_new,
        "tags_removed": tags_removed,
        "rolled": rolled,
        "note": "精神分析成功",
    }
