# -*- coding: utf-8 -*-
"""
@File     :   combat_resolve.py
@Desc     :   战斗结算原子工具：strike 对抗攻击结算（护甲/贯穿/重伤级联）与 maneuver 战技检定
@Note     :   纯计算永不写库——骰点/成功等级/伤害全部走 src.rules.combat 内核，工具只做
             实体读取、参数编排、diff 组装与摘要；落库统一走 commit.apply_turn_change；
             反击伤害不在此结算——防守方反击命中只标记事件，由 Combat Agent 换向再调一次
             strike（attacker/target 互换），保证每个动作单向、无歧义
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..core.exceptions import EntityNotFoundError
from ..rules import (
    ATTACK_KINDS,
    ATTACK_MELEE,
    ATTACK_RANGED,
    DAMAGE_IMPALING,
    DAMAGE_TYPES,
    DEFENSE_COUNTERATTACK,
    DEFENSE_DODGE,
    DEFENSE_NONE,
    SUCCESS_LEVEL_LABEL,
    TAG_MAJOR_WOUND,
    Difficulty,
    SuccessLevel,
    check_malfunction,
    maneuver_build_penalty,
    opposed_combat,
    parse_difficulty,
    resolve_check_target,
    resolve_physical_cascade,
    roll_damage_result,
    skill_check,
)
from ..storage.diff import empty_diff, record_numeric_change, record_tag_change

# 防御动作缺省技能：闪避用"闪避"技能、反击沿用攻击方近战技能（由调用方换向结算）
_DEFENSE_SKILL_DEFAULT = {
    DEFENSE_DODGE: "闪避",
    DEFENSE_COUNTERATTACK: None,  # 缺省沿用 attack_skill
}
_DEFENSE_VALUES = frozenset({DEFENSE_NONE, DEFENSE_DODGE, DEFENSE_COUNTERATTACK})
_ACTIONS = frozenset({"strike", "maneuver", "suspend"})

# 远程技能关键词：attack_kind 缺省时按技能名自动推断远程
_RANGED_SKILL_TOKENS = (
    "射击", "火器", "手枪", "步枪", "霰弹枪", "冲锋枪", "机枪", "重武器",
    "弓", "弩", "投掷", "firearm", "handgun", "rifle", "shotgun", "smg",
    "bow", "throw",
)


@dataclass
class CombatResolveInput:
    """规范化后的战斗结算输入（解析自工具调用原始参数）。"""

    world_id: str
    action: str
    attacker_id: str
    target_id: str
    attack_skill: Optional[str] = None
    defense: str = DEFENSE_NONE
    defense_skill: Optional[str] = None
    damage_expression: Optional[str] = None
    damage_bonus: str = ""
    target_armor: int = 0
    difficulty: str = "regular"
    bonus_penalty_dice: int = 0
    attacker_build: Optional[int] = None
    target_build: Optional[int] = None
    maneuver_kind: str = ""
    dry_run: bool = False
    override_hp_loss: Optional[int] = None
    attack_kind: str = ATTACK_MELEE
    damage_type: str = DAMAGE_IMPALING
    is_counterattack: bool = False
    malfunction: Optional[int] = None
    shots: int = 1
    surprise: bool = False
    outnumbered: bool = False
    defense_bonus_penalty_dice: int = 0
    threat: str = ""


def _require_text(value, name: str) -> str:
    """非空字符串校验与剥离，缺失抛 ValueError。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{name} 为必填")
    return text


def _normalize_dry_run(value: Any) -> bool:
    """把 dry_run 归一化为布尔值；兼容布尔值与常见真值字符串，缺省 False。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return bool(value)


def _parse_override_hp_loss(value: Any) -> Optional[int]:
    """校验 override_hp_loss：None 原样返回，非 None 必须为非负整数。"""
    if value is None:
        return None
    # 状态：bool 属于 int 子类需显式排除，负数、浮点与字符串一律拒绝，
    # 避免模型传入非法代价覆盖值污染物理级联
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("override_hp_loss 必须为非负整数")
    if value < 0:
        raise ValueError("override_hp_loss 必须为非负整数")
    return int(value)


def _parse_int_range(value: Any, name: str, *, default, low: int, high: int):
    """整数范围校验：None/空串取默认值，bool 与非整数拒绝，越界抛 ValueError。"""
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数")
    if value < low or value > high:
        raise ValueError(f"{name} 必须在 {low}~{high} 之间")
    return int(value)


def _parse_malfunction(value: Any) -> Optional[int]:
    """火器故障值：None 原样返回，非 None 必须为 1~100 整数。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("malfunction 必须为 1~100 整数")
    if value < 1 or value > 100:
        raise ValueError("malfunction 必须为 1~100 整数")
    return int(value)


def _infer_attack_kind(raw_kind: Any, attack_skill: Optional[str]) -> str:
    """归一化攻击类型：显式传值优先校验，缺省按攻击技能名推断远程/近战。"""
    kind = str(raw_kind or "").strip().lower()
    if kind:
        if kind not in ATTACK_KINDS:
            raise ValueError(f"非法 attack_kind: {kind}，可选 {sorted(ATTACK_KINDS)}")
        return kind
    skill = str(attack_skill or "").strip().lower()
    if skill and any(token in skill for token in _RANGED_SKILL_TOKENS):
        return ATTACK_RANGED
    return ATTACK_MELEE


