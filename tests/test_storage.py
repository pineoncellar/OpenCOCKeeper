# -*- coding: utf-8 -*-
"""
@File     :   test_storage.py
@Desc     :   存储层测试：世界/实体/轮次/历史 CRUD、回档、窗口裁剪、世界隔离、级联删除、schema 迁移
@Note     :   所有用例走 conftest 的独立临时库 + 900 测试段 world_id，不影响真实 data/app.db
"""

from __future__ import annotations

import pytest

from src.core.db import Database
from src.core.exceptions import (
    EntityNotFoundError,
    StorageError,
    TurnNotFoundError,
    WorldNotFoundError,
)
from src.core.ids import make_entity_id, make_world_id
from src.storage.schema import MIGRATIONS
from src.storage.storage import Storage


# ====================================================================
# 世界
# ====================================================================


def test_ensure_world_defaults(storage):
    wid = make_world_id(900, "alpha")
    world = storage.ensure_world(wid, module_name="test_module.docx")
    assert world["world_id"] == wid
    assert world["player_ids"] == []
    assert world["game_phase"] == "EXPLORATION"
    assert world["global_flags"] == {}
    assert world["global_recap"] == ""  # 迁移 1 补列后默认空串
    assert world["module_name"] == "test_module.docx"  # 迁移 3：世界绑定模组


def test_ensure_world_idempotent(storage):
    wid = make_world_id(900, "beta")
    first = storage.ensure_world(wid, module_name="test_module.docx", player_ids=["player_01"])
    second = storage.ensure_world(wid, module_name="test_module.docx", player_ids=["player_99"])  # 已存在则忽略
    assert first["player_ids"] == ["player_01"]
    assert second["player_ids"] == ["player_01"]


def test_update_world_global_recap(storage, world_id):
    storage.update_world(world_id, global_recap="队伍在耳室发现卡纳的日记")
    assert storage.get_world(world_id)["global_recap"] == "队伍在耳室发现卡纳的日记"
    storage.update_world(world_id, global_recap="")  # 传空串主动清空
    assert storage.get_world(world_id)["global_recap"] == ""


def test_update_world_partial_keeps_others(storage, world_id):
    storage.update_world(world_id, game_phase="COMBAT")
    world = storage.get_world(world_id)
    assert world["game_phase"] == "COMBAT"
    assert world["global_flags"] == {}
    assert world["global_recap"] == ""


def test_get_world_missing_returns_none(storage):
    assert storage.get_world(make_world_id(900, "nope")) is None


# ====================================================================
# 世界隔离：不同世界数据互不可见
# ====================================================================


def test_world_isolation(storage):
    a = make_world_id(900, "world_a")
    b = make_world_id(900, "world_b")
    storage.ensure_world(a, module_name="test_module.docx", global_recap="A 的提要")
    storage.ensure_world(b, module_name="test_module.docx", global_recap="B 的提要")
    storage.create_entity(a, "player_01", "PC", "费莉西蒂", hp=10)
    storage.append_turn(a, turn_num=1, state_diff={"numeric_changes": {"player_01.hp": -5}})
    storage.append_history(a, "user", "A 的对话")

    assert storage.get_entities(b) == []
    assert storage.get_world(b)["global_recap"] != storage.get_world(a)["global_recap"]
    assert storage.get_turn(b, 1) is None
    assert storage.query_history(b) == []


# ====================================================================
# 实体
# ====================================================================


def test_entity_crud_and_stats(storage, world_id):
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂", hp=10, hp_max=12,
                          attributes_and_skills={"侦查": 60}, inventory=[{"name": "手电筒"}])
    storage.adjust_stat(world_id, "player_01", "hp", -4)
    assert storage.get_entity(world_id, "player_01")["hp"] == 6
    storage.update_entity(world_id, "player_01", tags=["手臂流血"])
    assert storage.get_entity(world_id, "player_01")["tags"] == ["手臂流血"]
    storage.delete_entity(world_id, "player_01")
    assert storage.get_entity(world_id, "player_01") is None


def test_entity_requires_world(storage):
    with pytest.raises(WorldNotFoundError):
        storage.create_entity(make_world_id(900, "ghost"), "player_01", "PC", "x")


def test_entity_unknown_field_rejected(storage, world_id):
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂")
    with pytest.raises(ValueError):
        storage.update_entity(world_id, "player_01", hp="not-int")


