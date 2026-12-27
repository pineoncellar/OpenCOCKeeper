# -*- coding: utf-8 -*-
"""
@File     :   test_storylets_storage.py
@Desc     :   步骤 1 存储层测试：迁移 13 幂等、Storylets 分组/检索与精确回档、
             场景时空坐标多轮精确回档与旧存档兼容导入
@Note     :   全程使用 conftest 的独立临时库与 900 段 world_id，不触碰真实 data/app.db
"""

from __future__ import annotations

from src.core.db import Database
from src.memory.fake import FakeMemory
from src.storage.schema import MIGRATIONS
from src.storage.storage import Storage
from src.tools import world_save as ws


def _cards_without_world(rows):
    """去掉 world_id 后比较卡片内容，用于改名恢复断言。"""
    return [{k: v for k, v in r.items() if k != "world_id"} for r in rows]


def _sample_items():
    return [
        {
            "id": "s_visit",
            "title": "拜访事务所",
            "when": "玩家决定前往事务所调查",
            "content": "事务所门廊的铜牌已经发绿。",
            "repeatable": False,
            "scope": "事务所",
        },
        {
            "id": "s_rumor",
            "title": "街头传闻",
            "when": "玩家在酒馆打听消息",
            "content": "酒保压低声音说起码头失踪案。",
            "repeatable": True,
        },
    ]


# ====================================================================
# 迁移 11 与迁移 13
# ====================================================================


def test_migration_13_tables_and_idempotent(tmp_path):
    """旧库补齐迁移 13 后两表齐备、旧场景表移除，重复 migrate 不报错。"""
    db = Database(tmp_path / "old_storylets.db")
    db.migrate(MIGRATIONS[:11])
    assert db.user_version() == 11
    s = Storage(db=db)
    assert db.user_version() == len(MIGRATIONS)
    s.migrate()  # 状态：重复迁移保持幂等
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
    storylet_cols = [r[1] for r in conn.execute("PRAGMA table_info(world_storylets)")]
    history_cols = [r[1] for r in conn.execute("PRAGMA table_info(storylet_history)")]
    world_cols = [r[1] for r in conn.execute("PRAGMA table_info(world_state)")]
    conn.close()
    assert {"world_storylets", "storylet_history", "world_summary_history"} <= tables
    assert "scene_notes" not in tables
    assert {
        "idx_world_storylets_status",
        "idx_world_storylets_scope",
        "idx_storylet_history_turn",
        "idx_world_summary_history_turn",
    } <= indexes
    assert "idx_scene_notes_world" not in indexes
    assert storylet_cols == [
        "world_id", "id", "title", "when_cond", "content", "repeatable",
        "status", "source", "updated_at_turn", "scope",
    ]
    assert history_cols == [
        "id", "world_id", "turn_num", "storylet_id", "prev_row_json",
    ]
    assert "scene_state" in world_cols
    # 状态：回拨版本号重跑迁移 13/14，对象已存在仍须幂等不报错
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 12")
    assert db.migrate(MIGRATIONS) == len(MIGRATIONS)


# ====================================================================
# seed / list / get
# ====================================================================


def test_seed_storylets_idempotent_and_filters_dirty(storage, world_id):
    """克隆幂等、脏项跳过、排序与 repeatable 解码正确。"""
    items = _sample_items() + [
        {"id": "", "when": "缺 id", "content": "x"},
        {"id": "s_empty_when", "when": "   ", "content": "x"},
    ]
    assert storage.seed_storylets(world_id, items, turn_num=0) == 2
    assert storage.seed_storylets(world_id, items, turn_num=0) == 0
    rows = storage.list_storylets(world_id)
    assert [r["id"] for r in rows] == ["s_rumor", "s_visit"]
    by_id = {r["id"]: r for r in rows}
    assert by_id["s_visit"]["repeatable"] is False
    assert by_id["s_rumor"]["repeatable"] is True
    assert by_id["s_visit"]["status"] == "active"
    assert by_id["s_visit"]["source"] == "module"
    assert by_id["s_visit"]["when_cond"] == "玩家决定前往事务所调查"
    assert by_id["s_visit"]["scope"] == "事务所"
    assert by_id["s_rumor"]["scope"] == "全局"
    assert storage.get_storylet(world_id, "s_visit")["title"] == "拜访事务所"
    assert storage.get_storylet(world_id, "missing") is None