def parse_combat_resolve(raw: dict) -> CombatResolveInput:
    """校验并归一化战斗结算输入；必填缺失 / 非法枚举抛 ValueError。

    注入字段（world_id）由调用方剥离后传入，模型不可见；其余参数按动作清洗。
    """
    world_id = _require_text(raw.get("world_id"), "world_id")
    action = str(raw.get("action") or "").strip().lower()
    if action not in _ACTIONS:
        raise ValueError(f"非法 action: {raw.get('action')}，可选 {sorted(_ACTIONS)}")
    attacker_id = _require_text(raw.get("attacker_id"), "attacker_id")
    target_id = _require_text(raw.get("target_id"), "target_id")
    difficulty = str(raw.get("difficulty") or "regular").strip().lower()
    parse_difficulty(difficulty)  # 状态：尽早校验非法档位
    defense = str(raw.get("defense") or DEFENSE_NONE).strip().lower()
    if defense not in _DEFENSE_VALUES:
        raise ValueError(f"非法 defense: {defense}，可选 {sorted(_DEFENSE_VALUES)}")
    attack_skill = str(raw.get("attack_skill") or "").strip() or None
    attack_kind = _infer_attack_kind(raw.get("attack_kind"), attack_skill)
    damage_type = str(raw.get("damage_type") or DAMAGE_IMPALING).strip().lower()
    if damage_type not in DAMAGE_TYPES:
        raise ValueError(
            f"非法 damage_type: {damage_type}，可选 {sorted(DAMAGE_TYPES)}"
        )
    defense_bpd = raw.get("defense_bonus_penalty_dice", 0)
    if defense_bpd is None or defense_bpd == "":
        defense_bpd = 0
    if isinstance(defense_bpd, bool) or not isinstance(defense_bpd, int):
        raise ValueError("defense_bonus_penalty_dice 必须为整数")
    return CombatResolveInput(
        world_id=world_id,
        action=action,
        attacker_id=attacker_id,
        target_id=target_id,
        attack_skill=attack_skill,
        defense=defense,
        defense_skill=(raw.get("defense_skill") or "").strip() or None,
        damage_expression=(raw.get("damage_expression") or "").strip() or None,
        damage_bonus=str(raw.get("damage_bonus") or "").strip(),
        target_armor=int(raw.get("target_armor") or 0),
        difficulty=difficulty,
        bonus_penalty_dice=int(raw.get("bonus_penalty_dice") or 0),
        attacker_build=raw.get("attacker_build"),
        target_build=raw.get("target_build"),
        maneuver_kind=str(raw.get("maneuver_kind") or "").strip(),
        dry_run=_normalize_dry_run(raw.get("dry_run", False)),
        override_hp_loss=_parse_override_hp_loss(raw.get("override_hp_loss")),
        attack_kind=attack_kind,
        damage_type=damage_type,
        is_counterattack=_normalize_dry_run(raw.get("is_counterattack", False)),
        malfunction=_parse_malfunction(raw.get("malfunction")),
        shots=_parse_int_range(raw.get("shots"), "shots", default=1, low=1, high=3),
        surprise=_normalize_dry_run(raw.get("surprise", False)),
        outnumbered=_normalize_dry_run(raw.get("outnumbered", False)),
        defense_bonus_penalty_dice=int(defense_bpd),
        threat=str(raw.get("threat") or "").strip(),
    )


def _load_entity(storage, world_id: str, entity_id: str) -> dict:
    """按 ID 读取实体；不存在抛 EntityNotFoundError。"""
    entity = storage.get_entity(world_id, entity_id)
    if entity is None:
        raise EntityNotFoundError(f"实体不存在: {world_id}/{entity_id}")
    return entity


def _resolve_skill_value(entity: dict, name: str) -> int:
    """从实体的属性技能表解析检定目标值；无法解析抛 SkillNotFoundError 语义错误。"""
    try:
        target = resolve_check_target(entity["attributes_and_skills"] or {}, name)
    except KeyError:
        raise ValueError(f"检定项无法解析: {name}") from None
    if target.kind == "san":
        raise ValueError(f"战斗检定目标不能是理智: {name}")
    if target.value is None:
        raise ValueError(f"战斗检定目标无值: {name}")
    return int(target.value)


def _damage_block(expression: str, dmg) -> Dict[str, Any]:
    """把 DamageResult 展开为权威区 damage 块：保留旧字段并补充类型/极限信息。"""
    return {
        "expression": expression,
        "rolled": dmg.rolled,
        "max_value": dmg.max_value,
        "impale": dmg.impale,
        "total": dmg.total,
        "damage_type": dmg.damage_type,
        "extreme_damage": dmg.extreme_damage,
        "damage_bonus": dmg.damage_bonus,
        "bonus_rolled": dmg.bonus_rolled,
        "bonus_max": dmg.bonus_max,
    }


