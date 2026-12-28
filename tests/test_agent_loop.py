# -*- coding: utf-8 -*-
"""
@File     :   test_agent_loop.py
@Desc     :   主 Agent Function Calling 闭环测试：schema 注入剥离、ToolRunner 分发与
             state_diff 收集、run_tool_loop 收敛/触顶/失败路径（全程 fake LLM 零网络）
@Note     :   工具清单含主 Agent 目录/切片/规则技能/检定工具 + present_directive 收尾
@Note     :   复用 conftest 的 storage/world_id/_tmp_modules/fake_llm 夹具；
             check_and_update_stats 走真实工具实现但注入固定随机源保证确定性
"""

from __future__ import annotations

import json
import random

import pytest

from src.agent import (
    ToolRunner,
    build_default_runner,
    build_main_agent_schemas,
    build_tool_schemas,
    run_tool_loop,
)
from src.agent.schemas import main_agent_tool_names, tool_names
from src.storage.diff import (
    apply_diffs_to_entity,
    empty_diff,
    merge_diff,
    record_inventory_change,
    record_numeric_change,
    record_tag_change,
)


class _SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


# ====================================================================
# 工具 schema 注册
# ====================================================================


def test_main_agent_schemas_includes_present_directive():
    """主 Agent 工具清单：main_agent_tool_names() + present_directive 收尾工具。"""
    schemas = build_main_agent_schemas()
    names = [s["function"]["name"] for s in schemas]
    assert names[-1] == "present_directive"
    # 对齐名字清单而非硬数字：日后增删工具不需连带改测试
    assert set(names) == set(main_agent_tool_names()) | {"present_directive"}
    assert "switch_scene" not in names
    assert "query_archivist" in names


def test_build_tool_schemas_matches_tool_names():
    schemas = build_tool_schemas()
    assert len(schemas) == len(tool_names())
    names = {s["function"]["name"] for s in schemas}
    assert names == set(tool_names())


def test_schema_strips_injected_keys():
    stats = next(
        s for s in build_tool_schemas()
        if s["function"]["name"] == "check_and_update_stats"
    )
    params = stats["function"]["parameters"]
    assert "world_id" not in params["properties"]
    assert "turn_num" not in params["properties"]
    assert "entity_id" in params["properties"]
    assert "world_id" not in params["required"]
    assert "entity_id" in params["required"]


def test_schema_each_function_shape():
    for s in build_tool_schemas():
        assert s["type"] == "function"
        fn = s["function"]
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert "properties" in fn["parameters"]


# ====================================================================
# ToolRunner 分发
# ====================================================================


def _seed_pc(storage, world_id):
    """在测试世界建一个 PC 实体，供 stats/tags 工具操作。"""
    storage.create_entity(
        world_id, "pc_01", "PC", "测试调查员",
        hp=10, hp_max=12, san=60, san_max=99,
        attributes_and_skills={"侦查": 60},
        tags=["清醒"],
    )


async def test_runner_registers_default_tools(storage):
    runner = build_default_runner(storage)
    assert set(runner.names()) == set(tool_names())


async def test_runner_unknown_tool_returns_error(storage, world_id):
    runner = build_default_runner(storage)
    out = await runner.execute("no_such_tool", {}, world_id=world_id, turn_num=1)
    assert out["ok"] is False
    assert "未知工具" in out["error"]


async def test_runner_search_module_hits(storage, world_id):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "search_module", {"query": "测试模组"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is True
    assert isinstance(out["hits"], list)


async def test_runner_query_memory_without_backend(storage, world_id):
    runner = build_default_runner(storage, memory=None)
    out = await runner.execute(
        "query_memory", {"queries": ["测试"]}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is False  # 未配置记忆后端，返回可读错误而非抛出


async def test_runner_stats_strips_diff(storage, world_id):
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage, rng=random.Random(42))
    runner.reset_diffs()
    runner.reset_checks()
    out = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "skill_or_attribute": "侦查", "difficulty": "regular"},
        world_id=world_id, turn_num=1,
    )
    assert out["ok"] is True
    assert out["summary"]
    assert "state_diff" not in out  # 状态：diff 已抽出，不回填模型
    assert len(runner.collected_diffs) == 1  # 空 diff 也收集（本轮无状态变更）
    # 状态：检定结果保留权威副本（回填模型供核对，副本供 Narrator 核对）
    assert "check" in out  # 模型仍可见检定结果
    assert len(runner.collected_checks) == 1
    check = runner.collected_checks[0]
    assert check["entity_id"] == "pc_01"  # 副本带实体标识
    assert isinstance(check["roll_value"], int)
    assert isinstance(check["threshold"], int)
    assert check["success_level"] in {"CRITICAL", "EXTREME", "HARD", "REGULAR", "FAILURE", "FUMBLE"}
    assert check["success_level_label"]
    assert isinstance(check["is_success"], bool)


