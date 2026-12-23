# -*- coding: utf-8 -*-
"""
@File     :   test_storylets_runtime.py
@Desc     :   步骤 3 运行时测试：回合前轻量路由、L4 注入、回合后异步局部结算、
              周期全局维护与回档还原，全部走 FakeLLM 零网络
@Note     :   空池零 LLM 快路径与异常优雅降级是全局红线；测试用 conftest 独立临时库
              与 900 段 world_id，不触碰真实数据目录
"""

from __future__ import annotations

import asyncio
import json

import pytest

from src.agent.assembler import assemble
from src.agent.director import Director
from src.agent.narrator import Narrator
from src.agent.pipeline import run_narrated_turn
from src.agent import storylets as storylets_module
from src.agent.storylets import (
    _PENDING_SETTLE,
    maintain_storylets,
    route_storylets,
    schedule_storylet_settlement,
    settle_storylets,
    wait_pending_settlement,
)
from src.core.config import get_settings
from src.core.prompts import get_prompt
from src.llm.fake import FakeLLM
from src.memory import ConsolidationWorker, FakeMemory, rollback_world
from src.webui.trace_store import get_trace_store

SAMPLE_CARDS = [
    {
        "id": "s_visit",
        "title": "拜访事务所",
        "when": "玩家决定前往事务所调查",
        "content": "事务所门廊的铜牌已经发绿。",
        "repeatable": False,
    },
    {
        "id": "s_rumor",
        "title": "街头传闻",
        "when": "玩家在酒馆打听消息",
        "content": "酒保压低声音说起码头失踪案。",
        "repeatable": True,
    },
    {
        "id": "s_ledger",
        "title": "潮湿账簿",
        "when": "玩家翻查旧账簿",
        "content": "账簿夹层滑出一页记着失踪者姓名的收据。",
        "repeatable": False,
    },
]


def _seed(storage, world_id, cards=None):
    storage.seed_storylets(world_id, cards or SAMPLE_CARDS, turn_num=0)


def _seed_turn(storage, world_id, turn_num=1, action="调查员推门进入事务所"):
    storage.append_turn(
        world_id,
        turn_num=turn_num,
        context_data={"user": action, "assistant": "门廊里弥漫着潮湿的灰尘气息。"},
        state_diff={},
    )


def _event_types(world_id, turn_num):
    return [
        e.event_type for e in get_trace_store().load_turn(world_id, turn_num)
    ]


# ====================================================================
# 配置与提示词
# ====================================================================


def test_storylets_prompts_present_and_formattable():
    router_system = get_prompt("storylets.router_system")
    router_user = get_prompt(
        "storylets.router_user",
        scene="事务所", flags="阶段=调查", action="搜查书架", cards="- [s_a] 标题｜when: 触发",
    )
    settle_system = get_prompt("storylets.settle_system")
    settle_user = get_prompt(
        "storylets.settle_user", cards="- [s_a] 标题", directive="检定失败", state_diff="{}",
    )
    maintain_system = get_prompt("storylets.maintain_system")
    maintain_user = get_prompt(
        "storylets.maintain_user",
        recap="调查刚刚开始", recent="玩家：搜查房间", cards="（无）", max_add=3,
    )
    assert "matched_ids" in router_system and "最多命中 3" in router_system
    assert "搜查书架" in router_user and "s_a" in router_user
    assert "patches" in settle_system and "consume" in settle_system
    assert "检定失败" in settle_user
    assert "patches" in maintain_system and "add" in maintain_system
    assert "单次新增上限：3" in maintain_user


# ====================================================================
# 回合前轻量路由
# ====================================================================


async def test_route_empty_pool_zero_llm(storage, world_id, fake_llm):
    result = await route_storylets(
        storage, world_id, "调查员环视四周", llm=fake_llm.call,
    )
    assert result == []
    assert fake_llm.calls == []