def test_storylets_scope_filter_search_and_batch_get(storage, world_id):
    """scope 过滤、本地检索与按 ID 批量读取均按归一化分组工作。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {
                "op": "add",
                "id": "s_funeral",
                "scope": "葬礼现场",
                "title": "葬礼上的低语",
                "when": "玩家靠近灵堂",
                "content": "神父的祷词里混着一声冷笑。",
                "repeatable": False,
            },
            {
                "op": "add",
                "id": "s_default_scope",
                "scope": "   ",
                "title": "街头布告",
                "when": "玩家查看布告栏",
                "content": "悬赏启事已经被人撕去一角。",
                "repeatable": False,
            },
        ],
    )
    funeral = storage.list_storylets(world_id, scope="葬礼现场")
    assert [r["id"] for r in funeral] == ["s_funeral"]
    assert storage.get_storylet(world_id, "s_default_scope")["scope"] == "全局"
    assert storage.list_storylets(world_id, status="active", scope="全局")

    found = storage.search_storylets(world_id, query="冷笑")
    assert [r["id"] for r in found] == ["s_funeral"]
    assert [r["id"] for r in storage.search_storylets(world_id, scope="事务所")] == [
        "s_visit"
    ]
    assert storage.search_storylets(world_id, query="不存在的词") == []
    assert storage.search_storylets(world_id, limit=1)
    assert len(storage.search_storylets(world_id, limit=1)) == 1
    assert storage.search_storylets(world_id, limit=0) == []

    batch = storage.get_storylets_by_ids(
        world_id, ["s_funeral", "missing", "s_visit", "s_funeral"]
    )
    assert [r["id"] for r in batch] == ["s_funeral", "s_visit"]
    assert storage.get_storylets_by_ids(world_id, []) == []


def test_storylet_scope_update_and_history_restore(storage, world_id):
    """scope 更新保留/改写及快照回档完整还原，add 缺省回落全局。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    before = storage.get_storylet(world_id, "s_visit")
    storage.append_turn(world_id, turn_num=1, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "update", "id": "s_visit", "scope": "玛丽家", "content": "改写"},
            {"op": "update", "id": "s_rumor", "scope": "", "content": "保留分组"},
        ],
    )
    assert storage.get_storylet(world_id, "s_visit")["scope"] == "玛丽家"
    assert storage.get_storylet(world_id, "s_rumor")["scope"] == "全局"
    storage.undo_turn(world_id, 1)
    assert storage.get_storylet(world_id, "s_visit") == before
    assert storage.list_storylets(world_id) == [
        storage.get_storylet(world_id, "s_rumor"),
        before,
    ]


def test_scene_state_merge_and_consecutive_undo_turn(storage, world_id):
    """scene_state 合并规范化、commit_turn 自动记前值，连续 undo_turn 精确回档。"""
    assert storage.get_scene_state(world_id) == {}
    storage.set_scene_state(
        world_id,
        {"time": "黄昏", "location": "事务所", "present": "费莉西蒂", "junk": "忽略"},
    )
    assert storage.get_scene_state(world_id) == {
        "time": "黄昏",
        "location": "事务所",
        "present": "费莉西蒂",
    }
    storage.set_scene_state(world_id, {"location": "玛丽家"})
    merged = storage.get_scene_state(world_id)
    assert merged == {"time": "黄昏", "location": "玛丽家", "present": "费莉西蒂"}

    t1 = storage.commit_turn(
        world_id,
        1,
        state_diff={"numeric_changes": {}, "tags": {}, "inventory": {}},
        context_data={
            "scene_state": {"time": "夜", "location": "玛丽家", "present": "玛丽"},
        },
    )
    assert t1["context_data"]["prev_scene_state"] == merged
    assert t1["context_data"]["scene_state"]["location"] == "玛丽家"
    assert t1["state_diff"] == {"numeric_changes": {}, "tags": {}, "inventory": {}}
    after_t1 = storage.get_scene_state(world_id)
    assert after_t1 == {"time": "夜", "location": "玛丽家", "present": "玛丽"}

    t2 = storage.commit_turn(
        world_id,
        2,
        state_diff={"numeric_changes": {}, "tags": {}, "inventory": {}},
        context_data={"scene_state": {"location": "地下室"}},
    )
    assert t2["context_data"]["prev_scene_state"] == after_t1
    after_t2 = storage.get_scene_state(world_id)
    assert after_t2 == {"time": "夜", "location": "地下室", "present": "玛丽"}

    storage.commit_turn(world_id, 3, state_diff={}, context_data={"user": "等待"})
    storage.undo_turn(world_id, 3)
    assert storage.get_scene_state(world_id) == after_t2
    storage.undo_turn(world_id, 2)
    assert storage.get_scene_state(world_id) == after_t1
    storage.undo_turn(world_id, 1)
    assert storage.get_scene_state(world_id) == merged