async def test_runner_stats_secret_check_not_collected(storage, world_id):
    """暗骰：模型仍可见检定结果，但 secret=True 的检定不进权威区。"""
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage, rng=random.Random(7))
    runner.reset_checks()
    out = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "skill_or_attribute": "侦查", "secret": True},
        world_id=world_id, turn_num=1,
    )
    assert out["ok"] is True
    assert out["check"]["secret"] is True  # 模型仍看到骰值
    assert runner.collected_checks == []  # 权威区不收暗骰


async def test_runner_opposed_check_collects_both_sides_once(storage, world_id):
    """opposed_check 已挂载执行：双方检定各收一次，主 check 不重复入账。"""
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage, rng=random.Random(42))
    runner.reset_diffs()
    runner.reset_checks()
    out = await runner.execute(
        "opposed_check",
        {"attacker_id": "pc_01", "attacker_skill": "侦查", "defender_value": 50},
        world_id=world_id, turn_num=1,
    )
    assert out["ok"] is True
    assert out["summary"]
    assert "state_diff" not in out  # 对抗检定零副作用，diff 已抽出
    assert out["outcome"]["winner"] in {"a", "b", "tie", "none"}
    assert out["check"]["entity_id"] == "pc_01"  # 模型仍可见权威骰值
    # 状态：攻方（主 check）+ 守方（extra_checks）各入权威区一次，不重复
    assert len(runner.collected_checks) == 2
    # 主检定在前，追加检定在后
    assert [c["entity_id"] for c in runner.collected_checks] == ["pc_01", "NPC"]


async def test_runner_tags_collects_diff(storage, world_id):
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage)
    runner.reset_diffs()
    runner.reset_checks()
    out = await runner.execute(
        "manage_tags",
        {"entity_id": "pc_01", "add_tags": ["流血"], "remove_tags": ["清醒"]},
        world_id=world_id, turn_num=1,
    )
    assert out["ok"] is True
    assert "state_diff" not in out
    assert len(runner.collected_diffs) == 1
    assert "pc_01" in runner.collected_diffs[0]["tags"]
    assert runner.collected_checks == []  # 无检定工具不产生 check


async def test_same_turn_stats_overlay_hp_read_your_writes(storage, world_id):
    """同回合两次数值修改：后一次读到前序未提交的 HP 叠加视图。"""
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage, rng=random.Random(42))
    runner.reset_diffs()
    out1 = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "hp_change": 1},
        world_id=world_id, turn_num=1,
    )
    out2 = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "hp_change": -1},
        world_id=world_id, turn_num=1,
    )
    assert out1["stats_changed"]["hp"]["new"] == 11
    # 第二次调用读到叠加视图中的 hp=11，而非库内旧值 10
    assert out2["stats_changed"]["hp"]["old"] == 11
    assert out2["stats_changed"]["hp"]["new"] == 10
    merged = empty_diff()
    for diff in runner.collected_diffs:
        merge_diff(merged, diff)
    assert merged["numeric_changes"]["pc_01.hp"] == 0
    # 回合末仍未写库
    assert storage.get_entity(world_id, "pc_01")["hp"] == 10


