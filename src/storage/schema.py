# -*- coding: utf-8 -*-
"""
@File     :   schema.py
@Desc     :   存储层建表 DDL 迁移，经 db.migrate() 按 user_version 顺序应用
@Note     :   单库多世界；entities/recent_turns/chat_history_all/world_storylets 等均外键关联
             world_state，ON DELETE CASCADE 保证删世界时级联清理，杜绝孤儿数据；
             迁移 1 为 world_state 补充 global_recap 宏观前情提要列；
             迁移 9 与迁移 10 为 callable（ALTER 无 IF NOT EXISTS，需先 PRAGMA 预检）；
             迁移 11 新增 world_storylets 动态切片池与 storylet_history 快照日志；
             迁移 12 重建 scene_notes 为 6 列，彻底移除 clues 与 revealed_clues；
             迁移 13 移除 scene_notes 旧表，为 world_storylets 补 scope 分组列、
             为 world_state 补 scene_state 当前时空坐标列；
             迁移 14 新增 world_summary_history 摘要快照表，供回档精确恢复
             global_recap 与 table_profile，并幂等清洗 world_storylets 存量脏 scope；
             迁移 15 新增 pending_summary_turns，供批中回档后补全摘要与侧写；
             迁移 16 为 entities 补 san_day_start 与 san_day_loss 可回档数值列
"""

from __future__ import annotations

import sqlite3

from ..core.db import Migration


# ====================================================================
# 迁移 9：历史场景手记表 + 活跃场景软状态（表已于迁移 13 移除，旧列停用）
# ====================================================================


def _migrate_scene_notes(conn: sqlite3.Connection) -> None:
    """建 scene_notes 表并给 world_state 补 active_scene_key 列。

    历史迁移：原建表含 clues / revealed_clues 两列，迁移 12 已重建为 6 列并移除
    state_diff 第四分区 scene_clues；此处保留原建表以兼容老库按序升级。
    active_scene_key 对齐 combat_runtime 范式，原为程序权威软状态、不进 state_diff；
    迁移 13 后业务读写彻底停用，仅保留历史列兼容老库按序升级。因 ALTER TABLE 无
    IF NOT EXISTS，先 PRAGMA 预检以兼容已手动补过列的旧库（否则每次启动都抛
    duplicate column name）。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scene_notes (
            world_id         TEXT NOT NULL,
            scene_key        TEXT NOT NULL,
            scene_name       TEXT NOT NULL DEFAULT '',
            base_note        TEXT NOT NULL DEFAULT '',
            clues            TEXT NOT NULL DEFAULT '[]',
            revealed_clues   TEXT NOT NULL DEFAULT '[]',
            arrival_snapshot TEXT NOT NULL DEFAULT '',
            updated_at_turn  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (world_id, scene_key),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scene_notes_world ON scene_notes(world_id)"
    )
    existing = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
    if "active_scene_key" not in existing:  # 状态：残留库预检，已存在则跳过 ALTER
        conn.execute(
            "ALTER TABLE world_state ADD COLUMN active_scene_key TEXT NOT NULL DEFAULT ''"
        )


# ============================================
# 迁移 10：玩家风格侧写列
# ============================================


def _migrate_table_profile(conn: sqlite3.Connection) -> None:
    """给 world_state 补 table_profile 玩家风格侧写列。

    因 ALTER TABLE 无 IF NOT EXISTS，先 PRAGMA 预检以兼容已手动补过列的旧库，
    重复 migrate 保持幂等。
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
    if "table_profile" not in existing:  # 状态：残留库预检，已存在则跳过 ALTER
        conn.execute(
            "ALTER TABLE world_state ADD COLUMN table_profile TEXT NOT NULL DEFAULT ''"
        )


# ============================================
# 迁移 11：动态 Storylets 池与快照日志
# ============================================


