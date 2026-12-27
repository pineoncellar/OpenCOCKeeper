# -*- coding: utf-8 -*-
"""
@File     :   test_storylets_runtime.py
@Desc     :   步骤 4 运行时测试：回合后局部结算只针对实际翻开卡片、周期维护注入隐性后果与
              scope 分组，以及配置模板与 prompts.yaml 契约校验，全部走 FakeLLM 零网络
@Note     :   空翻卡零 LLM 快路径与异常优雅降级是全局红线；测试用 conftest 独立临时库
              与 900 段 world_id，不触碰真实数据目录
"""

from __future__ import annotations

import asyncio
import json

import yaml

from src.agent.director import Director
from src.agent.narrator import Narrator
from src.agent.pipeline import run_narrated_turn
from src.agent import storylets as storylets_module
from src.agent.storylets import (
    _PENDING_SETTLE,
    _render_cards,
    _render_recent_with_hidden,
    maintain_storylets,
    schedule_storylet_settlement,
    settle_storylets,
    wait_pending_settlement,
)
from src.core.config import PROJECT_ROOT
from src.core.prompts import get_prompt
from src.llm.fake import FakeLLM
from src.memory import ConsolidationWorker, FakeMemory, rollback_world
from src.webui.trace_store import get_trace_store

SAMPLE_CARDS = [
    {
        "id": "s_visit",
        "scope": "事务所",
        "title": "拜访事务所",
        "when": "玩家决定前往事务所调查",
        "content": "事务所门廊的铜牌已经发绿。",
        "repeatable": False,
    },
    {
        "id": "s_rumor",
        "scope": "镇上与警局",
        "title": "街头传闻",
        "when": "玩家在酒馆打听消息",
        "content": "酒保压低声音说起码头失踪案。",
        "repeatable": True,
    },
    {
        "id": "s_ledger",
        "scope": "事务所",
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
        context_data={
            "user": action,
            "assistant": "门廊里弥漫着潮湿的灰尘气息。",
        },
        state_diff={},
    )


def _force_default_max_add(monkeypatch, seen):
    """在配置缺省场景下读取 max_add_per_maintain，返回代码默认值而非本地 config.yaml。"""
    real_cfg = storylets_module._cfg

    def fake_cfg(key, default):
        if key == "max_add_per_maintain":
            seen["default"] = default
            return default
        return real_cfg(key, default)

    monkeypatch.setattr(storylets_module, "_cfg", fake_cfg)


# ====================================================================
# 配置与提示词
# ====================================================================


def test_storylets_prompts_present_and_formattable():
    settle_system = get_prompt("storylets.settle_system")
    settle_user = get_prompt(
        "storylets.settle_user",
        cards="- [s_a] 标题",
        narration="【档案室 - 夜】玩家只看到了第一段事实。",
        directive="检定失败",
        state_diff="{}",
    )
    maintain_system = get_prompt("storylets.maintain_system")
    maintain_user = get_prompt(
        "storylets.maintain_user",
        recap="调查刚刚开始",
        recent="玩家：搜查房间",
        cards="（无）",
        max_add=2,
    )
    assert "本轮主 Agent 实际翻阅" in settle_system
    assert "patches" in settle_system and "consume" in settle_system
    assert "以本轮玩家实际看到的演播叙事为准" in settle_system
    assert "严禁附带或篡改 repeatable" in settle_system
    assert "严禁把卡片标题" in settle_system
    assert "严禁编造" in settle_system
    assert "本轮玩家实际看到的演播叙事" in settle_user
    assert "玩家只看到了第一段事实" in settle_user
    assert "检定失败" in settle_user and "s_a" in settle_user
    assert "严禁历史回灌" in maintain_system
    assert "特例覆写优先" in maintain_system and "update" in maintain_system
    assert "不得丢失已披露边界" in maintain_system
    assert "when 书写铁律" in maintain_system and "未来所有会撞上" in maintain_system
    assert "主动退场" in maintain_system and "retire" in maintain_system
    assert "scope" in maintain_system and "patches" in maintain_system
    assert "单次新增上限：2" in maintain_user
    data = yaml.safe_load((PROJECT_ROOT / "prompts.yaml").read_text(encoding="utf-8"))
    assert "router_system" not in data["storylets"]
    assert "router_user" not in data["storylets"]


def test_config_template_storylets_and_archivist_fields():
    template = yaml.safe_load(
        (PROJECT_ROOT / "template" / "config.yaml.template").read_text(
            encoding="utf-8"
        )
    )
    storylets = template["context"]["storylets"]
    assert "router_tier" not in storylets
    assert "router_temperature" not in storylets
    assert storylets["catalog_inline_threshold"] == 35
    assert storylets["max_add_per_maintain"] == 2
    assert storylets["settle_wait_timeout"] == 1.5
    raw = (PROJECT_ROOT / "template" / "config.yaml.template").read_text(
        encoding="utf-8"
    )
    assert "建档 / 核验" not in raw
    assert "query_archivist" in raw


# ====================================================================
# 卡片与近程渲染
# ====================================================================


def test_render_cards_groups_by_scope():
    text = _render_cards(SAMPLE_CARDS, include_content=True)
    assert "【事务所】" in text and "【镇上与警局】" in text
    assert "- [s_visit] 拜访事务所" in text
    assert "一次性" in text and "可重复" in text


def test_render_recent_with_hidden_extracts_only_hidden_notes():
    recent = [
        {"turn_num": 3, "context_data": {"user": "张望窗后", "assistant": "窗内有灯"}},
        {
            "turn_num": 4,
            "context_data": {
                "hidden_notes": "玛丽在窗后撞见偷窥，暗中记仇。",
                "directive": "### 规则裁决\n- 侦查成功",
            },
        },
        {"turn_num": 5, "context_data": {}},
    ]
    text = _render_recent_with_hidden(recent)
    assert "第 4 轮 隐性后果（未告知玩家）：玛丽在窗后撞见偷窥，暗中记仇。" in text
    assert "第 4 轮 导演裁决摘要" in text
    assert "第 5 轮" not in text


# ====================================================================
# 回合后局部结算
# ====================================================================


async def test_settle_empty_opened_cards_zero_llm_fast_path(
    storage, world_id, fake_llm
):
    assert await settle_storylets(
        storage, world_id, 1, [], "手记", llm=fake_llm.call,
    ) == {"applied": [], "skipped": []}
    assert await settle_storylets(
        storage, world_id, 1, opened_cards=[], directive_text="手记",
        llm=fake_llm.call,
    ) == {"applied": [], "skipped": []}
    assert schedule_storylet_settlement(
        storage, world_id, 1, [], "手记", llm=fake_llm.call,
    ) is None
    assert fake_llm.calls == []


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
    assert rumor["scope"] == "镇上与警局"
    # 回档精确还原消费与改写
    storage.undo_turn(world_id, 1)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    assert storage.get_storylet(world_id, "s_rumor")["content"] == "酒保压低声音说起码头失踪案。"


async def test_settle_only_allows_actually_opened_cards(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    opened = [storage.get_storylet(world_id, "s_visit")]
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
        storage, world_id, 1, opened_cards=opened, directive_text="手记",
        state_diff={}, llm=fake_llm.call,
    )
    assert [e["id"] for e in result["applied"]] == ["s_visit"]
    reasons = {e["id"]: e["reason"] for e in result["skipped"]}
    assert reasons["s_hack"] == "add_forbidden_in_local_settle"
    assert reasons["s_rumor"] == "id_not_allowed"
    assert storage.get_storylet(world_id, "s_hack") is None
    assert storage.get_storylet(world_id, "s_rumor")["status"] == "active"


async def test_settle_partial_disclosure_update_then_consume_and_rollback(
    storage, world_id, fake_llm
):
    """部分披露先 update 分段保留，异步结算后 consume，逐轮回档精确复原。"""
    original_content = "事实A。事实B。"
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_partial",
                "scope": "档案室",
                "title": "双段事实",
                "when": "玩家翻阅档案",
                "content": original_content,
                "repeatable": False,
            }
        ],
    )
    _seed_turn(storage, world_id, turn_num=1, action="翻开档案第一页")
    card = storage.get_storylet(world_id, "s_partial")
    partial_content = "【已披露】事实A。【未披露】事实B。"
    narration1 = "【档案室 - 夜】你翻开第一页，只读到事实A。"
    fake_llm.set_response(
        "fast",
        json.dumps(
            {
                "patches": [
                    {
                        "op": "update",
                        "id": "s_partial",
                        "content": partial_content,
                    }
                ]
            },
            ensure_ascii=False,
        ),
    )
    result1 = await settle_storylets(
        storage,
        world_id,
        1,
        [card],
        "### 规则裁决\n- 只读到第一段事实。",
        state_diff={},
        llm=fake_llm.call,
        narration=narration1,
    )
    assert [e["op"] for e in result1["applied"]] == ["update"]
    after_turn1 = storage.get_storylet(world_id, "s_partial")
    assert after_turn1["status"] == "active"
    assert after_turn1["repeatable"] is False
    assert "【已披露】" in after_turn1["content"]
    assert "【未披露】" in after_turn1["content"]
    settle_call1 = fake_llm.calls[-1]
    assert settle_call1["tier"] == "fast"
    assert "以本轮玩家实际看到的演播叙事为准" in settle_call1["messages"][0]["content"]
    assert "严禁附带或篡改 repeatable" in settle_call1["messages"][0]["content"]
    assert narration1 in settle_call1["messages"][1]["content"]

    _seed_turn(storage, world_id, turn_num=2, action="追问第二段事实")
    narration2 = "【档案室 - 夜】他追问下去，事实B也浮出水面。"
    fake_llm.set_response(
        "fast",
        json.dumps(
            {"patches": [{"op": "consume", "id": "s_partial"}]},
            ensure_ascii=False,
        ),
    )
    task = schedule_storylet_settlement(
        storage,
        world_id,
        2,
        [after_turn1],
        "### 规则裁决\n- 剩余事实已披露完毕。",
        state_diff={},
        llm=fake_llm.call,
        narration=narration2,
    )
    assert task is not None
    await wait_pending_settlement(world_id, timeout=None)
    await asyncio.sleep(0)
    assert storage.get_storylet(world_id, "s_partial")["status"] == "consumed"
    settle_call2 = fake_llm.calls[-1]
    assert "以本轮玩家实际看到的演播叙事为准" in settle_call2["messages"][0]["content"]
    assert narration2 in settle_call2["messages"][1]["content"]

    await rollback_world(storage, FakeMemory(storage=storage), world_id, 2)
    restored_turn1 = storage.get_storylet(world_id, "s_partial")
    assert restored_turn1["status"] == "active"
    assert restored_turn1["content"] == partial_content
    assert restored_turn1["repeatable"] is False

    await rollback_world(storage, FakeMemory(storage=storage), world_id, 1)
    restored_initial = storage.get_storylet(world_id, "s_partial")
    assert restored_initial["status"] == "active"
    assert restored_initial["content"] == original_content
    assert restored_initial["repeatable"] is False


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


