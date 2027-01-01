# -*- coding: utf-8 -*-
"""
@File     :   schemas.py
@Desc     :   原子工具的 OpenAI Function Calling schema 集中注册（主 Agent 清单与开场清单同源）
@Note     :   注入参数剥离——world_id / turn_num 由调度器运行时注入，不暴露给模型填写，
             杜绝跨世界/错轮次；check_and_update_stats 复用 src.tools.schemas 的
             parameters 但剔除注入字段；build_tool_schemas 产出可直接喂 call_llm(tools=)；
             search_module 保留在全集内（开场 Agent 按键取它），只从主 Agent 清单侧过滤；
              list_storylets / open_storylet / read_rule_skill 为本地毫秒级只读翻书工具
"""

from __future__ import annotations

from typing import Any, Dict, List

from src.agent.directive import build_present_directive_schema
from src.core.prompts import get_prompt, get_tool_desc
from src.tools.schemas import to_openai_function_schema as _stats_parameters

# 注入参数：由 ToolRunner 在 execute 时强制注入，模型不可见、schema 中剔除
INJECTED_KEYS = frozenset({"world_id", "turn_num"})

# 各工具展示给模型的简短说明（决定模型何时/如何选用）；
# 正文外置 prompts.yaml（tools.*），_function 每次动态 get_tool_desc 支持热重载


def _drop_keys(parameters: Dict[str, Any], keys: frozenset) -> Dict[str, Any]:
    """从 parameters JSON Schema 剔除注入字段（properties 与 required 同步剔除）。"""
    props = dict(parameters.get("properties") or {})
    for k in keys:
        props.pop(k, None)
    required = [r for r in (parameters.get("required") or []) if r not in keys]
    out: Dict[str, Any] = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out


def _function(name: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
    """组装 OpenAI function 定义（description 动态读配置，热重载生效）。"""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": get_tool_desc(name),
            "parameters": parameters,
        },
    }


def _search_module_schema() -> Dict[str, Any]:
    """search_module 的 parameters：模型只填检索意图。"""
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": get_prompt("params.search_module.query")},
            "top_k": {"type": "integer", "description": get_prompt("params.search_module.top_k")},
        },
        "required": ["query"],
    }


def _query_memory_schema() -> Dict[str, Any]:
    """query_memory 的 parameters：模型只填语义化查询变体。"""
    return {
        "type": "object",
        "properties": {
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "description": get_prompt("params.query_memory.queries"),
            }
        },
        "required": ["queries"],
    }


def _manage_tags_schema() -> Dict[str, Any]:
    """manage_tags 的 parameters：模型只填目标实体与标签增删。"""
    return {
        "type": "object",
        "properties": {
            "entity_id": {"type": "string", "description": get_prompt("params.manage_tags.entity_id")},
            "add_tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": get_prompt("params.manage_tags.add_tags"),
            },
            "remove_tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": get_prompt("params.manage_tags.remove_tags"),
            },
        },
        "required": ["entity_id"],
    }


def _get_pc_background_schema() -> Dict[str, Any]:
    """get_pc_background 的 parameters：模型可只定位目标 PC，缺省查全部。"""
    return {
        "type": "object",
        "properties": {
            "entity_id": {
                "type": "string",
                "description": get_prompt("params.get_pc_background.entity_id"),
            },
        },
    }


def _search_rule_schema() -> Dict[str, Any]:
    """search_rule 的 parameters：模型只填规则检索意图（只读工具，无注入参数）。"""
    return {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": get_prompt("params.search_rule.query"),
            },
            "top_k": {"type": "integer", "description": get_prompt("params.search_rule.top_k")},
        },
        "required": ["query"],
    }


def _list_storylets_schema() -> Dict[str, Any]:
    """list_storylets 的 parameters：模型可按分组或关键词探查活跃切片目录。"""
    return {
        "type": "object",
        "properties": {
            "scope": {
                "type": "string",
                "description": get_prompt("params.list_storylets.scope"),
            },
            "query": {
                "type": "string",
                "description": get_prompt("params.list_storylets.query"),
            },
        },
    }


def _open_storylet_schema() -> Dict[str, Any]:
    """open_storylet 的 parameters：模型给出要翻开的切片 ID 列表。"""
    return {
        "type": "object",
        "properties": {
            "ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": get_prompt("params.open_storylet.ids"),
            },
        },
        "required": ["ids"],
    }


def _read_rule_skill_schema() -> Dict[str, Any]:
    """read_rule_skill 的 parameters：模型给出规则技能卡 ID。"""
    return {
        "type": "object",
        "properties": {
            "skill_id": {
                "type": "string",
                "description": get_prompt("params.read_rule_skill.skill_id"),
            },
        },
        "required": ["skill_id"],
    }


