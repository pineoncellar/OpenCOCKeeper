# -*- coding: utf-8 -*-
"""
@File     :   test_scene_store.py
@Desc     :   场景手记存储层测试：迁移 9 建表、迁移 12 重建 6 列、scene_notes CRUD、活跃场景软状态、级联清理
@Note     :   所有用例走 conftest 独立临时库 + 900 测试段 world_id，不触碰真实 data/app.db；
             契约见 docs/Archivist设计.md：scene_notes 仅保留 6 列客观资料与软状态
"""

from __future__ import annotations

import pytest

from src.core.db import Database
from src.core.exceptions import WorldNotFoundError
from src.core.ids import make_world_id
from src.storage.diff import empty_diff, is_empty
from src.storage.schema import MIGRATIONS
from src.storage.storage import Storage

SCENE_KEY = "scene_0001"
MODULE = "test_module.docx"
SCENE_NOTE_COLUMNS = {
    "world_id",
    "scene_key",
    "scene_name",
    "base_note",
    "arrival_snapshot",
    "updated_at_turn",
}


# ====================================================================
# 迁移 9 与迁移 12
# ====================================================================


def test_migration_12_scene_notes_schema(storage, tmp_db):
    with tmp_db.read() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(scene_notes)")}
        world_cols = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(scene_notes)")}
    assert cols == SCENE_NOTE_COLUMNS
    assert "active_scene_key" in world_cols
    assert "idx_scene_notes_world" in indexes
    assert tmp_db.user_version() == 12


def test_migration_9_tolerates_leftover_column(tmp_path):
    """旧库已带 active_scene_key 列（版本却是 8）时，预检须跳过 ALTER 而非抛 duplicate column。"""
    db = Database(tmp_path / "legacy.db")
    Storage(db=db)
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 8")  # 状态：模拟版本落后但结构已含该列的残留库
    Storage(db=db)  # 预检命中则不再 ALTER
    assert db.user_version() == 12


def test_migration_12_rebuilds_scene_notes_and_is_idempotent(tmp_path):
    """迁移 11 旧库带线索列时重建为精确 6 列并保留数据；重复执行保持幂等。"""
    db = Database(tmp_path / "legacy_scene.db")
    db.migrate(MIGRATIONS[:11])
    assert db.user_version() == 11
    with db.transaction() as conn:
        conn.execute("INSERT INTO world_state (world_id) VALUES (?)", ("world_legacy",))
        conn.execute(
            "INSERT INTO scene_notes (world_id, scene_key, scene_name, base_note, "
            "clues, revealed_clues, arrival_snapshot, updated_at_turn) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "world_legacy",
                SCENE_KEY,
                "玛丽家",
                "旧底稿",
                '[{"id": "clue_a"}]',
                '["clue_a"]',
                "双层木构旧宅",
                4,
            ),
        )
    assert db.migrate(MIGRATIONS) == 12
    with db.read() as conn:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(scene_notes)")]
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(scene_notes)")}
        row = conn.execute(
            "SELECT * FROM scene_notes WHERE world_id = ? AND scene_key = ?",
            ("world_legacy", SCENE_KEY),
        ).fetchone()
    assert cols == [
        "world_id",
        "scene_key",
        "scene_name",
        "base_note",
        "arrival_snapshot",
        "updated_at_turn",
    ]
    assert "idx_scene_notes_world" in indexes
    assert dict(row) == {
        "world_id": "world_legacy",
        "scene_key": SCENE_KEY,
        "scene_name": "玛丽家",
        "base_note": "旧底稿",
        "arrival_snapshot": "双层木构旧宅",
        "updated_at_turn": 4,
    }
    # 状态：回拨版本号重跑迁移 12，预检命中 6 列后应直接返回，不破坏数据
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 11")
    assert db.migrate(MIGRATIONS) == 12
    with db.read() as conn:
        cols_again = [row[1] for row in conn.execute("PRAGMA table_info(scene_notes)")]
        count = conn.execute("SELECT COUNT(*) FROM scene_notes").fetchone()[0]
    assert cols_again == cols
    assert count == 1


# ====================================================================
# diff 三分区
# ====================================================================


def test_empty_diff_has_only_three_partitions():
    diff = empty_diff()
    assert set(diff) == {"numeric_changes", "tags", "inventory"}
    assert is_empty(diff) is True


# ====================================================================
# scene_notes CRUD
# ====================================================================


def test_get_scene_note_missing_returns_none(storage, world_id):
    assert storage.get_scene_note(world_id, "scene_9999") is None


def test_upsert_scene_note_roundtrip(storage, world_id):
    note = storage.upsert_scene_note(
        world_id,
        SCENE_KEY,
        scene_name="玛丽家",
        base_note="# 场景手记：玛丽家\n\n### 1. 场景风貌与公开陈设\n- 环境基调：阴冷潮湿",
        arrival_snapshot="双层木构旧宅，窗帘紧闭",
        updated_at_turn=7,
    )
    assert note["world_id"] == world_id
    assert note["scene_key"] == SCENE_KEY
    assert note["scene_name"] == "玛丽家"
    assert note["arrival_snapshot"] == "双层木构旧宅，窗帘紧闭"
    assert note["updated_at_turn"] == 7
    assert set(note) == SCENE_NOTE_COLUMNS
    assert (
        storage.get_scene_note(world_id, SCENE_KEY)["base_note"]
        == note["base_note"]
    )


def test_upsert_scene_note_overwrites_base_note(storage, world_id):
    storage.upsert_scene_note(world_id, SCENE_KEY, scene_name="玛丽家", base_note="旧底稿")
    note = storage.upsert_scene_note(world_id, SCENE_KEY, scene_name="玛丽家", base_note="新底稿")
    assert note["base_note"] == "新底稿"
    assert len(storage.list_scene_notes(world_id)) == 1  # 同 key 覆盖而非新增行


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


def test_undo_ignores_legacy_scene_clues_diff(storage, world_id):
    """历史 state_diff 含已废弃的 scene_clues 分区时，回档须正常撤销数值并安全忽略旧键。"""
    storage.create_entity(world_id, "pc_01", "pc", "费莉西蒂", hp=10, hp_max=10)
    legacy_diff = {
        "numeric_changes": {"pc_01.hp": -2},
        "tags": {},
        "inventory": {},
        "scene_clues": {"scene_0001": {"added": ["old_clue"], "removed": []}},
    }
    storage.commit_turn(
        world_id,
        1,
        context_data={"user": "搜查", "assistant": "受伤"},
        state_diff=legacy_diff,
    )
    assert storage.get_entity(world_id, "pc_01")["hp"] == 8

    undone = storage.undo_turn(world_id, 1)
    assert undone is not None
    assert storage.get_entity(world_id, "pc_01")["hp"] == 10
