# -*- coding: utf-8 -*-
"""
@File     :   test_opening.py
@Desc     :   Opening Agent 开场测试：前置校验（无静默降级）/ 契约提取 / scene_state 写入与回滚
             / Turn 0 三件套落库 / 幂等保护 / 演播失败零残留
@Note     :   FakeLLM 模拟工具闭环（search + get_pc_background -> present_opening 交卷）；
             FakeMemory 内存后端验证 seed 记忆直写；turn 0 固化标记防二次提炼
"""

from __future__ import annotations

import pytest

from src.agent.opening import (
    build_opening_runner,
    run_opening_narration,
    run_opening_setup,
)
from src.core.exceptions import NarratorError, OpeningError
from src.webui.trace_store import get_trace_store
from src.memory.fake import FakeMemory


def _seed_pc(storage, world_id, entity_id="pc_01", occupation="私家侦探"):
    """在世界内创建一名带职业与背景的调查员。"""
    storage.create_entity(
        world_id, entity_id, "PC", "费莉西蒂",
        occupation=occupation,
        background={"belief": "真正的力量", "significant_person": "失踪的马瑟斯先生"},
    )


def _opening_step(
    scene_tag="阿诺兹堡 - 调查员事务所 - 雨后下午",
    narrative="雨后的清晨，委托人叩响事务所的门，递上一张名片与一份书单。",
    memories=("道格拉斯·金博尔一年前失踪未留踪迹。", "失窃的只有五本旧书。"),
    scene_state=None,
):
    """构造 fake 响应：首轮返回检索类工具调用，回填后调 present_opening 交卷。

    scene_state 为 None 时 present_opening 不填该字段（用于验证报幕拆分兜底）。
    """

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            arguments = {
                "scene_tag": scene_tag,
                "opening_summary": "受托委托：委托人求查叔叔失踪与旧书失窃。",
                "narrative_directive": narrative,
                "seeded_memories": list(memories),
            }
            if scene_state is not None:  # 状态：仅在显式指定时携带，否则验证缺省兜底
                arguments["scene_state"] = scene_state
            return {
                "text": None,
                "tool_calls": [
                    {"id": "c_open", "name": "present_opening", "arguments": arguments}
                ],
            }
        return {
            "text": None,
            "tool_calls": [
                {"id": "c1", "name": "search_module", "arguments": {"query": "引言"}},
                {"id": "c2", "name": "get_pc_background", "arguments": {}},
            ],
        }

    return step


# ====================================================================
# Opening Agent 专属 runner
# ====================================================================


def test_opening_runner_exposes_three_tools(storage):
    """开场 runner 只暴露 3 工具：search / get_pc_background / present_opening。"""
    runner = build_opening_runner(storage)
    assert set(runner.names()) == {
        "search_module",
        "get_pc_background",
        "present_opening",
    }


# ====================================================================
# 前置校验（无静默降级）
# ====================================================================


async def test_opening_setup_no_module_raises(storage, world_id):
    """未绑定模组：抛 OpeningError 拦截开场。"""
    storage.update_world(world_id, module_name="")  # 状态：解绑模组
    with pytest.raises(OpeningError):
        await run_opening_setup(storage, world_id)


async def test_opening_setup_no_pc_raises(storage, world_id):
    """无有效 PC 角色卡：抛 OpeningError 拦截开场。"""
    with pytest.raises(OpeningError):
        await run_opening_setup(storage, world_id)


async def test_opening_setup_missing_world_raises(storage):
    """世界不存在：抛 OpeningError。"""
    with pytest.raises(OpeningError):
        await run_opening_setup(storage, "world_no_such")


# ====================================================================
# 开场决策契约提取
# ====================================================================


async def test_opening_setup_extracts_contract(storage, world_id, fake_llm):
    """present_opening 交卷：契约四要素（报幕/大纲/手记/前情记忆）完整提取。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step())
    setup = await run_opening_setup(storage, world_id, llm=fake_llm.call)
    assert setup.scene_tag == "阿诺兹堡 - 调查员事务所 - 雨后下午"
    assert "叩响事务所" in setup.narrative_directive
    assert setup.scene_state == {"location": "阿诺兹堡 - 调查员事务所", "time": "雨后下午"}
    assert setup.summary == "受托委托：委托人求查叔叔失踪与旧书失窃。"
    assert setup.seeded_memories == [
        "道格拉斯·金博尔一年前失踪未留踪迹。",
        "失窃的只有五本旧书。",
    ]
    assert setup.converged is True


async def test_opening_setup_normalizes_present_list(
    storage, world_id, fake_llm
):
    """present_opening 传入 present 字符串列表时归一化为顿号拼接字符串。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response(
        "smart",
        _opening_step(
            scene_state={
                "time": "雨后下午",
                "location": "事务所",
                "present": ["费莉西蒂", "乔纳森", " "],
            }
        ),
    )
    setup = await run_opening_setup(storage, world_id, llm=fake_llm.call)
    assert setup.scene_state["present"] == "费莉西蒂、乔纳森"
    assert setup.scene_state["time"] == "雨后下午"


