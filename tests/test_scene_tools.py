# -*- coding: utf-8 -*-
"""
@File     :   test_scene_tools.py
@Desc     :   场景手记工具测试：主 Agent 清单重构（只摘 search_module、build_tool_schemas 保留它）、
             switch_scene / query_archivist 缺 LLM 的可读镜像
@Note     :   契约见 docs/Archivist设计.md 第十四节之二（清单重构硬点）；
             opening 依赖 build_tool_schemas() 里的 search_module，故只能在主 Agent 清单侧过滤
"""

from __future__ import annotations

import pytest

from src.agent.loop import build_default_runner
from src.agent.schemas import (
    build_main_agent_schemas,
    build_tool_schemas,
    main_agent_tool_names,
    tool_names,
)

# ====================================================================
# 工具清单
# ====================================================================


def test_build_tool_schemas_keeps_search_module_and_adds_scene_tools():
    names = [s["function"]["name"] for s in build_tool_schemas()]
    assert set(names) == set(tool_names())
    assert "search_module" in names  # opening 按键取它，绝不可摘除
    assert {"switch_scene", "query_archivist"} <= set(names)
    assert "reveal_clue" not in names


def test_main_agent_schemas_excludes_search_module():
    schemas = build_main_agent_schemas()
    names = [s["function"]["name"] for s in schemas]
    assert names[-1] == "present_directive"
    assert "search_module" not in names
    assert {"switch_scene", "query_archivist"} <= set(names)
    assert "reveal_clue" not in names
    assert set(names) == set(main_agent_tool_names()) | {"present_directive"}


def test_default_runner_registers_scene_tools(storage):
    """默认 runner 注册全集；search_module 仍注册但不在主 Agent schema 内（开场 Agent 用）。"""
    runner = build_default_runner(storage)
    assert set(tool_names()) <= set(runner.names())
    assert set(main_agent_tool_names()) <= set(runner.names())
    assert "switch_scene" in runner.names()
    assert "reveal_clue" not in runner.names()


# ====================================================================
# switch_scene / query_archivist：缺 LLM 时给可读镜像而非崩溃
# ====================================================================


def test_search_tools_include_query_archivist():
    """设计稿第十节：query_archivist 必须计入收敛计数（防反复检索不交卷）；switch_scene 维持搁置。"""
    from src.agent.loop import _SEARCH_TOOLS

    assert "query_archivist" in _SEARCH_TOOLS
    assert "switch_scene" not in _SEARCH_TOOLS


async def test_switch_scene_without_llm_returns_readable_error(storage, world_id):
    runner = build_default_runner(storage)  # 缺省 llm=None
    out = await runner.execute(
        "switch_scene", {"target_scene": "玛丽家"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is False
    assert "未配置 LLM" in out["error"]


async def test_query_archivist_without_llm_returns_readable_error(storage, world_id):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "query_archivist", {"query": "古籍署名"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is False
    assert "未配置 LLM" in out["error"]