async def test_route_filters_unknown_dedupes_truncates_and_publishes(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    extra = [
        {
            "id": f"s_extra_{i}",
            "title": f"额外切片{i}",
            "when": "玩家触发额外行动",
            "content": "额外内容",
            "repeatable": True,
        }
        for i in range(3)
    ]
    storage.seed_storylets(world_id, extra, turn_num=0)
    storage.update_world(world_id, active_scene_key="")
    fake_llm.set_response(
        "fast",
        json.dumps(
            {
                "matched_ids": [
                    "s_unknown",
                    "s_rumor",
                    "s_rumor",
                    "s_visit",
                    "s_ledger",
                    "s_extra_0",
                ]
            },
            ensure_ascii=False,
        ),
    )
    matched = await route_storylets(
        storage, world_id, "我向酒保打听码头的传闻",
        llm=fake_llm.call, turn_num=1,
    )
    assert [c["id"] for c in matched] == ["s_rumor", "s_visit", "s_ledger"]
    assert fake_llm.calls[-1]["tier"] == "fast"
    assert fake_llm.calls[-1]["kwargs"]["temperature"] == 0.1
    user_prompt = fake_llm.calls[-1]["messages"][-1]["content"]
    assert "我向酒保打听码头的传闻" in user_prompt
    assert "s_visit" in user_prompt and "玩家决定前往事务所调查" in user_prompt
    events = [
        e for e in get_trace_store().load_turn(world_id, 1)
        if e.event_type == "storylets_routed"
    ]
    assert events, "路由成功应发布 storylets_routed 事件"
    assert events[0].agent == "archivist"
    assert events[0].data["matched_ids"] == ["s_rumor", "s_visit", "s_ledger"]
    assert events[0].data["scanned_count"] == 6
    assert events[0].data["duration_ms"] >= 0


async def test_route_llm_failure_and_bad_json_degrade(storage, world_id, fake_llm):
    _seed(storage, world_id)
    fake_llm.set_response("fast", RuntimeError("router down"))
    assert await route_storylets(
        storage, world_id, "搜查", llm=fake_llm.call, turn_num=1,
    ) == []

    fake_llm.set_response("fast", "这不是 JSON")
    assert await route_storylets(
        storage, world_id, "搜查", llm=fake_llm.call, turn_num=1,
    ) == []

    async def raising_llm(tier, messages, **kwargs):
        raise RuntimeError("unexpected")

    assert await route_storylets(
        storage, world_id, "搜查", llm=raising_llm, turn_num=1,
    ) == []


# ====================================================================
# L4 注入与 Director 集成
# ====================================================================


def test_assemble_injects_matched_storylets_in_l4_only(storage, world_id):
    storage.update_world(world_id, global_recap="调查员抵达阿卡姆。")
    storage.upsert_scene_note(
        world_id,
        "scene_0001",
        scene_name="玛丽家",
        base_note="双层木构旧宅，窗帘紧闭。",
        clues=[],
        arrival_snapshot="旧宅",
    )
    storage.set_active_scene_key(world_id, "scene_0001")
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1, action="搜查书架")
    matched = [
        {
            "id": "s_rumor",
            "title": "街头传闻",
            "when_cond": "玩家在酒馆打听消息",
            "content": "酒保压低声音说起码头失踪案。",
            "repeatable": True,
        }
    ]
    bundle = assemble(
        storage, world_id, action="我再去码头看看", matched_storylets=matched,
    )
    assert bundle.storylet_ids == ["s_rumor"]
    assert "【本轮触发切片】" in bundle.snapshot
    assert "【本轮触发切片】" not in bundle.recent
    assert "酒保压低声音说起码头失踪案。" in bundle.prompt
    assert (
        bundle.prompt.index("【场景手记：玛丽家】")
        < bundle.prompt.index("【本轮触发切片】")
        < bundle.prompt.index("第 1 轮 玩家：搜查书架")
    )
    # 原有 L1-L3 结构不受影响
    assert "【全局故事大纲】" in bundle.prompt
    assert "【前情提要】" in bundle.prompt
    assert "【调查员状态】" in bundle.prompt
    assert bundle.token_budget["total"] == sum(
        bundle.token_budget[k]
        for k in ("l1_static", "l2_blueprint", "l3_memory", "l4_tail")
    )

    empty = assemble(storage, world_id, action="继续观察")
    assert "【本轮触发切片】" not in empty.prompt
    assert empty.storylet_ids == []


