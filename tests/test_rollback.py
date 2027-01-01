# -*- coding: utf-8 -*-
"""
@File     :   test_rollback.py
@Desc     :   按 turn_num 物理回档测试：storage.undo_from 单事务撤销 / 后端 delete_since
             / Memory.undo 门面 / rollback_world 双侧编排与幂等重试 / worker 不复活
@Note     :   全程 FakeMemoryBackend + FakeLLM + 真实 Storage（tmp 库），零网络零向量库；
             与 test_memory.py 共用 conftest 独立库隔离，不触碰真实 data/app.db
"""

from __future__ import annotations

import json
import re

import pytest

from src.core.exceptions import MemoryOperationError, TurnNotFoundError
from src.memory import (
    ConsolidationWorker,
    FakeMemory,
    FakeMemoryBackend,
    Memory,
    rollback_world,
)


# ============================================
# 工具
# ============================================


def _append_turns(storage, world_id: str, count: int) -> None:
    """按轮次 1..count 顺序写入若干未固化轮次（空 diff）。"""
    for i in range(1, count + 1):
        storage.append_turn(
            world_id,
            turn_num=i,
            context_data={"user": f"玩家行动 {i}", "kp": f"守秘人回应 {i}"},
            state_diff={},
        )


def _three_events_llm(messages):
    """按 prompt 区分事件提炼与 recap 两条路径，返回 3 条绑定轮次的事件。"""
    content = messages[0]["content"]
    if "原子事件" in content:
        return (
            '[{"event": "事件一", "turn": 1}, '
            '{"event": "事件二", "turn": 2}, '
            '{"event": "事件三", "turn": 3}]'
        )
    if "前情提要" in content:
        return "前三轮事件摘要。"
    return "fake-ok"


# ============================================
# Storage 层：undo_from
# ============================================


async def test_undo_from_reverses_and_removes(storage, world_id, fake_llm):
    """单事务撤销 >= N 轮：状态倒序反转、记录批量删除、返回被撤销轮次。"""
    storage.create_entity(world_id, "pc_01", "PC", "费莉西蒂", san=58, san_max=70)
    storage.commit_turn(world_id, 1, state_diff={"numeric_changes": {"pc_01.san": -1}})
    storage.commit_turn(world_id, 2, state_diff={"numeric_changes": {"pc_01.san": -2}})
    storage.commit_turn(world_id, 3, state_diff={"numeric_changes": {"pc_01.san": -3}})
    assert storage.get_entity(world_id, "pc_01")["san"] == 52

    undone = storage.undo_from(world_id, 2)
    assert [t["turn_num"] for t in undone] == [2, 3]
    # 状态：撤销 turn 2/3（+2/+3），turn 1 的 -1 保留 → 58-1+5 = 57
    assert storage.get_entity(world_id, "pc_01")["san"] == 57
    assert storage.get_turn(world_id, 2) is None
    assert storage.get_turn(world_id, 3) is None
    assert storage.get_turn(world_id, 1) is not None


def test_undo_from_missing_turn_raises(storage, world_id, fake_llm):
    """目标轮次已被窗口裁剪/不存在：抛 TurnNotFoundError，不静默吞掉。"""
    storage.append_turn(world_id, turn_num=1, context_data={"user": "u"})
    with pytest.raises(TurnNotFoundError):
        storage.undo_from(world_id, 5)


# ============================================
# 后端与门面：delete_since / undo
# ============================================


def test_backend_delete_since(storage, world_id, fake_llm):
    """FakeMemoryBackend 按 turn_num >= N 剔除，缺失 turn 条目保留。"""
    backend = FakeMemoryBackend()
    backend.add_events(
        [
            {"text": "a", "turn": 1},
            {"text": "b", "turn": 2},
            {"text": "c", "turn": 3},
            {"text": "d"},  # 无 turn → 绑定批内最大轮 3
        ],
        world_id=world_id,
        batch_turn_nums=[1, 2, 3],
    )
    assert backend.count(world_id) == 4
    n = backend.delete_since(world_id, 2)
    assert n == 3  # b(2)/c(3)/d(3) 被删，a(1) 保留
    assert backend.count(world_id) == 1