async def test_same_turn_stats_overlay_mp_overflow(storage, world_id):
    """同回合先 mp_change=-16 再 mp_change=-4：叠加视图读到 mp=0，透支伤血。"""
    storage.create_entity(
        world_id, "pc_01", "PC", "测试调查员",
        hp=10, hp_max=20, mp=16, mp_max=20, san=60, san_max=99,
        attributes_and_skills={"侦查": 60}, tags=[],
    )
    runner = build_default_runner(storage, rng=random.Random(42))
    runner.reset_diffs()
    out1 = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "mp_change": -16},
        world_id=world_id, turn_num=1,
    )
    out2 = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "mp_change": -4},
        world_id=world_id, turn_num=1,
    )
    assert out1["stats_changed"]["mp"]["new"] == 0
    assert out2["stats_changed"]["mp"]["old"] == 0
    assert out2["stats_changed"]["hp"]["old"] == 10
    assert out2["stats_changed"]["hp"]["new"] == 6
    merged = empty_diff()
    for diff in runner.collected_diffs:
        merge_diff(merged, diff)
    assert merged["numeric_changes"]["pc_01.mp"] == -16
    assert merged["numeric_changes"]["pc_01.hp"] == -4
    fresh = storage.get_entity(world_id, "pc_01")
    assert fresh["mp"] == 16 and fresh["hp"] == 10


async def test_same_turn_sc_does_not_accumulate_day_start_twice(storage, world_id):
    """连续两次 SC 通过叠加视图读到 san_day_start 已初始化，不重复累加。"""
    storage.create_entity(
        world_id, "pc_01", "PC", "测试调查员",
        hp=10, hp_max=12, san=60, san_max=99,
        san_day_start=0, san_day_loss=0,
        attributes_and_skills={"侦查": 60}, tags=[],
    )
    runner = build_default_runner(storage, rng=_SeqRng([7, 0, 8, 0]))
    runner.reset_diffs()
    out1 = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "san_sc_expression": "0/1"},
        world_id=world_id, turn_num=1,
    )
    out2 = await runner.execute(
        "check_and_update_stats",
        {"entity_id": "pc_01", "san_sc_expression": "0/1"},
        world_id=world_id, turn_num=1,
    )
    assert out1["stats_changed"]["san"]["new"] == 59
    assert out2["stats_changed"]["san"]["old"] == 59
    assert out2["stats_changed"]["san"]["new"] == 58
    merged = empty_diff()
    for diff in runner.collected_diffs:
        merge_diff(merged, diff)
    assert merged["numeric_changes"]["pc_01.san_day_start"] == 60
    assert merged["numeric_changes"]["pc_01.san_day_loss"] == 2


def test_apply_diffs_to_entity_overlays_without_mutating_source():
    """内存叠加视图：数值支持上限钳位，标签/背包增删生效且不改原字典。"""
    entity = {
        "id": "pc_01", "hp": 10, "hp_max": 12, "mp": 5, "mp_max": 6,
        "san": 60, "san_max": 99, "san_day_start": 60, "san_day_loss": 0,
        "tags": ["清醒"],
        "inventory": [{"name": "手电筒", "quantity": 1}],
    }
    d1 = empty_diff()
    record_numeric_change(d1, "pc_01.hp", -3)
    record_numeric_change(d1, "pc_01.san_day_loss", 5)
    record_tag_change(d1, "pc_01", "流血")
    record_inventory_change(d1, "pc_01", {"name": "钥匙", "quantity": 1})
    d2 = empty_diff()
    record_numeric_change(d2, "pc_01.hp", -20)
    record_tag_change(d2, "pc_01", "清醒", removed=True)
    record_inventory_change(
        d2, "pc_01", {"name": "手电筒", "quantity": 1}, removed=True
    )

    view = apply_diffs_to_entity(entity, [d1, d2])
    assert view["hp"] == 0  # 钳位到 [0, hp_max]
    assert view["san_day_loss"] == 5
    assert view["tags"] == ["流血"]
    assert [i["name"] for i in view["inventory"]] == ["钥匙"]
    # 入参实体不得被修改
    assert entity["hp"] == 10
    assert entity["san_day_loss"] == 0
    assert entity["tags"] == ["清醒"]
    assert entity["inventory"] == [{"name": "手电筒", "quantity": 1}]

    empty_view = apply_diffs_to_entity(entity, [])
    assert empty_view["hp"] == 10
    assert empty_view is not entity
    assert empty_view["tags"] is not entity["tags"]