async def test_director_routes_and_injects_storylets(storage, world_id, fake_llm):
    _seed(storage, world_id)
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂", hp=10, hp_max=12, san=58, san_max=70,
    )
    storage.update_world(world_id, player_ids=["pc_01"])

    def fast(messages):
        system = messages[0]["content"]
        if "路由器" in system:
            return json.dumps({"matched_ids": ["s_visit"]}, ensure_ascii=False)
        return json.dumps({"patches": []}, ensure_ascii=False)

    def smart(messages):
        if any(m["role"] == "tool" for m in messages):
            return {
                "text": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "present_directive",
                        "arguments": {"narrative_directive": "### 规则裁决\n- 无"},
                    }
                ],
            }
        return {
            "text": None,
            "tool_calls": [
                {
                    "id": "c0",
                    "name": "manage_tags",
                    "arguments": {"entity_id": "pc_01", "add_tags": ["专注"]},
                }
            ],
        }

    fake_llm.set_response("fast", fast)
    fake_llm.set_response("smart", smart)
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "我决定前往事务所拜访")
    assert [c["id"] for c in directive.matched_storylets] == ["s_visit"]
    routed = [
        c for c in fake_llm.calls
        if c["tier"] == "fast" and "路由器" in c["messages"][0]["content"]
    ]
    assert len(routed) == 1
    main_prompt = next(
        "\n".join(str(m.get("content") or "") for m in c["messages"])
        for c in fake_llm.calls
        if c["tier"] == "smart"
        and "总导演" in c["messages"][0]["content"]
    )
    assert "【本轮触发切片】" in main_prompt
    assert "事务所门廊的铜牌已经发绿。" in main_prompt


# ====================================================================
# 回合后局部结算
# ====================================================================


async def test_settle_failed_check_keeps_card_active(storage, world_id, fake_llm):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    card = storage.get_storylet(world_id, "s_visit")
    fake_llm.set_response("fast", json.dumps({"patches": []}))
    result = await settle_storylets(
        storage,
        world_id,
        1,
        [card],
        "### 规则裁决\n- 侦查检定失败，未能进入事务所。",
        state_diff={"numeric_changes": {}},
        llm=fake_llm.call,
    )
    assert result == {"applied": [], "skipped": []}
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    assert fake_llm.calls[-1]["tier"] == "fast"
    prompt = fake_llm.calls[-1]["messages"][-1]["content"]
    assert "侦查检定失败" in prompt
    assert "事务所门廊的铜牌已经发绿。" in prompt
    events = [
        e for e in get_trace_store().load_turn(world_id, 1)
        if e.event_type == "storylets_updated"
    ]
    assert events and events[0].data["phase"] == "settle"
    assert events[0].agent == "archivist"


