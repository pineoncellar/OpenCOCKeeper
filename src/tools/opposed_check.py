# -*- coding: utf-8 -*-
"""
@File     :   opposed_check.py
@Desc     :   对抗检定原子工具：攻守双方各掷一次 d100，比成功等级/原始值/重掷
@Note     :   纯计算不写库，规则走 src.rules.checks.opposed_check；守方可为已注册实体
             或未入库临时 NPC 数值；返回双方权威检定块与胜负结果，state_diff 恒为空
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from ..core.exceptions import EntityNotFoundError, SkillNotFoundError
from ..core.prompts import get_prompt
from ..rules import (
    SUCCESS_LEVEL_LABEL,
    opposed_check,
    parse_difficulty,
    resolve_check_target,
)
from ..storage.diff import empty_diff

_DIFFICULTY_ENUM = ("regular", "hard", "extreme")


def _require_text(value: Any, name: str) -> str:
    """非空字符串校验与剥离，缺失抛 ValueError。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{name} 为必填")
    return text


def _parse_int(value: Any, name: str, default: int = 0) -> int:
    """整数参数解析：空值回退默认值，bool/非整数抛 ValueError。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须为整数")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须为整数") from None


def _parse_bool(value: Any, default: bool = False) -> bool:
    """布尔参数归一：兼容布尔值、常见真值字符串与数值；空值回退默认值。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return default
        return text in {"1", "true", "yes", "on"}
    return bool(value)


def _load_entity(storage, world_id: str, entity_id: str) -> dict:
    """按 ID 读取实体；不存在抛 EntityNotFoundError。"""
    entity = storage.get_entity(world_id, entity_id)
    if entity is None:
        raise EntityNotFoundError(f"实体不存在: {world_id}/{entity_id}")
    return entity


def _resolve_entity_skill(entity: dict, name: str) -> int:
    """从实体属性技能表解析检定目标值；无法解析抛 SkillNotFoundError。"""
    try:
        target = resolve_check_target(entity.get("attributes_and_skills") or {}, name)
    except KeyError as e:
        raise SkillNotFoundError(f"检定项无法解析: {name}") from e
    if target.kind == "san":
        return int(entity.get("san") or 0)
    if target.value is None:
        raise SkillNotFoundError(f"检定项无值: {name}")
    return int(target.value)