# ====================================================================
# Storylets 本地翻书与规则技能工具
# ====================================================================


def _seed_storylet_pool(storage, world_id):
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_window",
                "scope": "玛丽家",
                "title": "窗后身影",
                "when": "玩家在玛丽家外张望",
                "content": "窗帘后有个苍白身影一闪而过。",
                "repeatable": True,
            },
            {
                "id": "s_police",
                "scope": "镇上与警局",
                "title": "警局传闻",
                "when": "玩家去警局打听失踪案",
                "content": "值班警员神色躲闪，说卷宗被调走了。",
                "repeatable": True,
            },
            {
                "id": "s_retired",
                "scope": "玛丽家",
                "title": "旧卡片",
                "when": "已被撤下的触发条件",
                "content": "不应返回的旧正文。",
                "repeatable": False,
            },
        ],
    )
    storage.apply_storylet_patches(
        world_id, 0, [{"op": "retire", "id": "s_retired"}]
    )


async def test_runner_list_storylets_returns_metadata_only(storage, world_id):
    _seed_storylet_pool(storage, world_id)
    runner = build_default_runner(storage)
    out = await runner.execute(
        "list_storylets", {"scope": "玛丽家"}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is True
    assert out["count"] == 1
    card = out["cards"][0]
    assert card == {
        "id": "s_window",
        "scope": "玛丽家",
        "title": "窗后身影",
        "when": "玩家在玛丽家外张望",
        "repeatable": True,
    }
    assert "content" not in card
    queried = await runner.execute(
        "list_storylets", {"query": "失踪"}, world_id=world_id, turn_num=1
    )
    assert [c["id"] for c in queried["cards"]] == ["s_police"]


async def test_runner_open_storylet_active_only_and_dedup_records(storage, world_id):
    _seed_storylet_pool(storage, world_id)
    runner = build_default_runner(storage)
    runner.reset_opened_storylets()
    out = await runner.execute(
        "open_storylet",
        {"ids": ["s_window", "s_window", "s_police", "s_missing", "s_retired"]},
        world_id=world_id,
        turn_num=1,
    )
    assert out["ok"] is True
    assert [c["id"] for c in out["cards"]] == ["s_window", "s_police"]
    assert out["cards"][0]["content"] == "窗帘后有个苍白身影一闪而过。"
    assert out["cards"][0]["scope"] == "玛丽家"
    assert out["missing_ids"] == ["s_missing", "s_retired"]
    assert [c["id"] for c in runner.opened_storylets] == ["s_window", "s_police"]

    # 状态：重复翻开同一卡片不重复登记本轮实际翻开集合
    again = await runner.execute(
        "open_storylet",
        {"ids": ["s_police", "s_window"]},
        world_id=world_id,
        turn_num=1,
    )
    assert again["ok"] is True
    assert [c["id"] for c in runner.opened_storylets] == ["s_window", "s_police"]
    runner.reset_opened_storylets()
    assert runner.opened_storylets == []


async def test_runner_open_storylet_truncates_to_five_and_rejects_empty(storage, world_id):
    _seed_storylet_pool(storage, world_id)
    storage.seed_storylets(
        world_id,
        [
            {
                "id": f"s_extra_{i}",
                "scope": "镇上与警局",
                "title": f"额外{i}",
                "when": f"触发{i}",
                "content": f"正文{i}",
                "repeatable": True,
            }
            for i in range(4)
        ],
    )
    runner = build_default_runner(storage)
    ids = ["s_window", "s_police", "s_extra_0", "s_extra_1", "s_extra_2", "s_extra_3"]
    out = await runner.execute(
        "open_storylet", {"ids": ids}, world_id=world_id, turn_num=1
    )
    assert out["ok"] is True
    assert [c["id"] for c in out["cards"]] == ids[:5]
    assert out["missing_ids"] == []
    empty = await runner.execute(
        "open_storylet", {"ids": []}, world_id=world_id, turn_num=1
    )
    assert empty["ok"] is False


async def test_runner_read_rule_skill_ok_and_available_ids(storage, world_id):
    runner = build_default_runner(storage)
    out = await runner.execute(
        "read_rule_skill", {"skill_id": "checks_and_push"},
        world_id=world_id, turn_num=1,
    )
    assert out["ok"] is True
    assert out["id"] == "checks_and_push"
    assert out["title"] and out["when"]
    assert "检定" in out["content"]
    bad = await runner.execute(
        "read_rule_skill", {"skill_id": "../checks_and_push"},
        world_id=world_id, turn_num=1,
    )
    assert bad["ok"] is False
    assert "checks_and_push" in bad["available_ids"]
    assert len(bad["available_ids"]) == 6


def test_search_tools_include_catalog_but_not_targeted_reads():
    from src.agent.loop import _SEARCH_TOOLS

    assert "list_storylets" in _SEARCH_TOOLS
    assert "query_archivist" in _SEARCH_TOOLS
    assert "open_storylet" not in _SEARCH_TOOLS
    assert "read_rule_skill" not in _SEARCH_TOOLS


async def test_tool_loop_storylets_and_rule_skill_closed_loop(
    storage, world_id, fake_llm
):
    _seed_storylet_pool(storage, world_id)
    runner = build_default_runner(storage)
    runner.reset_opened_storylets()
    tools = build_main_agent_schemas()

    def step(messages):
        tool_count = sum(1 for m in messages if m.get("role") == "tool")
        if tool_count == 0:
            return {"text": None, "tool_calls": [
                {"id": "c1", "name": "list_storylets", "arguments": {"scope": "玛丽家"}},
            ]}
        if tool_count == 1:
            return {"text": None, "tool_calls": [
                {"id": "c2", "name": "open_storylet", "arguments": {"ids": ["s_window"]}},
            ]}
        if tool_count == 2:
            return {"text": None, "tool_calls": [
                {"id": "c3", "name": "read_rule_skill",
                 "arguments": {"skill_id": "checks_and_push"}},
            ]}
        return "收敛：已掌握窗后身影与检定规则。"

    fake_llm.set_response("smart", step)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "我张望玛丽家的窗户"}],
        tools, runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    assert [c["name"] for c in result.tool_calls] == [
        "list_storylets", "open_storylet", "read_rule_skill",
    ]
    assert all(c["output"]["ok"] is True for c in result.tool_calls)
    assert [c["id"] for c in runner.opened_storylets] == ["s_window"]
    from src.webui import trace_store as ts

    trace_file = ts._turn_path(ts.TRACE_DIR, world_id, 1)
    events = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    opened_events = [
        e for e in events if e["event_type"] == "storylets_opened"
    ]
    assert opened_events and opened_events[0]["data"]["opened_ids"] == ["s_window"]