def _roll_attack(attacker: dict, attacker_id: str, p: CombatResolveInput, difficulty, bpd: int, rng):
    """掷攻击检定（奖惩骰净值 bpd）并返回 (CheckResult, 权威检定块)。"""
    atk_value = _resolve_skill_value(attacker, p.attack_skill)
    atk_result = skill_check(
        atk_value, difficulty, max(0, bpd), max(0, -bpd), rng
    )
    block = _check_block(
        label=p.attack_skill, entity_id=attacker_id,
        target_value=atk_value, result=atk_result, difficulty=p.difficulty,
        bonus_penalty_dice=bpd,
    )
    return atk_result, block


def _roll_defense(target: dict, target_id: str, defense_name: str, p: CombatResolveInput, rng):
    """掷防守方检定（defense_bonus_penalty_dice 与全仓一致：正=奖励、负=惩罚）。"""
    def_value = _resolve_skill_value(target, defense_name)
    def_bonus = max(0, p.defense_bonus_penalty_dice)
    def_penalty = max(0, -p.defense_bonus_penalty_dice)
    def_result = skill_check(
        def_value, Difficulty.REGULAR, def_bonus, def_penalty, rng
    )
    block = _check_block(
        label=defense_name, entity_id=target_id,
        target_value=def_value, result=def_result, difficulty="regular",
        bonus_penalty_dice=p.defense_bonus_penalty_dice,
    )
    return def_result, block


def _attach_con_check(
    physical: dict, target_id: str, extra_checks: List[dict], is_dry: bool
) -> None:
    """把重伤的 CON 检定并入权威区；试算只留 physical 预览不混入 extra_checks。"""
    cc = physical.get("con_check")
    if not cc:
        return
    cc = dict(cc)
    cc["entity_id"] = target_id
    cc["skill_or_attribute"] = cc.pop("target", "体质")
    # 状态：保留 wounds 已生成的中文标签，仅缺失时按枚举名回退查表
    label = cc.get("success_level_label")
    if not label:
        level = cc.get("success_level")
        level_enum = SuccessLevel[level] if isinstance(level, str) else level
        label = SUCCESS_LEVEL_LABEL.get(level_enum, "")
    cc["success_level_label"] = label
    physical["con_check"] = _compact_con(cc)
    if not is_dry:
        extra_checks.append(cc)


def _check_block(
    *,
    label: str,
    entity_id: str,
    target_value: int,
    result,
    difficulty,
    bonus_penalty_dice: int = 0,
) -> dict:
    """组装一条检定权威块（供 loop 汇入 collected_checks 透传 Narrator）。"""
    return {
        "entity_id": entity_id,
        "skill_or_attribute": label,
        "roll_value": result.roll_value,
        "threshold": result.threshold,
        "success_level": result.success_level.value,
        "success_level_label": SUCCESS_LEVEL_LABEL[result.success_level],
        "is_success": result.is_success,
        "tens_rolls": result.tens_rolls,
        "bonus_penalty_dice": bonus_penalty_dice,
        "difficulty": difficulty,
    }


# ============================================
# strike：对抗攻击结算
# ============================================


def _resolve_strike(storage, p: CombatResolveInput, rng) -> dict:
    """执行一次单向攻击结算：按 attack_kind 分派近战/远程，返回权威区与状态 diff。

    状态：攻击与防御检定在本函数内一并投出（双方一起掷骰）——挂起阶段不预投攻击，
    玩家在声明闪避/反击前无从得知攻击成败，避免“看着骰子再决策”。
    """
    attacker = _load_entity(storage, p.world_id, p.attacker_id)
    target = _load_entity(storage, p.world_id, p.target_id)
    if p.damage_expression is None:
        raise ValueError("strike 需要 damage_expression")
    if p.attack_skill is None:
        raise ValueError("strike 需要 attack_skill")
    if p.attack_kind == ATTACK_RANGED:
        return _resolve_ranged_strike(p, rng, attacker, target)
    return _resolve_melee_strike(p, rng, attacker, target)


