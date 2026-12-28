# -*- coding: utf-8 -*-
"""
@File     :   check_and_update_stats.py
@Desc     :   状态更新主工具：检定 + 硬数值级联 + 两阶段疯狂判定 + 现场救治 + 背包增减
@Note     :   纯计算永不写库，落库统一走 commit.apply_turn_change（决策 D1 合并提交）；
             规则全部走 src.rules，工具只做编排、镜像、diff 与 summary 组装
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from ..core.exceptions import (
    EntityNotFoundError,
    InvalidDiceExpressionError,
    ItemNotFoundError,
    SkillNotFoundError,
)
from ..rules import (
    SUCCESS_LEVEL_LABEL,
    TAG_DEAD,
    TAG_DYING,
    TAG_INDEFINITE_INSANITY,
    TAG_INSANITY_BOUT,
    TAG_INSANITY_UNDERLYING,
    TAG_MAJOR_WOUND,
    TAG_PERMANENT_INSANITY,
    TAG_STABILIZED,
    TAG_TEMPORARY_INSANITY,
    CheckResult,
    can_push_check,
    clamp_stat,
    is_bout_immune,
    normalize_target_name,
    parse_difficulty,
    resolve_check_target,
    resolve_damage_cascade,
    resolve_dying_con_check,
    resolve_first_aid,
    resolve_medicine,
    resolve_mp_overflow,
    resolve_psychoanalysis,
    resolve_sanity_loss,
    resolve_sc_roll,
    skill_check,
    stat_check,
)
from ..storage.diff import (
    empty_diff,
    record_inventory_change,
    record_numeric_change,
    record_tag_change,
)
from .schemas import StatsUpdateInput, parse_stats_update

# 数值字段（与 entities 表约定一致）  # 状态：字段映射
_NUMERIC_FIELDS = ("hp", "mp", "san")

# 救治方式 -> 检定技能名
_TREATMENT_SKILL = {
    "first_aid": "急救",
    "medicine": "医学",
    "psychoanalysis": "精神分析",
}

# 需要在 insanity 字段显式透出（而非静默 None）的判定失败原因
_JUDGMENT_VISIBLE_REASONS = ("no_int_stat", "int_protection", "bout_immune")

# 仅用于状态阶段的 Tag，不进入 suggested_tags 建议列表
_PHASE_TAGS = frozenset({TAG_INSANITY_BOUT, TAG_INSANITY_UNDERLYING})


def check_and_update_stats(
    storage, raw_input: dict, *, rng: Optional[object] = None
) -> dict:
    """三段式状态更新，返回结构化输出（含镜像、state_diff、rule_hints、summary_for_agent）。

    raw_input 为工具调用原始参数；本函数不写库，落库由协调器对返回的 state_diff 执行。
    rng 供测试注入确定骰序，缺省用真随机。
    """
    params = parse_stats_update(raw_input)
    entity = storage.get_entity(params.world_id, params.entity_id)
    if entity is None:
        raise EntityNotFoundError(f"实体不存在: {params.world_id}/{params.entity_id}")

    eid = params.entity_id
    diff = empty_diff()
    check_block: Optional[dict] = None
    check_result_obj: Optional[CheckResult] = None
    check_executed = False
    stats_changed: Dict[str, dict] = {}
    inventory_changed: Dict[str, list] = {"added": [], "removed": []}
    extra_checks: List[dict] = []
    summary: List[str] = []

    # ── 段 A：检定（理智 + SC 表达式时交由段 B2 单次掷骰，避免双骰）──
    skip_check_for_sc = False
    if params.skill_or_attribute:
        kind, _ = normalize_target_name(params.skill_or_attribute)
        skip_check_for_sc = kind == "san" and bool(params.san_sc_expression)
    if params.skill_or_attribute and not skip_check_for_sc:
        check_block, check_result_obj = _do_check(params, entity, rng)
        check_executed = True
        pushed_note = "（孤注一掷）" if check_block.get("is_pushed") else ""
        summary.append(
            f"执行 [{params.skill_or_attribute}] 检定{pushed_note}：出骰 "
            f"{check_block['roll_value']}/{check_block['threshold']}"
            f"（{check_block['success_level_label']}）"
        )
        if check_block.get("push_failed"):
            summary.append("孤注一掷失败")

    # ── 段 B1：MP 变更（含透支溢出伤害）──
    mp_overflow_damage = 0
    if params.mp_change is not None:
        overflow = resolve_mp_overflow(
            mp_old=int(entity["mp"]),
            mp_max=int(entity.get("mp_max") or 0),
            mp_delta=params.mp_change,
        )
        mp_applied = int(overflow["mp_applied"])
        stats_changed["mp"] = {
            "old": int(overflow["mp_old"]),
            "new": int(overflow["mp_new"]),
            "delta": mp_applied,
            "requested": params.mp_change,
        }
        record_numeric_change(diff, f"{eid}.mp", mp_applied)
        mp_overflow_damage = int(overflow["hp_overflow_damage"])
        if mp_overflow_damage > 0:
            summary.append(f"MP 透支溢出为 {mp_overflow_damage} 点 HP 伤害")

    # ── 段 B2：SAN 变更、SC 检定、单日计数与两阶段疯狂判定 ──
    existing_tags = list(entity.get("tags") or [])
    held_tags = list(existing_tags)
    eff_day_start = int(entity.get("san_day_start") or 0)
    new_day_loss = int(entity.get("san_day_loss") or 0)
    insanity_block: Optional[dict] = None
    suggested_tags: Optional[List[str]] = None
    insanity_hp = 0
    involuntary_action = False

    san_input = bool(params.san_sc_expression) or ((params.san_change or 0) < 0)
    if is_bout_immune(existing_tags) and san_input:
        insanity_block = {
            "triggered": False,
            "reason": "bout_immune",
            "type": "NONE",
            "bout_mode": params.bout_mode.upper(),
            "checks": [],
        }
        summary.append("处于疯狂发作中，免疫本次理智损失")
    else:
        if params.san_sc_expression:
            try:
                sc = resolve_sc_roll(
                    int(entity["san"]), params.san_sc_expression, rng=rng
                )
            except ValueError as e:
                raise InvalidDiceExpressionError(str(e)) from e
            sc_check = dict(sc["check_block"])
            if params.secret:
                sc_check["secret"] = True
            if check_block is None:
                check_block = sc_check
            else:
                extra_checks.append(sc_check)
            fumble_note = "（大失败满损）" if sc["is_fumble_max"] else ""
            summary.append(
                f"理智检定：出骰 {sc_check['roll_value']}/{sc_check['threshold']}"
                f"（{sc_check['success_level_label']}），理智损失 {sc['loss']} 点{fumble_note}"
            )
            involuntary_action = bool(sc["involuntary_action"])
            _apply_numeric(params, entity, diff, stats_changed, "san", -int(sc["loss"]))
        if params.san_change is not None:
            _apply_numeric(params, entity, diff, stats_changed, "san", params.san_change)

        san_rec = stats_changed.get("san")
        if san_rec and san_rec["delta"] < 0:
            san_loss = abs(int(san_rec["delta"]))
            san_old = int(san_rec["old"])
            san_new = int(san_rec["new"])
            old_day_start = int(entity.get("san_day_start") or 0)
            if old_day_start <= 0:
                record_numeric_change(diff, f"{eid}.san_day_start", san_old)
                eff_day_start = san_old
            else:
                eff_day_start = old_day_start
            old_day_loss = int(entity.get("san_day_loss") or 0)
            new_day_loss = old_day_loss + san_loss
            record_numeric_change(diff, f"{eid}.san_day_loss", san_loss)
            # 状态：单日累计一律送判——单次损失达当日起始 SAN 五分之一即不定性疯狂（首笔同样生效）
            insanity_res = resolve_sanity_loss(
                san_loss=san_loss,
                current_san_after=san_new,
                current_hp=int(entity["hp"]),
                int_val=_extract_int(entity),
                existing_tags=existing_tags,
                bout_mode=params.bout_mode.upper(),
                rng=rng,
                san_day_start=eff_day_start,
                san_day_loss_after=new_day_loss,
            )
            if (
                insanity_res.triggered
                or insanity_res.reason in _JUDGMENT_VISIBLE_REASONS
            ):
                insanity_block = insanity_res.to_dict()
                extra_checks.extend(insanity_res.checks)
            if insanity_res.triggered and insanity_res.tags:
                for tag in insanity_res.tags:
                    if tag not in held_tags:
                        record_tag_change(diff, eid, tag, removed=False)
                        held_tags.append(tag)
                visible_tags = [
                    tag for tag in insanity_res.tags if tag not in _PHASE_TAGS
                ]
                suggested_tags = visible_tags or list(insanity_res.tags)
            insanity_hp = -int(insanity_res.hp_loss)
            _append_insanity_summary(summary, insanity_res, san_loss)

    # ── 段 B3：HP 级联（MP 透支 + 扣血 → 物理级联；回血；遍体鳞伤折半）──
    cur_hp = int(entity["hp"])
    hp_max = int(entity.get("hp_max") or 0)
    direct_damage = max(0, -(params.hp_change or 0)) + mp_overflow_damage
    wound_cascade: Optional[dict] = None
    if direct_damage > 0:
        cascade = resolve_damage_cascade(
            hp_old=cur_hp,
            hp_max=hp_max,
            damage_total=direct_damage,
            armor=0,
            con=_extract_stat(entity, "CON"),
            rng=rng,
            already_major_wound=(TAG_MAJOR_WOUND in existing_tags),
            already_dying=(TAG_DYING in existing_tags),
        )
        wound_cascade = cascade
        stats_changed["hp"] = {
            "old": int(cascade["hp_old"]),
            "new": int(cascade["hp_new"]),
            "delta": int(cascade["hp_applied"]),
            "requested": -direct_damage,
        }
        record_numeric_change(diff, f"{eid}.hp", int(cascade["hp_applied"]))
        if cascade.get("con_check"):
            extra_checks.append(dict(cascade["con_check"]))
        for tag in cascade.get("tags") or []:
            if tag not in held_tags:
                record_tag_change(diff, eid, tag, removed=False)
                held_tags.append(tag)
        cur_hp = int(cascade["hp_new"])
        _append_wound_summary(summary, cascade)
    if (params.hp_change or 0) > 0:
        _apply_numeric(params, entity, diff, stats_changed, "hp", params.hp_change)
        cur_hp = int(stats_changed["hp"]["new"])
    if insanity_hp < 0:
        b_applied, b_new = clamp_stat(cur_hp, insanity_hp, low=0, high=hp_max)
        record_numeric_change(diff, f"{eid}.hp", b_applied)
        if "hp" in stats_changed:
            hp_rec = stats_changed["hp"]
            hp_rec["new"] = b_new
            hp_rec["delta"] = int(hp_rec["delta"]) + b_applied
            hp_rec["requested"] = int(hp_rec["requested"]) + insanity_hp
        else:
            stats_changed["hp"] = {
                "old": cur_hp,
                "new": b_new,
                "delta": b_applied,
                "requested": insanity_hp,
            }
        cur_hp = b_new

    # ── 段 B4：现场救治（复用段 A 检定结果，或补掷一次治疗检定）──
    treatment_result: Optional[dict] = None
    cur_san = (
        int(stats_changed["san"]["new"])
        if "san" in stats_changed
        else int(entity["san"])
    )
    if params.treatment:
        if not check_executed:
            # 状态：只换技能名，调用方显式传入的 target_value 原样保留
            t_params = replace(
                params,
                skill_or_attribute=_TREATMENT_SKILL[params.treatment],
            )
            check_block, check_result_obj = _do_check(t_params, entity, rng)
            check_executed = True
            summary.append(
                f"执行 [{_TREATMENT_SKILL[params.treatment]}] 检定：出骰 "
                f"{check_block['roll_value']}/{check_block['threshold']}"
                f"（{check_block['success_level_label']}）"
            )
        assert check_result_obj is not None
        if params.treatment == "first_aid":
            res = resolve_first_aid(
                hp_old=cur_hp,
                hp_max=hp_max,
                tags=list(held_tags),
                check_result=check_result_obj,
            )
        elif params.treatment == "medicine":
            res = resolve_medicine(
                hp_old=cur_hp,
                hp_max=hp_max,
                tags=list(held_tags),
                check_result=check_result_obj,
                rng=rng,
            )
        else:
            res = resolve_psychoanalysis(
                san_old=cur_san,
                san_max=int(entity.get("san_max") or 0),
                tags=list(held_tags),
                check_result=check_result_obj,
                rng=rng,
            )
        if not res.get("ok", False):
            raise ValueError(res.get("error") or "救治结算失败")
        treatment_result = res
        if params.treatment in ("first_aid", "medicine"):
            healed = int(res.get("healed") or 0)
            if healed:
                record_numeric_change(diff, f"{eid}.hp", healed)
                if "hp" in stats_changed:
                    hp_rec = stats_changed["hp"]
                    hp_rec["new"] = int(res["hp_new"])
                    hp_rec["delta"] = int(hp_rec["delta"]) + healed
                    hp_rec["requested"] = int(hp_rec["requested"]) + healed
                else:
                    stats_changed["hp"] = {
                        "old": cur_hp,
                        "new": int(res["hp_new"]),
                        "delta": healed,
                        "requested": healed,
                    }
                cur_hp = int(res["hp_new"])
        else:
            san_delta = int(res.get("san_delta") or 0)
            if san_delta:
                record_numeric_change(diff, f"{eid}.san", san_delta)
                if "san" in stats_changed:
                    san_rec = stats_changed["san"]
                    san_rec["new"] = int(res["san_new"])
                    san_rec["delta"] = int(san_rec["delta"]) + san_delta
                    san_rec["requested"] = int(san_rec["requested"]) + san_delta
                else:
                    stats_changed["san"] = {
                        "old": cur_san,
                        "new": int(res["san_new"]),
                        "delta": san_delta,
                        "requested": san_delta,
                    }
                cur_san = int(res["san_new"])
        for tag in res.get("tags_added") or []:
            if tag not in held_tags:
                record_tag_change(diff, eid, tag, removed=False)
                held_tags.append(tag)
        for tag in res.get("tags_removed") or []:
            if tag in held_tags:
                record_tag_change(diff, eid, tag, removed=True)
                held_tags.remove(tag)
        note = res.get("note") or ""
        if note:
            summary.append(str(note))

    # ── 段 B4.5：濒死/已稳定者主动掷体质检定，复用段 A 结果自动落硬状态 ──
    dying_hints: Dict[str, Any] = {}
    con_target = (
        normalize_target_name(params.skill_or_attribute)
        if params.skill_or_attribute
        else None
    )
    if (
        check_executed
        and check_result_obj is not None
        and not params.treatment
        and direct_damage == 0
        and con_target == ("stat", "CON")
        and TAG_DYING in held_tags
        and TAG_DEAD not in held_tags
    ):
        dying = resolve_dying_con_check(
            con=_extract_stat(entity, "CON"),
            stabilized=(TAG_STABILIZED in held_tags),
            check_result=check_result_obj,
        )
        if dying.get("ok"):
            if dying.get("died"):
                record_tag_change(diff, eid, TAG_DEAD, removed=False)
                held_tags.append(TAG_DEAD)
                summary.append("濒死体质检定失败，角色死亡")
                dying_hints["dead"] = True
            elif dying.get("relapsed"):
                if TAG_STABILIZED in held_tags:
                    record_tag_change(diff, eid, TAG_STABILIZED, removed=True)
                    held_tags.remove(TAG_STABILIZED)
                if cur_hp > 0:
                    record_numeric_change(diff, f"{eid}.hp", -cur_hp)
                    if "hp" in stats_changed:
                        hp_rec = stats_changed["hp"]
                        hp_rec["new"] = 0
                        hp_rec["delta"] = int(hp_rec["delta"]) - cur_hp
                        hp_rec["requested"] = int(hp_rec["requested"]) - cur_hp
                    else:
                        stats_changed["hp"] = {
                            "old": cur_hp,
                            "new": 0,
                            "delta": -cur_hp,
                            "requested": -cur_hp,
                        }
                    cur_hp = 0
                summary.append("稳定期体质检定失败，伤势恶化退回濒死")
                dying_hints["dying_relapsed"] = True
            elif dying.get("survived"):
                if TAG_STABILIZED in held_tags:
                    summary.append("稳定期体质检定通过，伤势维持稳定")
                else:
                    summary.append("濒死体质检定通过，暂保性命")

    for field in _NUMERIC_FIELDS:
        if field in stats_changed:
            m = stats_changed[field]
            high = int(entity.get(f"{field}_max") or 0)
            suffix = f"/{high}" if high else ""
            summary.append(
                f"{field.upper()} {m['delta']:+d}（剩余 {m['new']}{suffix}）"
            )

    # ── 段 B5：安全休整重置单日理智计数并清除可恢复疯狂 Tag ──
    if params.reset_san_day:
        cur_san = (
            int(stats_changed["san"]["new"])
            if "san" in stats_changed
            else int(entity["san"])
        )
        _reset_numeric_target(
            diff,
            f"{eid}.san_day_start",
            int(entity.get("san_day_start") or 0),
            cur_san,
        )
        _reset_numeric_target(
            diff, f"{eid}.san_day_loss", int(entity.get("san_day_loss") or 0), 0
        )
        if (
            TAG_INDEFINITE_INSANITY not in held_tags
            and TAG_PERMANENT_INSANITY not in held_tags
        ):
            for tag in (
                TAG_TEMPORARY_INSANITY,
                TAG_INSANITY_BOUT,
                TAG_INSANITY_UNDERLYING,
            ):
                if tag in held_tags:
                    record_tag_change(diff, eid, tag, removed=True)
                    held_tags.remove(tag)
        elif TAG_INDEFINITE_INSANITY in held_tags and TAG_INSANITY_BOUT in held_tags:
            record_tag_change(diff, eid, TAG_INSANITY_BOUT, removed=True)
            held_tags.remove(TAG_INSANITY_BOUT)
        summary.append("安全休整：重置单日理智计数并清除可恢复的疯狂状态")

    # ── 段 C：背包增减 ──
    _apply_inventory(params, entity, diff, inventory_changed, summary)

    rule_hints = _build_rule_hints(
        entity,
        stats_changed,
        involuntary_action=involuntary_action,
        eff_day_start=eff_day_start,
        new_day_loss=new_day_loss,
    )
    if dying_hints:
        rule_hints.update(dying_hints)

    return {
        "ok": True,
        "entity_id": params.entity_id,
        "check": check_block,
        "stats_changed": stats_changed or None,
        "inventory_changed": (
            inventory_changed
            if (inventory_changed["added"] or inventory_changed["removed"])
            else None
        ),
        "insanity": insanity_block,
        "suggested_tags": suggested_tags,
        "extra_checks": extra_checks or None,
        "rule_hints": rule_hints or None,
        "state_diff": diff,
        "wound_cascade": wound_cascade,
        "treatment_result": treatment_result,
        "summary_for_agent": _compose_summary(params, summary),
    }


# ============================================
# 段 A：检定
# ============================================


def _do_check(
    params: StatsUpdateInput, entity: dict, rng
) -> Tuple[dict, CheckResult]:
    """解析检定目标并执行 d100 检定，返回 (check 块, 原始 CheckResult)。"""
    difficulty = parse_difficulty(params.difficulty)
    bonus = max(0, params.bonus_penalty_dice)
    penalty = max(0, -params.bonus_penalty_dice)
    effective_bpd = params.bonus_penalty_dice
    kind, key = normalize_target_name(params.skill_or_attribute or "")

    if params.is_pushed:
        allowed, reason = can_push_check(kind, params.skill_or_attribute or "")
        if not allowed:
            raise ValueError(reason)

    # 状态：理智与幸运检定按规则不吃奖惩骰
    if kind == "san" or (kind == "stat" and key == "LUCK"):
        bonus = 0
        penalty = 0
        effective_bpd = 0

    if params.target_value is not None:
        result = skill_check(params.target_value, difficulty, bonus, penalty, rng)
    else:
        try:
            target = resolve_check_target(
                entity["attributes_and_skills"] or {}, params.skill_or_attribute
            )
        except KeyError as e:
            raise SkillNotFoundError(
                f"检定项无法解析: {params.skill_or_attribute}"
            ) from e
        if target.kind == "san":
            result = skill_check(int(entity["san"]), difficulty, bonus, penalty, rng)
        elif target.kind == "stat":
            # 状态：属性检定走 stat_check 且透传奖惩骰（此前丢弃奖惩骰的缺陷已修）
            result = stat_check(target.value, difficulty, bonus, penalty, rng)
        else:
            result = skill_check(target.value, difficulty, bonus, penalty, rng)

    block = {
        "skill_or_attribute": params.skill_or_attribute,
        "roll_value": result.roll_value,
        "threshold": result.threshold,
        "success_level": result.success_level.value,
        "success_level_label": SUCCESS_LEVEL_LABEL[result.success_level],
        "is_success": result.is_success,
        "tens_rolls": result.tens_rolls,
        "bonus_penalty_dice": effective_bpd,
    }
    if params.is_pushed:
        block["is_pushed"] = True
        if not result.is_success:
            block["push_failed"] = True
    if params.secret:
        block["secret"] = True
    return block, result


# ============================================
# 段 B：硬数值
# ============================================


def _apply_numeric(
    params: StatsUpdateInput,
    entity: dict,
    diff: dict,
    stats_changed: Dict[str, dict],
    field: str,
    request_delta: int,
) -> None:
    """对单个数值字段做 clamp 并记录镜像与 diff。

    状态：clamp 后取实际生效量写 diff——这是 undo 能精确还原的前提。
    """
    old = int(entity[field])
    high = entity.get(f"{field}_max")
    applied, new = clamp_stat(old, request_delta, high=high)
    stats_changed[field] = {
        "old": old,
        "new": new,
        "delta": applied,
        "requested": request_delta,
    }
    record_numeric_change(diff, f"{params.entity_id}.{field}", applied)


def _reset_numeric_target(
    diff: dict, path: str, old_db_val: int, target: int
) -> None:
    """把数值路径最终落库值精确对齐到 target（扣除本轮已累计 diff）。"""
    already = int(diff["numeric_changes"].get(path, 0))
    delta = target - old_db_val - already
    if delta:
        record_numeric_change(diff, path, delta)
    if int(diff["numeric_changes"].get(path, 0)) == 0:
        diff["numeric_changes"].pop(path, None)


# ============================================
# 段 C：背包
# ============================================


def _apply_inventory(
    params: StatsUpdateInput,
    entity: dict,
    diff: dict,
    inventory_changed: Dict[str, list],
    summary: List[str],
) -> None:
    """背包增删：新增须含 name；移除按 name 匹配完整 dict 记录，找不到抛错。"""
    current = list(entity["inventory"] or [])
    for item in params.items_to_add or []:
        if not isinstance(item, dict) or not item.get("name"):
            raise ValueError(f"背包新增项必须含 name: {item}")
        record_inventory_change(diff, params.entity_id, item, removed=False)
        inventory_changed["added"].append(item)
        summary.append(f"获得 {item['name']}")
    for name in params.items_to_remove or []:
        found = next((i for i in current if i.get("name") == name), None)
        if found is None:
            raise ItemNotFoundError(f"背包中不存在物品: {name}")
        record_inventory_change(diff, params.entity_id, found, removed=True)
        inventory_changed["removed"].append(name)
        summary.append(f"失去 {name}")


# ============================================
# 只读规则提示与摘要
# ============================================


def _extract_stat(entity: dict, code: str) -> Optional[int]:
    """按英文缩写（含中文别名兜底）读取属性；缺失返回 None。"""
    skills = entity.get("attributes_and_skills") or {}
    value = skills.get(code)
    if value is None:
        aliases = {"CON": "体质", "INT": "智力", "DEX": "敏捷", "STR": "力量"}
        alias = aliases.get(code)
        if alias:
            value = skills.get(alias)
    return int(value) if value is not None else None


def _extract_int(entity: dict) -> Optional[int]:
    """从属性表解析 INT：英文缩写优先，中文别名兜底；缺失返回 None（心智保护兜底）。"""
    return _extract_stat(entity, "INT")


def _build_rule_hints(
    entity: dict,
    stats_changed: Dict[str, dict],
    *,
    involuntary_action: bool = False,
    eff_day_start: int = 0,
    new_day_loss: int = 0,
) -> dict:
    """机械阈值事实：仅触达阈值时出现，绝不自动打 Tag。"""
    hints: Dict[str, Any] = {}
    if involuntary_action:
        hints["involuntary_action"] = True
    san = stats_changed.get("san")
    if san and san["delta"] < 0:
        loss = abs(int(san["delta"]))
        old = int(san["old"])
        if old > 0:
            hints["san_loss_ratio"] = round(loss / old, 3)
        # 状态：不定性阈值按当日起始 SAN 的五分之一累计损失判断
        hints["indefinite_insanity_hit"] = bool(
            eff_day_start > 0
            and new_day_loss >= max(1, eff_day_start // 5)
        )
    hp = stats_changed.get("hp")
    if hp:
        hp_max = int(entity.get("hp_max") or 0)
        if hp["requested"] < 0 and hp_max > 0:
            # 重伤按请求伤害判定（clamp 前的单次伤害量）  # 状态：伤害阈值
            hints["major_wound_hit"] = abs(hp["requested"]) >= hp_max / 2
        hints["hp_zero"] = hp["new"] == 0
    return hints


def _append_wound_summary(summary: List[str], cascade: dict) -> None:
    """物理级联摘要补充：死亡 / 重伤 / 倒地 / 濒死 / 昏迷。"""
    if cascade.get("dead"):
        summary.append("当场死亡")
        return
    if cascade.get("major_wound"):
        summary.append("构成重伤")
    if cascade.get("prone"):
        summary.append("倒地")
    if cascade.get("dying"):
        summary.append("陷入濒死")
    if cascade.get("unconscious"):
        summary.append("昏迷")


def _append_insanity_summary(summary: List[str], insanity_res, san_loss: int) -> None:
    """疯狂判定摘要补充：永久 / 不定性 / 临时 / 潜伏期再发 / 心智保护。"""
    if not insanity_res.triggered:
        note = {
            "no_int_stat": "实体无智力属性，心智封闭保持清醒",
            "int_protection": "智力检定失败，心智封闭保持清醒",
        }.get(insanity_res.reason)
        if note:
            summary.append(f"单次损失 {san_loss} 点理智，{note}")
        return
    if insanity_res.type == "PERMANENT":
        summary.append(f"单次损失 {san_loss} 点理智，SAN 归零陷入永久疯狂")
        return
    if insanity_res.type == "INDEFINITE":
        prefix = "单日累计理智损失达到五分之一"
        kind_label = "陷入不定性疯狂"
    elif insanity_res.reason == "underlying_relapse":
        prefix = f"单次损失 {san_loss} 点理智"
        kind_label = "潜伏期再发，再次陷入临时性疯狂"
    else:
        prefix = f"单次损失 {san_loss} 点理智"
        kind_label = "陷入临时性疯狂"
    bout = insanity_res.bout_result or {}
    bout_name = bout.get("name") or ""
    suffix = f"（{bout_name}）" if bout_name else ""
    summary.append(f"{prefix}，{kind_label}{suffix}")


def _compose_summary(params: StatsUpdateInput, parts: List[str]) -> str:
    """拼装主 Agent 速读摘要：一段中文，覆盖本轮全部变更，无编号序列。"""
    if not parts:
        return f"实体 {params.entity_id} 无变更。"
    return f"玩家 {params.entity_id} " + "，".join(parts) + "。"
