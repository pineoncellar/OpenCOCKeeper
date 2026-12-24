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
