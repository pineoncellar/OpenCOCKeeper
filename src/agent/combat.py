# -*- coding: utf-8 -*-
"""
@File     :   combat.py
@Desc     :   冲突记录态战况便签与态势渲染——独立 Combat Agent 已拆撤，战斗统一由主脑 Director 裁决
@Note     :   本模块只保留极薄记录态软状态（in_combat/round_num/turn_order/pending_attack/notes）与
             硬面板渲染，不跑 LLM、不推进轮序、不写库；物理真相仍由 combat_resolve 产 state_diff 落库，
             战况便签经 commit_turn 同事务落 combat_runtime 并可随回档精确恢复
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from src.core.exceptions import CombatError
from src.core.prompts import get_prompt
from src.rules import Combatant, dexterity_order
from src.rules.derived import derive_entity_stats

# 参战 NPC 临时标记：冲突活跃期间常驻，收束时由 diff 统一卸下
BATTLE_TAG = "战斗中"
_BATTLE_TAG = BATTLE_TAG  # 兼容旧引用别名

# 无行动能力的持久状态 Tag（战斗结束不清除，由后续救治/剧情处理）
_DISABLED_TAGS = frozenset({"昏迷", "濒死", "死亡"})

# 读取面板的候选属性键（英文缩写优先，中文兜底）
_DEX_KEYS = ("DEX", "敏捷")
_FIGHT_KEYS = ("斗殴", "格斗(斗殴)", "格斗")
_SHOOT_KEYS = ("射击(手枪)", "手枪", "步枪", "射击")
_DODGE_KEYS = ("闪避", "Dodge")
_ARMOR_KEYS = ("ARMOR", "护甲")
_DB_KEYS = ("DB", "伤害加值")
_BUILD_KEYS = ("BUILD", "体格")

# 挂起攻击透传的可选静态参数键（恢复 strike 时 setdefault 补齐）
_PENDING_OPTIONAL_KEYS = (
    "damage_bonus",
    "target_armor",
    "difficulty",
    "bonus_penalty_dice",
    "attack_kind",
    "damage_type",
    "malfunction",
    "shots",
    "surprise",
    "outnumbered",
    "threat",
)
_PENDING_REQUIRED_KEYS = (
    "attacker_id",
    "target_id",
    "attack_skill",
    "damage_expression",
)


# ============================================
# 记录态软状态读写与归一
# ============================================


def normalize_pending_attack(raw: Any) -> Optional[dict]:
    """规范化待响应攻击：必填四字段齐全才保留，可选静态参数按类型透传。"""
    if not isinstance(raw, dict):
        return None
    required = {k: str(raw.get(k) or "").strip() for k in _PENDING_REQUIRED_KEYS}
    if any(not v for v in required.values()):
        return None
    out: dict = {
        "attacker_id": required["attacker_id"],
        "target_id": required["target_id"],
        "attack_skill": required["attack_skill"],
        "damage_expression": required["damage_expression"],
        "damage_bonus": str(raw.get("damage_bonus") or "").strip(),
        "threat": str(raw.get("threat") or "").strip(),
    }
    # 状态：数值/枚举/布尔可选字段只在调用方确有提供时透传，缺省交由 combat_resolve 默认值
    int_fields = ("target_armor", "bonus_penalty_dice", "malfunction", "shots")
    bool_fields = ("surprise", "outnumbered")
    text_fields = ("difficulty", "attack_kind", "damage_type")
    for key in int_fields:
        value = raw.get(key)
        if value is None or value == "":
            continue
        try:
            out[key] = int(value)
        except (TypeError, ValueError):
            pass
    for key in bool_fields:
        if raw.get(key) is not None:
            out[key] = bool(raw.get(key))
    for key in text_fields:
        value = str(raw.get(key) or "").strip()
        if value:
            out[key] = value
    return out


def _normalize_acted_ids(raw: Any) -> List[str]:
    """规范化已行动实体 ID 列表：丢弃空值，去重并保序。"""
    out: List[str] = []
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        eid = str(item or "").strip()
        if eid and eid not in out:
            out.append(eid)
    return out


def _order_ids(cc: dict) -> List[str]:
    """提取先攻序中的实体 ID 序列（过滤空项）。"""
    out: List[str] = []
    for entry in (cc or {}).get("turn_order") or []:
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("entity_id") or "").strip()
        if eid:
            out.append(eid)
    return out


def read_combat(storage, world_id: str) -> dict:
    """读取规范化战况记录态；旧存档仅含 pending_reaction 时自动映射为 pending_attack。"""
    cc = storage.get_combat_runtime(world_id) or {}
    pending_raw = cc.get("pending_attack")
    if pending_raw is None and cc.get("pending_reaction") is not None:
        pending_raw = cc.get("pending_reaction")
    try:
        round_num = int(cc.get("round_num") or 1)
    except (TypeError, ValueError):
        round_num = 1
    turn_order = list(cc.get("turn_order") or [])
    pending = normalize_pending_attack(pending_raw)
    acted_ids = _normalize_acted_ids(cc.get("acted_ids"))
    current_actor = str(cc.get("current_actor") or "").strip() or None
    if current_actor is None and pending:
        current_actor = str(pending.get("attacker_id") or "").strip() or None
    if current_actor is None:
        # 状态：旧存档缺省时按先攻序推断首个未行动且未失能者
        entities = {e["id"]: e for e in storage.get_entities(world_id)}
        for eid in _order_ids({"turn_order": turn_order}):
            if eid in acted_ids or _incapacitated(entities.get(eid)):
                continue
            current_actor = eid
            break
    return {
        "in_combat": bool(cc.get("in_combat", False)),
        "round_num": round_num,
        "turn_order": turn_order,
        "pending_attack": pending,
        "notes": str(cc.get("notes") or ""),
        "acted_ids": acted_ids,
        "current_actor": current_actor,
    }


def save_combat(storage, world_id: str, cc: dict) -> None:
    """整体写回战况记录态软状态。"""
    storage.set_combat_runtime(world_id, cc or {})


# ============================================
# 先攻排序与兼容门面
# ============================================


def _extract(entity: dict, keys: Tuple[str, ...], default: int = 0) -> int:
    """从实体属性表按候选键取首个整数值；全部缺失返回 default。"""
    skills = entity.get("attributes_and_skills") or {}
    for k in keys:
        v = skills.get(k)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    return default


def _combatant(entity: dict, ready: bool) -> Combatant:
    """从实体面板构造先攻要素：DEX + 近战/远程技能值。"""
    return Combatant(
        entity_id=entity["id"],
        dex=_extract(entity, _DEX_KEYS),
        fight_skill=_extract(entity, _FIGHT_KEYS),
        shoot_skill=_extract(entity, _SHOOT_KEYS),
        ready_gun=ready,
    )


def build_combat_runtime(
    storage,
    world_id: str,
    participant_ids: List[str],
    *,
    ranged: bool = False,
    ready_gun_ids: Optional[List[str]] = None,
) -> dict:
    """纯计算构造战况记录态：校验参战实体 → DEX 排序 → 返回新切片（不写库）。"""
    entities = {e["id"]: e for e in storage.get_entities(world_id)}
    missing = [eid for eid in participant_ids if eid not in entities]
    if missing:
        raise CombatError(f"参战者不存在: {missing}")
    ready_set = set(ready_gun_ids or [])
    combatants = [
        _combatant(entities[eid], eid in ready_set) for eid in participant_ids
    ]
    order = dexterity_order(combatants, ranged=ranged)
    turn_order = [
        {
            "entity_id": entry.entity_id,
            "dex": entry.dex,
            "effective_dex": entry.effective_dex,
            "ready_gun": entry.entity_id in ready_set,
        }
        for entry in order
    ]
    return {
        "in_combat": True,
        "round_num": 1,
        "turn_order": turn_order,
        "pending_attack": None,
        "notes": "",
        "acted_ids": [],
        "current_actor": turn_order[0]["entity_id"] if turn_order else None,
    }


def next_unacted_actor(cc: dict, entities: Dict[str, dict]) -> Optional[str]:
    """沿先攻序返回首个既不在 acted_ids 中又未失能的实体 ID。"""
    acted = set(_normalize_acted_ids((cc or {}).get("acted_ids")))
    for eid in _order_ids(cc):
        if eid in acted:
            continue
        if _incapacitated((entities or {}).get(eid)):
            continue
        return eid
    return None


def sync_round_progress(
    cc: dict,
    entities: Dict[str, dict],
    *,
    newly_acted: Optional[List[str]] = None,
    explicit_current: Optional[str] = None,
) -> dict:
    """纯计算推进本轮行动进度：并入已行动者、整轮走完自动回卷并定当前回合归属。"""
    out = dict(cc or {})
    out["acted_ids"] = _normalize_acted_ids(out.get("acted_ids"))
    out["current_actor"] = str(out.get("current_actor") or "").strip() or None
    if not out.get("in_combat"):
        return out
    order = _order_ids(out)
    pending = out.get("pending_attack")
    pending = pending if isinstance(pending, dict) and pending else None
    suspended = str((pending or {}).get("attacker_id") or "").strip()
    acted = list(out["acted_ids"])
    for eid in _normalize_acted_ids(newly_acted):
        # 状态：挂起攻击的攻击者尚在等玩家应对，不记为已动完
        if eid not in order or eid in acted or eid == suspended:
            continue
        acted.append(eid)
    out["acted_ids"] = acted
    if pending is None:
        movable = [
            eid for eid in order if not _incapacitated((entities or {}).get(eid))
        ]
        if movable and all(eid in acted for eid in movable):
            try:
                out["round_num"] = int(out.get("round_num") or 1) + 1
            except (TypeError, ValueError):
                out["round_num"] = 2
            out["acted_ids"] = []
    if suspended:
        out["current_actor"] = suspended
    else:
        explicit = str(explicit_current or "").strip()
        if explicit and explicit in order:
            out["current_actor"] = explicit
        else:
            out["current_actor"] = next_unacted_actor(out, entities)
    return out


def start_combat(
    storage,
    world_id: str,
    participant_ids: List[str],
    *,
    ranged: bool = False,
    ready_gun_ids: Optional[List[str]] = None,
) -> dict:
    """兼容门面：构造战况记录态并落盘，同时给参战实体追加战斗中标记。"""
    cc = build_combat_runtime(
        storage, world_id, participant_ids, ranged=ranged, ready_gun_ids=ready_gun_ids
    )
    save_combat(storage, world_id, cc)
    entities = {e["id"]: e for e in storage.get_entities(world_id)}
    # 状态：入场临时标记（非持久伤情），脱战时统一卸下
    for eid in participant_ids:
        entity = entities.get(eid)
        if entity is None:
            continue
        tags = list(entity.get("tags") or [])
        if BATTLE_TAG not in tags:
            storage.update_entity(world_id, eid, tags=tags + [BATTLE_TAG])
    return cc


def end_combat(storage, world_id: str) -> None:
    """兼容门面：卸下所有带战斗中标记实体的临时标记并清空战况记录态。"""
    raw = storage.get_combat_runtime(world_id) or {}
    order_ids = {
        entry.get("entity_id")
        for entry in (raw.get("turn_order") or [])
        if isinstance(entry, dict) and entry.get("entity_id")
    }
    for entity in storage.get_entities(world_id):
        tags = list(entity.get("tags") or [])
        if BATTLE_TAG not in tags and entity["id"] not in order_ids:
            continue
        if BATTLE_TAG in tags:
            storage.update_entity(
                world_id,
                entity["id"],
                tags=[t for t in tags if t != BATTLE_TAG],
            )
    save_combat(storage, world_id, {})


# ============================================
# 开战公告与态势渲染
# ============================================


def render_combat_order(storage, world_id: str, cc: dict) -> str:
    """渲染先攻参考序为可读文本（序号 + 实体名 + DEX），供工具回填与开场公告。"""
    names = {e["id"]: (e.get("name") or e["id"]) for e in storage.get_entities(world_id)}
    lines: List[str] = []
    for i, entry in enumerate(cc.get("turn_order") or [], start=1):
        eid = entry.get("entity_id")
        dex = entry.get("effective_dex")
        try:
            dex_text = str(int(dex))
        except (TypeError, ValueError):
            dex_text = str(dex)
        mark = "（拔枪待击）" if entry.get("ready_gun") else ""
        lines.append(f"{i}. {names.get(eid, eid)}（DEX {dex_text}）{mark}")
    return "\n".join(lines)


def render_combat_intro(storage, world_id: str, cc: dict) -> str:
    """渲染战斗开场公告：正式分界线 + 先攻顺序，供 pipeline 程序拼接在叙事之前。

    状态：纯程序拼装，绝不注入 Narrator 上下文（避免排版文本引发模型模仿与格式污染）。
    """
    banner = (get_prompt("combat.intro_banner") or "").strip()
    title = (get_prompt("combat.intro_order_title") or "").strip()
    order = render_combat_order(storage, world_id, cc)
    if not order:
        return banner
    return f"{banner}\n\n{title}\n{order}"


def is_combat_active(cc: dict, entities: Dict[str, dict]) -> bool:
    """冲突是否活跃：in_combat 为真或存在带战斗中标记的非 PC 实体。"""
    if (cc or {}).get("in_combat"):
        return True
    for entity in (entities or {}).values():
        if entity.get("type") == "PC":
            continue
        if BATTLE_TAG in (entity.get("tags") or []):
            return True
    return False


def _incapacitated(entity: Optional[dict]) -> bool:
    """是否失去行动能力：HP 归零或带持久失去行动 Tag。"""
    if entity is None:
        return True
    if int(entity.get("hp") or 0) <= 0:
        return True
    return bool(_DISABLED_TAGS & set(entity.get("tags") or []))


def _stat_value(skills: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[Any]:
    """从属性技能表按候选键取首个非空值；缺失返回 None。"""
    for key in keys:
        value = skills.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _entity_label(entities: Dict[str, dict], entity_id: str) -> str:
    """渲染实体标签：名称(id)；实体缺失时只回 ID。"""
    if not entity_id:
        return "未知"
    entity = entities.get(entity_id) or {}
    name = str(entity.get("name") or "").strip()
    return f"{name}({entity_id})" if name else entity_id


def _render_fighter_panel(entity: dict) -> str:
    """渲染单个敌对实体硬面板：HP/护甲/DEX/DB 体格/战斗技能/状态/持械。"""
    eid = str(entity.get("id") or "")
    name = str(entity.get("name") or eid)
    skills = entity.get("attributes_and_skills") or {}
    hp = int(entity.get("hp") or 0)
    hp_max = int(entity.get("hp_max") or 0)
    parts = [f"{name}({eid})", f"HP {hp}/{hp_max}"]
    armor = _stat_value(skills, _ARMOR_KEYS)
    if armor is not None:
        parts.append(f"护甲:{armor}")
    parts.append(f"DEX {_extract(entity, _DEX_KEYS)}")
    db = _stat_value(skills, _DB_KEYS)
    build = _stat_value(skills, _BUILD_KEYS)
    if (db is None or build is None) and (
        _stat_value(skills, ("STR", "力量")) is not None
        and _stat_value(skills, ("SIZ", "体型")) is not None
    ):
        derived = derive_entity_stats(skills)
        if db is None:
            db = derived["db"]
        if build is None:
            build = derived["build"]
    if db is not None and build is not None:
        parts.append(f"DB {db}/体格 {build}")
    elif db is not None:
        parts.append(f"DB {db}")
    elif build is not None:
        parts.append(f"体格 {build}")
    skill_bits: List[str] = []
    for key, value in skills.items():
        key_text = str(key)
        if value is None or str(value).strip() == "":
            continue
        if any(tok in key_text for tok in ("格斗", "斗殴", "射击", "手枪", "步枪", "闪避", "Dodge")):
            skill_bits.append(f"{key_text}:{value}")
    if skill_bits:
        parts.append("技能 " + "/".join(skill_bits))
    tags = [str(t) for t in (entity.get("tags") or []) if str(t).strip()]
    if tags:
        parts.append("状态:" + "/".join(tags))
    inv = entity.get("inventory") or []
    if inv:
        first = inv[0]
        weapon = first.get("name") if isinstance(first, dict) else str(first)
        if weapon:
            parts.append(f"持械:{weapon}")
    return "- " + " | ".join(parts)


def render_combat_snapshot(
    storage,
    world_id: str,
    cc: dict,
    entities: Optional[Dict[str, dict]] = None,
) -> str:
    """仅冲突活跃时渲染【当前冲突态势】；探索期返回空串零 token。"""
    if entities is None:
        entities = {e["id"]: e for e in storage.get_entities(world_id)}
    if not is_combat_active(cc, entities):
        return ""
    order = (cc or {}).get("turn_order") or []
    order_ids = {
        entry.get("entity_id")
        for entry in order
        if isinstance(entry, dict) and entry.get("entity_id")
    }
    lines: List[str] = ["【当前冲突态势】"]
    foes = [
        entity
        for entity in entities.values()
        if entity.get("type") != "PC"
        and (
            entity.get("id") in order_ids
            or BATTLE_TAG in (entity.get("tags") or [])
        )
    ]
    for entity in sorted(foes, key=lambda e: str(e.get("id") or "")):
        lines.append(_render_fighter_panel(entity))
    if order:
        round_num = (cc or {}).get("round_num") or 1
        acted = set(_normalize_acted_ids((cc or {}).get("acted_ids")))
        current_actor = str((cc or {}).get("current_actor") or "").strip() or (
            next_unacted_actor(cc or {}, entities) or ""
        )
        seq: List[str] = []
        for index, entry in enumerate(order, start=1):
            eid = entry.get("entity_id")
            entity = entities.get(eid)
            label = str((entity or {}).get("name") or eid)
            mark = ""
            if _incapacitated(entity):
                mark = "（已倒下）"
            elif eid == current_actor:
                mark = "（◀ 当前回合）"
            elif eid in acted:
                mark = "（已行动）"
            elif entry.get("ready_gun"):
                mark = "（拔枪待击）"
            seq.append(f"{index}.{label}{mark}")
        lines.append(
            f"【先攻参考序】（第 {round_num} 轮）" + " → ".join(seq)
        )
        pending_raw = (cc or {}).get("pending_attack")
        has_pending = isinstance(pending_raw, dict) and bool(pending_raw)
        if not has_pending and current_actor:
            lines.append(
                f"【当前回合】轮到 {_entity_label(entities, current_actor)} 行动。"
            )
    notes = str((cc or {}).get("notes") or "").strip()
    if notes:
        lines.append(f"【战况便签】{notes}")
    pending = (cc or {}).get("pending_attack")
    if isinstance(pending, dict) and pending:
        atk = _entity_label(entities, str(pending.get("attacker_id") or ""))
        tgt = _entity_label(entities, str(pending.get("target_id") or ""))
        skill = str(pending.get("attack_skill") or "")
        expr = str(pending.get("damage_expression") or "")
        bonus = str(pending.get("damage_bonus") or "").strip()
        dmg = f"{expr}+{bonus}" if bonus else expr
        threat = str(pending.get("threat") or "").strip()
        threat_text = f"威胁：{threat}。" if threat else ""
        lines.append(
            f"【待响应攻击】{atk} 向 {tgt} 发起 {skill}（伤害 {dmg}）。"
            f"{threat_text}此刻为 {atk} 的攻击回合（非 {tgt} 的主动回合），"
            f"攻击检定尚未投骰，仅等待玩家对本次攻击做出应对。"
        )
    return "\n".join(lines)