def test_scene_state_undo_from_multiple_turns(storage, world_id):
    """undo_from 以区间内最早变更的前值精确恢复，支持连续多轮倒序回档。"""
    t0 = storage.commit_turn(
        world_id,
        0,
        state_diff={},
        context_data={
            "scene_state": {"time": "晨", "location": "事务所", "present": "费莉西蒂"}
        },
    )
    assert t0["context_data"]["prev_scene_state"] == {}
    after_t0 = storage.get_scene_state(world_id)
    storage.commit_turn(
        world_id,
        1,
        state_diff={},
        context_data={"scene_state": {"location": "书房"}},
    )
    after_t1 = storage.get_scene_state(world_id)
    storage.commit_turn(world_id, 2, state_diff={}, context_data={"user": "无坐标变化"})
    storage.commit_turn(
        world_id,
        3,
        state_diff={},
        context_data={"scene_state": {"time": "夜"}},
    )

    storage.undo_from(world_id, 2)
    assert storage.get_scene_state(world_id) == after_t1
    storage.undo_from(world_id, 1)
    assert storage.get_scene_state(world_id) == after_t0
    storage.undo_from(world_id, 0)
    assert storage.get_scene_state(world_id) == {}


def test_seed_storylets_turn0_rollback(storage, world_id):
    """开场 Turn 0 克隆后 undo_turn(world_id, 0) 清空全部切片与快照。"""
    storage.append_turn(world_id, turn_num=0, state_diff={})
    assert storage.seed_storylets(world_id, _sample_items(), turn_num=0) == 2
    assert len(storage.list_storylets(world_id)) == 2
    storage.undo_turn(world_id, 0)
    assert storage.list_storylets(world_id) == []
    data = storage.export_world(world_id)
    assert data["storylet_history"] == []


# ====================================================================
# apply_storylet_patches
# ====================================================================


def test_apply_storylet_patches_all_ops(storage, world_id):
    """consume / retire / update / add 全部生效，未知 op 记入 skipped。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    result = storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "consume", "id": "s_visit"},
            {"op": "retire", "id": "s_rumor"},
            {
                "op": "update",
                "id": "s_visit",
                "content": "门廊的铜牌已经彻底发黑。",
                "repeatable": True,
            },
            {
                "op": "add",
                "id": "s_dynamic",
                "title": "码头夜雾",
                "when": "玩家在夜间靠近码头",
                "content": "浓雾里传来铁链拖地声。",
                "repeatable": False,
            },
            {"op": "delete", "id": "s_visit"},
        ],
    )
    assert len(result["applied"]) == 4
    assert len(result["skipped"]) == 1
    assert result["skipped"][0]["reason"] == "unknown_op"
    visit = storage.get_storylet(world_id, "s_visit")
    assert visit["status"] == "consumed"
    assert visit["content"] == "门廊的铜牌已经彻底发黑。"
    assert visit["repeatable"] is True
    assert visit["updated_at_turn"] == 1
    assert storage.get_storylet(world_id, "s_rumor")["status"] == "retired"
    dynamic = storage.get_storylet(world_id, "s_dynamic")
    assert dynamic["status"] == "active"
    assert dynamic["source"] == "dynamic"
    assert dynamic["when_cond"] == "玩家在夜间靠近码头"
    assert storage.get_storylet(world_id, "s_visit") is not None  # 禁止物理删行


def test_patch_guardrails_allowed_ids_max_and_truncate(storage, world_id):
    """局部结算白名单、上限拦截、重名拦截与正文截断。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    # 局部结算：拒绝 add，且只能改命中卡
    local = storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "add", "id": "s_new", "when": "x", "content": "y"},
            {"op": "consume", "id": "s_visit"},
            {"op": "retire", "id": "s_rumor"},
        ],
        allowed_ids={"s_visit"},
    )
    assert [e["id"] for e in local["applied"]] == ["s_visit"]
    reasons = {e["id"]: e["reason"] for e in local["skipped"]}
    assert reasons["s_new"] == "add_forbidden_in_local_settle"
    assert reasons["s_rumor"] == "id_not_allowed"

    # 重名 + max_add + 截断
    global_result = storage.apply_storylet_patches(
        world_id,
        2,
        [
            {"op": "add", "id": "s_visit", "when": "重名", "content": "x"},
            {
                "op": "add",
                "id": "s_long",
                "when": "玩家阅读档案",
                "content": "   " + "甲" * 30 + "   ",
                "repeatable": True,
            },
            {"op": "add", "id": "s_extra", "when": "玩家离开", "content": "x"},
        ],
        max_add=1,
        max_content_chars=10,
    )
    assert [e["id"] for e in global_result["applied"]] == ["s_long"]
    assert storage.get_storylet(world_id, "s_long")["content"] == "甲" * 10
    reasons = {e["id"]: e["reason"] for e in global_result["skipped"]}
    assert reasons["s_visit"] == "duplicate_id"
    assert reasons["s_extra"] == "max_add_reached"

    # max_active：当前 active 仅 s_long 一张，把上限设为 1 后 add 被拦
    capped = storage.apply_storylet_patches(
        world_id,
        3,
        [{"op": "add", "id": "s_capped", "when": "x", "content": "y"}],
        max_active=1,
    )
    assert capped["applied"] == []
    assert capped["skipped"][0]["reason"] == "max_active_reached"