def _resolve_melee_strike(
    p: CombatResolveInput, rng, attacker: dict, target: dict
) -> dict:
    """近战 strike：围攻奖励骰、偷袭不可防御、对抗防御与伤害级联。"""
    difficulty = parse_difficulty(p.difficulty)
    # 状态：围攻（以多打少）给攻击方 +1 奖励骰
    effective_bpd = p.bonus_penalty_dice + (1 if p.outnumbered else 0)
    atk_result, atk_block = _roll_attack(
        attacker, p.attacker_id, p, difficulty, effective_bpd, rng
    )

    extra_checks: List[dict] = []
    # 状态：偷袭时目标本轮不可防御，强制按无防御结算
    defense = DEFENSE_NONE if p.surprise else p.defense
    defense_name = p.defense_skill
    if defense == DEFENSE_COUNTERATTACK and not defense_name:
        defense_name = p.attack_skill  # 状态：反击缺省沿用攻击方技能（近战互搏）
    if defense_name is None:
        defense_name = _DEFENSE_SKILL_DEFAULT.get(defense) or None

    outcome: Dict[str, Any] = {}
    def_block: Optional[dict] = None
    if defense != DEFENSE_NONE and defense_name:
        def_result, def_block = _roll_defense(
            target, p.target_id, defense_name, p, rng
        )
        extra_checks.append(def_block)
        outcome = opposed_combat(
            atk_result.success_level, def_result.success_level, defense
        )
    else:
        outcome = opposed_combat(atk_result.success_level, SuccessLevel.FAILURE, DEFENSE_NONE)
    if p.surprise:
        outcome["surprise"] = True

    diff = empty_diff()
    damage: Dict[str, Any] = {}
    physical: Dict[str, Any] = {}
    parts: List[str] = []
    is_dry = bool(p.dry_run)
    dry_prefix = "[试算未落账] " if is_dry else ""
    if not outcome["attacker_hits"]:
        parts.append(f"未命中 {target['name']}")
        # 状态：即使攻击落空，防守方声明过的防御检定仍如实报出——
        # 大失败等后果都挂在防御检定上，不能因攻击失败而隐去
        if def_block:
            parts.append(
                f"{target['name']}的{def_block.get('skill_or_attribute')}检定 "
                f"{def_block.get('roll_value')}/{def_block.get('threshold')} "
                f"{def_block.get('success_level_label')}"
            )
        result = {
            "ok": True,
            "check": atk_block,
            "extra_checks": extra_checks,
            "outcome": outcome,
            "damage": None,
            "physical": None,
            "state_diff": {} if is_dry else diff,
            "summary_for_agent": dry_prefix + _compose_summary(p, parts),
        }
        if is_dry:
            result["dry_run"] = True
        return result

    # 状态：命中路径——伤害（DB/贯穿/钝击极限）+ 护甲 + 重伤级联全在规则内核结算
    expr = p.damage_expression
    dmg = roll_damage_result(
        expr, atk_result.success_level, rng,
        damage_bonus=p.damage_bonus, damage_type=p.damage_type,
        is_counterattack=p.is_counterattack,
    )
    damage = _damage_block(expr, dmg)
    hp_old = int(target["hp"] or 0)
    hp_max = int(target.get("hp_max") or 0)
    con = _extract_stat(target, "CON")
    # 状态：试算只展示理论级联不落账；显式 override_hp_loss 以玩家选择的净伤害
    # 走 armor=0 的物理级联，使 HP 扣减与重伤/濒死判定严格自洽
    applied_override = p.override_hp_loss if (not is_dry) else None
    if applied_override is not None:
        damage["raw_total"] = dmg.total
        damage["applied_override"] = applied_override
        physical = resolve_physical_cascade(
            hp_old=hp_old,
            hp_max=hp_max,
            armor=0,
            damage_total=applied_override,
            con=con,
            rng=rng,
            already_major_wound=TAG_MAJOR_WOUND in (target["tags"] or []),
        )
    else:
        physical = resolve_physical_cascade(
            hp_old=hp_old,
            hp_max=hp_max,
            armor=p.target_armor,
            damage_total=dmg.total,
            con=con,
            rng=rng,
            already_major_wound=TAG_MAJOR_WOUND in (target["tags"] or []),
        )
    # 状态：物理真相进 diff——HP 扣减记录实际生效量（全被甲挡时净 0 不写），
    # Tag 只补"新出现"的持久状态，避免重复打标；试算模式直接跳过写 diff
    if not is_dry:
        if physical["hp_applied"]:
            record_numeric_change(diff, f"{p.target_id}.hp", physical["hp_applied"])
        existing_tags = set(target["tags"] or [])
        for tag in physical["tags"]:
            if tag not in existing_tags:
                record_tag_change(diff, p.target_id, tag, removed=False)
    _attach_con_check(physical, p.target_id, extra_checks, is_dry)

    reported_total = (
        applied_override if applied_override is not None else damage["total"]
    )
    parts.append(f"命中 {target['name']}")
    if damage["impale"]:
        parts.append(f"贯穿（满额 {damage['max_value']} + 掷骰 {damage['rolled']}）")
    elif damage["extreme_damage"]:
        bonus_note = f" + DB {damage['bonus_max']}" if damage["bonus_max"] else ""
        parts.append(f"钝击极限（满额 {damage['max_value']}{bonus_note}）")
    parts.append(f"造成 {reported_total} 点伤害")
    if physical["major_wound"]:
        parts.append("构成重伤")
    if physical["dying"]:
        parts.append(f"目标陷入濒死（HP 归零）")
    if physical["unconscious"]:
        parts.append("目标昏迷倒下")
    if physical.get("dead"):
        parts.append("目标当场死亡")
    result = {
        "ok": True,
        "check": atk_block,
        "extra_checks": extra_checks,
        "outcome": outcome,
        "damage": damage,
        "physical": physical,
        "state_diff": {} if is_dry else diff,
        "summary_for_agent": dry_prefix + _compose_summary(p, parts),
    }
    if is_dry:
        result["dry_run"] = True
    return result