def _start_combat_schema() -> Dict[str, Any]:
    """start_combat 的 parameters：模型声明参战实体、交战方式与补注册面板。

    participant_ids 为已注册参战者实体 ID；new_entities 用于补注册未登记怪物。
    """
    return {
        "type": "object",
        "properties": {
            "participant_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": get_prompt("params.start_combat.participant_ids"),
            },
            "ranged": {
                "type": "boolean",
                "description": get_prompt("params.start_combat.ranged"),
            },
            "ready_gun_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": get_prompt("params.start_combat.ready_gun_ids"),
            },
            "new_entities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "entity_id": {"type": "string"},
                        "name": {"type": "string"},
                        "hp": {"type": "integer"},
                        "dex": {"type": "integer"},
                        "fight_skill": {"type": "integer"},
                        "shoot_skill": {"type": "integer"},
                        "armor": {"type": "integer"},
                        "build": {"type": "integer"},
                        "db": {"type": "string"},
                        "dodge": {"type": "integer"},
                        "con": {"type": "integer"},
                        "mov": {"type": "integer"},
                        "weapon": {"type": "string"},
                    },
                    "required": ["entity_id", "name", "hp", "dex"],
                },
                "description": get_prompt("params.start_combat.new_entities"),
            },
        },
        "required": ["participant_ids"],
    }


def _opposed_check_schema() -> Dict[str, Any]:
    """opposed_check 的 parameters：复用对抗检定工具 OpenAI schema 并剔除注入字段。"""
    from src.tools.opposed_check import build_opposed_check_schema

    return _drop_keys(build_opposed_check_schema(), INJECTED_KEYS)


def _combat_resolve_schema() -> Dict[str, Any]:
    """combat_resolve 的 parameters：复用原子工具 schema 并剔除注入字段。"""
    from src.tools.combat_resolve import build_combat_resolve_schema

    return _drop_keys(build_combat_resolve_schema(), INJECTED_KEYS)


def _query_archivist_schema() -> Dict[str, Any]:
    """query_archivist 的 parameters：模型只填单步速查问题。"""
    return {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": get_prompt("params.query_archivist.query"),
            },
        },
        "required": ["query"],
    }


def build_tool_schemas() -> List[Dict[str, Any]]:
    """返回原子工具全集的 OpenAI function 定义数组，供 call_llm(tools=...) 使用。

    check_and_update_stats 复用 tools.schemas 的 parameters 但剔除注入字段，
    其余工具 schema 各自独立定义；字段名与工具实现完全一致。
    """
    stats_params = _drop_keys(_stats_parameters(), INJECTED_KEYS)
    return [
        _function("search_module", _search_module_schema()),
        _function("query_memory", _query_memory_schema()),
        _function("check_and_update_stats", stats_params),
        _function("manage_tags", _manage_tags_schema()),
        _function("get_pc_background", _get_pc_background_schema()),
        _function("search_rule", _search_rule_schema()),
        _function("list_storylets", _list_storylets_schema()),
        _function("open_storylet", _open_storylet_schema()),
        _function("read_rule_skill", _read_rule_skill_schema()),
        _function("start_combat", _start_combat_schema()),
        _function("opposed_check", _opposed_check_schema()),
        _function("combat_resolve", _combat_resolve_schema()),
        _function("query_archivist", _query_archivist_schema()),
    ]


# 主 Agent 不再直连模组检索：模组原文按需经 local storylet 目录与 query_archivist 兜底；
# 开场 Agent 仍按键取 search_module，故它必须留在全集内，只从主 Agent 清单侧过滤
_MAIN_AGENT_EXCLUDED = frozenset({"search_module"})


def tool_names() -> List[str]:
    """原子工具全集名字清单（供注册、日志与 schema 对齐断言使用）。"""
    return [s["function"]["name"] for s in build_tool_schemas()]


def main_agent_tool_names() -> List[str]:
    """主 Agent 可用工具名（全集去掉 _MAIN_AGENT_EXCLUDED）。"""
    return [n for n in tool_names() if n not in _MAIN_AGENT_EXCLUDED]


def build_main_agent_schemas() -> List[Dict[str, Any]]:
    """主 Agent 完整工具清单：main_agent_tool_names() + present_directive 收尾工具。

    供 Director.run_turn 喂给 call_llm(tools=...)；收尾工具由闭环 stop 语义拦截，
    不参与普通工具执行（runner 侧另有兼底 handler 防失效）。
    """
    schemas = [
        s for s in build_tool_schemas()
        if s["function"]["name"] not in _MAIN_AGENT_EXCLUDED
    ]
    return [*schemas, build_present_directive_schema()]