def test_patch_same_batch_retire_then_add_frees_max_active_slot(storage, world_id):
    """同批先 retire 释放活跃名额，后续 add 在 max_active 边界下仍可写入。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    result = storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "retire", "id": "s_visit"},
            {
                "op": "add",
                "id": "s_dock_fog",
                "title": "码头夜雾",
                "when": "玩家夜间靠近码头",
                "content": "浓雾里传来铁链拖地声。",
                "repeatable": False,
            },
        ],
        max_active=2,
    )
    assert [e["id"] for e in result["applied"]] == ["s_visit", "s_dock_fog"]
    assert result["skipped"] == []
    assert storage.get_storylet(world_id, "s_visit")["status"] == "retired"
    assert storage.get_storylet(world_id, "s_dock_fog")["status"] == "active"


def test_patch_add_requires_when_content_and_parses_repeatable_strings(
    storage, world_id
):
    """add 拒绝缺 when/content 的脏项，字符串 false/0 正确解析为不可重复。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    result = storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "add", "id": "s_no_when", "when": "   ", "content": "正文"},
            {"op": "add", "id": "s_no_content", "when": "触发", "content": "  "},
            {
                "op": "add",
                "id": "s_false_str",
                "when": "触发",
                "content": "正文",
                "repeatable": "false",
            },
            {
                "op": "add",
                "id": "s_zero_str",
                "when": "触发",
                "content": "正文",
                "repeatable": "0",
            },
            {
                "op": "add",
                "id": "s_true_str",
                "when": "触发",
                "content": "正文",
                "repeatable": "true",
            },
        ],
    )
    assert [e["id"] for e in result["applied"]] == [
        "s_false_str",
        "s_zero_str",
        "s_true_str",
    ]
    reasons = {e["id"]: e["reason"] for e in result["skipped"]}
    assert reasons["s_no_when"] == "missing_when"
    assert reasons["s_no_content"] == "missing_content"
    assert storage.get_storylet(world_id, "s_false_str")["repeatable"] is False
    assert storage.get_storylet(world_id, "s_zero_str")["repeatable"] is False
    assert storage.get_storylet(world_id, "s_true_str")["repeatable"] is True


def test_patch_update_cannot_tamper_status(storage, world_id):
    """update 即使携带 status 也不得改动卡片生命周期状态。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    result = storage.apply_storylet_patches(
        world_id,
        1,
        [
            {
                "op": "update",
                "id": "s_visit",
                "status": "retired",
                "content": "门廊铜牌已经发黑。",
            },
            {"op": "update", "id": "s_rumor", "status": "consumed"},
        ],
    )
    assert [e["id"] for e in result["applied"]] == ["s_visit", "s_rumor"]
    visit = storage.get_storylet(world_id, "s_visit")
    assert visit["status"] == "active"
    assert visit["content"] == "门廊铜牌已经发黑。"
    assert storage.get_storylet(world_id, "s_rumor")["status"] == "active"


def test_patch_require_turn_exists_rejects_undone_turn(storage, world_id):
    """require_turn_exists=True 时，已被回档撤销的轮次整批拒绝且不留孤儿历史。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.append_turn(world_id, turn_num=1, state_diff={})
    storage.undo_turn(world_id, 1)
    result = storage.apply_storylet_patches(
        world_id,
        1,
        [{"op": "consume", "id": "s_visit"}],
        require_turn_exists=True,
    )
    assert result == {
        "applied": [],
        "skipped": [{"reason": "turn_undone", "turn_num": 1}],
    }
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    history = storage.export_world(world_id)["storylet_history"]
    assert all(row["turn_num"] == 0 for row in history)

    # 轮次仍存在时照常写入，开场轮 0 不受存在性校验限制
    storage.append_turn(world_id, turn_num=2, state_diff={})
    ok = storage.apply_storylet_patches(
        world_id,
        2,
        [{"op": "consume", "id": "s_visit"}],
        require_turn_exists=True,
    )
    assert [e["id"] for e in ok["applied"]] == ["s_visit"]
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"


# ====================================================================
# 精确回档
# ====================================================================


