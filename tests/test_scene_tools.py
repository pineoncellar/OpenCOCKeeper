# -*- coding: utf-8 -*-
"""
@File     :   test_scene_tools.py
@Desc     :   场景手记三工具测试：主 Agent 清单重构（只摘 search_module、build_tool_schemas 保留它）、
             reveal_clue 强白名单与 scene_clues 增量、switch_scene / query_archivist 缺 LLM 的可读镜像
@Note     :   契约见 docs/Archivist设计.md 第十节（两道硬门禁）与第十四节之二（清单重构硬点）；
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

SCENE_KEY = "scene_0001"
SCENE_B = "scene_0002"


def _clue(clue_id: str, truth: str = "衣柜里藏着血衣") -> dict:
    return {"id": clue_id, "gate": "搜查衣柜内部", "truth": truth, "retired": False}


@pytest.fixture
def scene_note(storage, world_id):
    """一份已建档的场景手记，并把活跃场景指针指向它。"""
    storage.upsert_scene_note(
        world_id,
        SCENE_KEY,
        scene_name="玛丽家",
        clues=[_clue("clue_closet_blood")],
        arrival_snapshot="双层木构旧宅，窗帘紧闭",
    )
    storage.set_active_scene_key(world_id, SCENE_KEY)
    return SCENE_KEY


# ====================================================================
# 工具清单
# ====================================================================


def test_build_tool_schemas_keeps_search_module_and_adds_scene_tools():
    names = [s["function"]["name"] for s in build_tool_schemas()]
    assert set(names) == set(tool_names())
    assert "search_module" in names  # opening 按键取它，绝不可摘除
    assert {"switch_scene", "reveal_clue", "query_archivist"} <= set(names)


def test_main_agent_schemas_excludes_search_module():
    schemas = build_main_agent_schemas()
    names = [s["function"]["name"] for s in schemas]
    assert names[-1] == "present_directive"
    assert "search_module" not in names
    assert {"switch_scene", "reveal_clue", "query_archivist"} <= set(names)
    assert set(names) == set(main_agent_tool_names()) | {"present_directive"}


def test_default_runner_registers_scene_tools(storage):
    """默认 runner 注册全集；search_module 仍注册但不在主 Agent schema 内（开场 Agent 用）。"""
    runner = build_default_runner(storage)
    assert set(tool_names()) <= set(runner.names())
    assert set(main_agent_tool_names()) <= set(runner.names())
    assert "switch_scene" in runner.names()


# ====================================================================
# reveal_clue：强白名单 + 增量 diff
# ====================================================================


async def test_reveal_clue_rejects_unknown_id(storage, world_id, scene_note):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "reveal_clue", {"clue_id": "clue_not_exist"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is False
    assert "门禁" in out["error"]
    assert out["allowed"] == ["clue_closet_blood"]
    assert runner.collected_diffs == []  # 非法 id 绝不产 diff


async def test_reveal_clue_missing_active_scene(storage, world_id):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "reveal_clue", {"clue_id": "clue_x"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is False
    assert runner.collected_diffs == []


async def test_reveal_clue_returns_truth_and_diff(storage, world_id, scene_note):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "reveal_clue", {"clue_id": "clue_closet_blood"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is True
    assert out["scene_key"] == SCENE_KEY
    assert out["truth"] == "衣柜里藏着血衣"  # 命中门禁后回填封存真相
    assert "state_diff" not in out  # diff 已被 runner 抽走，不回填模型
    assert runner.collected_diffs[0]["scene_clues"] == {
        SCENE_KEY: {"added": ["clue_closet_blood"], "removed": []}
    }


async def test_reveal_clue_repeat_is_idempotent(storage, world_id, scene_note):
    """同轮重复解锁同一 id：第二次不再产 diff（与既有实现一致的幂等语义）。"""
    runner = build_default_runner(storage)
    await runner.execute(
        "reveal_clue", {"clue_id": "clue_closet_blood"}, world_id=world_id, turn_num=1
    )
    out = await runner.execute(
        "reveal_clue", {"clue_id": "clue_closet_blood"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is True
    assert out.get("already_revealed") is True
    assert len(runner.collected_diffs) == 1


async def test_reveal_clue_explicit_scene_key_allows_other_scene(storage, world_id, scene_note):
    """显式传 scene_key 时按该场景校验（支持复述他场景已知事实，不被误判）。"""
    storage.upsert_scene_note(world_id, SCENE_B, scene_name="老宅书房", clues=[_clue("clue_b")])
    runner = build_default_runner(storage)
    out = await runner.execute(
        "reveal_clue",
        {"clue_id": "clue_b", "scene_key": SCENE_B},
        world_id=world_id,
        turn_num=1,
    )
    assert out["ok"] is True
    assert runner.collected_diffs[0]["scene_clues"] == {
        SCENE_B: {"added": ["clue_b"], "removed": []}
    }
    assert storage.get_active_scene_key(world_id) == SCENE_KEY  # 未动活跃指针


async def test_reveal_clue_wrong_scene_key_reports_missing(storage, world_id, scene_note):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "reveal_clue",
        {"clue_id": "clue_closet_blood", "scene_key": "scene_9999"},
        world_id=world_id,
        turn_num=1,
    )
    assert out["ok"] is False
    assert "不存在" in out["error"]


# ====================================================================
# switch_scene / query_archivist：缺 LLM 时给可读镜像而非崩溃
# ====================================================================


async def test_reveal_clue_rejects_retired_unrevealed(storage, world_id, scene_note):
    """已停用且未解锁的线索不在白名单内：装配已隐藏它，白名单也必须一致拒绝。"""
    storage.upsert_scene_note(
        world_id,
        SCENE_B,
        scene_name="老宅书房",
        clues=[_clue("clue_r"), {**_clue("clue_old"), "retired": True}],
    )
    runner = build_default_runner(storage)
    out = await runner.execute(
        "reveal_clue", {"clue_id": "clue_old", "scene_key": SCENE_B}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is False
    assert out["allowed"] == ["clue_r"]
    assert runner.collected_diffs == []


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