def _resolve_ranged_strike(
    p: CombatResolveInput, rng, attacker: dict, target: dict
) -> dict:
    """远程 strike：禁反击、跃入掩体惩罚骰、多发点射与卡壳中止，逐发顺序级联扣血。"""
    if not p.surprise and p.defense == DEFENSE_COUNTERATTACK:
        raise ValueError("远程攻击不可反击，只能选择 none 或 dodge（跃入掩体）")
    difficulty = parse_difficulty(p.difficulty)
    is_dry = bool(p.dry_run)
    dry_prefix = "[试算未落账] " if is_dry else ""
    effective_bpd = p.bonus_penalty_dice
    extra_checks: List[dict] = []
    def_block: Optional[dict] = None
    def_result = None
    dive_ok = False
    # 状态：跃入掩体——防守方先掷闪避，成功则给本次射击附加 1 枚惩罚骰
    if not p.surprise and p.defense == DEFENSE_DODGE:
        defense_name = (
            p.defense_skill
            or _DEFENSE_SKILL_DEFAULT.get(DEFENSE_DODGE)
            or "闪避"
        )
        def_result, def_block = _roll_defense(
            target, p.target_id, defense_name, p, rng
        )
        extra_checks.append(def_block)
        dive_ok = def_result.is_success
        if dive_ok:
            effective_bpd -= 1

    diff = empty_diff()
    hp_cur = int(target["hp"] or 0)
    hp_max = int(target.get("hp_max") or 0)
    con = _extract_stat(target, "CON")
    live_tags = set(target["tags"] or [])
    major_flag = TAG_MAJOR_WOUND in live_tags
    applied_override = p.override_hp_loss if (not is_dry and p.shots == 1) else None
    shot_results: List[dict] = []
    atk_blocks: List[dict] = []
    parts: List[str] = []
    total_damage = 0
    hit_count = 0
    malfunctioned_any = False
    jammed_shot: Optional[int] = None

    if dive_ok:
        parts.append("防守方跃入掩体（须放弃下次攻击）")

    for idx in range(1, p.shots + 1):
        # 状态：多发点射每发自动叠加 1 枚惩罚骰
        shot_bpd = effective_bpd - 1 if p.shots >= 2 else effective_bpd
        atk_result, atk_block = _roll_attack(
            attacker, p.attacker_id, p, difficulty, shot_bpd, rng
        )
        atk_blocks.append(atk_block)
        # 状态：第 1 发检定块已在主 check，仅后续发入 extra_checks 避免重复播报
        if idx >= 2:
            extra_checks.append(atk_block)
        shot_outcome: Dict[str, Any] = {
            "attack_kind": ATTACK_RANGED,
            "attacker_level": atk_result.success_level.value,
            "defender_level": def_result.success_level.value if def_result else "none",
            "defense": DEFENSE_NONE if p.surprise else p.defense,
            "attacker_hits": False,
            "defender_evades": dive_ok,
            "counter_hits": False,
            "attacker_failed": atk_result.success_level in (
                SuccessLevel.FAILURE, SuccessLevel.FUMBLE
            ),
            "attacker_fumbled": atk_result.success_level is SuccessLevel.FUMBLE,
            "defender_fumbled": bool(
                def_result and def_result.success_level is SuccessLevel.FUMBLE
            ),
            "dive_for_cover_succeeded": dive_ok,
            "malfunctioned": False,
            "surprise": bool(p.surprise),
        }
        # 状态：达到故障值即卡壳，该发未命中并立即中止后续点射
        if check_malfunction(atk_result.roll_value, p.malfunction):
            shot_outcome["malfunctioned"] = True
            malfunctioned_any = True
            jammed_shot = idx
            shot_results.append({
                "shot": idx, "check": atk_block, "outcome": shot_outcome,
                "damage": None, "physical": None,
            })
            break
        if not atk_result.is_success:
            shot_results.append({
                "shot": idx, "check": atk_block, "outcome": shot_outcome,
                "damage": None, "physical": None,
            })
            continue
        # 状态：远程命中不与闪避比成功等级，攻击检定成功即命中
        shot_outcome["attacker_hits"] = True
        hit_count += 1
        dmg = roll_damage_result(
            p.damage_expression, atk_result.success_level, rng,
            damage_bonus=p.damage_bonus, damage_type=p.damage_type,
            is_counterattack=False,
        )
        damage = _damage_block(p.damage_expression, dmg)
        if applied_override is not None:
            damage["raw_total"] = dmg.total
            damage["applied_override"] = applied_override
            physical = resolve_physical_cascade(
                hp_old=hp_cur, hp_max=hp_max, armor=0,
                damage_total=applied_override, con=con, rng=rng,
                already_major_wound=major_flag,
            )
        else:
            physical = resolve_physical_cascade(
                hp_old=hp_cur, hp_max=hp_max, armor=p.target_armor,
                damage_total=dmg.total, con=con, rng=rng,
                already_major_wound=major_flag,
            )
        hp_cur = physical["hp_new"]
        # 状态：基于更新后的 HP 与 Tag 顺序级联，试算仍不写 diff
        if not is_dry:
            if physical["hp_applied"]:
                record_numeric_change(
                    diff, f"{p.target_id}.hp", physical["hp_applied"]
                )
            for tag in physical["tags"]:
                if tag not in live_tags:
                    record_tag_change(diff, p.target_id, tag, removed=False)
        for tag in physical["tags"]:
            live_tags.add(tag)
        if TAG_MAJOR_WOUND in physical["tags"]:
            major_flag = True
        _attach_con_check(physical, p.target_id, extra_checks, is_dry)
        total_damage += dmg.total
        shot_results.append({
            "shot": idx, "check": atk_block, "outcome": shot_outcome,
            "damage": damage, "physical": physical,
        })

    if p.shots == 1:
        shot = shot_results[0]
        outcome = shot["outcome"]
        damage = shot["damage"]
        physical = shot["physical"]
        if damage is not None:
            reported_total = (
                applied_override if applied_override is not None else damage["total"]
            )
            parts.append(f"命中 {target['name']}")
            if damage["impale"]:
                parts.append(
                    f"贯穿（满额 {damage['max_value']} + 掷骰 {damage['rolled']}）"
                )
            elif damage["extreme_damage"]:
                bonus_note = f" + DB {damage['bonus_max']}" if damage["bonus_max"] else ""
                parts.append(f"钝击极限（满额 {damage['max_value']}{bonus_note}）")
            parts.append(f"造成 {reported_total} 点伤害")
            if physical["major_wound"]:
                parts.append("构成重伤")
            if physical["dying"]:
                parts.append("目标陷入濒死（HP 归零）")
            if physical["unconscious"]:
                parts.append("目标昏迷倒下")
            if physical.get("dead"):
                parts.append("目标当场死亡")
        else:
            if outcome["malfunctioned"]:
                parts.append("武器卡壳，未命中")
            else:
                parts.append(f"未命中 {target['name']}")
            if def_block:
                parts.append(
                    f"{target['name']}的{def_block.get('skill_or_attribute')}检定 "
                    f"{def_block.get('roll_value')}/{def_block.get('threshold')} "
                    f"{def_block.get('success_level_label')}"
                )
        result = {
            "ok": True,
            "check": atk_blocks[0],
            "extra_checks": extra_checks,
            "outcome": outcome,
            "damage": damage,
            "physical": physical,
            "state_diff": {} if is_dry else diff,
            "summary_for_agent": dry_prefix + _compose_summary(p, parts),
        }
    else:
        for shot in shot_results:
            idx = shot["shot"]
            if shot["outcome"]["malfunctioned"]:
                parts.append(f"第 {idx} 发卡壳未命中")
            elif shot["damage"] is not None:
                parts.append(f"第 {idx} 发命中，造成 {shot['damage']['total']} 点伤害")
            else:
                parts.append(f"第 {idx} 发未命中")
        if malfunctioned_any:
            parts.append("武器卡壳，后续点射中止")
        parts.append(f"共命中 {hit_count} 发，总伤害 {total_damage} 点")
        # 状态：顶层 physical 取最后一次命中后的累计级联结果
        last_physical = None
        for shot in reversed(shot_results):
            if shot["physical"] is not None:
                last_physical = shot["physical"]
                break
        if last_physical is not None:
            if last_physical["major_wound"]:
                parts.append("构成重伤")
            if last_physical["dying"]:
                parts.append("目标陷入濒死（HP 归零）")
            if last_physical["unconscious"]:
                parts.append("目标昏迷倒下")
            if last_physical.get("dead"):
                parts.append("目标当场死亡")
        agg_damage = None
        if hit_count:
            agg_damage = {
                "expression": p.damage_expression,
                "total": total_damage,
                "damage_type": p.damage_type,
                "damage_bonus": p.damage_bonus,
                "hits": hit_count,
            }
        outcome = {
            "attack_kind": ATTACK_RANGED,
            "shots": p.shots,
            "hits": hit_count,
            "attacker_hits": hit_count > 0,
            "defender_evades": dive_ok,
            "counter_hits": False,
            "malfunctioned": malfunctioned_any,
            "jammed_shot": jammed_shot,
            "dive_for_cover_succeeded": dive_ok,
            "surprise": bool(p.surprise),
        }
        result = {
            "ok": True,
            "check": atk_blocks[0] if atk_blocks else None,
            "extra_checks": extra_checks,
            "outcome": outcome,
            "damage": agg_damage,
            "physical": last_physical,
            "shot_results": shot_results,
            "state_diff": {} if is_dry else diff,
            "summary_for_agent": dry_prefix + _compose_summary(p, parts),
        }
    if is_dry:
        result["dry_run"] = True
    return result