def test_undo_turn_restores_consume_update_add(storage, world_id):
    """单轮回档精确还原消费、改写与新增。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    before = storage.list_storylets(world_id)
    storage.append_turn(world_id, turn_num=1, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "consume", "id": "s_visit"},
            {"op": "update", "id": "s_rumor", "content": "被改写的内容"},
            {"op": "add", "id": "s_new", "when": "触发", "content": "新增内容"},
        ],
    )
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"
    assert storage.get_storylet(world_id, "s_rumor")["content"] == "被改写的内容"
    assert storage.get_storylet(world_id, "s_new") is not None

    storage.undo_turn(world_id, 1)
    assert storage.list_storylets(world_id) == before
    assert storage.get_storylet(world_id, "s_new") is None
    history = storage.export_world(world_id)["storylet_history"]
    assert len(history) == 2
    assert {row["turn_num"] for row in history} == {0}


def test_undo_same_turn_multiple_updates_and_consume_replays_reverse(
    storage, world_id
):
    """同一轮内多次 update 后 consume，回档按快照逆序回放还原到本轮之前。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    before = storage.list_storylets(world_id)
    storage.append_turn(world_id, turn_num=1, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        1,
        [{"op": "update", "id": "s_visit", "content": "第一版内容"}],
    )
    storage.apply_storylet_patches(
        world_id,
        1,
        [{"op": "update", "id": "s_visit", "content": "第二版内容"}],
    )
    storage.apply_storylet_patches(
        world_id,
        1,
        [{"op": "consume", "id": "s_visit"}],
    )
    card = storage.get_storylet(world_id, "s_visit")
    assert card["content"] == "第二版内容"
    assert card["status"] == "consumed"

    storage.undo_turn(world_id, 1)
    assert storage.list_storylets(world_id) == before
    history_turns = {
        row["turn_num"]
        for row in storage.export_world(world_id)["storylet_history"]
    }
    assert history_turns == {0}


def test_undo_from_restores_multiple_turns(storage, world_id):
    """多轮回档按快照逆序还原，并清理对应快照行。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.append_turn(world_id, turn_num=1, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "consume", "id": "s_visit"},
            {"op": "add", "id": "s_c1", "when": "第一轮触发", "content": "第一版"},
        ],
    )
    after_turn1 = storage.list_storylets(world_id)
    storage.append_turn(world_id, turn_num=2, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        2,
        [
            {"op": "update", "id": "s_c1", "content": "第二版"},
            {"op": "add", "id": "s_c2", "when": "第二轮触发", "content": "新增二"},
        ],
    )
    storage.append_turn(world_id, turn_num=3, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        3,
        [
            {"op": "retire", "id": "s_c2"},
            {"op": "add", "id": "s_c3", "when": "第三轮触发", "content": "新增三"},
        ],
    )

    storage.undo_from(world_id, 2)
    assert storage.list_storylets(world_id) == after_turn1
    assert storage.get_storylet(world_id, "s_c1")["content"] == "第一版"
    assert storage.get_storylet(world_id, "s_c2") is None
    assert storage.get_storylet(world_id, "s_c3") is None
    assert storage.get_storylet(world_id, "s_visit")["status"] == "consumed"
    history_turns = {
        row["turn_num"]
        for row in storage.export_world(world_id)["storylet_history"]
    }
    assert history_turns == {0, 1}

    storage.undo_from(world_id, 1)
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    assert storage.get_storylet(world_id, "s_c1") is None


# ====================================================================
# 导出导入与 world_save
# ====================================================================


def test_export_import_roundtrip_keeps_storylets(storage, world_id):
    """导出后改名导入：卡片池、scope、时空坐标与快照日志完整恢复且可继续回档。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.commit_turn(
        world_id,
        1,
        state_diff={},
        context_data={
            "scene_state": {"time": "夜", "location": "事务所", "present": "费莉西蒂"}
        },
    )
    storage.apply_storylet_patches(
        world_id,
        1,
        [{"op": "consume", "id": "s_visit"}],
    )
    data = storage.export_world(world_id)
    assert "scene_notes" not in data
    assert data["world"]["scene_state"]
    assert data["world_storylets"][0]["scope"]
    assert len(data["world_storylets"]) == 2
    assert len(data["storylet_history"]) == 3

    target = "world_storylets_restored"
    storage.import_world(data, target)
    assert _cards_without_world(storage.list_storylets(target)) == _cards_without_world(
        storage.list_storylets(world_id)
    )
    assert storage.get_scene_state(target) == {
        "time": "夜",
        "location": "事务所",
        "present": "费莉西蒂",
    }
    assert storage.get_storylet(target, "s_visit")["status"] == "consumed"
    assert storage.get_storylet(target, "s_visit")["scope"] == "事务所"
    assert len(storage.export_world(target)["storylet_history"]) == 3
    # 导入后仍可按快照精确回档（存档内已有第 1 轮记录）
    storage.undo_turn(target, 1)
    assert storage.get_storylet(target, "s_visit")["status"] == "active"
    assert storage.get_storylet(target, "s_visit")["scope"] == "事务所"
    assert storage.get_scene_state(target) == {}