# ====================================================================
# run_tool_loop 闭环
# ====================================================================


def _fake_llm_step(tool_payloads, final_text="收敛：检定成功，剧情推进。"):
    """构造 fake 响应函数：首轮返回 tool_calls，回填后收敛为文本。"""

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return final_text
        return {"text": None, "tool_calls": list(tool_payloads)}

    return step


async def test_tool_loop_converges_with_two_tools(storage, world_id, fake_llm):
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage)
    tools = build_tool_schemas()
    fake_llm.set_response(
        "smart",
        _fake_llm_step(
            [
                {"id": "call_1", "name": "manage_tags",
                 "arguments": {"entity_id": "pc_01", "add_tags": ["流血"]}},
                {"id": "call_2", "name": "check_and_update_stats",
                 "arguments": {"entity_id": "pc_01", "hp_change": -3}},
            ]
        ),
    )
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "调查员搜索房间"}],
        tools, runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    assert result.iterations == 2  # 首轮工具 + 回填后收敛
    assert len(result.tool_calls) == 2
    assert result.tool_calls[0]["name"] == "manage_tags"
    assert result.final.is_ok
    assert result.final.text == "收敛：检定成功，剧情推进。"
    # 两个工具各产出一个 diff（manage_tags 真实增删 + stats hp 变更）
    assert len(runner.collected_diffs) == 2
    assert runner.collected_diffs[1]["numeric_changes"]["pc_01.hp"] == -3
    # hp 变更无检定段 → 无检定结果副本
    assert runner.collected_checks == []