async def test_memory_undo_clears_search(storage, world_id, fake_llm):
    """固化后 Memory.undo：RAG 中 >= N 的记忆消失，早于 N 的保留。"""
    fake_llm.set_response("standard", _three_events_llm)
    _append_turns(storage, world_id, 3)
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    result = await memory.consolidate(world_id)
    assert result.events_written == 3

    n = await memory.undo(world_id, 2)
    assert n == 2  # turn 2/3 记忆被删
    hits = await memory.search("事件", world_id, top_k=10)
    assert len(hits) == 1  # 只剩 turn 1


async def test_memory_undo_clear_all(storage, world_id, fake_llm):
    """turn_num <= 1：过滤器匹配并清空该世界全部 RAG 记忆。"""
    fake_llm.set_response("standard", _three_events_llm)
    _append_turns(storage, world_id, 3)
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    await memory.consolidate(world_id)

    n = await memory.undo(world_id, 1)
    assert n == 3
    assert not (await memory.search("事件", world_id, top_k=10))


async def test_fake_memory_undo(storage, world_id, fake_llm):
    """FakeMemory（假门面）也提供 undo 转发，离线全链路可直接走它。"""
    fake = FakeMemory(storage=storage)
    _append_turns(storage, world_id, 2)
    await fake.consolidate(world_id)
    assert fake._backend.count(world_id) == 2

    n = await fake.undo(world_id, 2)
    assert n == 1
    assert fake._backend.count(world_id) == 1


# ============================================
# 上层编排：rollback_world
# ============================================


async def test_rollback_world_both_sides(storage, world_id, fake_llm):
    """先 SQLite 后 RAG：物理状态与语义记忆同步回归。"""
    storage.create_entity(world_id, "pc_01", "PC", "费莉西蒂", san=58, san_max=70)
    fake_llm.set_response("standard", _three_events_llm)
    for i in range(1, 4):
        storage.commit_turn(
            world_id, i, state_diff={"numeric_changes": {"pc_01.san": -1}}
        )
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    await memory.consolidate(world_id)
    assert len(await memory.search("事件", world_id, top_k=10)) == 3

    deleted = await rollback_world(storage, memory, world_id, 2)
    assert deleted == 2  # RAG 删 turn>=2
    # 状态：SQLite turn 2/3 删除，san 回滚到只保留 turn 1 的 -1 → 58-1+2 = 57
    assert storage.get_turn(world_id, 2) is None
    assert storage.get_turn(world_id, 3) is None
    assert storage.get_entity(world_id, "pc_01")["san"] == 57
    # 状态：RAG 只剩 turn 1 记忆
    assert len(await memory.search("事件", world_id, top_k=10)) == 1


async def test_rollback_world_idempotent_retry(storage, world_id, fake_llm):
    """半完成态重试：SQLite 目标轮次已删时跳过物理段、仅补 RAG，不抛错。"""
    fake_llm.set_response("standard", _three_events_llm)
    _append_turns(storage, world_id, 3)
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    await memory.consolidate(world_id)

    # 状态：模拟首次回档中途失败——SQLite 段已完成、RAG 未清
    storage.undo_from(world_id, 2)
    deleted = await rollback_world(storage, memory, world_id, 2)
    assert deleted == 2  # 仅补 RAG
    assert len(await memory.search("事件", world_id, top_k=10)) == 1


async def test_worker_no_resurrect_after_rollback(storage, world_id, fake_llm):
    """回档后后台 Worker 再扫描：不把已撤销轮次重新固化写回 RAG。"""
    fake_llm.set_response("standard", _three_events_llm)
    _append_turns(storage, world_id, 3)
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    worker = ConsolidationWorker(memory, storage=storage, min_turns=2)

    await worker._process_pending()
    assert len(await memory.search("事件", world_id, top_k=10)) == 3

    await rollback_world(storage, memory, world_id, 2, worker=worker)
    assert storage.get_turn(world_id, 2) is None

    # 状态：SQLite 已无被撤销轮次，Worker 扫描不会产生增量写回
    await worker._process_pending()
    assert len(await memory.search("事件", world_id, top_k=10)) == 1