def test_import_legacy_snapshot_ignores_scene_notes_and_defaults(
    storage, world_id
):
    """旧存档多余 scene_notes 键静默忽略，缺失 scope/scene_state 自动补默认值。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    data = storage.export_world(world_id)
    data["scene_notes"] = [
        {
            "world_id": world_id,
            "scene_key": "scene_0001",
            "scene_name": "旧手记",
            "base_note": "历史遗留",
        }
    ]
    data["world"].pop("scene_state", None)
    for row in data["world_storylets"]:
        row.pop("scope", None)
    data["world"]["active_scene_key"] = "scene_0001"
    target = "world_storylets_legacy"
    storage.import_world(data, target)
    assert storage.list_storylets(target)
    assert {r["scope"] for r in storage.list_storylets(target)} == {"全局"}
    assert storage.get_scene_state(target) == {}
    assert storage.get_world(target)["scene_state"] == {}
    assert "scene_notes" not in storage.export_world(target)


def test_import_legacy_snapshot_without_storylets(storage, world_id):
    """旧存档缺 world_storylets / storylet_history 键时优雅降级为空列表。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    data = storage.export_world(world_id)
    data.pop("world_storylets")
    data.pop("storylet_history")
    target = "world_storylets_legacy"
    storage.import_world(data, target)
    assert storage.list_storylets(target) == []
    assert storage.export_world(target)["storylet_history"] == []


async def test_save_restore_world_keeps_storylets(
    storage, world_id, tmp_path, monkeypatch
):
    """/world save 到 /world load -save 恢复后卡片池与快照保真。"""
    backup_root = tmp_path / "backups"
    monkeypatch.setattr(ws, "_backup_root", lambda: backup_root)
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.append_turn(world_id, turn_num=1, state_diff={})
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "consume", "id": "s_visit"},
            {"op": "add", "id": "s_dyn", "when": "动态触发", "content": "动态卡"},
        ],
    )
    before = storage.list_storylets(world_id)
    mem = FakeMemory(storage=storage)
    ws.save_world(storage, mem, world_id, "s_storylets")

    restored = "world_storylets_from_save"
    await ws.restore_world(storage, mem, None, restored, "s_storylets")
    assert _cards_without_world(storage.list_storylets(restored)) == _cards_without_world(
        before
    )
    assert storage.get_storylet(restored, "s_dyn")["source"] == "dynamic"
    history = storage.export_world(restored)["storylet_history"]
    assert len(history) == 4
    storage.undo_turn(restored, 1)
    assert storage.get_storylet(restored, "s_visit")["status"] == "active"
    assert storage.get_storylet(restored, "s_dyn") is None