async def test_tool_loop_injects_world_and_turn(world_id, fake_llm):
    # 用自定义 runner 捕获注入参数，验证 world_id/turn_num 确实传给工具
    runner = ToolRunner()
    seen = {}

    def spy(**kwargs):
        seen.update(kwargs)
        return {"ok": True, "echo": kwargs}

    runner.register("spy", spy)
    fake_llm.set_response(
        "smart", _fake_llm_step([{"id": "c", "name": "spy", "arguments": {"x": 1}}])
    )
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "hi"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=7,
    )
    assert result.converged is True
    assert seen.get("world_id") == world_id
    assert seen.get("turn_num") == 7
    assert seen.get("x") == 1


async def test_tool_loop_hits_max_iterations(storage, world_id, fake_llm):
    runner = build_default_runner(storage)
    tools = build_tool_schemas()

    def always_tool(messages):
        return {"text": None, "tool_calls": [
            {"id": "c", "name": "manage_tags",
             "arguments": {"entity_id": "ghost", "add_tags": ["x"]}},
        ]}

    fake_llm.set_response("smart", always_tool)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "hi"}],
        tools, runner, world_id=world_id, turn_num=1, max_iterations=3,
    )
    assert result.converged is False
    assert result.iterations == 3
    assert not result.final.is_ok
    assert "未收敛" in result.final.error
    # 幽灵实体触发 EntityNotFoundError，但以错误镜像回填不中断循环
    assert result.tool_calls[-1]["output"]["ok"] is False


async def test_tool_loop_unknown_tool_then_converges(storage, world_id, fake_llm):
    runner = build_default_runner(storage)
    tools = build_tool_schemas()
    fake_llm.set_response(
        "smart",
        _fake_llm_step([{"id": "c", "name": "no_such_tool", "arguments": {}}]),
    )
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "hi"}],
        tools, runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    assert result.tool_calls[0]["output"] == {"ok": False, "error": "未知工具: no_such_tool"}


async def test_tool_loop_llm_failure_returns_early(world_id, fake_llm):
    runner = build_default_runner(None)
    tools = build_tool_schemas()
    fake_llm.set_response("smart", RuntimeError("boom"))
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "hi"}],
        tools, runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is False
    assert result.iterations == 1
    assert not result.final.is_ok
    assert "boom" in result.final.error


async def test_tool_loop_injects_converge_hint_after_many_searches(world_id, fake_llm):
    """检索类工具反复调用超阈值后，收敛提示并入首条 system 引导模型收尾。"""
    runner = ToolRunner()
    runner.register("search_module", lambda **kw: {"ok": True, "echo": kw})
    tools = build_tool_schemas()

    def always_search(messages):
        return {"text": None, "tool_calls": [
            {"id": "c", "name": "search_module", "arguments": {"query": "x"}}]}

    fake_llm.set_response("smart", always_search)
    result = await run_tool_loop(
        fake_llm.call, "smart",
        [{"role": "system", "content": "你是守秘人"}, {"role": "user", "content": "hi"}],
        tools, runner, world_id=world_id, turn_num=1,
        max_iterations=6, hint_after=2,
    )
    assert result.converged is False
    # 提示并入首条 system；不得在 tool 消息后新增独立 system（避免模型误读复读）
    assert "present_directive" in result.final.messages[0]["content"]
    assert not any(
        i > 0 and m.get("role") == "system"
        for i, m in enumerate(result.final.messages)
    )


async def test_tool_loop_stop_tool_converges_and_extracts(storage, world_id, fake_llm):
    """stop_tool_name 命中即交卷：收尾工具不执行、不回填，参数写入 stop_call。"""
    _seed_pc(storage, world_id)
    runner = build_default_runner(storage)
    tools = build_main_agent_schemas()

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [
                {"id": "c2", "name": "present_directive",
                 "arguments": {"narrative_directive": "### 规则裁决\n- 侦查成功"}}]}
        return {"text": None, "tool_calls": [
            {"id": "c1", "name": "manage_tags",
             "arguments": {"entity_id": "pc_01", "add_tags": ["流血"]}}]}

    fake_llm.set_response("smart", step)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "搜索房间"}],
        tools, runner, world_id=world_id, turn_num=1,
        stop_tool_name="present_directive",
    )
    assert result.converged is True
    assert result.stop_call is not None
    assert result.stop_call["name"] == "present_directive"
    assert result.stop_call["arguments"]["narrative_directive"] == "### 规则裁决\n- 侦查成功"
    # 只执行了首轮 manage_tags，收尾工具不执行
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["name"] == "manage_tags"