def _migrate_storylets(conn: sqlite3.Connection) -> None:
    """建 world_storylets 与 storylet_history 两张表。

    world_storylets 存世界级动态切片池（模组克隆卡与运行时动态卡同池）；
    storylet_history 记录每次变更前整行快照，供 undo_turn / undo_from 精确回档，
    不侵入 state_diff 三分区。两表均用 CREATE IF NOT EXISTS，重复迁移幂等。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS world_storylets (
            world_id        TEXT NOT NULL,
            id              TEXT NOT NULL,
            title           TEXT NOT NULL DEFAULT '',
            when_cond       TEXT NOT NULL DEFAULT '',
            content         TEXT NOT NULL DEFAULT '',
            repeatable      INTEGER NOT NULL DEFAULT 0,
            status          TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'consumed', 'retired')),
            source          TEXT NOT NULL DEFAULT 'module'
                            CHECK (source IN ('module', 'dynamic')),
            updated_at_turn INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (world_id, id),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_world_storylets_status "
        "ON world_storylets(world_id, status)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS storylet_history (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            world_id      TEXT NOT NULL,
            turn_num      INTEGER NOT NULL,
            storylet_id   TEXT NOT NULL,
            prev_row_json TEXT,
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_storylet_history_turn "
        "ON storylet_history(world_id, turn_num, id)"
    )


# ============================================
# 迁移 12：重建 scene_notes 移除线索门禁列
# ============================================


def _migrate_drop_scene_clues(conn: sqlite3.Connection) -> None:
    """重建 scene_notes 为 6 列，彻底移除 clues 与 revealed_clues。

    先 PRAGMA 预检两列，均不存在时直接返回，保证新库按序迁移与重复调用幂等；
    重建采用标准新建表、拷贝 6 列、删旧表、改名、补索引的流程，避免残留列与索引不一致。
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(scene_notes)")}
    if "clues" not in columns and "revealed_clues" not in columns:
        return  # 状态：已是 6 列结构，幂等跳过
    conn.execute(
        """
        CREATE TABLE scene_notes_new (
            world_id         TEXT NOT NULL,
            scene_key        TEXT NOT NULL,
            scene_name       TEXT NOT NULL DEFAULT '',
            base_note        TEXT NOT NULL DEFAULT '',
            arrival_snapshot TEXT NOT NULL DEFAULT '',
            updated_at_turn  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (world_id, scene_key),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "INSERT INTO scene_notes_new "
        "(world_id, scene_key, scene_name, base_note, arrival_snapshot, updated_at_turn) "
        "SELECT world_id, scene_key, scene_name, base_note, arrival_snapshot, updated_at_turn "
        "FROM scene_notes"
    )
    conn.execute("DROP TABLE scene_notes")
    conn.execute("ALTER TABLE scene_notes_new RENAME TO scene_notes")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scene_notes_world ON scene_notes(world_id)"
    )


# 迁移 13：移除 scene_notes 旧表，补齐 scope 与 scene_state 列
# ============================================


def _migrate_minimal_harness(conn: sqlite3.Connection) -> None:
    """移除 scene_notes 旧表并补齐切片分组与时空坐标列。

    历史迁移 9 / 12 保留不动，保证新老库按 0→13 顺序平滑升级；
    本迁移所有 DDL 都先做 PRAGMA 预检或 IF NOT EXISTS，重复执行保持幂等。
    """
    storylet_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(world_storylets)")
    }
    if "scope" not in storylet_cols:  # 状态：残留库预检，已存在则跳过 ALTER
        conn.execute(
            "ALTER TABLE world_storylets ADD COLUMN scope TEXT NOT NULL DEFAULT '全局'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_world_storylets_scope "
        "ON world_storylets(world_id, status, scope)"
    )
    world_cols = {row[1] for row in conn.execute("PRAGMA table_info(world_state)")}
    if "scene_state" not in world_cols:  # 状态：残留库预检，已存在则跳过 ALTER
        conn.execute(
            "ALTER TABLE world_state ADD COLUMN scene_state TEXT NOT NULL DEFAULT '{}'"
        )
    conn.execute("DROP TABLE IF EXISTS scene_notes")  # 状态：旧场景手记表彻底退场


# 迁移 14：摘要快照表（回档精确恢复前情提要与玩家风格侧写）
# ============================================


def _clean_migrated_scope(raw: object) -> str:
    """迁移清洗分组名：剥离首尾空白与成对外层括号，剥空回落全局。"""
    text = str(raw or "").strip()
    while len(text) >= 2 and (
        (text.startswith("【") and text.endswith("】"))
        or (text.startswith("[") and text.endswith("]"))
    ):
        text = text[1:-1].strip()
    return text or "全局"


def _migrate_pending_summary_turns(conn: sqlite3.Connection) -> None:
    """保留已经写入 RAG 的批次前缀，直至下一批摘要提交。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_summary_turns (
            world_id     TEXT NOT NULL,
            turn_num     INTEGER NOT NULL,
            context_data TEXT NOT NULL,
            batch_end    INTEGER,
            PRIMARY KEY (world_id, turn_num),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """
    )


def _migrate_entity_san_day_tracking(conn: sqlite3.Connection) -> None:
    """给 entities 补 san_day_start 与 san_day_loss 两个可回档数值列。

    san_day_start 记录当日理智起始值、san_day_loss 记录当日已损失理智，均走
    state_diff 数值分区回档；因 ALTER TABLE 无 IF NOT EXISTS，先 PRAGMA 预检
    以兼容已手动补过列的旧库，重复 migrate 保持幂等。
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(entities)")}
    if "san_day_start" not in existing:  # 状态：残留库预检，已存在则跳过 ALTER
        conn.execute(
            "ALTER TABLE entities ADD COLUMN san_day_start INTEGER NOT NULL DEFAULT 0"
        )
    if "san_day_loss" not in existing:  # 状态：残留库预检，已存在则跳过 ALTER
        conn.execute(
            "ALTER TABLE entities ADD COLUMN san_day_loss INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_world_summary_history(conn: sqlite3.Connection) -> None:
    """建 world_summary_history 快照表与索引，并幂等清洗存量脏 scope。

    两对象均用 CREATE IF NOT EXISTS，重复执行迁移保持幂等；行与 world_state
    经外键级联清理，世界删除时不残留孤儿快照；world_storylets 存量行仅在清洗
    结果变化时逐行 UPDATE，避免无意义写放大。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS world_summary_history (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            world_id           TEXT NOT NULL,
            first_turn_num     INTEGER NOT NULL,
            last_turn_num      INTEGER NOT NULL,
            prev_global_recap  TEXT NOT NULL DEFAULT '',
            prev_table_profile TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_world_summary_history_turn "
        "ON world_summary_history(world_id, last_turn_num, id)"
    )
    rows = conn.execute(
        "SELECT world_id, id, scope FROM world_storylets"
    ).fetchall()
    for row in rows:
        raw_scope = row[2]
        cleaned = _clean_migrated_scope(raw_scope)
        if cleaned == raw_scope:
            continue  # 状态：已是干净分组，跳过写入
        conn.execute(
            "UPDATE world_storylets SET scope = ? WHERE world_id = ? AND id = ?",
            (cleaned, row[0], row[1]),
        )


# 迁移脚本：每个元素是一组单条 SQL 语句或一个 callable(conn)，列表索引即 schema 版本号
# 新迁移只能 append 到本列表**末尾**——序号有断档（迁移 7 被已回退的设计占用），
# 插空档会让既有库（版本号已推进）永远不执行该迁移
MIGRATIONS: list[Migration] = [
    # 迁移 0：四张核心表 + 索引
    [
        """
        CREATE TABLE IF NOT EXISTS world_state (
            world_id     TEXT PRIMARY KEY,
            player_ids   TEXT NOT NULL DEFAULT '[]',
            game_phase   TEXT NOT NULL DEFAULT 'EXPLORATION',
            global_flags TEXT NOT NULL DEFAULT '{}',
            created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS entities (
            world_id              TEXT NOT NULL,
            id                    TEXT NOT NULL,
            type                  TEXT NOT NULL,
            name                  TEXT NOT NULL,
            hp                    INTEGER NOT NULL DEFAULT 0,
            hp_max                INTEGER NOT NULL DEFAULT 0,
            mp                    INTEGER NOT NULL DEFAULT 0,
            mp_max                INTEGER NOT NULL DEFAULT 0,
            san                   INTEGER NOT NULL DEFAULT 0,
            san_max               INTEGER NOT NULL DEFAULT 0,
            attributes_and_skills TEXT NOT NULL DEFAULT '{}',
            inventory             TEXT NOT NULL DEFAULT '[]',
            tags                  TEXT NOT NULL DEFAULT '[]',
            created_at            TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            updated_at            TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (world_id, id),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(world_id, type)",
        """
        CREATE TABLE IF NOT EXISTS recent_turns (
            world_id     TEXT NOT NULL,
            turn_id      TEXT NOT NULL,
            turn_num     INTEGER NOT NULL,
            context_data TEXT NOT NULL DEFAULT '{}',
            state_diff   TEXT NOT NULL DEFAULT '{}',
            created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (world_id, turn_id),
            UNIQUE (world_id, turn_num),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_recent_turns_num ON recent_turns(world_id, turn_num)",
        """
        CREATE TABLE IF NOT EXISTS chat_history_all (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            world_id   TEXT NOT NULL,
            role       TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (world_id) REFERENCES world_state(world_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_chat_history_world ON chat_history_all(world_id, id)",
    ],
    # 迁移 1：world_state 增加 global_recap 列（宏观记忆固化写回的全局前情提要）
    # 已有库走 ALTER TABLE 补列，全新库按序执行后字段同样齐备；NOT NULL DEFAULT '' 保证存量行不空
    [
        "ALTER TABLE world_state ADD COLUMN global_recap TEXT NOT NULL DEFAULT ''",
    ],
    # 迁移 2：recent_turns 增加 solidified 固化标记列，跟踪"已提炼进 RAG"的轮次
    # 固化接口据此找出尚未固化的轮次，避免重复提炼；默认 0=未固化
    [
        "ALTER TABLE recent_turns ADD COLUMN solidified INTEGER NOT NULL DEFAULT 0",
        "CREATE INDEX IF NOT EXISTS idx_recent_turns_solidified "
        "ON recent_turns(world_id, solidified, turn_num)",
    ],
    # 迁移 3：world_state 增加 module_name 列（世界绑定的模组文件名）
    # 世界初始化时强制绑定 data/modules 下已存在的模组文件，空串代表未绑定
    # （自由扮演/自定义剧情）；文件存在性校验在存储层 ensure_world/update_world 完成
    [
        "ALTER TABLE world_state ADD COLUMN module_name TEXT NOT NULL DEFAULT ''",
    ],
    # 迁移 4：entities 增加 background 列（调查员入模组前的背景故事 JSON）
    # 键与 glyphkeeper Character 字段对齐：appearance_desc 形象描述 / belief 思想与信念 /
    # significant_person 重要之人 / significant_place 意义非凡之地 / cherished_possession 宝贵之物 /
    # trait 特质 / injury_scar 伤口和疤痕 / phobias_manias 恐惧症和躁狂症 / full_backstory 背景故事；
    # 属"入局前固定资产"随卡持久化，模组内新事件走记忆库不写回本列
    [
        "ALTER TABLE entities ADD COLUMN background TEXT NOT NULL DEFAULT '{}'",
    ],
    # 迁移 5：entities 增加 occupation 职业列（角色卡 xlsx E5 格子，导入/建卡时写入）
    [
        "ALTER TABLE entities ADD COLUMN occupation TEXT NOT NULL DEFAULT ''",
    ],
    # 迁移 6：world_state 增加 status 生命周期状态列（ACTIVE 活跃 / ARCHIVED 已结团归档）
    # 归档世界只读、后台固化 Worker 轮询跳过；与 game_phase（剧情阶段）语义分离，严禁复用
    [
        "ALTER TABLE world_state ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE'",
        "CREATE INDEX IF NOT EXISTS idx_world_status ON world_state(status)",
    ],
    # 迁移 8：world_state 增加 combat_runtime 战斗运行时软状态列（JSON）
    # 战场切片（in_combat/round_num/turn_order/cursor/pending_reaction/outnumbered）为
    # 程序拥有的权威状态，Combat Agent 读写、绝不进 state_diff 参与回档逆向；
    # 物理真相（HP/Tag）仍走 state_diff，回档后由战斗恢复逻辑依据存活实体重放收敛
    [
        "ALTER TABLE world_state ADD COLUMN combat_runtime TEXT NOT NULL DEFAULT '{}'",
    ],
    # 迁移 9：scene_notes 场景手记表 + world_state.active_scene_key 活跃场景软状态
    # （历史结构，迁移 13 已移除表并停用该列；callable 内部 PRAGMA 预检见 _migrate_scene_notes）
    _migrate_scene_notes,
    # 迁移 10：world_state.table_profile 玩家风格侧写（后台双轨固化写回的自然语言侧写）
    # （callable，内部先 PRAGMA 预检再 ALTER，见文件上方 _migrate_table_profile）
    _migrate_table_profile,
    # 迁移 11：world_storylets 动态切片池 + storylet_history 变更前快照日志
    # （callable，内部 CREATE IF NOT EXISTS，见文件上方 _migrate_storylets）
    _migrate_storylets,
    # 迁移 12：scene_notes 重建移除 clues / revealed_clues 两列
    # （callable，内部 PRAGMA 预检与重建表，见文件上方 _migrate_drop_scene_clues）
    _migrate_drop_scene_clues,
    # 迁移 13：移除 scene_notes，world_storylets.scope 分组列与 world_state.scene_state 列
    # （callable，内部 PRAGMA 预检与 DROP TABLE IF EXISTS，见文件上方 _migrate_minimal_harness）
    _migrate_minimal_harness,
    # 迁移 14：world_summary_history 摘要快照表，供回档恢复 global_recap 与 table_profile
    # （callable，内部 CREATE IF NOT EXISTS，见文件上方 _migrate_world_summary_history）
    _migrate_world_summary_history,
    # 迁移 15：批中回档保留的轮次只补摘要和侧写。
    _migrate_pending_summary_turns,
    # 迁移 16：entities 补 san_day_start / san_day_loss 可回档数值列
    # （callable，内部 PRAGMA 预检再 ALTER，见文件上方 _migrate_entity_san_day_tracking）
    _migrate_entity_san_day_tracking,
]