def test_tags_add_remove(storage, world_id):
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂")
    storage.add_tag(world_id, "player_01", "临时发狂:纵火狂")
    storage.add_tag(world_id, "player_01", "临时发狂:纵火狂")  # 去重
    assert storage.get_entity(world_id, "player_01")["tags"] == ["临时发狂:纵火狂"]
    storage.remove_tag(world_id, "player_01", "临时发狂:纵火狂")
    assert storage.get_entity(world_id, "player_01")["tags"] == []


def test_entity_background_crud(storage, world_id):
    """背景列（迁移 4）存取：create 携带背景 JSON，get 还原 dict，update 可整体替换。"""
    bg = {
        "appearance_desc": "略卷的蓝褐色长发，绑成高马尾",
        "belief": "真正的力量，不在于驱散自身的阴影",
        "significant_person": "失踪的马瑟斯先生",
        "significant_place": "马瑟斯的事务所",
        "cherished_possession": "唯一一张和塞恩的合影",
        "trait": "言语温和，保持医者的距离",
        "injury_scar": "无",
        "phobias_manias": "无",
        "full_backstory": "费莉西蒂·利丝的少女时代……",
    }
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂", background=bg)
    assert storage.get_entity(world_id, "player_01")["background"] == bg
    storage.update_entity(world_id, "player_01", background={"belief": "新信念"})
    assert storage.get_entity(world_id, "player_01")["background"] == {"belief": "新信念"}


def test_entity_background_defaults_empty(storage, world_id):
    """不传 background 时默认空 dict（迁移 4 默认 '{}'）。"""
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂")
    assert storage.get_entity(world_id, "player_01")["background"] == {}


def test_entity_occupation_crud(storage, world_id):
    """职业列（迁移 5）：create 携带 occupation，get 返回，update 可改。"""
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂", occupation="医生")
    assert storage.get_entity(world_id, "player_01")["occupation"] == "医生"
    storage.update_entity(world_id, "player_01", occupation="私家侦探")
    assert storage.get_entity(world_id, "player_01")["occupation"] == "私家侦探"


def test_entity_occupation_defaults_empty(storage, world_id):
    """不传 occupation 时默认为空串。"""
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂")
    assert storage.get_entity(world_id, "player_01")["occupation"] == ""


# ====================================================================
# 轮次 / 回档
# ====================================================================


def test_append_and_get_turn(storage, world_id):
    storage.append_turn(world_id, turn_num=1, context_data={"user": "hi"},
                        state_diff={"numeric_changes": {"player_01.hp": -5}})
    turn = storage.get_turn(world_id, 1)
    assert turn["turn_num"] == 1
    assert turn["state_diff"]["numeric_changes"] == {"player_01.hp": -5}


def test_recent_window_prunes_old_turns(storage, world_id):
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂")
    storage = Storage(db=storage.db, turns_window=3)  # 用更小窗口便于断言
    for n in range(1, 6):
        storage.append_turn(world_id, turn_num=n, state_diff={"numeric_changes": {}})
    turns = storage.get_recent_turns(world_id)
    assert [t["turn_num"] for t in turns] == [3, 4, 5]
    assert storage.get_turn(world_id, 1) is None  # 超窗不可回档


def test_undo_turn_restores_state(storage, world_id):
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂", hp=10)
    storage.add_tag(world_id, "player_01", "手臂流血")
    storage.append_turn(
        world_id, turn_num=1,
        state_diff={"numeric_changes": {"player_01.hp": -6},
                    "tags": {"player_01": {"added": ["手臂流血"], "removed": []}},
                    "inventory": {"player_01": {"added": [{"name": "火柴"}], "removed": []}}},
    )
    # 本轮内把 hp 扣到 4
    storage.adjust_stat(world_id, "player_01", "hp", -6)
    assert storage.get_entity(world_id, "player_01")["hp"] == 4
    storage.undo_turn(world_id, 1)
    entity = storage.get_entity(world_id, "player_01")
    assert entity["hp"] == 10
    assert entity["tags"] == []
    assert entity["inventory"] == []
    assert storage.get_turn(world_id, 1) is None  # 撤销后轮次记录被删除


def test_undo_inventory_removes_by_name(storage, world_id):
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂")
    storage.append_turn(
        world_id, turn_num=1,
        state_diff={"numeric_changes": {},
                    "tags": {}, "inventory": {"player_01": {"added": [{"name": "火柴"}], "removed": []}}},
    )
    storage.update_entity(world_id, "player_01", inventory=[{"name": "火柴"}, {"name": "手电筒"}])
    storage.undo_turn(world_id, 1)
    assert storage.get_entity(world_id, "player_01")["inventory"] == [{"name": "手电筒"}]