# ============================================
# maneuver：战技检定
# ============================================


def _resolve_maneuver(storage, p: CombatResolveInput, rng) -> dict:
    """执行一次战技检定：体格比对 + 合并奖惩骰 + 目标可闪避/反击的对抗判定。"""
    attacker = _load_entity(storage, p.world_id, p.attacker_id)
    target = _load_entity(storage, p.world_id, p.target_id)  # 状态：目标必须存在，校验即读
    if p.attack_skill is None:
        raise ValueError("maneuver 需要 maneuver_skill（经 attack_skill 传入）")
    if p.attacker_build is None or p.target_build is None:
        raise ValueError("maneuver 需要 attacker_build 与 target_build")

    build = maneuver_build_penalty(int(p.attacker_build), int(p.target_build))

    diff = empty_diff()
    parts: List[str] = []
    extra_checks: List[dict] = []
    skill = p.attack_skill
    if build["intercept"]:
        # 状态：物理拦截——体型压制使战技直接失败，不再掷骰（引擎确定性裁决）
        label = p.maneuver_kind or "战技"
        parts.append(f"体格差距过大，{label}被物理拦截")
        return {
            "ok": True,
            "check": None,
            "extra_checks": extra_checks,
            "build": build,
            "is_success": False,
            "state_diff": diff,
            "summary_for_agent": _compose_summary(p, parts),
        }

    # 状态：合并外部奖惩骰、围攻奖励骰与体格劣势惩罚骰
    net_bpd = (
        p.bonus_penalty_dice
        + (1 if p.outnumbered else 0)
        - build["penalty_dice"]
    )
    value = _resolve_skill_value(attacker, skill)
    result = skill_check(
        value, Difficulty.REGULAR, max(0, net_bpd), max(0, -net_bpd), rng
    )
    # 状态：战技奖惩骰并入权威区，Narrator 可展示体型劣势惩罚与围攻奖励过程
    check = _check_block(
        label=skill, entity_id=p.attacker_id,
        target_value=value, result=result, difficulty="regular",
        bonus_penalty_dice=net_bpd,
    )
    extra_checks.append(check)

    # 状态：非偷袭且目标有防御时，防守方掷闪避/反击走对抗表裁决
    outcome: Optional[Dict[str, Any]] = None
    defense = DEFENSE_NONE if p.surprise else p.defense
    defense_name = p.defense_skill
    if defense == DEFENSE_COUNTERATTACK and not defense_name:
        defense_name = p.attack_skill
    if defense_name is None:
        defense_name = _DEFENSE_SKILL_DEFAULT.get(defense) or None
    if defense != DEFENSE_NONE and defense_name:
        def_result, def_block = _roll_defense(
            target, p.target_id, defense_name, p, rng
        )
        extra_checks.append(def_block)
        outcome = opposed_combat(
            result.success_level, def_result.success_level, defense
        )
    is_success = (
        bool(outcome["attacker_hits"]) if outcome is not None else result.is_success
    )
    label = p.maneuver_kind or "战技"
    if is_success:
        parts.append(f"{label}命中成功")
    elif outcome is not None and outcome["counter_hits"]:
        parts.append(f"{label}被反击")
    elif outcome is not None and outcome["defender_evades"]:
        parts.append(f"{label}被闪开")
    else:
        parts.append(f"{label}未奏效")
    payload = {
        "ok": True,
        "check": check,
        "extra_checks": extra_checks,
        "build": build,
        "is_success": is_success,
        "state_diff": diff,
        "summary_for_agent": _compose_summary(p, parts),
    }
    if outcome is not None:
        payload["outcome"] = outcome
    return payload