async def test_worker_shared_lock_identity(storage, world_id, fake_llm):
    """get_world_lock 返回同一世界同一把锁，rollback 与固化共享互斥。"""
    worker = ConsolidationWorker(
        FakeMemory(storage=storage), storage=storage, min_turns=1
    )
    assert worker.get_world_lock(world_id) is worker.get_world_lock(world_id)


def test_undo_from_restores_scene_state_range(storage, world_id, fake_llm):
    """物理回档同一事务内按区间起点 prev_scene_state 精确恢复时空坐标。"""
    storage.commit_turn(
        world_id,
        1,
        state_diff={},
        context_data={
            "scene_state": {"time": "晨", "location": "事务所", "present": "费莉西蒂"}
        },
    )
    after_t1 = storage.get_scene_state(world_id)
    storage.commit_turn(
        world_id,
        2,
        state_diff={},
        context_data={"scene_state": {"location": "玛丽家"}},
    )
    storage.commit_turn(
        world_id,
        3,
        state_diff={},
        context_data={"scene_state": {"time": "夜"}},
    )

    storage.undo_from(world_id, 2)
    assert storage.get_scene_state(world_id) == after_t1
    storage.undo_from(world_id, 1)
    assert storage.get_scene_state(world_id) == {}


def test_undo_turn_restores_combat_runtime(storage, world_id):
    """单轮写入活跃冲突态，undo_turn 精确恢复回 {}。"""
    combat = {"active": True, "round": 1, "participants": ["pc_01"]}
    storage.commit_turn(world_id, 1, state_diff={}, combat_runtime=combat)
    assert storage.get_combat_runtime(world_id) == combat

    storage.undo_turn(world_id, 1)
    assert storage.get_combat_runtime(world_id) == {}


def test_undo_from_restores_combat_runtime_snapshots(storage, world_id):
    """多轮连续变更 combat_runtime，undo_from 到中间轮或开战前均精确恢复。"""
    t1 = {"active": True, "phase": "combat", "round": 1}
    t2 = {"active": True, "phase": "suspended", "round": 1}
    storage.commit_turn(world_id, 1, state_diff={}, combat_runtime=t1)
    storage.commit_turn(world_id, 2, state_diff={}, combat_runtime=t2)
    storage.commit_turn(world_id, 3, state_diff={}, combat_runtime={})
    assert storage.get_combat_runtime(world_id) == {}

    storage.undo_from(world_id, 2)
    assert storage.get_combat_runtime(world_id) == t1

    storage.undo_from(world_id, 1)
    assert storage.get_combat_runtime(world_id) == {}


def test_undo_turn_deletes_created_entity(storage, world_id):
    """created_entity_ids 配合 state_diff 改血量/Tag 后，undo_turn 无报错并删实体。"""
    storage.create_entity(world_id, "npc_01", "NPC", "暴徒", hp=10, hp_max=10)
    storage.commit_turn(
        world_id,
        1,
        state_diff={
            "numeric_changes": {"npc_01.hp": -3},
            "tags": {"npc_01": {"added": ["受伤"]}},
        },
        context_data={"created_entity_ids": ["npc_01"]},
    )
    entity = storage.get_entity(world_id, "npc_01")
    assert entity["hp"] == 7 and "受伤" in entity["tags"]

    storage.undo_turn(world_id, 1)
    assert storage.get_entity(world_id, "npc_01") is None


def test_undo_from_deletes_created_entities(storage, world_id):
    """多轮新建实体随 undo_from 回档彻底删除，早于目标轮的实体保留。"""
    storage.create_entity(world_id, "npc_01", "NPC", "暴徒", hp=10, hp_max=10)
    storage.commit_turn(
        world_id,
        1,
        state_diff={"numeric_changes": {"npc_01.hp": -3}},
        context_data={"created_entity_ids": ["npc_01"]},
    )
    storage.create_entity(world_id, "npc_02", "NPC", "同伙", hp=8, hp_max=8)
    storage.commit_turn(
        world_id,
        2,
        state_diff={
            "numeric_changes": {"npc_02.hp": -2},
            "tags": {"npc_02": {"added": ["倒地"]}},
        },
        context_data={"created_entity_ids": ["npc_02"]},
    )

    storage.undo_from(world_id, 2)
    assert storage.get_entity(world_id, "npc_02") is None
    assert storage.get_entity(world_id, "npc_01") is not None

    storage.undo_from(world_id, 1)
    assert storage.get_entity(world_id, "npc_01") is None


