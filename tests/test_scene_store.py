# -*- coding: utf-8 -*-
"""
@File     :   test_scene_store.py
@Desc     :   场景手记存储层测试：迁移 9 表结构、scene_notes 冷热双列 CRUD、活跃场景软状态、级联清理
@Note     :   所有用例走 conftest 独立临时库 + 900 测试段 world_id，不触碰真实 data/app.db；
             契约见 docs/Archivist设计.md 第四、七节（clues 与 revealed_clues 为 JSON 数组，
             revealed_clues=None 表示不改动该列）
"""

from __future__ import annotations

import pytest

from src.core.db import Database
from src.core.exceptions import WorldNotFoundError
from src.core.ids import make_world_id
from src.storage.storage import Storage

SCENE_KEY = "scene_0001"
MODULE = "test_module.docx"


def _clue(clue_id: str, gate: str = "搜查衣柜内部", truth: str = "衣柜里藏着血衣") -> dict:
    return {"id": clue_id, "gate": gate, "truth": truth, "retired": False}


# ====================================================================
# 迁移 9
# ====================================================================


def test_migration_9_creates_scene_notes_schema(storage, tmp_db):
    with tmp_db.read() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(scene_notes)")}
        world_cols = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(scene_notes)")}
    assert cols == {
        "world_id",
        "scene_key",
        "scene_name",
        "base_note",
        "clues",
        "revealed_clues",
        "arrival_snapshot",
        "updated_at_turn",
    }
    assert "active_scene_key" in world_cols
    assert "idx_scene_notes_world" in indexes
    assert tmp_db.user_version() == 10


def test_migration_9_tolerates_leftover_column(tmp_path):
    """旧库已带 active_scene_key 列（版本却是 8）时，预检须跳过 ALTER 而非抛 duplicate column。"""
    db = Database(tmp_path / "legacy.db")
    Storage(db=db)
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 8")  # 状态：模拟版本落后但结构已含该列的残留库
    Storage(db=db)  # 预检命中则不再 ALTER
    assert db.user_version() == 10


# ====================================================================
# scene_notes 冷热双列
# ====================================================================


def test_get_scene_note_missing_returns_none(storage, world_id):
    assert storage.get_scene_note(world_id, "scene_9999") is None


def test_upsert_scene_note_roundtrip(storage, world_id):
    note = storage.upsert_scene_note(
        world_id,
        SCENE_KEY,
        scene_name="玛丽家",
        base_note="# 场景手记：玛丽家\n\n### 1. 场景风貌与公开陈设\n- 环境基调：阴冷潮湿",
        clues=[_clue("clue_closet_blood")],
        arrival_snapshot="双层木构旧宅，窗帘紧闭",
        updated_at_turn=7,
    )
    assert note["world_id"] == world_id
    assert note["scene_key"] == SCENE_KEY
    assert note["scene_name"] == "玛丽家"
    assert note["clues"] == [_clue("clue_closet_blood")]  # JSON 列往返为结构
    assert note["revealed_clues"] == []
    assert note["arrival_snapshot"] == "双层木构旧宅，窗帘紧闭"
    assert note["updated_at_turn"] == 7
    assert storage.get_scene_note(world_id, SCENE_KEY)["clues"] == [_clue("clue_closet_blood")]


def test_upsert_scene_note_overwrites_base_note(storage, world_id):
    storage.upsert_scene_note(world_id, SCENE_KEY, scene_name="玛丽家", base_note="旧底稿")
    note = storage.upsert_scene_note(world_id, SCENE_KEY, scene_name="玛丽家", base_note="新底稿")
    assert note["base_note"] == "新底稿"
    assert len(storage.list_scene_notes(world_id)) == 1  # 同 key 覆盖而非新增行


def test_upsert_scene_note_revealed_none_keeps_existing(storage, world_id):
    """revealed_clues=None 表示本次不改动该列——重审写底稿时绝不能冲掉解锁记录。"""
    storage.upsert_scene_note(world_id, SCENE_KEY, revealed_clues=["clue_a"])
    note = storage.upsert_scene_note(world_id, SCENE_KEY, base_note="重审后的新描述")
    assert note["revealed_clues"] == ["clue_a"]
    assert note["base_note"] == "重审后的新描述"


def test_upsert_scene_note_missing_world_raises(storage):
    with pytest.raises(WorldNotFoundError):
        storage.upsert_scene_note(make_world_id(900, "ghost"), SCENE_KEY, base_note="x")


def test_upsert_scene_note_empty_key_raises(storage, world_id):
    """空 scene_key 会写出无法被 active_scene_key 指向的孤儿行，入口直接拒绝。"""
    with pytest.raises(ValueError):
        storage.upsert_scene_note(world_id, "", base_note="x")


def test_list_scene_notes_isolated_and_ordered(storage):
    a = make_world_id(900, "scene_a")
    b = make_world_id(900, "scene_b")
    storage.ensure_world(a, module_name=MODULE)
    storage.ensure_world(b, module_name=MODULE)
    storage.upsert_scene_note(a, "scene_0002", scene_name="二楼书房")
    storage.upsert_scene_note(a, "scene_0001", scene_name="门厅")
    storage.upsert_scene_note(b, "scene_0009", scene_name="别处")
    notes = storage.list_scene_notes(a)
    assert [n["scene_key"] for n in notes] == ["scene_0001", "scene_0002"]
    assert [n["scene_name"] for n in notes] == ["门厅", "二楼书房"]
    assert [n["scene_key"] for n in storage.list_scene_notes(b)] == ["scene_0009"]


def test_set_revealed_clues_dedupes(storage, world_id):
    storage.upsert_scene_note(world_id, SCENE_KEY, clues=[_clue("clue_a")])
    assert storage.set_revealed_clues(world_id, SCENE_KEY, ["clue_a", "clue_a", "clue_b"]) is True
    assert storage.get_scene_note(world_id, SCENE_KEY)["revealed_clues"] == ["clue_a", "clue_b"]


def test_set_revealed_clues_missing_scene_returns_false(storage, world_id):
    assert storage.set_revealed_clues(world_id, "scene_9999", ["clue_a"]) is False


# ====================================================================
# 活跃场景软状态（对齐 combat_runtime 范式）
# ====================================================================


def test_active_scene_key_default_and_set(storage, world_id):
    assert storage.get_active_scene_key(world_id) == ""
    storage.set_active_scene_key(world_id, SCENE_KEY)
    assert storage.get_active_scene_key(world_id) == SCENE_KEY
    storage.set_active_scene_key(world_id, "")  # 过渡态（路途/时间跳跃）允许清空
    assert storage.get_active_scene_key(world_id) == ""


def test_ensure_world_accepts_active_scene_key(storage):
    wid = make_world_id(900, "opening_scene")
    world = storage.ensure_world(wid, module_name=MODULE, active_scene_key="scene_0001")
    assert world["active_scene_key"] == "scene_0001"
    assert storage.get_active_scene_key(wid) == "scene_0001"


def test_update_world_partial_keeps_active_scene_key(storage, world_id):
    storage.set_active_scene_key(world_id, SCENE_KEY)
    storage.update_world(world_id, game_phase="COMBAT")  # 不传该字段即不改动
    assert storage.get_active_scene_key(world_id) == SCENE_KEY


def test_delete_world_cascades_scene_notes(storage, world_id, tmp_db):
    storage.upsert_scene_note(world_id, SCENE_KEY, scene_name="玛丽家")
    assert storage.delete_world(world_id) is True
    with tmp_db.read() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM scene_notes WHERE world_id = ?", (world_id,)
        ).fetchone()[0]
    assert left == 0