def test_undo_missing_turn_raises(storage, world_id):
    with pytest.raises(TurnNotFoundError):
        storage.undo_turn(world_id, 99)


# ====================================================================
# 历史冷备
# ====================================================================


def test_history_append_and_query(storage, world_id):
    storage.append_history(world_id, "user", "第一句")
    storage.append_history(world_id, "assistant", "第二句")
    rows = storage.query_history(world_id)
    assert [r["content"] for r in rows] == ["第一句", "第二句"]
    after = storage.query_history(world_id, since_id=1)
    assert [r["content"] for r in after] == ["第二句"]
    assert storage.query_history(world_id, limit=1)[0]["content"] == "第一句"


# ====================================================================
# 级联删除
# ====================================================================


def test_delete_world_cascades(storage):
    wid = make_world_id(900, "cascade")
    storage.ensure_world(wid, module_name="test_module.docx")
    storage.create_entity(wid, "player_01", "PC", "费莉西蒂")
    storage.append_turn(wid, turn_num=1, state_diff={"numeric_changes": {}})
    storage.append_history(wid, "user", "内容")
    assert storage.delete_world(wid) is True
    assert storage.get_world(wid) is None
    assert storage.get_entities(wid) == []
    assert storage.get_turn(wid, 1) is None
    assert storage.query_history(wid) == []


# ====================================================================
# schema 迁移：旧库补 global_recap 列
# ====================================================================


def test_migration_adds_global_recap_to_old_db(tmp_path):
    # 模拟存量库：仅应用迁移 0，再走 Storage 自动迁移补齐
    db = Database(tmp_path / "old.db")
    db.migrate(MIGRATIONS[:1])
    assert db.user_version() == 1
    s = Storage(db=db)  # 触发迁移 1 + 迁移 2
    assert db.user_version() == len(MIGRATIONS)
    conn = db.connect()
    world_cols = [r[1] for r in conn.execute("PRAGMA table_info(world_state)")]
    turn_cols = [r[1] for r in conn.execute("PRAGMA table_info(recent_turns)")]
    conn.close()
    assert "global_recap" in world_cols  # 迁移 1：宏观前情提要列
    assert "solidified" in turn_cols  # 迁移 2：固化进度标记列
    assert "module_name" in world_cols  # 迁移 3：世界绑定模组列
    wid = make_world_id(900, "migrated")
    s.ensure_world(wid, module_name="test_module.docx")
    assert s.get_world(wid)["global_recap"] == ""
    assert s.get_world(wid)["module_name"] == "test_module.docx"


# ====================================================================
# 迁移 13：移除旧场景表、scene_state 列与旧存档兼容导入
# ====================================================================


def test_migration_13_drops_scene_notes_and_adds_scene_state(tmp_path):
    """迁移 13 从 12 版旧库平滑升级：旧场景表移除，时空坐标列默认空字典。"""
    db = Database(tmp_path / "v12.db")
    db.migrate(MIGRATIONS[:12])
    assert db.user_version() == 12
    s = Storage(db=db)
    assert db.user_version() == len(MIGRATIONS)
    conn = db.connect()
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    world_cols = {r[1] for r in conn.execute("PRAGMA table_info(world_state)")}
    storylet_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(world_storylets)")
    }
    conn.close()
    assert "scene_notes" not in tables
    assert "world_summary_history" in tables
    assert "scene_state" in world_cols
    assert "scope" in storylet_cols

    wid = make_world_id(900, "migrated13")
    s.ensure_world(wid, module_name="test_module.docx")
    assert s.get_world(wid)["scene_state"] == {}
    assert s.get_scene_state(wid) == {}


def test_migration_15_adds_pending_summary_turns(tmp_path):
    db = Database(tmp_path / "v14.db")
    db.migrate(MIGRATIONS[:14])
    assert db.user_version() == 14
    storage = Storage(db=db)
    assert db.user_version() == len(MIGRATIONS)  # 状态：自动升到最新版（含迁移 16）
    assert storage.get_pending_summary_turns("missing", 1) == []
    assert db.migrate(MIGRATIONS) == len(MIGRATIONS)


