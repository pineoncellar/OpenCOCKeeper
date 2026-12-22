# -*- coding: utf-8 -*-
"""
@File     :   test_table_profile.py
@Desc     :   玩家风格侧写测试：迁移 10 幂等、存储 CRUD 与存档保留、剖析摘要、后台双轨固化
@Note     :   走 conftest 独立临时库与 FakeLLM；side effect 断言覆盖 LLM 异常整批回退与机械轮保旧
"""

from __future__ import annotations

import json

import pytest

from src.core.exceptions import MemoryOperationError
from src.core.ids import make_world_id
from src.memory import FakeMemory, FakeMemoryBackend, Memory
from src.memory.interface import _render_player_dialogue
from src.storage.schema import MIGRATIONS, _migrate_table_profile
from src.tools import world_save as ws
from src.webui.db_inspector import api_get_world, api_list_worlds


class _Req:
    """极简 aiohttp.request 桩：只提供处理器实际读取的属性。"""

    def __init__(self, storage, *, match_info=None):
        self.app = {"storage": storage}
        self.query = {}
        self.match_info = match_info or {}


async def _json(resp) -> dict:
    return json.loads(resp.body.decode("utf-8"))


def _append_turns(storage, world_id: str, turns: list[dict]) -> None:
    """按列表顺序写入未固化轮次。"""
    for i, ctx in enumerate(turns, start=1):
        storage.append_turn(
            world_id, turn_num=i, context_data=ctx, state_diff={},
        )


def _dual_track_llm(messages):
    """按 prompt 区分事件提炼、recap 与侧写三条路径。"""
    content = messages[0]["content"]
    if "原子事件" in content:
        return '[{"event": "队伍在书房发现密信", "turn": 1}]'
    if "前情提要" in content:
        return "队伍进入旧宅，在书房发现密信。"
    if "玩家风格侧写" in content:
        return "行动节奏偏慢，重视氛围沉浸，解谜喜欢先观察再动手。"
    return "fake-ok"


def test_fake_backend_import_rag_accepts_mem0_payload():
    """真实 Mem0 导出的 payload 包装应还原出正文与轮次、地点、结局元数据。"""
    backend = FakeMemoryBackend()
    records = [
        {
            "id": "mem_a",
            "vector": [0.1, 0.2],
            "payload": {
                "memory": "守秘人记录的第一条事实",
                "turn_num": 3,
                "location": "书房",
            },
        },
        {
            "id": "mem_b",
            "vector": [],
            "payload": {
                "data": "终局后日谈片段",
                "turn_num": 7,
                "ending_type": "hd",
            },
        },
        {
            "id": "mem_c",
            "vector": [],
            "payload": {"text": "以 text 字段承载的记忆"},
        },
        {"id": "mem_d", "vector": [], "payload": {"other": "无正文"}},
    ]
    assert backend.import_rag(records, "world_mem0") == 3
    exported = backend.export_rag("world_mem0")
    assert [item["text"] for item in exported] == [
        "守秘人记录的第一条事实",
        "终局后日谈片段",
        "以 text 字段承载的记忆",
    ]
    assert exported[0]["turn_num"] == 3
    assert exported[0]["location"] == "书房"
    assert exported[1]["turn_num"] == 7
    assert exported[1]["ending_type"] == "hd"


# ============================================
# 迁移 10
# ============================================


def test_render_player_dialogue_skips_mechanical_turns():
    """（战斗轮自动推进）与 [KP 主动结团] 同属机械轮，不得污染玩家侧写素材。"""
    turns = [
        {"turn_num": 1, "context_data": {
            "user": "（战斗轮自动推进）", "assistant": "战斗继续"}},
        {"turn_num": 2, "context_data": {
            "user": "[KP 主动结团]", "assistant": "终局手记"}},
        {"turn_num": 3, "context_data": {
            "user": "我推开门", "assistant": "门后是走廊"}},
    ]
    rendered = _render_player_dialogue(turns)
    assert "（战斗轮自动推进）" not in rendered
    assert "[KP 主动结团]" not in rendered
    assert "我推开门" in rendered


def test_migration_10_appended_and_idempotent(storage, tmp_db):
    assert callable(MIGRATIONS[-1])
    with tmp_db.read() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
    assert "table_profile" in cols
    # 重复执行迁移 callable 不得因 duplicate column 抛错
    with tmp_db.transaction() as conn:
        _migrate_table_profile(conn)
    storage.migrate()
    with tmp_db.read() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
    assert "table_profile" in cols


# ============================================
# 存储层 CRUD 与存档恢复
# ============================================


def test_storage_table_profile_crud(storage, world_id):
    storage.update_world(world_id, table_profile="偏好慢节奏沉浸")
    assert storage.get_world(world_id)["table_profile"] == "偏好慢节奏沉浸"
    storage.update_world(world_id, global_recap="新提要")
    assert storage.get_world(world_id)["table_profile"] == "偏好慢节奏沉浸"
    storage.update_world(world_id, table_profile="")
    assert storage.get_world(world_id)["table_profile"] == ""


def test_storage_ensure_world_accepts_table_profile(storage):
    wid = make_world_id(900, "profile_init")
    world = storage.ensure_world(
        wid, module_name="test_module.docx", table_profile="初始侧写",
    )
    assert world["table_profile"] == "初始侧写"