def test_undo_turn_without_combat_preserves_runtime(storage, world_id):
    """常规轮回档不携带 combat_runtime 变更，不影响既有战场切片。"""
    storage.set_combat_runtime(world_id, {"active": True, "round": 2})
    storage.commit_turn(world_id, 1, state_diff={})

    storage.undo_turn(world_id, 1)
    assert storage.get_combat_runtime(world_id) == {"active": True, "round": 2}


# ============================================
# 摘要快照回档与 trace 清理
# ============================================


async def test_rollback_world_restores_summary_across_batches(storage, world_id):
    """连续两批固化后回档后一批：前情提要与侧写精确回到第一批结果。"""
    _append_turns(storage, world_id, 3)
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    storage.commit_consolidation(
        world_id, [1, 2], global_recap="recap_1", table_profile="profile_1"
    )
    storage.commit_consolidation(
        world_id, [3], global_recap="recap_2", table_profile="profile_2"
    )
    assert storage.get_world(world_id)["global_recap"] == "recap_2"
    assert storage.get_world(world_id)["table_profile"] == "profile_2"

    await rollback_world(storage, memory, world_id, 3)
    assert storage.get_world(world_id)["global_recap"] == "recap_1"
    assert storage.get_world(world_id)["table_profile"] == "profile_1"


async def test_rollback_world_mid_batch_restores_pre_batch_summary(storage, world_id):
    """同批多轮从批中间回档：摘要回到批前值，RAG 只删 turn >= 回档点的记忆。"""
    _append_turns(storage, world_id, 3)
    storage.update_world(world_id, global_recap="recap_0", table_profile="profile_0")
    backend = FakeMemoryBackend()
    backend.add_events(
        [
            {"text": "事件一", "turn": 1},
            {"text": "事件二", "turn": 2},
            {"text": "事件三", "turn": 3},
        ],
        world_id=world_id,
        batch_turn_nums=[1, 2, 3],
    )
    memory = Memory(backend=backend, storage=storage)
    assert storage.commit_consolidation(
        world_id, [1, 2, 3], global_recap="recap_1", table_profile="profile_1"
    ) == 3

    deleted = await rollback_world(storage, memory, world_id, 2)
    assert deleted == 2
    assert backend.count(world_id) == 1
    assert storage.get_world(world_id)["global_recap"] == "recap_0"
    assert storage.get_world(world_id)["table_profile"] == "profile_0"