def test_delete_world_cascades_storylets(storage, world_id):
    """删除世界级联清理切片池与快照日志。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    assert storage.delete_world(world_id) is True
    assert storage.list_storylets(world_id) == []
    data = storage.export_world(world_id)
    assert data is None


def test_migration_14_cleans_existing_dirty_scopes_idempotent(tmp_path):
    """迁移 13→14 清洗 world_storylets 存量脏 scope，只保留纯分组名且可重跑。"""
    db = Database(tmp_path / "dirty_scope.db")
    db.migrate(MIGRATIONS[:13])
    assert db.user_version() == 13
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO world_state (world_id) VALUES (?)",
            ("world_dirty_scope",),
        )
        conn.executemany(
            "INSERT INTO world_storylets "
            "(world_id, id, title, when_cond, content, repeatable, status, "
            "source, updated_at_turn, scope) "
            "VALUES (?, ?, ?, ?, ?, ?, 'active', 'module', 0, ?)",
            [
                ("world_dirty_scope", "s_cn", "甲", "触发", "正文", 0, "【约翰家】"),
                ("world_dirty_scope", "s_en", "乙", "触发", "正文", 0, "[ 码头 ]"),
                ("world_dirty_scope", "s_space", "丙", "触发", "正文", 0, "  事务所  "),
                ("world_dirty_scope", "s_empty", "丁", "触发", "正文", 0, " 【】 "),
                ("world_dirty_scope", "s_clean", "戊", "触发", "正文", 0, "警局"),
            ],
        )

    Storage(db=db)
    assert db.user_version() == len(MIGRATIONS)
    conn = db.connect()
    try:
        scopes = {
            row["id"]: row["scope"]
            for row in conn.execute(
                "SELECT id, scope FROM world_storylets WHERE world_id = ?",
                ("world_dirty_scope",),
            )
        }
    finally:
        conn.close()
    assert scopes == {
        "s_cn": "约翰家",
        "s_en": "码头",
        "s_space": "事务所",
        "s_empty": "全局",
        "s_clean": "警局",
    }
    # 状态：回拨版本号重跑迁移 14，清洗结果保持幂等
    with db.transaction() as conn:
        conn.execute("PRAGMA user_version = 13")
    assert db.migrate(MIGRATIONS) == len(MIGRATIONS)


def test_dirty_scope_row_matches_list_and_search_filters(storage, world_id):
    """直插脏 scope 行后，按纯分组名或带括号名过滤 list/search 均能命中。"""
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_dirty",
                "scope": "全局",
                "title": "约翰家旧影",
                "when": "玩家靠近约翰家",
                "content": "窗帘后有人影。",
            },
            {
                "id": "s_other",
                "scope": "事务所",
                "title": "事务所档案",
                "when": "玩家翻阅档案",
                "content": "档案夹已经发黄。",
            },
        ],
        turn_num=0,
    )
    with storage.db.transaction() as conn:
        conn.execute(
            "UPDATE world_storylets SET scope = ? WHERE world_id = ? AND id = ?",
            ("【约翰家】", world_id, "s_dirty"),
        )
    for query_scope in ("约翰家", "【约翰家】", "[约翰家]"):
        assert [
            r["id"] for r in storage.list_storylets(world_id, scope=query_scope)
        ] == ["s_dirty"]
        assert [
            r["id"] for r in storage.search_storylets(world_id, scope=query_scope)
        ] == ["s_dirty"]
    # 状态：仅空括号清洗后为空，不按 scope 过滤
    assert {
        r["id"] for r in storage.list_storylets(world_id, scope="【】")
    } == {"s_dirty", "s_other"}
    assert {
        r["id"] for r in storage.search_storylets(world_id, scope="[]")
    } == {"s_dirty", "s_other"}
    assert storage.get_storylet(world_id, "s_dirty")["scope"] == "约翰家"


def test_patch_update_empty_bracket_scope_preserves_existing(storage, world_id):
    """update 传 scope 为【】/[] 时保留原分组，合法带括号值仍归一写入。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "update", "id": "s_visit", "scope": "【】", "title": "改一"},
            {"op": "update", "id": "s_visit", "scope": "[]", "title": "改二"},
            {"op": "update", "id": "s_visit", "scope": "  【】  ", "title": "改三"},
        ],
    )
    card = storage.get_storylet(world_id, "s_visit")
    assert card["scope"] == "事务所"
    assert card["title"] == "改三"

    storage.apply_storylet_patches(
        world_id,
        2,
        [{"op": "update", "id": "s_visit", "scope": "【玛丽家】"}],
    )
    assert storage.get_storylet(world_id, "s_visit")["scope"] == "玛丽家"


def test_scope_normalization_strips_brackets_on_write_and_decode(storage, world_id):
    """scope 写入与旧脏行解码都剥离外层成对【】/[]，剥空回落默认分组。"""
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_bracket_cn",
                "scope": "【幕后与全局】",
                "when": "玩家追问幕后黑手",
                "content": "有人提起镇上旧案。",
            },
            {
                "id": "s_bracket_en",
                "scope": "[约翰家]",
                "when": "玩家造访约翰家",
                "content": "门廊灯亮着。",
            },
            {
                "id": "s_empty_bracket",
                "scope": "【【】】",
                "when": "玩家查看空分组",
                "content": "没有线索。",
            },
        ],
        turn_num=0,
    )
    assert storage.get_storylet(world_id, "s_bracket_cn")["scope"] == "幕后与全局"
    assert storage.get_storylet(world_id, "s_bracket_en")["scope"] == "约翰家"
    assert storage.get_storylet(world_id, "s_empty_bracket")["scope"] == "全局"
    assert [r["id"] for r in storage.list_storylets(world_id, scope="【幕后与全局】")] == [
        "s_bracket_cn"
    ]

    # 状态：模拟历史脏行直接落库带括号 scope，读出时同样归一
    with storage.db.transaction() as conn:
        conn.execute(
            "UPDATE world_storylets SET scope = ? WHERE world_id = ? AND id = ?",
            ("【【约翰家】】", world_id, "s_bracket_en"),
        )
    assert storage.get_storylet(world_id, "s_bracket_en")["scope"] == "约翰家"
    assert storage.export_world(world_id)["world_storylets"]
    listed = {r["id"]: r for r in storage.list_storylets(world_id)}
    assert listed["s_bracket_en"]["scope"] == "约翰家"