def _check_block(
    *,
    entity_id: str,
    label: str,
    result,
    difficulty: str,
    bonus_penalty_dice: int,
    secret: bool,
) -> Dict[str, Any]:
    """组装一条对抗检定权威块。"""
    block: Dict[str, Any] = {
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
    if secret:
        block["secret"] = True
    return block


def _compact_check_block(block: Dict[str, Any]) -> Dict[str, Any]:
    """保留权威区可见字段（结构统一，直接返回副本）。"""
    return dict(block)


def opposed_check_tool(
    storage, raw_input: dict, *, rng: Optional[object] = None
) -> dict:
    """对抗检定工具门面：解析输入、解析双方检定值、调用规则内核并打包权威块。

    raw_input 为工具调用原始参数（含 world_id）；本函数不写库，state_diff 恒为空。
    rng 供测试注入确定骰序，缺省用真随机。
    """
    raw = raw_input or {}
    world_id = _require_text(raw.get("world_id"), "world_id")
    attacker_id = _require_text(raw.get("attacker_id"), "attacker_id")
    attacker_skill = _require_text(raw.get("attacker_skill"), "attacker_skill")
    attacker_difficulty = (
        str(raw.get("attacker_difficulty") or "regular").strip().lower()
    )
    defender_difficulty = (
        str(raw.get("defender_difficulty") or "regular").strip().lower()
    )
    parse_difficulty(attacker_difficulty)
    parse_difficulty(defender_difficulty)
    attacker_bpd = _parse_int(
        raw.get("attacker_bonus_penalty_dice"), "attacker_bonus_penalty_dice"
    )
    defender_bpd = _parse_int(
        raw.get("defender_bonus_penalty_dice"), "defender_bonus_penalty_dice"
    )
    allow_reroll = _parse_bool(raw.get("allow_reroll"), True)
    secret = _parse_bool(raw.get("secret"), False)

    defender_id = str(raw.get("defender_id") or "").strip()
    raw_defender_value = raw.get("defender_value")
    has_defender_value = raw_defender_value is not None and not (
        isinstance(raw_defender_value, str) and not raw_defender_value.strip()
    )
    if not defender_id and not has_defender_value:
        raise ValueError("defender_id 与 defender_value 至少提供其一")
    if defender_id and has_defender_value:
        raise ValueError("defender_id 与 defender_value 只能二选一")

    attacker = _load_entity(storage, world_id, attacker_id)
    a_value = _resolve_entity_skill(attacker, attacker_skill)
    attacker_label = str(attacker.get("name") or attacker_id)

    if defender_id:
        defender = _load_entity(storage, world_id, defender_id)
        defender_skill = (
            str(raw.get("defender_skill") or "").strip() or attacker_skill
        )
        b_value = _resolve_entity_skill(defender, defender_skill)
        defender_entity_id = defender_id
        defender_label = str(defender.get("name") or defender_id)
        resolved_defender_id: Optional[str] = defender_id
    else:
        defender_skill = str(raw.get("defender_skill") or "").strip() or "对抗"
        if isinstance(raw_defender_value, bool):
            raise ValueError("defender_value 必须为 0~200 的整数")
        try:
            b_value = int(str(raw_defender_value).strip())
        except (TypeError, ValueError):
            raise ValueError("defender_value 必须为 0~200 的整数") from None
        if not 0 <= b_value <= 200:
            raise ValueError("defender_value 必须为 0~200 的整数")
        defender_entity_id = "NPC"
        defender_label = "临时 NPC"
        resolved_defender_id = None

    result = opposed_check(
        a_value,
        b_value,
        a_difficulty=parse_difficulty(attacker_difficulty),
        b_difficulty=parse_difficulty(defender_difficulty),
        a_bonus=max(0, attacker_bpd),
        a_penalty=max(0, -attacker_bpd),
        b_bonus=max(0, defender_bpd),
        b_penalty=max(0, -defender_bpd),
        a_label=attacker_skill,
        b_label=defender_skill,
        a_entity_id=attacker_id,
        b_entity_id=defender_entity_id,
        allow_reroll=allow_reroll,
        rng=rng,
    )

    a_block = _check_block(
        entity_id=attacker_id,
        label=attacker_skill,
        result=result.a_check,
        difficulty=attacker_difficulty,
        bonus_penalty_dice=attacker_bpd,
        secret=secret,
    )
    b_block = _check_block(
        entity_id=defender_entity_id,
        label=defender_skill,
        result=result.b_check,
        difficulty=defender_difficulty,
        bonus_penalty_dice=defender_bpd,
        secret=secret,
    )

    winner_entity_id: Optional[str] = None
    if result.winner == "a":
        winner_entity_id = attacker_id
    elif result.winner == "b":
        winner_entity_id = defender_entity_id
    outcome = {
        "winner": result.winner,
        "winner_entity_id": winner_entity_id,
        "tiebreak": result.tiebreak,
        "reroll_a": result.reroll_a,
        "reroll_b": result.reroll_b,
    }

    parts = [
        f"{attacker_label}的{attacker_skill}检定 "
        f"{a_block['roll_value']}/{a_block['threshold']} "
        f"{a_block['success_level_label']}",
        f"{defender_label}的{defender_skill}检定 "
        f"{b_block['roll_value']}/{b_block['threshold']} "
        f"{b_block['success_level_label']}",
    ]
    if result.winner == "a":
        parts.append(f"{attacker_label}胜出")
    elif result.winner == "b":
        parts.append(f"{defender_label}胜出")
    elif result.winner == "tie":
        parts.append("双方平局僵持")
    else:
        parts.append("双方均失败，无人胜出")
    if (
        result.tiebreak == "reroll"
        and result.reroll_a is not None
        and result.reroll_b is not None
    ):
        parts.append(f"重掷破局 {result.reroll_a} 比 {result.reroll_b}")

    return {
        "ok": True,
        "world_id": world_id,
        "attacker_id": attacker_id,
        "defender_id": resolved_defender_id,
        "check": a_block,
        "extra_checks": [_compact_check_block(b_block)],
        "outcome": outcome,
        "state_diff": empty_diff(),
        "summary_for_agent": "，".join(parts) + "。",
    }


def build_opposed_check_schema() -> Dict[str, Any]:
    """导出 opposed_check 的 OpenAI Function Calling parameters JSON Schema。

    注入字段（world_id）不在此暴露，由调用方传入后剥离。
    """
    p = get_prompt
    return {
        "type": "object",
        "properties": {
            "attacker_id": {
                "type": "string",
                "description": p("params.opposed_check.attacker_id"),
            },
            "attacker_skill": {
                "type": "string",
                "description": p("params.opposed_check.attacker_skill"),
            },
            "attacker_difficulty": {
                "type": "string",
                "enum": list(_DIFFICULTY_ENUM),
                "description": p("params.opposed_check.attacker_difficulty"),
            },
            "attacker_bonus_penalty_dice": {
                "type": "integer",
                "description": p(
                    "params.opposed_check.attacker_bonus_penalty_dice"
                ),
            },
            "defender_id": {
                "type": "string",
                "description": p("params.opposed_check.defender_id"),
            },
            "defender_skill": {
                "type": "string",
                "description": p("params.opposed_check.defender_skill"),
            },
            "defender_value": {
                "type": "integer",
                "minimum": 0,
                "maximum": 200,
                "description": p("params.opposed_check.defender_value"),
            },
            "defender_difficulty": {
                "type": "string",
                "enum": list(_DIFFICULTY_ENUM),
                "description": p("params.opposed_check.defender_difficulty"),
            },
            "defender_bonus_penalty_dice": {
                "type": "integer",
                "description": p(
                    "params.opposed_check.defender_bonus_penalty_dice"
                ),
            },
            "allow_reroll": {
                "type": "boolean",
                "description": p("params.opposed_check.allow_reroll"),
            },
            "secret": {
                "type": "boolean",
                "description": p("params.opposed_check.secret"),
            },
        },
        "required": ["attacker_id", "attacker_skill"],
    }