def test_import_world_preserves_and_falls_back_profile(storage, world_id):
    storage.update_world(world_id, table_profile="玩家偏好快切直入")
    exported = storage.export_world(world_id)
    restored = make_world_id(900, "profile_restore")
    storage.import_world(exported, restored)
    assert storage.get_world(restored)["table_profile"] == "玩家偏好快切直入"
    # 旧存档无 table_profile 键时回落空串，不得触发 NOT NULL 失败
    legacy = json.loads(json.dumps(exported))
    legacy["world"].pop("table_profile", None)
    legacy_target = make_world_id(900, "profile_legacy")
    storage.import_world(legacy, legacy_target)
    assert storage.get_world(legacy_target)["table_profile"] == ""


async def test_world_save_roundtrip_keeps_table_profile(
    storage, world_id, tmp_path, monkeypatch
):
    backup_root = tmp_path / "backups"
    monkeypatch.setattr(ws, "_backup_root", lambda: backup_root)
    storage.update_world(world_id, table_profile="冷静理性，爱用盘外招")
    mem = FakeMemory(storage=storage)
    ws.save_world(storage, mem, world_id, "profile_save")
    restored = make_world_id(900, "profile_save_restore")
    await ws.restore_world(storage, mem, None, restored, "profile_save")
    assert storage.get_world(restored)["table_profile"] == "冷静理性，爱用盘外招"


# ============================================
# 数据剖析器摘要
# ============================================


async def test_db_inspector_lists_truncated_table_profile(storage, world_id):
    long_profile = "节奏快" * 80
    storage.update_world(world_id, table_profile=long_profile)
    data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in data["worlds"] if w["world_id"] == world_id)
    assert item["table_profile"] == long_profile[:120]
    detail = await _json(await api_get_world(_Req(storage, match_info={"id": world_id})))
    assert detail["world"]["table_profile"] == long_profile


# ============================================
# 后台双轨固化
# ============================================


async def test_consolidate_updates_recap_and_profile(storage, world_id, fake_llm):
    fake_llm.set_response("standard", _dual_track_llm)
    _append_turns(storage, world_id, [
        {"user": "我慢慢品茶观察窗外", "assistant": "雾气在杯口打转"},
    ])
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)

    result = await memory.consolidate(world_id)
    world = storage.get_world(world_id)
    assert result.recap_updated is True
    assert result.profile_updated is True
    assert result.ok is True
    assert result.brief()["profile"] is True
    assert world["global_recap"] == "队伍进入旧宅，在书房发现密信。"
    assert "行动节奏偏慢" in world["table_profile"]
    # 侧写 prompt 携带旧侧写与玩家真实发言
    profile_prompt = next(
        c["messages"][0]["content"]
        for c in fake_llm.calls
        if "玩家风格侧写" in c["messages"][0]["content"]
    )
    assert "我慢慢品茶观察窗外" in profile_prompt


async def test_consolidate_profile_uses_old_and_truncates(
    storage, world_id, fake_llm
):
    storage.update_world(world_id, table_profile="旧侧写")
    fake_llm.set_response("standard", _dual_track_llm)
    _append_turns(storage, world_id, [{"user": "一脚踹开卧室门"}])
    memory = Memory(
        backend=FakeMemoryBackend(), storage=storage, profile_max_chars=10,
    )
    await memory.consolidate(world_id)
    world = storage.get_world(world_id)
    assert len(world["table_profile"]) <= 10
    profile_prompt = next(
        c["messages"][0]["content"]
        for c in fake_llm.calls
        if "玩家风格侧写" in c["messages"][0]["content"]
    )
    assert "旧侧写" in profile_prompt


async def test_consolidate_mechanical_turns_keep_old_profile(
    storage, world_id, fake_llm
):
    storage.update_world(world_id, table_profile="原有侧写")

    def llm(messages):
        content = messages[0]["content"]
        if "玩家风格侧写" in content:
            raise AssertionError("机械轮不应调用侧写生成")
        if "原子事件" in content:
            return '[{"event": "KP 主动结团", "turn": 1}]'
        if "前情提要" in content:
            return "结团收尾提要。"
        return "fake-ok"

    fake_llm.set_response("standard", llm)
    _append_turns(storage, world_id, [
        {"user": "[KP 主动结团]", "assistant": "终局手记"},
        {"user": "   ", "assistant": "空输入占位"},
    ])
    memory = Memory(backend=FakeMemoryBackend(), storage=storage)

    result = await memory.consolidate(world_id)
    assert result.profile_updated is False
    assert result.recap_updated is True
    assert storage.get_world(world_id)["table_profile"] == "原有侧写"


async def test_consolidate_profile_failure_leaves_no_side_effects(
    storage, world_id, fake_llm
):
    storage.update_world(world_id, global_recap="旧提要", table_profile="旧侧写")
    backend = FakeMemoryBackend()

    def llm(messages):
        content = messages[0]["content"]
        if "原子事件" in content:
            return '[{"event": "队伍发现密信", "turn": 1}]'
        if "前情提要" in content:
            return "新提要"
        if "玩家风格侧写" in content:
            return RuntimeError("profile boom")
        return "fake-ok"

    fake_llm.set_response("standard", llm)
    _append_turns(storage, world_id, [{"user": "我检查书桌抽屉"}])
    memory = Memory(backend=backend, storage=storage)

    with pytest.raises(MemoryOperationError):
        await memory.consolidate(world_id)
    world = storage.get_world(world_id)
    assert backend.count(world_id) == 0
    assert world["global_recap"] == "旧提要"
    assert world["table_profile"] == "旧侧写"
    assert len(storage.get_unsolidified_turns(world_id)) == 1