# ============================================
# suspend：NPC 发起攻击的挂起结算（不结算防御/伤害）
# ============================================


def _resolve_suspend(storage, p: CombatResolveInput, rng) -> dict:
    """NPC 对玩家发起攻击的挂起登记：只存攻击意图，不投任何检定。

    状态：为公平起见，攻击检定推迟到玩家声明防御后与防御检定一起掷——
    若挂起时先投攻击，玩家便能先看到成败再决定闪避/反击（等于白看底牌）。
    rng 参数仅为与其它动作签名一致，本路径不消耗骰序。
    """
    _load_entity(storage, p.world_id, p.attacker_id)
    _load_entity(storage, p.world_id, p.target_id)  # 状态：双方必须存在，校验即读
    if p.damage_expression is None:
        raise ValueError("suspend 需要 damage_expression")
    if p.attack_skill is None:
        raise ValueError("suspend 需要 attack_skill")

    return {
        "ok": True,
        "check": None,
        "extra_checks": [],
        "outcome": None,
        "damage": None,
        "physical": None,
        "suspend": {
            "attacker_id": p.attacker_id,
            "target_id": p.target_id,
            "attack_skill": p.attack_skill,
            "damage_expression": p.damage_expression,
            "damage_bonus": p.damage_bonus,
            "target_armor": p.target_armor,
            "difficulty": p.difficulty,
            "bonus_penalty_dice": p.bonus_penalty_dice,
            "attack_kind": p.attack_kind,
            "damage_type": p.damage_type,
            "malfunction": p.malfunction,
            "shots": p.shots,
            "surprise": p.surprise,
            "outnumbered": p.outnumbered,
            "threat": p.threat,
        },
        "state_diff": empty_diff(),
        "summary_for_agent": (
            f"{p.attacker_id} 的攻击已挂起，等待 {p.target_id} 先声明防御；"
            "双方检定将在玩家声明后一起掷出。"
        ),
    }


# ============================================
# 工具门面
# ============================================


def combat_resolve(
    storage, raw_input: dict, *, rng: Optional[object] = None
) -> dict:
    """战斗结算门面：按 action 分派 suspend / strike / maneuver，返回统一结构（含 state_diff）。

    raw_input 为工具调用原始参数；本函数不写库，落库由协调器对返回的 state_diff 执行。
    rng 供测试注入确定骰序，缺省用真随机。
    """
    p = parse_combat_resolve(raw_input)
    if p.action == "suspend":
        return _resolve_suspend(storage, p, rng)
    if p.action == "strike":
        return _resolve_strike(storage, p, rng)
    return _resolve_maneuver(storage, p, rng)