async def test_tool_loop_keeps_thought_in_backfill(world_id, fake_llm):
    """ReAct 思考流：模型在 tool_calls 时输出的 content 思考正文须回填进下一轮上下文。"""
    runner = ToolRunner()
    runner.register("spy", lambda **kw: {"ok": True})

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return "收敛：检定成功，剧情推进。"
        return {"text": "接触面判定：这扇铁门表面能反馈什么", "tool_calls": [
            {"id": "c", "name": "spy", "arguments": {}}]}

    fake_llm.set_response("smart", step)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "观察铁门"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    # 首轮回填的 assistant 消息须保留当步思考正文，供下一轮延续推演
    backfill = [m for m in result.final.messages if m["role"] == "assistant"]
    assert len(backfill) == 1
    assert backfill[0].get("content") == "接触面判定：这扇铁门表面能反馈什么"


async def test_tool_loop_backfills_reasoning_content(world_id, fake_llm):
    """DeepSeek 官方推理模式兼容：模型 tool_calls 轮返回 reasoning_content 时，
    回填的 assistant 消息须原样携带该字段——官方 API 多轮回传缺失即拒绝请求。"""
    runner = ToolRunner()
    runner.register("spy", lambda **kw: {"ok": True})

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return "收敛：检定成功，剧情推进。"
        return {"text": "表层思考", "reasoning_content": "深层思考：分析铁门结构",
                "tool_calls": [{"id": "c", "name": "spy", "arguments": {}}]}

    fake_llm.set_response("smart", step)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "观察铁门"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    # 回填的 assistant 消息须带当步 reasoning_content（非空才写，非推理模型零侵入）
    backfill = [m for m in result.final.messages if m["role"] == "assistant"]
    assert len(backfill) == 1
    assert backfill[0].get("reasoning_content") == "深层思考：分析铁门结构"


async def test_tool_loop_omits_reasoning_when_absent(world_id, fake_llm):
    """非推理模型不返回 reasoning_content 时，回填消息不得凭空造该键。"""
    runner = ToolRunner()
    runner.register("spy", lambda **kw: {"ok": True})

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return "收敛。"
        return {"text": "表层思考", "tool_calls": [{"id": "c", "name": "spy", "arguments": {}}]}

    fake_llm.set_response("smart", step)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "观察铁门"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    backfill = [m for m in result.final.messages if m["role"] == "assistant"]
    assert len(backfill) == 1
    assert "reasoning_content" not in backfill[0]


async def test_tool_loop_thought_persisted_to_trace(world_id, fake_llm):
    """显式思考计入 Trace：llm_response 记录当步思考正文，
    后续 llm_request 回填消息含上一步思考正文（ReAct 思考流全链路可复盘）。"""
    from src.webui import trace_store as ts

    runner = ToolRunner()
    runner.register("spy", lambda **kw: {"ok": True})
    # 前两轮带思考正文发起工具调用，第三轮纯文本收敛
    thoughts = iter(["思考1：接触面判定", "思考2：信息已足"])

    def step(messages):
        try:
            text = next(thoughts)
        except StopIteration:
            return "收敛：剧情推进。"
        return {"text": text, "tool_calls": [{"id": "c", "name": "spy", "arguments": {}}]}

    fake_llm.set_response("smart", step)
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "观察铁门"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=1,
    )
    assert result.converged is True
    assert result.iterations == 3
    # 读落盘的 turn-000001.jsonl，验证思考正文进入 Trace 全链路
    trace_file = ts._turn_path(ts.TRACE_DIR, world_id, 1)
    events = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # 响应侧：每条 llm_response 完整记录当步思考正文
    resp_contents = [
        e["data"].get("content") for e in events if e["event_type"] == "llm_response"
    ]
    assert resp_contents[:2] == ["思考1：接触面判定", "思考2：信息已足"]
    assert resp_contents[-1] == "收敛：剧情推进。"
    # 回填侧：第二/三轮 llm_request 的消息里含前一轮回填的思考正文
    reqs = [e for e in events if e["event_type"] == "llm_request"]
    assert len(reqs) == 3
    assert any(
        m.get("role") == "assistant" and m.get("content") == "思考1：接触面判定"
        for m in reqs[1]["data"]["messages"]
    )
    assert any(
        m.get("role") == "assistant" and m.get("content") == "思考2：信息已足"
        for m in reqs[2]["data"]["messages"]
    )