async def test_mid_batch_rollback_replays_only_summary_after_pruning(
    tmp_db, world_id, fake_llm
):
    """批中回档后，保留轮次即使已被窗口裁剪也只补摘要和侧写，不重复写 RAG。"""
    from src.storage.storage import Storage

    storage = Storage(db=tmp_db, turns_window=3)
    backend = FakeMemoryBackend()
    memory = Memory(backend=backend, storage=storage)
    _append_turns(storage, world_id, 3)
    fake_llm.set_response("standard", _three_events_llm)
    await memory.consolidate(world_id)
    await rollback_world(storage, memory, world_id, 3)
    assert storage.get_turn(world_id, 1)["solidified"] == 1
    assert backend.count(world_id) == 2

    for n in (3, 4):
        storage.append_turn(
            world_id, turn_num=n, context_data={"user": f"新行动 {n}"}, state_diff={}
        )
    assert storage.get_turn(world_id, 1) is None
    saved = storage.export_world(world_id)
    storage.delete_world(world_id)
    storage.import_world(saved, world_id)

    prompts = {}

    def standard(messages):
        content = messages[0]["content"]
        if "原子事件" in content:
            prompts["events"] = content
            turn = 4 if "新行动 4" in content else 3
            return json.dumps([{"event": "新事件", "turn": turn}])
        prompts["recap" if "前情提要整理器" in content else "profile"] = content
        return "ok"

    def fail_profile(messages):
        return "" if "牌桌观察员" in messages[0]["content"] else standard(messages)

    fake_llm.set_response("standard", fail_profile)
    with pytest.raises(MemoryOperationError):
        await memory.consolidate(world_id, up_to_turn=3)
    assert backend.count(world_id) == 2
    assert not storage.get_world(world_id)["global_recap"]

    fake_llm.set_response("standard", standard)
    result = await memory.consolidate(world_id, up_to_turn=3)
    assert result.turns_solidified == [3]
    assert backend.count(world_id) == 3
    assert "玩家行动" not in prompts["events"]
    for field in ("recap", "profile"):
        assert "玩家行动 1" in prompts[field] and "玩家行动 2" in prompts[field]
        assert "玩家行动 3" not in prompts[field]
        assert "新行动 4" not in prompts[field]
    await memory.consolidate(world_id)
    assert "玩家行动" not in prompts["recap"] + prompts["profile"]
    assert backend.count(world_id) == 4

    # 二次回档再次撤销补写的摘要。第 1 轮已不在近程窗口，仍需参与下次固化。
    await rollback_world(storage, memory, world_id, 3)
    assert [t["turn_num"] for t in storage.get_pending_summary_turns(world_id, 3)] == [1, 2]
    await rollback_world(storage, memory, world_id, 2)
    assert storage.next_turn_num(world_id) == 2
    assert [t["turn_num"] for t in storage.get_pending_summary_turns(world_id, 3)] == [1]


def test_rollback_keeps_pruned_prefix_until_batch_leaves_window(tmp_db, world_id):
    from src.storage.storage import Storage

    storage = Storage(db=tmp_db, turns_window=3)
    _append_turns(storage, world_id, 3)
    storage.commit_consolidation(world_id, [1, 2, 3], global_recap="recap")
    storage.append_turn(world_id, turn_num=4)
    assert storage.get_turn(world_id, 1) is None
    storage.undo_from(world_id, 3)
    assert [t["turn_num"] for t in storage.get_pending_summary_turns(world_id, 3)] == [1, 2]

    storage.append_turn(world_id, turn_num=3)
    storage.commit_consolidation(world_id, [1, 2, 3], global_recap="updated")
    for n in (4, 5, 6):
        storage.append_turn(world_id, turn_num=n)
    assert storage.export_world(world_id)["pending_summary_turns"] == []


def test_undo_turn_restores_summary(storage, world_id):
    """单轮 undo_turn 同样恢复被污染批次的摘要与侧写。"""
    _append_turns(storage, world_id, 2)
    storage.update_world(world_id, global_recap="recap_0", table_profile="profile_0")
    storage.commit_consolidation(
        world_id, [1, 2], global_recap="recap_1", table_profile="profile_1"
    )
    storage.undo_turn(world_id, 2)
    assert storage.get_world(world_id)["global_recap"] == "recap_0"
    assert storage.get_world(world_id)["table_profile"] == "profile_0"


async def test_memory_consolidate_to_rollback_double_batch_full_chain(
    storage, world_id, fake_llm
):
    """真实 Memory.consolidate 双批固化后 rollback_world，摘要与侧写精确回到第一批。"""
    state = {"recap": 0}

    def standard(messages):
        content = messages[0]["content"]
        if "原子事件" in content:
            turns = re.findall(r"第(\d+)轮", content)
            return json.dumps(
                [
                    {"event": f"事件{t}", "turn": int(t)}
                    for t in turns
                ],
                ensure_ascii=False,
            )
        if "前情提要整理器" in content:
            state["recap"] += 1
            return f"recap_{state['recap']}"
        if "牌桌观察员" in content:
            return f"profile_{state['recap']}"
        return "fake-ok"

    fake_llm.set_response("standard", standard)
    storage.update_world(world_id, global_recap="recap_0", table_profile="profile_0")
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    _append_turns(storage, world_id, 2)
    first = await memory.consolidate(world_id)
    assert first.turns_solidified == [1, 2]
    assert storage.get_world(world_id)["global_recap"] == "recap_1"
    assert storage.get_world(world_id)["table_profile"] == "profile_1"

    storage.append_turn(
        world_id,
        turn_num=3,
        context_data={"user": "玩家行动 3", "kp": "守秘人回应 3"},
        state_diff={},
    )
    second = await memory.consolidate(world_id)
    assert second.turns_solidified == [3]
    assert storage.get_world(world_id)["global_recap"] == "recap_2"
    assert storage.get_world(world_id)["table_profile"] == "profile_2"

    await rollback_world(storage, memory, world_id, 3)
    world = storage.get_world(world_id)
    assert world["global_recap"] == "recap_1"
    assert world["table_profile"] == "profile_1"
    assert len(storage.export_world(world_id)["world_summary_history"]) == 1