def build_combat_resolve_schema() -> Dict[str, Any]:
    """导出 combat_resolve 的 OpenAI Function Calling parameters JSON Schema。

    注入字段（world_id）不在此暴露，由 agent/schemas 层 _drop_keys 剔除。
    """
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["strike", "maneuver", "suspend"],
                "description": "strike 对抗攻击结算（双方一起掷骰）；maneuver 战技检定；suspend 挂起 NPC 攻击等玩家先声明防御（suspend 必须同时提供 attack_skill 与 damage_expression，及可选 threat）",
            },
            "attacker_id": {"type": "string", "description": "攻击方/施技方实体 ID"},
            "target_id": {"type": "string", "description": "目标实体 ID"},
            "attack_skill": {"type": "string", "description": "攻击/战技用技能名（如 斗殴、手枪）"},
            "defense": {
                "type": "string",
                "enum": ["none", "dodge", "counterattack"],
                "description": "目标防御动作：闪避平级防守方胜，反击须严格高于攻击方且平局攻方胜",
            },
            "attack_kind": {
                "type": "string",
                "enum": ["melee", "ranged"],
                "description": "攻击类型：melee 近战 / ranged 远程火器；缺省按技能名自动推断（射击/火器类为 ranged，其余为 melee），远程禁反击可跃入掩体",
            },
            "damage_type": {
                "type": "string",
                "enum": ["impaling", "blunt"],
                "description": "伤害类型：impaling 贯穿（极限成功满额+加骰，默认）/ blunt 钝击（极限成功取满额不掷骰）",
            },
            "is_counterattack": {
                "type": "boolean",
                "description": "仅 strike 命中时生效；true 表示反击伤害，锁定常规成功不吃极限加伤",
            },
            "malfunction": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "火器故障值 1~100；射击骰点达到即卡壳未命中并中止后续点射",
            },
            "shots": {
                "type": "integer",
                "minimum": 1,
                "maximum": 3,
                "description": "远程点射发数 1~3（默认 1）；多发每发自动叠加 1 枚惩罚骰",
            },
            "surprise": {
                "type": "boolean",
                "description": "偷袭：目标本轮不可防御，强制按 defense=none 结算",
            },
            "outnumbered": {
                "type": "boolean",
                "description": "以多打少（围攻）：近战攻击与战技奖惩骰 +1",
            },
            "defense_bonus_penalty_dice": {
                "type": "integer",
                "description": "防守方防御检定（闪避/反击/跃入掩体）的奖惩骰：正=奖励，负=惩罚",
            },
            "defense_skill": {"type": "string", "description": "防御用技能名；缺省按防御动作推断"},
            "damage_expression": {"type": "string", "description": "武器伤害表达式（如 1D6、2D6+2）"},
            "damage_bonus": {"type": "string", "description": "伤害加成 DB（如 1D4），空/0 不叠加"},
            "target_armor": {"type": "integer", "description": "目标护甲值，0 无护甲"},
            "difficulty": {
                "type": "string",
                "enum": ["regular", "hard", "extreme"],
                "description": "攻击检定难度（hard/extreme 以难中换取贯穿）",
            },
            "bonus_penalty_dice": {
                "type": "integer",
                "description": "奖惩骰：正=奖励（援护/优势），负=惩罚（掩体/倒地）",
            },
            "attacker_build": {"type": "integer", "description": "攻击方体格 Build（maneuver 用）"},
            "target_build": {"type": "integer", "description": "目标体格 Build（maneuver 用）"},
            "maneuver_kind": {"type": "string", "description": "战技类型描述（绊摔/擒抱/缴械等）"},
            "dry_run": {
                "type": "boolean",
                "description": "仅 strike 生效；true 时只试算掷骰与理论伤害级联，不写入任何 HP/Tag 变更",
            },
            "override_hp_loss": {
                "type": "integer",
                "minimum": 0,
                "description": "仅 strike 命中时生效；非负整数，覆盖实际净伤害用于代价转化",
            },
            "threat": {
                "type": "string",
                "description": "仅 suspend 生效，简短威胁描述，如‘利爪直取咽喉’",
            },
        },
        "required": ["action", "attacker_id", "target_id"],
    }


def _extract_stat(entity: dict, code: str) -> Optional[int]:
    """从实体属性表按英文缩写取属性值（CON/DEX/STR 等）；缺失返回 None 容错。"""
    skills = entity.get("attributes_and_skills") or {}
    value = skills.get(code)
    return int(value) if value is not None else None


def _compact_con(cc: dict) -> dict:
    """压缩 CON 检定块：剔除嵌套 target 键，仅保留权威区可见字段。"""
    return {
        "kind": cc.get("kind", "con_check_major_wound"),
        "entity_id": cc.get("entity_id"),
        "skill_or_attribute": cc.get("skill_or_attribute", "体质"),
        "roll_value": cc.get("roll_value"),
        "threshold": cc.get("threshold"),
        "success_level": cc.get("success_level"),
        "success_level_label": cc.get("success_level_label"),
        "is_success": cc.get("is_success"),
    }


def _compose_summary(p: CombatResolveInput, parts: List[str]) -> str:
    """拼装 Combat Agent 速读摘要：一段中文，无编号序列。"""
    if not parts:
        return f"{p.attacker_id} 对 {p.target_id} 未产生有效动作。"
    return "，".join(parts) + "。"