def test_migration_14_adds_world_summary_history_and_idempotent(tmp_path):
    """迁移 14：13 版旧库升级建摘要快照表与索引，重复 migrate 保持幂等。"""
    db = Database(tmp_path / "v13.db")
    db.migrate(MIGRATIONS[:13])
    assert db.user_version() == 13
    Storage(db=db)
    assert db.user_version() == len(MIGRATIONS)
    assert db.migrate(MIGRATIONS) == len(MIGRATIONS)
    conn = db.connect()
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    indexes = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        )
    }
    cols = [r[1] for r in conn.execute("PRAGMA table_info(world_summary_history)")]
    conn.close()
    assert "world_summary_history" in tables
    assert "idx_world_summary_history_turn" in indexes
    assert cols == [
        "id", "world_id", "first_turn_num", "last_turn_num",
        "prev_global_recap", "prev_table_profile",
    ]


def test_import_legacy_world_data_defaults(storage, world_id):
    """兼容旧存档 JSON：忽略多余 scene_notes 键，补 scope 与 scene_state 默认值。"""
    storage.seed_storylets(world_id, [{"id": "s_old", "when": "旧卡", "content": "旧文"}])
    data = storage.export_world(world_id)
    data["scene_notes"] = [{"scene_key": "scene_0001", "base_note": "旧手记"}]
    data["world"].pop("scene_state", None)
    for row in data["world_storylets"]:
        row.pop("scope", None)
    target = make_world_id(900, "legacy_import")
    storage.import_world(data, target)
    assert storage.get_world(target)["scene_state"] == {}
    assert storage.get_scene_state(target) == {}
    assert storage.get_storylet(target, "s_old")["scope"] == "全局"


def test_create_entity_san_day_tracking_default_and_explicit(storage, world_id):
    """迁移 16：未传 san_day_start 时默认对齐 san、
    san_day_loss 默认 0；显式传入则原样落库。"""
    storage.create_entity(world_id, "player_01", "PC", "费莉西蒂", san=55, san_max=99)
    default_row = storage.get_entity(world_id, "player_01")
    assert default_row["san_day_start"] == 55  # 状态：默认取当前 san 作为当日起始值
    assert default_row["san_day_loss"] == 0
    storage.create_entity(
        world_id, "npc_01", "NPC", "酒保",
        san=40, san_max=60, san_day_start=70, san_day_loss=13,
    )
    explicit_row = storage.get_entity(world_id, "npc_01")
    assert explicit_row["san_day_start"] == 70
    assert explicit_row["san_day_loss"] == 13


def test_san_day_columns_undo_roundtrip(storage, world_id):
    """走 numeric_changes 改 san_day_start / san_day_loss 后，
    undo_turn 能精确还原两列。"""
    storage.create_entity(
        world_id, "player_01", "PC", "费莉西蒂",
        san=55, san_max=99, san_day_start=60, san_day_loss=5,
    )
    storage.commit_turn(
        world_id, 1,
        state_diff={
            "numeric_changes": {
                "player_01.san_day_start": -8,
                "player_01.san_day_loss": 9,
            }
        },
    )
    changed = storage.get_entity(world_id, "player_01")
    assert changed["san_day_start"] == 52
    assert changed["san_day_loss"] == 14
    storage.undo_turn(world_id, 1)
    restored = storage.get_entity(world_id, "player_01")
    assert restored["san_day_start"] == 60  # 状态：回档精确还原当日起始理智
    assert restored["san_day_loss"] == 5


def test_export_import_san_day_columns_and_legacy_fallback(storage, world_id):
    """导出/导入保留两列；删掉两键模拟老存档时，分别回落 san 与 0。"""
    storage.create_entity(
        world_id, "player_01", "PC", "费莉西蒂",
        san=55, san_max=99, san_day_start=61, san_day_loss=7,
    )
    data = storage.export_world(world_id)
    target = make_world_id(900, "san_day_import")
    storage.import_world(data, target)
    imported = storage.get_entity(target, "player_01")
    assert imported["san_day_start"] == 61  # 状态：新存档两列原样迁移
    assert imported["san_day_loss"] == 7
    legacy = storage.export_world(world_id)
    for row in legacy["entities"]:  # 状态：移除两列模拟迁移 16 前的老存档
        row.pop("san_day_start", None)
        row.pop("san_day_loss", None)
    legacy_target = make_world_id(900, "san_day_legacy")
    storage.import_world(legacy, legacy_target)
    fallback = storage.get_entity(legacy_target, "player_01")
    assert fallback["san_day_start"] == 55  # 状态：缺键回落当前 san
    assert fallback["san_day_loss"] == 0