async def test_maintain_injects_hidden_notes_and_scope_passthrough(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    storage.append_turn(
        world_id,
        turn_num=1,
        context_data={
            "user": "我趴在玛丽家窗户外偷看",
            "assistant": "窗内灯影晃动，你似乎被发现了。",
            "hidden_notes": "玛丽在窗后撞见偷窥，暗中记仇，再次接触会戒备升级。",
        },
        state_diff={},
    )
    captured = {}

    def standard(messages):
        captured["prompt"] = messages[-1]["content"]
        return json.dumps(
            {
                "patches": [
                    {
                        "op": "update",
                        "id": "s_rumor",
                        "title": "玛丽警戒升级",
                        "when": "再次见到玛丽、登门或试图潜入玛丽家时",
                        "content": "玛丽已将偷窥者记在心上，见到此人便戒备。",
                    },
                    {
                        "op": "add",
                        "id": "s_tail",
                        "scope": "玛丽家",
                        "title": "窗后记恨",
                        "when": "再次接近玛丽家窗下时",
                        "content": "窗后有人留意脚步，玛丽已暗中记仇。",
                        "repeatable": False,
                    },
                ]
            },
            ensure_ascii=False,
        )

    fake_llm.set_response("standard", standard)
    result = await maintain_storylets(
        storage, world_id, turn_num=1, llm=fake_llm.call,
    )
    prompt = captured["prompt"]
    assert "玛丽在窗后撞见偷窥，暗中记仇" in prompt
    assert "【事务所】" in prompt and "【镇上与警局】" in prompt
    assert "s_tail" in [e["id"] for e in result["applied"]]
    rumor = storage.get_storylet(world_id, "s_rumor")
    assert rumor["title"] == "玛丽警戒升级"
    assert rumor["when_cond"] == "再次见到玛丽、登门或试图潜入玛丽家时"
    assert rumor["scope"] == "镇上与警局"
    tail = storage.get_storylet(world_id, "s_tail")
    assert tail["scope"] == "玛丽家" and tail["source"] == "dynamic"
    events = [
        e for e in get_trace_store().load_turn(world_id, 1)
        if e.event_type == "storylets_updated"
    ]
    assert events and events[0].data["phase"] == "maintain"


async def test_maintain_default_max_add_is_two(
    storage, world_id, fake_llm, monkeypatch
):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    seen = {}
    _force_default_max_add(monkeypatch, seen)
    captured = {}

    def standard(messages):
        captured["prompt"] = messages[-1]["content"]
        return json.dumps(
            {
                "patches": [
                    {
                        "op": "add",
                        "id": f"s_new_{i}",
                        "scope": "镇上与警局",
                        "title": f"新增{i}",
                        "when": f"玩家第{i}次靠近码头",
                        "content": "未来钩子正文。",
                        "repeatable": False,
                    }
                    for i in range(3)
                ]
            },
            ensure_ascii=False,
        )

    fake_llm.set_response("standard", standard)
    result = await maintain_storylets(
        storage, world_id, turn_num=1, llm=fake_llm.call,
    )
    assert seen["default"] == 2
    assert "单次新增上限：2" in captured["prompt"]
    applied_add_ids = [
        e["id"] for e in result["applied"] if e["op"] == "add"
    ]
    assert applied_add_ids == ["s_new_0", "s_new_1"]
    reasons = {e["id"]: e["reason"] for e in result["skipped"]}
    assert reasons["s_new_2"] == "max_add_reached"
    assert storage.get_storylet(world_id, "s_new_2") is None


async def test_maintain_adds_retires_and_caps(
    storage, world_id, fake_llm, monkeypatch
):
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    seen = {}
    _force_default_max_add(monkeypatch, seen)
    fake_llm.set_response(
        "standard",
        json.dumps(
            {
                "patches": [
                    {"op": "retire", "id": "s_ledger"},
                    {
                        "op": "add",
                        "id": "s_dock",
                        "scope": "码头",
                        "title": "码头夜雾",
                        "when": "玩家夜间靠近码头",
                        "content": "浓雾里传来铁链拖地声。",
                        "repeatable": False,
                    },
                    {
                        "op": "add",
                        "id": "s_lighthouse",
                        "scope": "码头",
                        "title": "灯塔灯语",
                        "when": "玩家观察灯塔",
                        "content": "灯光按固定节奏明灭。",
                        "repeatable": True,
                    },
                    {
                        "op": "add",
                        "id": "s_third",
                        "scope": "码头",
                        "title": "第三张超限卡",
                        "when": "玩家试图触发第三张",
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
    assert applied_ids.count("s_third") == 0
    reasons = {e["id"]: e["reason"] for e in result["skipped"]}
    assert reasons["s_third"] == "max_add_reached"
    assert storage.get_storylet(world_id, "s_ledger")["status"] == "retired"
    dock = storage.get_storylet(world_id, "s_dock")
    assert dock["source"] == "dynamic" and dock["status"] == "active"
    assert dock["scope"] == "码头"
    assert fake_llm.calls[-1]["tier"] == "standard"
    prompt = fake_llm.calls[-1]["messages"][-1]["content"]
    assert "单次新增上限：2" in prompt


async def test_maintain_respects_max_active_and_graceful_errors(
    storage, world_id, fake_llm
):
    cards = [
        {
            "id": f"s_{i:02d}",
            "scope": "全局",
            "title": f"切片{i}",
            "when": "玩家触发",
            "content": "正文",
            "repeatable": True,
        }
        for i in range(50)
    ]
    _seed(storage, world_id, cards)
    _seed_turn(storage, world_id, turn_num=1)
    fake_llm.set_response(
        "standard",
        json.dumps(
            {
                "patches": [
                    {
                        "op": "add",
                        "id": "s_over",
                        "scope": "全局",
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


async def test_maintain_skips_write_when_turn_undone(storage, world_id, fake_llm):
    """目标轮次已被回档撤销时，维护写入整批放弃并返回 turn_undone。"""
    _seed(storage, world_id)
    _seed_turn(storage, world_id, turn_num=1)
    storage.undo_turn(world_id, 1)
    fake_llm.set_response(
        "standard",
        json.dumps(
            {
                "patches": [
                    {
                        "op": "add",
                        "id": "s_orphan",
                        "scope": "全局",
                        "title": "回档后写入",
                        "when": "玩家再次触发",
                        "content": "不应落库的孤儿切片。",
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
    assert result["skipped"] == [{"reason": "turn_undone", "turn_num": 1}]
    assert storage.get_storylet(world_id, "s_orphan") is None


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
                            "scope": "玛丽家",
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
        maintain_min_turns=1,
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
    worker = ConsolidationWorker(
        memory, storage=storage, min_turns=1, maintain_min_turns=1,
    )

    def standard(messages):
        system = messages[0]["content"]
        if "周期维护器" in system:
            return json.dumps(
                {
                    "patches": [
                        {
                            "op": "add",
                            "id": "s_worker",
                            "scope": "全局",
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
# 管线集成：仅对实际翻开卡片调度异步局部结算
# ====================================================================


async def test_pipeline_schedules_settlement_only_for_opened_cards(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂", hp=10, hp_max=12, san=58, san_max=70,
    )
    storage.update_world(world_id, player_ids=["pc_01"])

    def fast(messages):
        return json.dumps(
            {
                "patches": [
                    {"op": "consume", "id": "s_visit"},
                    {"op": "consume", "id": "s_rumor"},
                ]
            },
            ensure_ascii=False,
        )

    def smart(messages):
        tool_count = sum(1 for m in messages if m.get("role") == "tool")
        if tool_count == 0:
            return {
                "text": None,
                "tool_calls": [
                    {
                        "id": "c0",
                        "name": "open_storylet",
                        "arguments": {"ids": ["s_visit"]},
                    }
                ],
            }
        if tool_count == 1:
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
                    "id": "c2",
                    "name": "present_directive",
                    "arguments": {"narrative_directive": "### 规则裁决\n- 调查成功"},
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
    assert [c["id"] for c in turn.directive.opened_storylets] == ["s_visit"]
    task = _PENDING_SETTLE.get(world_id)
    assert task is not None, "实际翻开切片后应挂接后台局部结算任务"
    await task
    await asyncio.sleep(0)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"
    assert storage.get_storylet(world_id, "s_rumor")["status"] == "active"
    assert storage.get_storylet(world_id, "s_rumor")["content"] == (
        "酒保压低声音说起码头失踪案。"
    )
    storage.undo_turn(world_id, turn.directive.turn_num)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"


async def test_pipeline_skips_settlement_when_no_card_opened(
    storage, world_id, fake_llm
):
    _seed(storage, world_id)
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂", hp=10, hp_max=12, san=58, san_max=70,
    )
    storage.update_world(world_id, player_ids=["pc_01"])
    expected_directive = "### 规则裁决\n- 观察四周"
    fake_llm.set_response(
        "smart",
        {
            "text": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "name": "present_directive",
                    "arguments": {"narrative_directive": expected_directive},
                }
            ],
        },
    )
    fake_llm.set_response("standard", "门廊上只有潮湿的尘土。")
    director = Director(storage, llm=fake_llm.call, tier="smart")
    narrator = Narrator(llm=fake_llm.call)
    turn = await run_narrated_turn(
        storage, world_id, "我站在门口观察",
        director=director, narrator=narrator,
    )
    assert turn.directive.converged is True
    assert turn.directive.narrative_directive == expected_directive
    assert turn.directive.opened_storylets == []
    assert world_id not in _PENDING_SETTLE
    assert all(call["tier"] != "fast" for call in fake_llm.calls)