async def test_opening_setup_filters_truncated_memories(storage, world_id, fake_llm):
    """seeded_memories 含截断半句（无结尾标点）时：过滤残缺，只保留完整句子入 RAG。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response(
        "smart",
        _opening_step(
            memories=(
                "费莉西蒂在伦敦贝克街附近经营一家名为",  # 半截话（截断，无结尾标点）
                "道格拉斯·金博尔一年前失踪未留踪迹。",    # 完整句
                "失窃的只有五本旧书",                      # 半截话（截断，无结尾标点）
            )
        ),
    )
    setup = await run_opening_setup(storage, world_id, llm=fake_llm.call)
    assert setup.seeded_memories == ["道格拉斯·金博尔一年前失踪未留踪迹。"]


# ====================================================================
# Turn 0 三件套落库
# ====================================================================


async def test_opening_narration_commits_turn0_three_part(storage, world_id, fake_llm):
    """开场演播三件套齐全：落 turn 0 + seed 记忆 + 标记已固化防二次提炼。"""
    _seed_pc(storage, world_id)
    mem = FakeMemory(storage=storage)
    fake_llm.set_response("smart", _opening_step())
    fake_llm.set_response(
        "standard",
        "【阿诺兹堡 - 调查员事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门……",
    )
    opened = await run_opening_narration(storage, world_id, memory=mem, llm=fake_llm.call)
    assert opened.narration
    # ① turn 0 落库：directive 手记 + scene_tag + assistant 叙事
    turn = storage.get_turn(world_id, 0)
    assert turn is not None
    cd = turn["context_data"]
    assert cd["directive"] and "叩响事务所" in cd["directive"]
    assert cd["scene_tag"] == "阿诺兹堡 - 调查员事务所 - 雨后下午"
    assert cd["assistant"] == opened.narration
    assert cd["prev_scene_state"] == {}
    assert cd["scene_state"] == opened.setup.scene_state
    assert storage.get_scene_state(world_id) == {
        "location": "阿诺兹堡 - 调查员事务所", "time": "雨后下午", "present": "",
    }
    # ② seed 记忆直写 RAG（内存后端桶内绑 turn 0）
    hits = await mem.search("道格拉斯", world_id)
    assert any("道格拉斯" in h.text for h in hits)
    # ③ 标记已固化：无未固化轮次，后台 Worker 不会对开场二次提炼
    assert storage.get_unsolidified_turns(world_id) == []


async def test_opening_narration_initializes_global_recap(storage, world_id, fake_llm):
    """正常开场且 opening_summary 非空：global_recap 初始化为 setup.summary。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step())
    fake_llm.set_response(
        "standard",
        "【阿诺兹堡 - 调查员事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门……",
    )
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)
    world = storage.get_world(world_id)
    assert world is not None
    assert world.get("global_recap") == opened.setup.summary


async def test_opening_narration_publishes_trace_event(storage, world_id, fake_llm):
    """开场演播发布 narration trace 事件（turn 0），供 WebUI SSE 与 export_dialogue 读取。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step())
    fake_llm.set_response(
        "standard",
        "【阿诺兹堡 - 调查员事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门……",
    )
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)
    # TraceStore 中 turn 0 应有一条 narration 事件，正文即开场白
    events = get_trace_store().load_turn(world_id, 0)
    nars = [e for e in events if e.event_type == "narration"]
    assert nars, "开场应发布 narration trace 事件"
    assert nars[0].turn_num == 0
    assert nars[0].data["narration"] == opened.narration


async def test_opening_narration_publishes_trace_event(storage, world_id, fake_llm):
    """开场演播发布 narration trace 事件（turn 0），供 WebUI SSE 与 export_dialogue 读取。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step())
    fake_llm.set_response(
        "standard",
        "【阿诺兹堡 - 调查员事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门……",
    )
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)
    # TraceStore 中 turn 0 应有一条 narration 事件，正文即开场白
    events = get_trace_store().load_turn(world_id, 0)
    nars = [e for e in events if e.event_type == "narration"]
    assert nars, "开场应发布 narration trace 事件"
    assert nars[0].turn_num == 0
    assert nars[0].data["narration"] == opened.narration


async def test_opening_narration_already_opened_raises(storage, world_id):
    """已开场（turn 0 存在）再初始化：幂等保护抛 OpeningError。"""
    _seed_pc(storage, world_id)
    storage.commit_turn(world_id, 0, state_diff={}, context_data={"directive": "已开场"})
    with pytest.raises(OpeningError):
        await run_opening_narration(storage, world_id)


# ====================================================================
# 演播失败：副作用后置，零残留可重试
# ====================================================================


class _BadNarrator:
    """演播必失败的假 Narrator，验证开场失败不残留半开场状态。"""

    async def narrate(self, directive, **kwargs):
        raise NarratorError("演播崩溃")