def test_undo_turn_zero_preserves_summary(storage, world_id):
    """undo_turn(0) 无覆盖该轮的快照，不改摘要与侧写、不删快照。"""
    for turn in (0, 1, 2):
        storage.append_turn(world_id, turn_num=turn, state_diff={})
    storage.update_world(world_id, global_recap="recap_0", table_profile="profile_0")
    storage.commit_consolidation(
        world_id, [1, 2], global_recap="recap_1", table_profile="profile_1"
    )
    storage.undo_turn(world_id, 0)
    world = storage.get_world(world_id)
    assert world["global_recap"] == "recap_1"
    assert world["table_profile"] == "profile_1"
    assert len(storage.export_world(world_id)["world_summary_history"]) == 1


def test_undo_turn_uncovered_turn_preserves_summary(storage, world_id):
    """仅 [2, 4] 固化时 undo_turn(1) 不被该批覆盖，不改摘要。"""
    _append_turns(storage, world_id, 4)
    storage.update_world(world_id, global_recap="recap_0", table_profile="profile_0")
    storage.commit_consolidation(
        world_id, [2, 4], global_recap="recap_24", table_profile="profile_24"
    )
    storage.undo_turn(world_id, 1)
    world = storage.get_world(world_id)
    assert world["global_recap"] == "recap_24"
    assert world["table_profile"] == "profile_24"
    assert len(storage.export_world(world_id)["world_summary_history"]) == 1


def test_undo_turn_keeps_later_batch_then_undo_from_restores(
    storage, world_id
):
    """[1,2] 与 [3,4] 两批并存时单轮 undo_turn(2) 不破坏后续快照，undo_from(3) 仍回 r1。"""
    _append_turns(storage, world_id, 4)
    storage.update_world(world_id, global_recap="recap_0", table_profile="profile_0")
    storage.commit_consolidation(
        world_id, [1, 2], global_recap="recap_1", table_profile="profile_1"
    )
    storage.commit_consolidation(
        world_id, [3, 4], global_recap="recap_2", table_profile="profile_2"
    )

    storage.undo_turn(world_id, 2)
    world = storage.get_world(world_id)
    assert world["global_recap"] == "recap_2"
    assert world["table_profile"] == "profile_2"
    assert len(storage.export_world(world_id)["world_summary_history"]) == 2
    assert storage.get_turn(world_id, 2) is None

    storage.undo_from(world_id, 3)
    world = storage.get_world(world_id)
    assert world["global_recap"] == "recap_1"
    assert world["table_profile"] == "profile_1"
    summary_rows = storage.export_world(world_id)["world_summary_history"]
    assert len(summary_rows) == 1
    assert summary_rows[0]["first_turn_num"] == 1
    assert summary_rows[0]["last_turn_num"] == 2


async def test_rollback_world_deletes_traces_since(storage, world_id):
    """回档同步删除 turn >= start_turn 的 trace 文件，保留更早轮次。"""
    from src.webui.trace_engine import make_llm_request_event
    from src.webui.trace_store import get_trace_store

    _append_turns(storage, world_id, 3)
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)
    store = get_trace_store()
    for turn in (1, 2, 3):
        store.append(
            make_llm_request_event("smart", [], None, world_id=world_id, turn_num=turn)
        )

    await rollback_world(storage, memory, world_id, 2)
    assert store.load_turn(world_id, 1)
    assert store.load_turn(world_id, 2) == []
    assert store.load_turn(world_id, 3) == []