async def test_tool_loop_trace_carries_agent_duration_and_usage(world_id, fake_llm):
    """闭环 trace：llm_request / llm_response 带 agent、duration_ms 与 usage。"""
    from src.llm.client import LLMResult
    from src.webui import trace_store as ts

    runner = ToolRunner()
    runner.register("spy", lambda **kw: {"ok": True})
    fake_llm.set_response(
        "smart",
        LLMResult(
            text="收敛：剧情推进。", tier="smart", model_name="fake-smart",
            messages=[], duration_ms=37,
            usage={
                "prompt_tokens": 8, "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 2},
            },
        ),
    )
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "观察铁门"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=1,
        agent="director",
    )
    assert result.converged is True
    trace_file = ts._turn_path(ts.TRACE_DIR, world_id, 1)
    events = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    req = next(e for e in events if e["event_type"] == "llm_request")
    resp = next(e for e in events if e["event_type"] == "llm_response")
    assert req["agent"] == "director"
    assert resp["agent"] == "director"
    assert resp["data"]["model"] == "fake-smart"
    assert resp["data"]["duration_ms"] == 37
    assert resp["data"]["usage"]["prompt_tokens_details"]["cached_tokens"] == 2


async def test_tool_loop_trace_agent_covers_tool_and_converge_events(
    storage, world_id, fake_llm
):
    """自定义 agent 名同时落到工具调用/结果与收敛事件，供前端按 Agent 归类。"""
    from src.webui import trace_store as ts

    _seed_pc(storage, world_id)
    runner = build_default_runner(storage)
    fake_llm.set_response(
        "smart",
        _fake_llm_step([
            {"id": "call_1", "name": "manage_tags",
             "arguments": {"entity_id": "pc_01", "add_tags": ["流血"]}},
        ]),
    )
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "调查员检查伤口"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=1,
        agent="combat",
    )
    assert result.converged is True
    trace_file = ts._turn_path(ts.TRACE_DIR, world_id, 1)
    events = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for etype in ("llm_request", "llm_response", "tool_call", "tool_result", "converge"):
        matched = [e for e in events if e["event_type"] == etype]
        assert matched and all(e["agent"] == "combat" for e in matched), etype
    responses = [e for e in events if e["event_type"] == "llm_response"]
    assert all(e["data"]["duration_ms"] >= 0 for e in responses)


async def test_tool_loop_strict_tool_handler_ignores_agent_inject(world_id, fake_llm):
    """回归：agent 仅用于 trace 归属，不得注入工具参数——严格签名工具须正常执行。"""
    from src.webui import trace_store as ts

    runner = ToolRunner()

    def strict_tool(x, world_id, turn_num):
        return {"ok": True, "echo": {"x": x, "world_id": world_id, "turn_num": turn_num}}

    runner.register("strict_tool", strict_tool)
    fake_llm.set_response(
        "smart",
        _fake_llm_step([{"id": "c1", "name": "strict_tool", "arguments": {"x": 1}}]),
    )
    result = await run_tool_loop(
        fake_llm.call, "smart", [{"role": "user", "content": "hi"}],
        build_tool_schemas(), runner, world_id=world_id, turn_num=3,
        agent="director",
    )
    assert result.converged is True
    out = result.tool_calls[0]["output"]
    assert out["ok"] is True
    assert out["echo"] == {"x": 1, "world_id": world_id, "turn_num": 3}
    trace_file = ts._turn_path(ts.TRACE_DIR, world_id, 3)
    events = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for etype in ("tool_call", "tool_result"):
        matched = [e for e in events if e["event_type"] == etype]
        assert matched and all(e["agent"] == "director" for e in matched), etype