def test_patch_update_repeatable_none_or_blank_preserves_existing(storage, world_id):
    """update 携带 repeatable=None 或纯空白串时跳过该列，保留既有可重复属性。"""
    storage.seed_storylets(world_id, _sample_items(), turn_num=0)
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "update", "id": "s_rumor", "content": "改写一", "repeatable": None},
            {"op": "update", "id": "s_rumor", "content": "改写二", "repeatable": ""},
            {"op": "update", "id": "s_rumor", "content": "改写三", "repeatable": "   "},
            {"op": "update", "id": "s_rumor", "content": "改写四", "repeatable": False},
        ],
    )
    card = storage.get_storylet(world_id, "s_rumor")
    assert card["content"] == "改写四"
    assert card["repeatable"] is False

    storage.seed_storylets(
        world_id,
        [{"id": "s_keep", "when": "触发", "content": "正文", "repeatable": True}],
        turn_num=0,
    )
    storage.apply_storylet_patches(
        world_id,
        2,
        [{"op": "update", "id": "s_keep", "repeatable": None, "content": "新正文"}],
    )
    kept = storage.get_storylet(world_id, "s_keep")
    assert kept["repeatable"] is True
    assert kept["content"] == "新正文"


def test_scene_state_normalizes_list_fields_to_dunhao(storage, world_id):
    """scene_state 传入列表时过滤空白项并以顿号拼接，不写成 Python 列表字符串。"""
    storage.set_scene_state(
        world_id,
        {"time": ["黄昏", " "], "location": ["事务所", "书房"], "present": ["费莉西蒂", "乔纳森", ""]},
    )
    assert storage.get_scene_state(world_id) == {
        "time": "黄昏",
        "location": "事务所、书房",
        "present": "费莉西蒂、乔纳森",
    }


# ====================================================================
# 切片正文清洗
# ====================================================================


def test_clean_storylet_content_strips_card_header_echo(storage, world_id):
    """模型误抄卡片头时剥离标题/when/触发类型/内容前缀，普通正文保持原样。"""
    echoed = (
        "- [s_a] 码头夜雾｜when: 玩家夜间靠近码头\n"
        "  触发类型：可重复\n"
        "  内容：浓雾里传来铁链拖地声。"
    )
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {
                "op": "add",
                "id": "s_echo",
                "title": "码头夜雾",
                "when": "玩家夜间靠近码头",
                "content": echoed,
            },
        ],
    )
    assert storage.get_storylet(world_id, "s_echo")["content"] == "浓雾里传来铁链拖地声。"

    storage.apply_storylet_patches(
        world_id,
        2,
        [
            {
                "op": "update",
                "id": "s_echo",
                "content": (
                    "标题｜when: 条件\n\n"
                    "触发类型：一次性\n"
                    "内容：\n改写后的正文"
                ),
            },
            {
                "op": "add",
                "id": "s_plain",
                "when": "触发",
                "content": "普通正文只讲述剧情。",
            },
        ],
    )
    assert storage.get_storylet(world_id, "s_echo")["content"] == "改写后的正文"
    # 状态：非卡片头的普通正文原样保留，不做任何剥离
    assert storage.get_storylet(world_id, "s_plain")["content"] == "普通正文只讲述剧情。"


def test_clean_storylet_content_preserves_undisclosed_tail(storage, world_id):
    """超限时压缩【已披露】前缀并完整保留【未披露】尾段，尾段自身超限则在限内截断。"""
    tail = "【未披露】玛丽在窗后认出偷窥者是乔纳森。"
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {
                "op": "add",
                "id": "s_tail",
                "when": "触发",
                "content": "【已披露】" + "甲" * 60 + "\n" + tail,
            },
        ],
        max_content_chars=40,
    )
    stored = storage.get_storylet(world_id, "s_tail")["content"]
    assert len(stored) <= 40
    assert stored.endswith(tail)
    assert "…" in stored

    long_content = "【已披露】前情\n【未披露】" + "乙" * 80
    storage.apply_storylet_patches(
        world_id,
        2,
        [
            {
                "op": "add",
                "id": "s_long_tail",
                "when": "触发",
                "content": long_content,
            },
        ],
        max_content_chars=20,
    )
    truncated = storage.get_storylet(world_id, "s_long_tail")["content"]
    assert len(truncated) <= 20
    assert truncated.startswith("【未披露】")


def test_clean_storylet_content_plain_truncate_without_marker(storage, world_id):
    """无【未披露】标记时仍按上限直接截断。"""
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {
                "op": "add",
                "id": "s_plain_long",
                "when": "触发",
                "content": "丙" * 30,
            },
        ],
        max_content_chars=12,
    )
    assert storage.get_storylet(world_id, "s_plain_long")["content"] == "丙" * 12
