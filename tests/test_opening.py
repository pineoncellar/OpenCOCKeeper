# -*- coding: utf-8 -*-
"""
@File     :   test_opening.py
@Desc     :   Opening Agent 开场测试：前置校验（无静默降级）/ 契约提取 / Turn 0 三件套落库
             / 幂等保护 / 演播失败零残留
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


def _scene_build_json(scene_name: str) -> str:
    """档案官建档输出（JSON），供 fake 在收到建档请求时返回。"""
    import json

    return json.dumps(
        {
            "scene_name": scene_name,
            "arrival_snapshot": "事务所所在的街角雨后泛着水光",
            "base_note": "# 场景手记：事务所\n### 1. 场景风貌与公开陈设\n- 环境基调：雨后的潮气",
            "clues": [],
        },
        ensure_ascii=False,
    )


def _opening_step(
    scene_tag="阿诺兹堡 - 调查员事务所 - 雨后下午",
    narrative="雨后的清晨，委托人叩响事务所的门，递上一张名片与一份书单。",
    memories=("道格拉斯·金博尔一年前失踪未留踪迹。", "失窃的只有五本旧书。"),
    scene_name=None,
):
    """构造 fake 响应：首轮返回检索类工具调用，回填后调 present_opening 交卷。

    scene_name 为 None 时 present_opening 不填该字段（用于验证降级取报幕首段）；
    若收到档案官建档请求（system 含「档案官」），返回建档 JSON。
    """

    def step(messages):
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        if "档案官" in system:
            return _scene_build_json(scene_name or "测试模组")
        if any(m["role"] == "tool" for m in messages):
            arguments = {
                "scene_tag": scene_tag,
                "opening_summary": "受托委托：委托人求查叔叔失踪与旧书失窃。",
                "narrative_directive": narrative,
                "seeded_memories": list(memories),
            }
            if scene_name is not None:  # 状态：仅在显式指定时携带，否则验证缺省降级
                arguments["scene_name"] = scene_name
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
    assert setup.summary == "受托委托：委托人求查叔叔失踪与旧书失窃。"
    assert setup.seeded_memories == [
        "道格拉斯·金博尔一年前失踪未留踪迹。",
        "失窃的只有五本旧书。",
    ]
    assert setup.converged is True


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
    fake_llm.set_response("smart", _opening_step(scene_name="测试模组"))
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
    assert (storage.get_world(world_id) or {}).get("global_recap") == ""

    retried = await run_opening_narration(
        storage, world_id, memory=FakeMemory(storage=storage), llm=fake_llm.call,
    )
    assert retried.narration
    assert storage.get_turn(world_id, 0) is not None


# ====================================================================
# 开局建档（设计稿第十一节裁决 2：开场即建档）
# ====================================================================


async def test_opening_builds_scene_note(storage, world_id, fake_llm):
    """present_opening 给出 scene_name 时：落一份手记并切活跃场景指针。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step(scene_name="测试模组"))
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)

    assert opened.setup.scene_name == "测试模组"
    notes = storage.list_scene_notes(world_id)
    assert len(notes) == 1
    assert notes[0]["scene_name"] == "测试模组"
    assert notes[0]["arrival_snapshot"]  # 入口快照就位
    assert storage.get_active_scene_key(world_id) == notes[0]["scene_key"]
    assert storage.get_turn(world_id, 0) is not None  # 三件套照常落库


async def test_opening_scene_note_without_explicit_llm(storage, world_id, fake_llm, monkeypatch):
    """不传 llm 时动态解析 src.llm.call_llm：开场建档不跳过，手记落库并切换活跃场景。"""
    _seed_pc(storage, world_id)
    monkeypatch.setattr("src.llm.call_llm", fake_llm.call)
    fake_llm.set_response("smart", _opening_step(scene_name="测试模组"))
    fake_llm.set_response(
        "standard",
        "【测试模组 - 事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门……",
    )
    opened = await run_opening_narration(storage, world_id)

    assert opened.setup.scene_name == "测试模组"
    notes = storage.list_scene_notes(world_id)
    assert len(notes) == 1
    assert notes[0]["scene_name"] == "测试模组"
    assert notes[0]["base_note"]
    assert notes[0]["arrival_snapshot"]
    assert storage.get_active_scene_key(world_id) == notes[0]["scene_key"]


async def test_opening_scene_name_falls_back_to_scene_tag(storage, world_id, fake_llm):
    """present_opening 漏填 scene_name：降级取报幕首段，不抛错。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response(
        "smart",
        _opening_step(scene_tag="测试模组 - 事务所 - 雨后下午", scene_name=None),
    )
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)

    assert opened.setup.scene_name == "测试模组"
    assert storage.get_active_scene_key(world_id)  # 用降级名建档成功
    assert storage.list_scene_notes(world_id)[0]["scene_name"] == "测试模组"


async def test_opening_scene_build_failure_degrades(storage, world_id, fake_llm):
    """建档失败（模组检索为空）不阻断开场：Turn 0 照常落库，装配走占位兜底。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _opening_step(scene_name="北极考察站"))
    opened = await run_opening_narration(storage, world_id, llm=fake_llm.call)

    assert opened.narration
    assert storage.get_turn(world_id, 0) is not None
    assert storage.list_scene_notes(world_id) == []
    assert storage.get_active_scene_key(world_id) == ""
