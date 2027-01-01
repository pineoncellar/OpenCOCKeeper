# -*- coding: utf-8 -*-
"""
@File     :   directive.py
@Desc     :   《叙事决策大纲》契约模块：present_directive 收尾工具 schema + NarrativeDirective 产物
@Note     :   混合契约——state_changes 由程序从工具执行 diff 合并（模型不可见，杜绝幻觉重报）；
             narrative_directive 为 Markdown 自由文本，程序不解析子字段，原样透传 Narrator；
             checks 为程序从工具执行保留的检定结果权威副本（掷骰值/成功等级等），透传 Narrator；
             契约结构见 docs/主agent叙事决策大纲.md
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.core.prompts import get_prompt

# 收尾工具名：主 Agent 信息完备后调用即交卷，闭环据此提前收敛
PRESENT_DIRECTIVE_NAME = "present_directive"

# 结局类型：跑团圈通用三分类，缺失/非法时归一化兜底为 TD（真实结局）
ENDING_TYPE_HD = "HD"
ENDING_TYPE_TD = "TD"
ENDING_TYPE_BD = "BD"
ENDING_TYPES = frozenset({ENDING_TYPE_HD, ENDING_TYPE_TD, ENDING_TYPE_BD})
DEFAULT_ENDING_TYPE = ENDING_TYPE_TD  # 状态：is_ending 为真但类型缺失/非法时的兜底

# 收尾工具 schema 构造函数：description 动态读配置（热重载生效）；
# state_changes 不暴露（状态以程序执行为准），终局信号 is_ending / ending_type 为模型权威
# （与程序权威区 state_changes / checks 不同）——软结局判定信任模型，缺失按非终局处理
def build_present_directive_schema() -> Dict[str, Any]:
    """构建 present_directive 收尾工具 schema；description 动态读配置（热重载生效）。"""
    return {
        "type": "function",
        "function": {
            "name": PRESENT_DIRECTIVE_NAME,
            "description": get_prompt("directive.present_directive"),
            "parameters": {
                "type": "object",
                "properties": {
                    "narrative_directive": {
                        "type": "string",
                        "description": get_prompt("directive.params.narrative_directive"),
                    },
                    "is_ending": {
                        "type": "boolean",
                        "description": get_prompt("directive.params.is_ending"),
                    },
                    "ending_type": {
                        "type": "string",
                        "enum": [ENDING_TYPE_HD, ENDING_TYPE_TD, ENDING_TYPE_BD],
                        "description": get_prompt("directive.params.ending_type"),
                    },
                    "scene_state": {
                        "type": "object",
                        "description": get_prompt("directive.params.scene_state"),
                        "properties": {
                            "time": {"type": "string", "description": "当前时间，仅在变化时填写"},
                            "location": {"type": "string", "description": "当前地点，仅在变化时填写"},
                            "present": {"type": "string", "description": "在场角色，仅在变化时填写"},
                        },
                    },
                    "hidden_notes": {
                        "type": "string",
                        "description": get_prompt("directive.params.hidden_notes"),
                    },
                    "combat_state": {
                        "type": "object",
                        "description": get_prompt("directive.params.combat_state"),
                        "properties": {
                            "active": {
                                "type": "boolean",
                                "description": "填 false 收束当前冲突，清空战况便签并卸下在场实体“战斗中”标记",
                            },
                            "round_num": {
                                "type": "integer",
                                "description": "可选，记录参考轮次",
                            },
                            "notes": {
                                "type": "string",
                                "description": "可选，1~2 句极简战况便签",
                            },
                            "clear_pending_attack": {
                                "type": "boolean",
                                "description": "可选，为 true 时清空当前待响应攻击",
                            },
                            "acted_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "可选，补充记录本轮非攻击行动的已行动实体 ID",
                            },
                            "current_actor": {
                                "type": "string",
                                "description": "可选，显式指定下一拍轮到哪位实体",
                            },
                        },
                    },
                },
                "required": ["narrative_directive"],
            },
        },
    }


# 兼容旧引用：import 时求值一次的默认 schema（导出符号不破坏；
# 运行时请走 build_present_directive_schema() 以保证热重载生效）
PRESENT_DIRECTIVE_SCHEMA: Dict[str, Any] = build_present_directive_schema()


@dataclass
class NarrativeDirective:
    """主 Agent 一轮决策的最终交付物，供下游 Narrator 演播与日志留存。"""

    state_changes: dict                       # 合并后的 state_diff（程序权威，可回档）
    narrative_directive: str                  # Markdown 导演手记（程序不解析）
    turn_num: int                             # 本轮轮次号
    converged: bool = True                    # 是否经 present_directive 正常交卷（False=文本降级）
    checks: List[dict] = field(default_factory=list)  # 本轮检定结果权威副本（掷骰值/成功等级，透传 Narrator）
    is_ending: bool = False                   # 是否终局轮（模型权威的叙事信号，非程序判定）
    ending_type: str = ""                     # 终局类型 HD/TD/BD，非终局为空串
    combat_intro: str = ""                    # 战斗开场公告（start_combat 后由程序生成，透传 Narrator 宣布战斗开始）
    scene_state: Optional[Dict[str, str]] = None  # 本轮更新后的时空坐标（仅模型填写时存在）
    hidden_notes: str = ""                    # 本轮埋下的隐性后果（存库但不透传 Narrator）
    opened_storylets: List[Dict[str, Any]] = field(default_factory=list)  # 本轮实际翻开的切片（供回合后局部结算）
    combat_active: bool = False                # 本轮是否处于冲突活跃期（供管线选战斗演播契约）
    combat_state: Optional[Dict[str, Any]] = None  # 模型交卷的冲突状态指令（active/round_num/notes/clear_pending_attack）
    combat_context: str = ""                  # 战场回合脉络（纯公开语义事实，透传 Narrator，不含横幅与暗数值）
    combat_status_line: str = ""              # 单行程序状态条（仅程序拼接在演播之前，绝不进 Narrator 上下文）
    combat_ended: bool = False                # 本轮是否完成冲突收束（供管线末尾拼冲突结束横幅）


def extract_narrative_directive(
    arguments: Optional[dict], fallback: str = ""
) -> str:
    """从收尾调用参数中提取叙事导演手记；缺失或非文本时降级用 fallback。

    防止模型漏填导致解析崩溃——宁可降级也不中断主 Agent 回合。
    """
    if not arguments:
        return fallback
    value = arguments.get("narrative_directive")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


def _flatten_scene_field(raw: Any) -> str:
    """场景字段提取：字符串去空白，列表/元组过滤空白项后用顿号拼接。"""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (list, tuple)):
        parts = [
            str(item).strip()
            for item in raw
            if item is not None and str(item).strip()
        ]
        return "、".join(parts)
    return ""


def extract_scene_state(arguments: Optional[dict]) -> Optional[Dict[str, str]]:
    """从收尾调用参数提取时空坐标；缺失、非对象或全空时返回 None。

    仅保留 time / location / present 三个短字符串字段并去首尾空白，
    列表值过滤空白元素后以顿号拼接；未知键、空串与空列表丢弃，
    确保只有明确时空变化才触发落库与回档记录。
    """
    if not arguments:
        return None
    value = arguments.get("scene_state")
    if not isinstance(value, dict):
        return None
    state: Dict[str, str] = {}
    for key in ("time", "location", "present"):
        text = _flatten_scene_field(value.get(key))
        if text:
            state[key] = text
    return state or None


def extract_hidden_notes(arguments: Optional[dict]) -> str:
    """从收尾调用参数提取隐性后果笔记；非文本或空白返回空串。"""
    if not arguments:
        return ""
    value = arguments.get("hidden_notes")
    if isinstance(value, str):
        return value.strip()
    return ""


def extract_combat_state(arguments: Optional[dict]) -> Optional[Dict[str, Any]]:
    """从收尾调用参数提取冲突状态指令：仅保留合法非空字段，全空返回 None。

    active / clear_pending_attack 仅接受布尔值，round_num 仅接受正整数，
    notes 仅接受非空字符串并去首尾空白；未知键与非法类型一律丢弃。
    """
    if not arguments:
        return None
    value = arguments.get("combat_state")
    if not isinstance(value, dict):
        return None
    state: Dict[str, Any] = {}
    if isinstance(value.get("active"), bool):
        state["active"] = value["active"]
    round_num = value.get("round_num")
    if isinstance(round_num, int) and not isinstance(round_num, bool) and round_num > 0:
        state["round_num"] = round_num
    notes = value.get("notes")
    if isinstance(notes, str) and notes.strip():
        state["notes"] = notes.strip()
    if isinstance(value.get("clear_pending_attack"), bool):
        state["clear_pending_attack"] = value["clear_pending_attack"]
    acted_raw = value.get("acted_ids")
    if isinstance(acted_raw, (list, tuple)):
        acted: List[str] = []
        for item in acted_raw:
            eid = str(item or "").strip()
            if eid and eid not in acted:
                acted.append(eid)
        if acted:
            state["acted_ids"] = acted
    current_actor = value.get("current_actor")
    if isinstance(current_actor, str) and current_actor.strip():
        state["current_actor"] = current_actor.strip()
    return state or None


def extract_ending(arguments: Optional[dict]) -> Tuple[bool, str]:
    """从收尾调用参数提取终局信号，返回 (is_ending, ending_type)。

    is_ending 非真（缺失/False）一律按正常回合处理，ending_type 置空串；
    is_ending 为真但 ending_type 缺失/非法时归一化兜底为 TD（真实结局），
    保证收尾管线始终拿到合法类型，杜绝脏值流入落库与快照。
    """
    if not arguments or not arguments.get("is_ending"):
        return False, ""
    et = str(arguments.get("ending_type") or "").strip().upper()
    if et not in ENDING_TYPES:
        et = DEFAULT_ENDING_TYPE
    return True, et