async def test_opening_narration_narrator_failure_no_side_effect(storage, world_id, fake_llm):
    """Narrator 演播失败：统一转 OpeningError，且未落 turn 0、未 seed 记忆。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step())
    with pytest.raises(OpeningError):
        await run_opening_narration(
            storage, world_id, narrator=_BadNarrator(), llm=fake_llm.call,
        )
    assert storage.get_turn(world_id, 0) is None
    assert storage.get_unsolidified_turns(world_id) == []


async def test_opening_narration_seed_failure_rolls_back_turn0(
    storage, world_id, fake_llm, monkeypatch
):
    """seed_events 抛错：转 OpeningError 并回滚 Turn 0，随后可干净重试。"""
    _seed_pc(storage, world_id)
    state = {"time": "雨后下午", "location": "事务所", "present": "委托人与调查员"}
    fake_llm.set_response("smart", _opening_step(scene_state=state))
    fake_llm.set_response(
        "standard",
        "【测试模组 - 事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门……",
    )
    memory = FakeMemory(storage=storage)

    async def _broken_seed(*args, **kwargs):
        raise RuntimeError("seed 崩溃")

    monkeypatch.setattr(memory, "seed_events", _broken_seed)
    with pytest.raises(OpeningError):
        await run_opening_narration(storage, world_id, memory=memory, llm=fake_llm.call)
    assert storage.get_turn(world_id, 0) is None
    assert storage.get_scene_state(world_id) == {}
    assert (storage.get_world(world_id) or {}).get("global_recap") == ""
    # 状态：落库失败回滚时不应产生幽灵 narration trace 事件
    assert [
        e for e in get_trace_store().load_turn(world_id, 0)
        if e.event_type == "narration"
    ] == []

    retried = await run_opening_narration(
        storage, world_id, memory=FakeMemory(storage=storage), llm=fake_llm.call,
    )
    assert retried.narration
    assert storage.get_turn(world_id, 0) is not None
    assert storage.get_scene_state(world_id) == {
        "time": "雨后下午", "location": "事务所", "present": "委托人与调查员",
    }


# ====================================================================
# 开场时空坐标（scene_state 写入、报幕兜底与回滚）
# ====================================================================


def test_present_opening_schema_uses_scene_state_not_scene_name():
    """present_opening schema 已移除旧 scene_name 建档字段，新增可选 scene_state。"""
    from src.agent.opening import PRESENT_OPENING_SCHEMA

    params = PRESENT_OPENING_SCHEMA["function"]["parameters"]
    props = params["properties"]
    assert "scene_state" in props
    assert "scene_name" not in props
    assert set(props["scene_state"]["properties"]) == {"time", "location", "present"}
    assert params["required"] == ["scene_tag", "narrative_directive", "seeded_memories"]


async def test_opening_persists_scene_state(storage, world_id, fake_llm):
    """present_opening 给出 scene_state 时：写入 world_state 并在 Turn 0 记 prev_scene_state。"""
    _seed_pc(storage, world_id)
    state = {"time": "雨后下午", "location": "事务所", "present": "委托人与调查员"}
    fake_llm.set_response("smart", _opening_step(scene_state=state))
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)

    assert opened.setup.scene_state == state
    assert storage.get_scene_state(world_id) == state
    turn = storage.get_turn(world_id, 0)
    assert turn["context_data"]["scene_state"] == state
    assert turn["context_data"]["prev_scene_state"] == {}
    assert storage.get_turn(world_id, 0) is not None


async def test_opening_scene_state_falls_back_to_scene_tag(storage, world_id, fake_llm):
    """present_opening 漏填 scene_state：从报幕拆分兜底，不抛错。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response(
        "smart",
        _opening_step(scene_tag="测试模组 - 事务所 - 雨后下午", scene_state=None),
    )
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)

    assert opened.setup.scene_state == {
        "time": "雨后下午", "location": "测试模组 - 事务所",
    }
    assert storage.get_scene_state(world_id) == {
        "time": "雨后下午", "location": "测试模组 - 事务所", "present": "",
    }
    assert storage.get_turn(world_id, 0) is not None


def test_opening_and_narrator_prompts_forbid_early_npc_infodump():
    """开场提示词禁止 NPC 在 Turn 0 提前吐露案情或抛选项菜单。"""
    from src.core.prompts import get_prompt

    opening_sys = get_prompt("opening.system")
    present_desc = get_prompt("opening.present_opening")
    narrator_sys = get_prompt("narrator.system")
    assert "严禁让 NPC 在开场" in opening_sys
    assert "严禁让 NPC 抛调查方向列表或选择题" in opening_sys
    assert "严禁把尚未开口的 NPC 案情细节" in opening_sys
    assert "严禁让 NPC 在开场自动吐露" in present_desc
    assert "严禁让 NPC 提前倾倒案情" in narrator_sys