async def test_settle_consumes_one_time_and_updates_repeatable(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    cards = [
        storage.get_storylet(world_id, "s_visit"),
        storage.get_storylet(world_id, "s_rumor"),
    ]
    fake_llm.set_response(
        "fast",
        json.dumps(
            {
                "patches": [
                    {"op": "consume", "id": "s_visit"},
                    {
                        "op": "update",
                        "id": "s_rumor",
                        "content": "酒保改口说失踪者最后出现在灯塔。",
                    },
                ]
            },
            ensure_ascii=False,
        ),
    )
    result = await settle_storylets(
        storage, world_id, 1, cards,
        "### 规则裁决\n- 事务所调查成功，酒馆追问成功。",
        state_diff={}, llm=fake_llm.call,
    )
    assert [e["id"] for e in result["applied"]] == ["s_visit", "s_rumor"]
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"
    rumor = storage.get_storylet(world_id, "s_rumor")
    assert rumor["status"] == "active"
    assert rumor["content"] == "酒保改口说失踪者最后出现在灯塔。"
    assert rumor["updated_at_turn"] == 1
    # 回档精确还原消费与改写
    storage.undo_turn(world_id, 1)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    assert storage.get_storylet(world_id, "s_rumor")["content"] == "酒保压低声音说起码头失踪案。"


async def test_settle_guardrails_reject_add_and_unmatched(storage, world_id, fake_llm):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    cards = [storage.get_storylet(world_id, "s_visit")]
    fake_llm.set_response(
        "fast",
        json.dumps(
            {
                "patches": [
                    {"op": "add", "id": "s_hack", "when": "x", "content": "y"},
                    {"op": "consume", "id": "s_rumor"},
                    {"op": "consume", "id": "s_visit"},
                ]
            },
            ensure_ascii=False,
        ),
    )
    result = await settle_storylets(
        storage, world_id, 1, cards, "手记", state_diff={}, llm=fake_llm.call,
    )
    assert [e["id"] for e in result["applied"]] == ["s_visit"]
    reasons = {e["id"]: e["reason"] for e in result["skipped"]}
    assert reasons["s_hack"] == "add_forbidden_in_local_settle"
    assert reasons["s_rumor"] == "id_not_allowed"
    assert storage.get_storylet(world_id, "s_hack") is None
    assert storage.get_storylet(world_id, "s_rumor")["status"] == "active"


async def test_settle_empty_and_exception_graceful(storage, world_id, fake_llm):
    assert await settle_storylets(
        storage, world_id, 1, [], "手记", llm=fake_llm.call,
    ) == {"applied": [], "skipped": []}
    assert fake_llm.calls == []
    _seed(storage, world_id)
    card = storage.get_storylet(world_id, "s_visit")
    fake_llm.set_response("fast", RuntimeError("settle down"))
    assert await settle_storylets(
        storage, world_id, 1, [card], "手记", llm=fake_llm.call,
    ) == {"applied": [], "skipped": []}
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"


async def test_schedule_settlement_serial_and_wait_timeout(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    _seed_turn(storage, world_id, turn_num=2)
    card = storage.get_storylet(world_id, "s_visit")

    def fast(messages):
        user = messages[-1]["content"]
        if "第 1 轮" in user or "第一轮" in user:
            return json.dumps({"patches": [{"op": "consume", "id": "s_visit"}]})
        return json.dumps({"patches": []})

    fake_llm.set_response("fast", fast)
    real_settle = storylets_module.settle_storylets

    async def slow_settle(*args, **kwargs):
        await asyncio.sleep(0.02)
        return await real_settle(*args, **kwargs)

    storylets_module.settle_storylets = slow_settle
    try:
        task1 = schedule_storylet_settlement(
            storage, world_id, 1, [card], "第一轮手记", llm=fake_llm.call,
        )
        task2 = schedule_storylet_settlement(
            storage, world_id, 2, [card], "第二轮手记", llm=fake_llm.call,
        )
        assert task1 is not None and task2 is not None
        await wait_pending_settlement(world_id, timeout=0.001)
        await asyncio.gather(task1, task2)
        await asyncio.sleep(0)
        assert world_id not in _PENDING_SETTLE
    finally:
        storylets_module.settle_storylets = real_settle


async def test_rollback_cancels_pending_settlement_without_orphan_history(
    storage, world_id
):
    """回档先取消挂起的局部结算，撤销后不得留下孤儿历史或补写切片状态。"""
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    card = storage.get_storylet(world_id, "s_visit")
    started = asyncio.Event()
    hang = asyncio.Event()

    async def blocking_llm(tier, messages, **kwargs):
        started.set()
        await hang.wait()
        return json.dumps(
            {"patches": [{"op": "consume", "id": "s_visit"}]},
            ensure_ascii=False,
        )

    task = schedule_storylet_settlement(
        storage, world_id, 1, [card], "第一轮手记", llm=blocking_llm,
    )
    assert task is not None
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await rollback_world(storage, FakeMemory(storage=storage), world_id, 1)

    assert task.cancelled()
    assert storage.get_turn(world_id, 1) is None
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    history = storage.export_world(world_id)["storylet_history"]
    assert all(row["turn_num"] == 0 for row in history)
    assert world_id not in _PENDING_SETTLE


# ====================================================================
# 周期全局维护
# ====================================================================


async def test_maintain_skip_when_no_cards_and_no_dialogue(
    storage, world_id, fake_llm
):
    result = await maintain_storylets(storage, world_id, llm=fake_llm.call)
    assert result == {"applied": [], "skipped": []}
    assert fake_llm.calls == []


async def test_maintain_adds_dynamic_retires_and_caps(storage, world_id, fake_llm):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    fake_llm.set_response(
        "standard",
        json.dumps(
            {
                "patches": [
                    {"op": "retire", "id": "s_ledger"},
                    {
                        "op": "add",
                        "id": "s_dock",
                        "title": "码头夜雾",
                        "when": "玩家夜间靠近码头",
                        "content": "浓雾里传来铁链拖地声。",
                        "repeatable": False,
                    },
                    {
                        "op": "add",
                        "id": "s_lighthouse",
                        "title": "灯塔灯语",
                        "when": "玩家观察灯塔",
                        "content": "灯光按固定节奏明灭。",
                        "repeatable": True,
                    },
                    {
                        "op": "add",
                        "id": "s_tavern",
                        "title": "酒馆暗门",
                        "when": "玩家查看酒馆后厨",
                        "content": "后厨木柜后藏着一扇窄门。",
                        "repeatable": False,
                    },
                    {
                        "op": "add",
                        "id": "s_fourth",
                        "title": "第四张超限卡",
                        "when": "玩家试图触发第四张",
                        "content": "不应被写入。",
                        "repeatable": False,
                    },
                ]
            },
            ensure_ascii=False,
        ),
    )
    result = await maintain_storylets(
        storage, world_id, turn_num=1, llm=fake_llm.call,
    )
    applied_ids = [e["id"] for e in result["applied"]]
    assert "s_ledger" in applied_ids
    assert applied_ids.count("s_fourth") == 0
    reasons = {e["id"]: e["reason"] for e in result["skipped"]}
    assert reasons["s_fourth"] == "max_add_reached"
    assert storage.get_storylet(world_id, "s_ledger")["status"] == "retired"
    dock = storage.get_storylet(world_id, "s_dock")
    assert dock["source"] == "dynamic" and dock["status"] == "active"
    assert fake_llm.calls[-1]["tier"] == "standard"
    prompt = fake_llm.calls[-1]["messages"][-1]["content"]
    assert "单次新增上限：3" in prompt
    events = [
        e for e in get_trace_store().load_turn(world_id, 1)
        if e.event_type == "storylets_updated"
    ]
    assert events and events[0].data["phase"] == "maintain"


async def test_maintain_respects_max_active_and_graceful_errors(
    storage, world_id, fake_llm
):
    cards = [
        {
            "id": f"s_{i:02d}",
            "title": f"切片{i}",
            "when": "玩家触发",
            "content": "正文",
            "repeatable": True,
        }
        for i in range(50)
    ]
    _seed(storage, world_id, cards)
    fake_llm.set_response(
        "standard",
        json.dumps(
            {
                "patches": [
                    {
                        "op": "add",
                        "id": "s_over",
                        "title": "超限",
                        "when": "触发",
                        "content": "不应写入",
                        "repeatable": False,
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )
    result = await maintain_storylets(
        storage, world_id, turn_num=1, llm=fake_llm.call,
    )
    assert result["applied"] == []
    assert result["skipped"][0]["reason"] == "max_active_reached"

    fake_llm.set_response("standard", RuntimeError("maintain down"))
    assert await maintain_storylets(
        storage, world_id, turn_num=1, llm=fake_llm.call,
    ) == {"applied": [], "skipped": []}


async def test_maintain_waits_pending_settlement_before_snapshot(storage, world_id):
    """维护开始先等待挂起局部结算完成，避免按过期活跃快照生成补丁。"""
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    card = storage.get_storylet(world_id, "s_visit")

    async def slow_settle_llm(tier, messages, **kwargs):
        await asyncio.sleep(0.02)
        return json.dumps(
            {"patches": [{"op": "consume", "id": "s_visit"}]},
            ensure_ascii=False,
        )

    task = schedule_storylet_settlement(
        storage, world_id, 1, [card], "第一轮手记", llm=slow_settle_llm,
    )
    assert task is not None
    seen = {}

    async def maintain_llm(tier, messages, **kwargs):
        seen["prompt"] = messages[-1]["content"]
        return json.dumps({"patches": []}, ensure_ascii=False)

    result = await maintain_storylets(
        storage, world_id, turn_num=1, llm=maintain_llm,
    )
    assert result == {"applied": [], "skipped": []}
    assert task.done()
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"
    assert "- [s_visit]" not in seen["prompt"]


async def test_worker_passes_custom_llm_to_maintain(storage, world_id, fake_llm):
    """ConsolidationWorker 显式传入的 llm 直达周期维护，不依赖全局 patch。"""
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    custom = FakeLLM()

    def standard(messages):
        if "周期维护器" in messages[0]["content"]:
            return json.dumps(
                {
                    "patches": [
                        {
                            "op": "add",
                            "id": "s_worker_custom",
                            "title": "定制固化新增",
                            "when": "玩家追查新线索",
                            "content": "由自定义 LLM 写入的切片。",
                            "repeatable": False,
                        }
                    ]
                },
                ensure_ascii=False,
            )
        return "custom-ok"

    custom.set_response("standard", standard)
    fake_llm.set_response("standard", RuntimeError("全局 LLM 不应被调用"))
    memory = FakeMemory(storage=storage)
    worker = ConsolidationWorker(
        memory, storage=storage, min_turns=1, llm=custom.call,
    )
    await worker._process_pending()
    assert storage.get_storylet(world_id, "s_worker_custom") is not None
    assert any(
        "周期维护器" in call["messages"][0]["content"]
        for call in custom.calls
    )
    assert fake_llm.calls == []


async def test_worker_maintains_storylets_after_consolidate(
    storage, world_id, fake_llm, monkeypatch
):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    memory = FakeMemory(storage=storage)
    worker = ConsolidationWorker(memory, storage=storage, min_turns=1)

    def standard(messages):
        system = messages[0]["content"]
        if "周期维护器" in system:
            return json.dumps(
                {
                    "patches": [
                        {
                            "op": "add",
                            "id": "s_worker",
                            "title": "固化后新增",
                            "when": "玩家追查新线索",
                            "content": "新切片内容。",
                            "repeatable": False,
                        }
                    ]
                },
                ensure_ascii=False,
            )
        return "fake-ok"

    fake_llm.set_response("standard", standard)
    await worker._process_pending()
    assert storage.get_unsolidified_turns(world_id) == []
    assert storage.get_storylet(world_id, "s_worker") is not None

    # 维护抛错也绝不阻断或回滚主记忆固化
    _seed_turn(storage, world_id, turn_num=2)

    async def boom(*args, **kwargs):
        raise RuntimeError("maintain boom")

    monkeypatch.setattr(storylets_module, "maintain_storylets", boom)
    await worker._process_pending()
    assert storage.get_unsolidified_turns(world_id) == []


# ====================================================================
# 管线集成：Director 命中后调度异步局部结算
# ====================================================================


async def test_pipeline_schedules_settlement_after_commit(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂", hp=10, hp_max=12, san=58, san_max=70,
    )
    storage.update_world(world_id, player_ids=["pc_01"])

    def fast(messages):
        system = messages[0]["content"]
        if "路由器" in system:
            return json.dumps(
                {"matched_ids": ["s_visit", "s_rumor"]}, ensure_ascii=False,
            )
        return json.dumps(
            {
                "patches": [
                    {"op": "consume", "id": "s_visit"},
                    {"op": "update", "id": "s_rumor", "content": "旧传闻已过时。"},
                ]
            },
            ensure_ascii=False,
        )

    def smart(messages):
        if any(m["role"] == "tool" for m in messages):
            return {
                "text": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "present_directive",
                        "arguments": {"narrative_directive": "### 规则裁决\n- 调查成功"},
                    }
                ],
            }
        return {
            "text": None,
            "tool_calls": [
                {
                    "id": "c0",
                    "name": "manage_tags",
                    "arguments": {"entity_id": "pc_01", "add_tags": ["专注"]},
                }
            ],
        }

    fake_llm.set_response("fast", fast)
    fake_llm.set_response("smart", smart)
    fake_llm.set_response("standard", "雨夜里的事务所门廊泛着潮气。")
    director = Director(storage, llm=fake_llm.call, tier="smart")
    narrator = Narrator(llm=fake_llm.call)
    turn = await run_narrated_turn(
        storage, world_id, "我决定前往事务所拜访",
        director=director, narrator=narrator,
    )
    assert [c["id"] for c in turn.directive.matched_storylets] == [
        "s_visit", "s_rumor",
    ]
    task = _PENDING_SETTLE.get(world_id)
    assert task is not None, "命中切片后应挂接后台局部结算任务"
    await task
    await asyncio.sleep(0)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"
    assert storage.get_storylet(world_id, "s_rumor")["content"] == "旧传闻已过时。"
    storage.undo_turn(world_id, turn.directive.turn_num)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    assert storage.get_storylet(world_id, "s_rumor")["content"] == "酒保压低声音说起码头失踪案。"
