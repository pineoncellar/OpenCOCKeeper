# -*- coding: utf-8 -*-
"""
@File     :   storage.py
@Desc     :   存储层门面：核心表 CRUD（世界/实体/轮次/历史冷备 + world_storylets 切片池
             + storylet_history 快照日志）+ 时空坐标回档 + 全量导出导入
@Note     :   红线：所有方法强制显式 world_id，绝不接受窗口/会话 id；
             JSON 列统一经 core.json 编解码；undo 依赖 state_diff 取反后原子应用
             （scene_state 走 context_data.prev_scene_state 精确回档，不进 state_diff）
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List, Optional

from ..core import json as cjson
from ..core.config import get_settings
from ..core.db import Database, get_db
from ..core.exceptions import (
    EntityNotFoundError,
    StorageError,
    TurnNotFoundError,
    WorldNotFoundError,
)
from ..core.ids import make_turn_id
from ..core.log import get_logger
from .diff import negate_diff
from .schema import MIGRATIONS

# 白名单：拒绝拼接任意列名，从根上防 SQL 注入与误改
_NUMERIC_COLUMNS = frozenset({
    "hp", "hp_max", "mp", "mp_max", "san", "san_max",
    "san_day_start", "san_day_loss",
})
_JSON_COLUMNS = frozenset({"attributes_and_skills", "inventory", "tags", "background"})
_TEXT_COLUMNS = frozenset({"type", "name", "occupation"})

# 世界行显式列清单：跳过迁移 9 遗留的旧活跃场景列，业务只读写当前时空坐标
_WORLD_COLUMNS = (
    "world_id", "player_ids", "game_phase", "global_flags", "created_at",
    "global_recap", "module_name", "status", "combat_runtime", "table_profile",
    "scene_state",
)

# 当前时空坐标固定三字段（时间/地点/在场），未知键统一忽略
_SCENE_STATE_FIELDS = ("time", "location", "present")
_DEFAULT_SCOPE = "全局"

# 世界生命周期状态：ACTIVE 可游玩 / ARCHIVED 已结团归档（只读、Worker 跳过）
WORLD_STATUS_ACTIVE = "ACTIVE"
WORLD_STATUS_ARCHIVED = "ARCHIVED"
WORLD_STATUSES = frozenset({WORLD_STATUS_ACTIVE, WORLD_STATUS_ARCHIVED})

# Storylet 合法状态（与迁移 11 的 CHECK 约束保持一致）与允许的 Patch 操作
_STORYLET_STATUSES = frozenset({"active", "consumed", "retired"})
_STORYLET_PATCH_OPS = frozenset({"consume", "retire", "update", "add"})

logger = get_logger(__name__)


# ============================================
# 行解码
# ============================================


def _strip_scope_brackets(value: Any) -> str:
    """剥离首尾空白与成对外层【】/[]，返回纯分组名（可能为空串）。"""
    text = str(value or "").strip()
    while len(text) >= 2 and (
        (text.startswith("【") and text.endswith("】"))
        or (text.startswith("[") and text.endswith("]"))
    ):
        text = text[1:-1].strip()
    return text


def _normalize_scope(value: Any, default: str = _DEFAULT_SCOPE) -> str:
    """分组名清洗：剥离括号后为空则回落默认分组。"""
    return _strip_scope_brackets(value) or default


def _coerce_scene_field(raw: Any) -> str:
    """场景字段归一：列表/元组过滤空白后以顿号拼接，其余标量转去空白字符串。"""
    if isinstance(raw, (list, tuple)):
        parts = [
            str(item).strip()
            for item in raw
            if item is not None and str(item).strip()
        ]
        return "、".join(parts)
    if isinstance(raw, str):
        return raw.strip()
    if raw is None:
        return ""
    return str(raw).strip()


def _decode_scene_state(raw: Any) -> dict:
    """解析 scene_state：非法或空串容错返回 {}，非 dict 也视为空。"""
    parsed = cjson.loads_or(raw, {})
    if not isinstance(parsed, dict):
        return {}
    return parsed


def _decode_combat_runtime(raw: Any) -> dict:
    """解析 combat_runtime：非法或空串容错返回 {}，非 dict 也视为空。"""
    parsed = cjson.loads_or(raw, {})
    if not isinstance(parsed, dict):
        return {}
    return parsed


def _normalize_scene_state(
    value: Any, base: Optional[dict] = None
) -> Dict[str, str]:
    """按三字段合并并规范化场景坐标，未知键忽略、值统一为短字符串。"""
    incoming = value if isinstance(value, dict) else {}
    current = base if isinstance(base, dict) else {}
    merged: Dict[str, str] = {}
    for key in _SCENE_STATE_FIELDS:
        if key in incoming:
            merged[key] = _coerce_scene_field(incoming.get(key))
        else:
            merged[key] = _coerce_scene_field(current.get(key))
    return merged


def _decode_world(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["player_ids"] = cjson.loads_or(result.get("player_ids")) or []
    result["global_flags"] = cjson.loads_or(result.get("global_flags")) or {}
    result["combat_runtime"] = cjson.loads_or(result.get("combat_runtime")) or {}
    result["scene_state"] = _decode_scene_state(result.get("scene_state"))
    return result


def _decode_entity(row: sqlite3.Row) -> dict:
    result = dict(row)
    for field in _JSON_COLUMNS:
        result[field] = cjson.loads_or(result.get(field))
    return result


def _decode_turn(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["context_data"] = cjson.loads_or(result.get("context_data"))
    result["state_diff"] = cjson.loads_or(result.get("state_diff"))
    return result


def _decode_storylet(row: sqlite3.Row) -> dict:
    """Storylet 行解码：repeatable 整数列还原为 bool，scope 缺省归一为全局。"""
    result = dict(row)
    result["repeatable"] = bool(result.get("repeatable"))
    result["scope"] = _normalize_scope(result.get("scope"))
    return result


# ============================================
# Storage 门面
# ============================================


class Storage:
    """存储层统一入口，所有写操作走事务、所有方法都强制带 world_id。"""

    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        auto_migrate: bool = True,
        turns_window: Optional[int] = None,
    ) -> None:
        self._db = db or get_db()
        # 近程窗口缺省取 config.memory.recent_turns_window
        self._turns_window = int(
            turns_window or get_settings().get("memory.recent_turns_window", 20)
        )
        if auto_migrate:
            self.migrate()

    @property
    def db(self) -> Database:
        """底层 Database 实例（高级用法可绕过门面直连）。"""
        return self._db

    def migrate(self) -> int:
        """应用全部未执行的建表迁移，幂等可重复调用。"""
        return self._db.migrate(MIGRATIONS)

    def _require_world(self, world_id: str) -> None:
        if self.get_world(world_id) is None:
            raise WorldNotFoundError(f"世界不存在: {world_id}，请先 ensure_world 创建")

    def _require_entity(self, world_id: str, entity_id: str) -> None:
        if self.get_entity(world_id, entity_id) is None:
            raise EntityNotFoundError(f"实体不存在: {world_id}/{entity_id}")

    # ============================================
    # 世界全局状态
    # ============================================

    def ensure_world(
        self,
        world_id: str,
        *,
        module_name: str = "",
        player_ids: Optional[List[str]] = None,
        game_phase: str = "EXPLORATION",
        global_flags: Optional[Dict[str, Any]] = None,
        global_recap: str = "",
        status: str = WORLD_STATUS_ACTIVE,
        table_profile: str = "",
    ) -> dict:
        """确保世界存在（不存在则创建），返回当前世界状态。

        实体/轮次均外键依赖世界，因此创建任何数据前必须先有世界行。
        强制约束：创建世界必须绑定 data/modules 下已存在的模组文件，
        缺省/空串/文件不存在一律抛 ModuleFileMissingError 且世界不创建
        （文件校验在事务前）；已存在的世界保持 INSERT OR IGNORE 幂等语义，
        换绑走 update_world。combat_runtime 战场切片为软状态，新建世界默认为空；
        table_profile 为玩家风格侧写初始文本，缺省空串；scene_state 缺省空坐标。
        """
        from ..module.loader import resolve as resolve_module
        resolve_module(module_name)  # 强制必填：非空 + 白名单 + 文件存在  # 状态：绑定校验
        if status not in WORLD_STATUSES:
            raise ValueError(f"非法世界状态: {status}（可选 {sorted(WORLD_STATUSES)}）")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO world_state "
                "(world_id, player_ids, game_phase, global_flags, global_recap, module_name, "
                "status, table_profile) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    world_id,
                    cjson.dumps(player_ids or []),
                    game_phase,
                    cjson.dumps(global_flags or {}),
                    global_recap,
                    module_name,
                    status,
                    table_profile or "",
                ),
            )
        world = self.get_world(world_id)
        if world is None:
            # 理论上不会走到，防御未知驱动行为
            raise StorageError(f"创建世界 {world_id} 失败")
        return world

    def get_world(self, world_id: str) -> Optional[dict]:
        """读取世界状态；不存在返回 None。"""
        with self._db.read() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_WORLD_COLUMNS)} FROM world_state WHERE world_id = ?",
                (world_id,),
            ).fetchone()
        return _decode_world(row) if row else None

    def list_worlds(self, *, status: Optional[str] = None) -> List[dict]:
        """列出世界（按 world_id 排序）；status 非空时只返回该状态的世界。

        供 Worker 扫描只处理 ACTIVE 世界、归档世界静默跳过。
        """
        query = f"SELECT {', '.join(_WORLD_COLUMNS)} FROM world_state"
        params: List[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY world_id"
        with self._db.read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_decode_world(r) for r in rows]

    def update_world(
        self,
        world_id: str,
        *,
        module_name: Optional[str] = None,
        player_ids: Optional[List[str]] = None,
        game_phase: Optional[str] = None,
        global_flags: Optional[Dict[str, Any]] = None,
        global_recap: Optional[str] = None,
        status: Optional[str] = None,
        combat_runtime: Optional[Dict[str, Any]] = None,
        table_profile: Optional[str] = None,
        scene_state: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """部分更新世界状态；传入 None 的字段保持不变。

        module_name 传值即换绑模组（须是 data/modules 下存在的文件），
        传空串可解绑；global_recap 是宏观记忆固化写回的全局前情提要，
        传空串可主动清空，传 None 表示本次不改动；status 传值须为
        ACTIVE/ARCHIVED 之一，终局收尾据此把世界置为归档；
        combat_runtime 传 dict 即整体覆写战场切片（软状态，仅读取覆盖不参与回档）；
        table_profile 传字符串（含空串）即更新玩家风格侧写，传 None 不改动；
        scene_state 传 dict 即规范化覆写当前时空坐标，传 None 不改动。
        """
        self._require_world(world_id)
        from ..module.loader import resolve as resolve_module
        sets: List[str] = []
        params: List[Any] = []
        if module_name is not None:
            # 非空换绑须为 data/modules 下存在的文件；空串表示解绑（允许清空）  # 状态：换绑/解绑
            if module_name:
                resolve_module(module_name)
            sets.append("module_name = ?")
            params.append(module_name)
        if player_ids is not None:
            sets.append("player_ids = ?")
            params.append(cjson.dumps(player_ids))
        if game_phase is not None:
            sets.append("game_phase = ?")
            params.append(game_phase)
        if global_flags is not None:
            sets.append("global_flags = ?")
            params.append(cjson.dumps(global_flags))
        if global_recap is not None:
            sets.append("global_recap = ?")
            params.append(global_recap)
        if status is not None:
            if status not in WORLD_STATUSES:
                raise ValueError(f"非法世界状态: {status}（可选 {sorted(WORLD_STATUSES)}）")
            sets.append("status = ?")
            params.append(status)
        if combat_runtime is not None:
            sets.append("combat_runtime = ?")
            params.append(cjson.dumps(combat_runtime))
        if table_profile is not None:
            # 状态：传空串表示清空侧写；None 已在上面跳过，保持原值不动
            sets.append("table_profile = ?")
            params.append(table_profile)
        if scene_state is not None:
            state = _normalize_scene_state(scene_state, self.get_scene_state(world_id))
            sets.append("scene_state = ?")
            params.append(cjson.dumps(state))
        if sets:
            params.append(world_id)
            with self._db.transaction() as conn:
                conn.execute(
                    f"UPDATE world_state SET {', '.join(sets)} WHERE world_id = ?",
                    params,
                )
        return self.get_world(world_id)

    def get_combat_runtime(self, world_id: str) -> dict:
        """读取战斗运行时软状态（无则空字典）；Combat Agent 的战场切片唯一读写口。"""
        world = self.get_world(world_id)
        return (world or {}).get("combat_runtime") or {}

    def set_combat_runtime(self, world_id: str, cc: Dict[str, Any]) -> dict:
        """整体覆写战斗运行时软状态（不含则清除战斗标记）。"""
        return self.update_world(world_id, combat_runtime=cc or {}
                )
        return self.get_world(world_id)

    # ============================================
    # 当前时空坐标（2 行 scene_state，不进 state_diff）
    # ============================================

    def get_scene_state(self, world_id: str) -> dict:
        """读取世界当前时空坐标；无世界或未设置返回 {}。"""
        world = self.get_world(world_id)
        state = (world or {}).get("scene_state") or {}
        return state if isinstance(state, dict) else {}

    def set_scene_state(self, world_id: str, scene_state: dict) -> dict:
        """合并写入当前时空坐标，仅保留 time / location / present 三字段。"""
        current = self.get_scene_state(world_id)
        merged = _normalize_scene_state(scene_state, current)
        return self.update_world(world_id, scene_state=merged)

    # ============================================
    # 动态 Storylets 切片池与精确回档
    # ============================================

    def list_storylets(
        self,
        world_id: str,
        status: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> List[dict]:
        """列出某世界切片池（按 updated_at_turn ASC, id ASC），可按状态/分组筛选。"""
        sql = "SELECT * FROM world_storylets WHERE world_id = ?"
        params: List[Any] = [world_id]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY updated_at_turn ASC, id ASC"
        with self._db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        cards = [_decode_storylet(r) for r in rows]
        # 状态：SQL 只按世界/状态取行，scope 在解码归一后匹配，兼容直插脏行
        scope_filter = _strip_scope_brackets(scope) if scope is not None else ""
        if scope_filter:
            cards = [card for card in cards if card["scope"] == scope_filter]
        return cards

    def get_storylets_by_ids(
        self, world_id: str, ids: List[str]
    ) -> List[dict]:
        """按 ID 列表批量读取切片，返回按输入顺序去重后的已存在行。"""
        ordered: List[str] = []
        for item in ids or []:
            sid = str(item or "").strip()
            if sid and sid not in ordered:
                ordered.append(sid)
        if not ordered:
            return []
        placeholders = ",".join("?" * len(ordered))
        with self._db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM world_storylets WHERE world_id = ? "
                f"AND id IN ({placeholders})",
                [world_id, *ordered],
            ).fetchall()
        by_id = {str(r["id"]): _decode_storylet(r) for r in rows}
        return [by_id[sid] for sid in ordered if sid in by_id]

    def search_storylets(
        self,
        world_id: str,
        *,
        scope: Optional[str] = None,
        query: Optional[str] = None,
        status: Optional[str] = "active",
        limit: int = 30,
    ) -> List[dict]:
        """本地毫秒级检索切片：按状态/分组过滤，query 匹配 ID/标题/条件/正文。"""
        if limit is not None and int(limit) <= 0:
            return []
        sql = "SELECT * FROM world_storylets WHERE world_id = ?"
        params: List[Any] = [world_id]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY updated_at_turn ASC, id ASC"
        with self._db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        scope_filter = _strip_scope_brackets(scope) if scope is not None else ""
        needle = str(query or "").strip().lower()
        result: List[dict] = []
        for row in rows:
            card = _decode_storylet(row)
            if scope_filter and card["scope"] != scope_filter:
                continue  # 状态：按归一化分组匹配，脏行同样命中
            if needle:
                haystack = " ".join(
                    str(card.get(field) or "")
                    for field in ("id", "title", "when_cond", "content", "scope")
                ).lower()
                if needle not in haystack:
                    continue
            result.append(card)
            if limit is not None and len(result) >= max(int(limit), 0):
                break
        return result

    def get_storylet(self, world_id: str, storylet_id: str) -> Optional[dict]:
        """读取单个切片；不存在返回 None。"""
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM world_storylets WHERE world_id = ? AND id = ?",
                (world_id, storylet_id),
            ).fetchone()
        return _decode_storylet(row) if row else None

    def seed_storylets(
        self, world_id: str, items: List[dict], *, turn_num: int = 0
    ) -> int:
        """开局克隆模组模板卡到世界池，幂等并返回实际插入条数。

        忽略缺 id 或 when/when_cond 为空的脏项；scope 缺省回落为全局；
        实际插入的卡同事务写入一条 prev_row_json=NULL 的快照，使开场异常
        undo_turn(world_id, 0) 能清干净。
        """
        self._require_world(world_id)
        inserted = 0
        with self._db.transaction() as conn:
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                storylet_id = str(item.get("id") or "").strip()
                when_cond = str(item.get("when_cond") or item.get("when") or "").strip()
                if not storylet_id or not when_cond:
                    continue  # 状态：脏项跳过，不落无法路由的空壳卡
                title = str(item.get("title") or "").strip()
                content = str(item.get("content") or "").strip()
                repeatable = self._coerce_repeatable(item.get("repeatable"))
                scope = _normalize_scope(item.get("scope"))
                cur = conn.execute(
                    "INSERT OR IGNORE INTO world_storylets "
                    "(world_id, id, title, when_cond, content, repeatable, status, "
                    "source, updated_at_turn, scope) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'active', 'module', ?, ?)",
                    (
                        world_id,
                        storylet_id,
                        title,
                        when_cond,
                        content,
                        repeatable,
                        int(turn_num),
                        scope,
                    ),
                )
                if cur.rowcount <= 0:
                    continue  # 状态：已存在则保持原卡，幂等不重复记快照
                conn.execute(
                    "INSERT INTO storylet_history "
                    "(world_id, turn_num, storylet_id, prev_row_json) VALUES (?, ?, ?, NULL)",
                    (world_id, int(turn_num), storylet_id),
                )
                inserted += 1
        return inserted

    def apply_storylet_patches(
        self,
        world_id: str,
        turn_num: int,
        patches: List[dict],
        *,
        allowed_ids: Optional[set] = None,
        max_active: int = 50,
        max_add: Optional[int] = None,
        max_content_chars: int = 800,
        require_turn_exists: bool = False,
    ) -> dict:
        """单事务执行受限 Storylet Patch 列表，返回 applied / skipped 明细。

        防失控硬护栏：禁止物理删行；局部结算传入 allowed_ids 时拒绝 add 且
        只允许操作命中卡；add 受 max_active / max_add / 重名与必填字段拦截；
        content 截断；require_turn_exists=True 且 turn_num > 0 时在同一写事务先校
        验该轮仍存在，已被回档撤销则整批放弃并返回 turn_undone。
        每条实际生效的变更在写 world_storylets 前同事务记 storylet_history 快照。
        """
        self._require_world(world_id)
        applied: List[dict] = []
        skipped: List[dict] = []
        with self._db.transaction() as conn:
            if require_turn_exists and int(turn_num) > 0:
                turn_row = conn.execute(
                    "SELECT 1 FROM recent_turns WHERE world_id = ? AND turn_num = ?",
                    (world_id, int(turn_num)),
                ).fetchone()
                if turn_row is None:
                    # 状态：目标轮次已被回档撤销，整批放弃避免写出孤儿快照
                    return {
                        "applied": [],
                        "skipped": [
                            {"reason": "turn_undone", "turn_num": int(turn_num)}
                        ],
                    }
            active_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM world_storylets "
                    "WHERE world_id = ? AND status = 'active'",
                    (world_id,),
                ).fetchone()[0]
            )
            added_count = 0
            for patch in patches or []:
                if not isinstance(patch, dict):
                    skipped.append({"op": "", "id": "", "reason": "invalid_patch"})
                    continue
                op = str(patch.get("op") or "").strip()
                storylet_id = str(patch.get("id") or "").strip()
                entry = {"op": op, "id": storylet_id}
                if op not in _STORYLET_PATCH_OPS:
                    skipped.append({**entry, "reason": "unknown_op"})
                    continue
                if op == "add":
                    if allowed_ids is not None:
                        skipped.append({**entry, "reason": "add_forbidden_in_local_settle"})
                        continue
                    if max_add is not None and added_count >= max_add:
                        skipped.append({**entry, "reason": "max_add_reached"})
                        continue
                    if active_count >= max_active:
                        skipped.append({**entry, "reason": "max_active_reached"})
                        continue
                    if not storylet_id:
                        skipped.append({**entry, "reason": "missing_id"})
                        continue
                    title = str(patch.get("title") or "").strip()
                    when_cond = str(
                        patch.get("when_cond") or patch.get("when") or ""
                    ).strip()
                    content = self._clean_storylet_content(
                        patch.get("content"), max_content_chars
                    )
                    if not when_cond:
                        skipped.append({**entry, "reason": "missing_when"})
                        continue
                    if not content:
                        skipped.append({**entry, "reason": "missing_content"})
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM world_storylets WHERE world_id = ? AND id = ?",
                        (world_id, storylet_id),
                    ).fetchone()
                    if exists:
                        skipped.append({**entry, "reason": "duplicate_id"})
                        continue
                    repeatable = self._coerce_repeatable(patch.get("repeatable"))
                    scope = _normalize_scope(patch.get("scope"))
                    conn.execute(
                        "INSERT INTO world_storylets "
                        "(world_id, id, title, when_cond, content, repeatable, "
                        "status, source, updated_at_turn, scope) "
                        "VALUES (?, ?, ?, ?, ?, ?, 'active', 'dynamic', ?, ?)",
                        (
                            world_id,
                            storylet_id,
                            title,
                            when_cond,
                            content,
                            repeatable,
                            int(turn_num),
                            scope,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO storylet_history "
                        "(world_id, turn_num, storylet_id, prev_row_json) "
                        "VALUES (?, ?, ?, NULL)",
                        (world_id, int(turn_num), storylet_id),
                    )
                    active_count += 1
                    added_count += 1
                    applied.append(entry)
                    continue
                if allowed_ids is not None and storylet_id not in allowed_ids:
                    skipped.append({**entry, "reason": "id_not_allowed"})
                    continue
                row = conn.execute(
                    "SELECT * FROM world_storylets WHERE world_id = ? AND id = ?",
                    (world_id, storylet_id),
                ).fetchone()
                if row is None:
                    skipped.append({**entry, "reason": "not_found"})
                    continue
                prev_row = dict(row)
                if op == "consume":
                    conn.execute(
                        "UPDATE world_storylets SET status = 'consumed', updated_at_turn = ? "
                        "WHERE world_id = ? AND id = ?",
                        (int(turn_num), world_id, storylet_id),
                    )
                    if prev_row.get("status") == "active":
                        active_count -= 1  # 状态：同批释放名额，后续 add 可复用
                elif op == "retire":
                    conn.execute(
                        "UPDATE world_storylets SET status = 'retired', updated_at_turn = ? "
                        "WHERE world_id = ? AND id = ?",
                        (int(turn_num), world_id, storylet_id),
                    )
                    if prev_row.get("status") == "active":
                        active_count -= 1  # 状态：同批释放名额，后续 add 可复用
                else:
                    sets = ["updated_at_turn = ?"]
                    params: List[Any] = [int(turn_num)]
                    if "title" in patch:
                        sets.append("title = ?")
                        params.append(str(patch.get("title") or "").strip())
                    if "when" in patch or "when_cond" in patch:
                        sets.append("when_cond = ?")
                        params.append(
                            str(patch.get("when_cond") or patch.get("when") or "").strip()
                        )
                    if "content" in patch:
                        sets.append("content = ?")
                        params.append(
                            self._clean_storylet_content(
                                patch.get("content"), max_content_chars
                            )
                        )
                    if "repeatable" in patch:
                        raw_repeatable = patch.get("repeatable")
                        # 状态：None 或纯空白串视为模型未提供，保留既有可重复属性
                        if raw_repeatable is not None and not (
                            isinstance(raw_repeatable, str)
                            and not raw_repeatable.strip()
                        ):
                            sets.append("repeatable = ?")
                            params.append(self._coerce_repeatable(raw_repeatable))
                    cleaned_scope = _strip_scope_brackets(patch.get("scope"))
                    if cleaned_scope:
                        sets.append("scope = ?")
                        params.append(cleaned_scope)  # 状态：空串/纯空白/空括号均保留原分组
                    # 状态：update 不允许改 status，状态流转只能走 consume/retire
                    params.extend([world_id, storylet_id])
                    conn.execute(
                        f"UPDATE world_storylets SET {', '.join(sets)} "
                        "WHERE world_id = ? AND id = ?",
                        params,
                    )
                conn.execute(
                    "INSERT INTO storylet_history "
                    "(world_id, turn_num, storylet_id, prev_row_json) VALUES (?, ?, ?, ?)",
                    (world_id, int(turn_num), storylet_id, cjson.dumps(prev_row)),
                )
                applied.append(entry)
        return {"applied": applied, "skipped": skipped}

    @staticmethod
    def _clean_storylet_content(value: Any, max_content_chars: int) -> str:
        """切片正文清理：剥掉误抄的卡片头，超限时压缩【已披露】前缀并保留【未披露】尾段。"""
        text = str(value or "").strip()
        lines = text.split("\n")
        # 状态：模型误把 _render_cards 渲染的卡片头抄回 content，逐行剥掉并跳过紧随其后的空行
        header_re = re.compile(
            r"^\s*(?:-\s*\[[^\]]+\]\s*)?[^\n]*[｜|]\s*when\s*[:：]", re.IGNORECASE
        )
        trigger_re = re.compile(r"^\s*触发类型\s*[:：]\s*(?:可重复|一次性)\s*$")
        while lines:
            if header_re.match(lines[0]) or trigger_re.match(lines[0]):
                lines.pop(0)
                while lines and not lines[0].strip():
                    lines.pop(0)
                continue
            break
        if lines:
            lines[0] = re.sub(r"^\s*内容\s*[:：]\s*", "", lines[0], count=1)
        text = "\n".join(lines).strip()
        if not (
            max_content_chars
            and max_content_chars > 0
            and len(text) > int(max_content_chars)
        ):
            return text
        limit = int(max_content_chars)
        idx = text.rfind("【未披露】")
        if idx < 0:
            return text[:limit].strip()
        # 状态：保留【未披露】尾段，超限只压缩【已披露】前缀，绝不把未披露信息截掉
        tail = text[idx:].strip()
        if len(tail) >= limit:
            return tail[:limit].strip()
        prefix = text[:idx].rstrip()
        if not prefix:
            return tail
        sep = "\n" if "\n" in text[:idx] else ""
        budget = limit - len(tail) - len(sep)
        if budget <= 0:
            return tail
        if budget == 1:
            return (prefix[:1] + sep + tail)[:limit].strip()
        return (prefix[: budget - 1].rstrip() + "…" + sep + tail).strip()

    @staticmethod
    def _coerce_repeatable(value: Any) -> int:
        """repeatable 归一化为 0/1：字符串仅真值词记 1，"false"/"0" 等记 0。"""
        if isinstance(value, str):
            return 1 if value.strip().lower() in {"1", "true", "yes", "on"} else 0
        return 1 if value else 0

    def _rollback_storylets(
        self,
        conn: sqlite3.Connection,
        world_id: str,
        from_turn: int,
        *,
        exact_turn: bool = False,
    ) -> None:
        """按快照日志逆序回放 Storylet 变更（undo_turn / undo_from 事务内调用）。"""
        condition = "turn_num = ?" if exact_turn else "turn_num >= ?"
        rows = conn.execute(
            f"SELECT * FROM storylet_history WHERE world_id = ? AND {condition} "
            "ORDER BY id DESC",
            (world_id, int(from_turn)),
        ).fetchall()
        for row in rows:
            prev = row["prev_row_json"]
            if prev is None:
                conn.execute(
                    "DELETE FROM world_storylets WHERE world_id = ? AND id = ?",
                    (world_id, row["storylet_id"]),
                )
                continue
            snapshot = cjson.loads_or(prev)
            if not isinstance(snapshot, dict):
                # 状态：损坏快照无法还原，告警后跳过该行继续回放其余记录
                logger.warning(
                    "storylet_history 快照损坏，已跳过: world=%s id=%s",
                    world_id,
                    row["storylet_id"],
                )
                continue
            conn.execute(
                "INSERT OR REPLACE INTO world_storylets "
                "(world_id, id, title, when_cond, content, repeatable, status, "
                "source, updated_at_turn, scope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    world_id,
                    str(snapshot.get("id") or row["storylet_id"]),
                    snapshot.get("title", ""),
                    snapshot.get("when_cond", ""),
                    snapshot.get("content", ""),
                    int(snapshot.get("repeatable", 0) or 0),
                    snapshot.get("status", "active"),
                    snapshot.get("source", "module"),
                    int(snapshot.get("updated_at_turn", 0) or 0),
                    _normalize_scope(snapshot.get("scope")),
                ),
            )
        conn.execute(
            f"DELETE FROM storylet_history WHERE world_id = ? AND {condition}",
            (world_id, int(from_turn)),
        )

    def delete_world(self, world_id: str) -> bool:
        """删除世界及其所有实体/轮次/历史（外键级联）；返回是否删除成功。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM world_state WHERE world_id = ?", (world_id,)
            )
        return cur.rowcount > 0

    # ============================================
    # 实体与角色
    # ============================================

    def create_entity(
        self,
        world_id: str,
        entity_id: str,
        entity_type: str,
        name: str,
        *,
        hp: int = 0,
        hp_max: int = 0,
        mp: int = 0,
        mp_max: int = 0,
        san: int = 0,
        san_max: int = 0,
        san_day_start: Optional[int] = None,
        san_day_loss: int = 0,
        attributes_and_skills: Optional[Dict[str, Any]] = None,
        inventory: Optional[List[dict]] = None,
        tags: Optional[List[str]] = None,
        background: Optional[Dict[str, Any]] = None,
        occupation: str = "",
    ) -> dict:
        """新建实体；世界必须已存在，否则抛 WorldNotFoundError。

        background 为调查员入模组前的背景故事 JSON（形象/信念/羁绊/创伤等），
        与 glyphkeeper Character 背景字段键对齐，键见 storage/schema.py 迁移 4 注释；
        occupation 为调查员职业（角色卡 xlsx E5，如"私家侦探"）；
        san_day_start 为当日理智起始值（未传时默认取 san）、san_day_loss 为当日已损失理智
        （迁移 16 新增两列，走 numeric_changes 可回档）。
        """
        if san_day_start is None:  # 状态：未显式传入时当日起始理智对齐当前 san
            san_day_start = san
        self._require_world(world_id)
        with self._db.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO entities (world_id, id, type, name, hp, hp_max, mp, mp_max, "
                    "san, san_max, san_day_start, san_day_loss, attributes_and_skills, "
                    "inventory, tags, background, occupation) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        world_id,
                        entity_id,
                        entity_type,
                        name,
                        hp,
                        hp_max,
                        mp,
                        mp_max,
                        san,
                        san_max,
                        san_day_start,
                        san_day_loss,
                        cjson.dumps(attributes_and_skills or {}),
                        cjson.dumps(inventory or []),
                        cjson.dumps(tags or []),
                        cjson.dumps(background or {}),
                        occupation,
                    ),
                )
            except sqlite3.IntegrityError as e:
                # 外键失败说明世界缺失，主键冲突说明实体重复，分开提示便于定位
                if "FOREIGN KEY" in str(e):
                    raise WorldNotFoundError(f"世界不存在: {world_id}") from e
                raise StorageError(f"创建实体 {entity_id} 失败: {e}") from e
        return self.get_entity(world_id, entity_id)

    def get_entity(self, world_id: str, entity_id: str) -> Optional[dict]:
        """读取单个实体；不存在返回 None。"""
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE world_id = ? AND id = ?",
                (world_id, entity_id),
            ).fetchone()
        return _decode_entity(row) if row else None

    def get_entities(
        self, world_id: str, *, entity_type: Optional[str] = None
    ) -> List[dict]:
        """读取某世界全部实体，可按 type 过滤（PC/NPC/SCENE/ITEM）。"""
        sql = "SELECT * FROM entities WHERE world_id = ?"
        params: List[Any] = [world_id]
        if entity_type is not None:
            sql += " AND type = ?"
            params.append(entity_type)
        sql += " ORDER BY id"
        with self._db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_decode_entity(r) for r in rows]

    def update_entity(self, world_id: str, entity_id: str, **fields: Any) -> dict:
        """部分更新实体；字段按白名单校验，JSON 字段传 Python 对象即可。"""
        self._require_entity(world_id, entity_id)
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key in _NUMERIC_COLUMNS:
                if not isinstance(value, int):
                    raise ValueError(
                        f"字段 {key} 需要整数，收到 {type(value).__name__}"
                    )
                sets.append(f"{key} = ?")
                params.append(value)
            elif key in _JSON_COLUMNS:
                sets.append(f"{key} = ?")
                params.append(cjson.dumps(value))
            elif key in _TEXT_COLUMNS:
                sets.append(f"{key} = ?")
                params.append(value)
            else:
                raise ValueError(f"未知实体字段: {key}")
        if not sets:
            return self.get_entity(world_id, entity_id)
        sets.append("updated_at = datetime('now', 'localtime')")
        params.extend([world_id, entity_id])
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE entities SET {', '.join(sets)} "
                "WHERE world_id = ? AND id = ?",
                params,
            )
        return self.get_entity(world_id, entity_id)

    def delete_entity(self, world_id: str, entity_id: str) -> bool:
        """删除实体；返回是否删除成功。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM entities WHERE world_id = ? AND id = ?",
                (world_id, entity_id),
            )
        return cur.rowcount > 0

    def adjust_stat(self, world_id: str, entity_id: str, field: str, delta: int) -> int:
        """原子增减数值字段（hp/san 等），返回调整后的新值。"""
        if field not in _NUMERIC_COLUMNS:
            raise ValueError(f"不可调整的数值字段: {field}")
        self._require_entity(world_id, entity_id)
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE entities SET {field} = {field} + ?, "
                "updated_at = datetime('now', 'localtime') "
                "WHERE world_id = ? AND id = ?",
                (delta, world_id, entity_id),
            )
            row = conn.execute(
                f"SELECT {field} FROM entities WHERE world_id = ? AND id = ?",
                (world_id, entity_id),
            ).fetchone()
        return int(row[0])

    def add_tag(self, world_id: str, entity_id: str, tag: str) -> dict:
        """给实体追加一个 Tag（去重），返回更新后的实体。"""
        entity = self.get_entity(world_id, entity_id)
        if entity is None:
            raise EntityNotFoundError(f"实体不存在: {world_id}/{entity_id}")
        tags = entity["tags"]
        if tag not in tags:
            tags.append(tag)
        return self.update_entity(world_id, entity_id, tags=tags)

    def remove_tag(self, world_id: str, entity_id: str, tag: str) -> dict:
        """移除实体上的一个 Tag（不存在则静默），返回更新后的实体。"""
        entity = self.get_entity(world_id, entity_id)
        if entity is None:
            raise EntityNotFoundError(f"实体不存在: {world_id}/{entity_id}")
        tags = entity["tags"]
        if tag in tags:
            tags.remove(tag)
        return self.update_entity(world_id, entity_id, tags=tags)

    # ============================================
    # 最近对话与回档
    # ============================================

    def append_turn(
        self,
        world_id: str,
        *,
        turn_num: int,
        context_data: Optional[Dict[str, Any]] = None,
        state_diff: Optional[dict] = None,
    ) -> dict:
        """写入一轮记录并裁剪近程窗口，返回落库的轮次 dict。"""
        self._require_world(world_id)
        turn_id = make_turn_id(world_id, turn_num)
        with self._db.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO recent_turns (world_id, turn_id, turn_num, "
                    "context_data, state_diff) VALUES (?, ?, ?, ?, ?)",
                    (
                        world_id,
                        turn_id,
                        turn_num,
                        cjson.dumps(context_data or {}),
                        cjson.dumps(state_diff or {}),
                    ),
                )
            except sqlite3.IntegrityError as e:
                raise StorageError(f"写入轮次 {turn_id} 失败（可能重复）: {e}") from e
            self._prune_turns(conn, world_id)
        return self.get_turn(world_id, turn_num)

    def commit_turn(
        self,
        world_id: str,
        turn_num: int,
        *,
        state_diff: Optional[dict] = None,
        context_data: Optional[Dict[str, Any]] = None,
        scene_state: Optional[Dict[str, Any]] = None,
        combat_runtime: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """单事务内应用 state_diff、场景时空变更并写入轮次记录。

        与 append_turn 的差异：本方法把「应用 diff」与「写轮次」放同一事务，
        保证一轮变更与回档记录原子一致，崩溃不留半截状态；空 diff 也允许。
        context_data 携带 scene_state（或显式传 scene_state）时，同事务把变更前
        的旧 scene_state 精确记入 context_data["prev_scene_state"] 并更新世界坐标，
        不侵入 state_diff 三分区；combat_runtime 同理记入 prev_combat_runtime。
        """
        self._require_world(world_id)
        diff = state_diff or {}
        ctx = dict(context_data or {})
        scene_patch = scene_state if scene_state is not None else ctx.get("scene_state")
        scene_update = isinstance(scene_patch, dict) and (
            scene_state is not None or "scene_state" in ctx
        )
        combat_patch = (
            combat_runtime if combat_runtime is not None else ctx.get("combat_runtime")
        )
        combat_update = isinstance(combat_patch, dict) and (
            combat_runtime is not None or "combat_runtime" in ctx
        )
        turn_id = make_turn_id(world_id, turn_num)
        with self._db.transaction() as conn:
            if scene_update:
                row = conn.execute(
                    "SELECT scene_state FROM world_state WHERE world_id = ?",
                    (world_id,),
                ).fetchone()
                prev_state = _decode_scene_state(row["scene_state"] if row else "{}")
                merged = _normalize_scene_state(scene_patch, prev_state)
                ctx["prev_scene_state"] = prev_state
                ctx["scene_state"] = scene_patch
                conn.execute(
                    "UPDATE world_state SET scene_state = ? WHERE world_id = ?",
                    (cjson.dumps(merged), world_id),
                )  # 状态：同事务记录旧时空并写入新坐标
            if combat_update:
                row = conn.execute(
                    "SELECT combat_runtime FROM world_state WHERE world_id = ?",
                    (world_id,),
                ).fetchone()
                prev_combat = _decode_combat_runtime(
                    row["combat_runtime"] if row else "{}"
                )
                if "prev_combat_runtime" not in ctx:
                    ctx["prev_combat_runtime"] = prev_combat
                ctx["combat_runtime"] = combat_patch
                conn.execute(
                    "UPDATE world_state SET combat_runtime = ? WHERE world_id = ?",
                    (cjson.dumps(combat_patch), world_id),
                )  # 状态：同事务记录旧战场并写入新切片
            if diff:
                self._apply_diff(conn, world_id, diff)  # 状态：应用本轮变更
            try:
                conn.execute(
                    "INSERT INTO recent_turns (world_id, turn_id, turn_num, "
                    "context_data, state_diff) VALUES (?, ?, ?, ?, ?)",
                    (
                        world_id,
                        turn_id,
                        turn_num,
                        cjson.dumps(ctx),
                        cjson.dumps(diff),
                    ),
                )
            except sqlite3.IntegrityError as e:
                raise StorageError(f"写入轮次 {turn_id} 失败（可能重复）: {e}") from e
            self._prune_turns(conn, world_id)
        return self.get_turn(world_id, turn_num)

    def update_turn_context_data(
        self, world_id: str, turn_num: int, **updates: Any
    ) -> dict:
        """合并更新某轮次 context_data 字段，不触碰 state_diff（回档单元不变）。

        供串行管线把 Narrator 玩家视角叙事覆盖 assistant、手记转存 directive 等；
        updates 为要合并写回的键值；轮次不存在抛 TurnNotFoundError。
        """
        turn = self.get_turn(world_id, turn_num)
        if turn is None:
            raise TurnNotFoundError(
                f"轮次不存在: world={world_id} turn={turn_num}"
            )
        merged = dict(turn.get("context_data") or {})
        merged.update(updates)
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE recent_turns SET context_data = ? "
                "WHERE world_id = ? AND turn_num = ?",
                (cjson.dumps(merged), world_id, turn_num),
            )
        return self.get_turn(world_id, turn_num)

    def _prune_turns(self, conn: sqlite3.Connection, world_id: str) -> None:
        # 只保留最近 N 轮；被裁掉的轮次连同其 state_diff 一并删除，超出窗口即不可回档
        row = conn.execute(
            "SELECT turn_num FROM recent_turns WHERE world_id = ? "
            "ORDER BY turn_num DESC LIMIT 1 OFFSET ?",
            (world_id, self._turns_window),
        ).fetchone()
        if row is None:
            return
        cutoff = row["turn_num"]
        # 批尾仍可回档时，保存移出窗口的批次前缀。只留摘要素材，不延长回档窗口。
        conn.execute(
            "INSERT OR IGNORE INTO pending_summary_turns "
            "(world_id, turn_num, context_data, batch_end) "
            "SELECT t.world_id, t.turn_num, t.context_data, h.last_turn_num "
            "FROM recent_turns t JOIN world_summary_history h ON h.world_id = t.world_id "
            "AND t.turn_num BETWEEN h.first_turn_num AND h.last_turn_num "
            "WHERE t.world_id = ? AND t.solidified = 1 AND t.turn_num <= ? "
            "AND h.last_turn_num > ?",
            (world_id, cutoff, cutoff),
        )
        conn.execute(
            "DELETE FROM pending_summary_turns WHERE world_id = ? AND batch_end <= ?",
            (world_id, cutoff),
        )
        conn.execute(
            "DELETE FROM recent_turns WHERE world_id = ? AND turn_num <= ?",
            (world_id, cutoff),
        )

    def get_turn(self, world_id: str, turn_num: int) -> Optional[dict]:
        """按轮次号读取单条记录；不存在返回 None。"""
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM recent_turns WHERE world_id = ? AND turn_num = ?",
                (world_id, turn_num),
            ).fetchone()
        return _decode_turn(row) if row else None

    def get_recent_turns(self, world_id: str, *, limit: Optional[int] = None) -> List[dict]:
        """按时间正序返回近程上下文，limit 缺省为窗口大小。"""
        limit = limit or self._turns_window
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM recent_turns WHERE world_id = ? "
                " ORDER BY turn_num DESC LIMIT ?) ORDER BY turn_num ASC",
                (world_id, limit),
            ).fetchall()
        return [_decode_turn(r) for r in rows]

    def next_turn_num(self, world_id: str) -> int:
        """返回下一可用轮次号：当前最大 turn_num + 1，无轮次则从 1 开始。

        主 Agent 编排器据此自增轮次，保证每次落库轮次号单调递增。
        """
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(turn_num), 0) + 1 AS n "
                "FROM (SELECT MAX(turn_num) AS turn_num FROM recent_turns WHERE world_id = ? "
                "UNION ALL SELECT MAX(turn_num) FROM pending_summary_turns "
                "WHERE world_id = ? AND batch_end IS NULL)",
                (world_id, world_id),
            ).fetchone()
        return int(row["n"])

    def get_unsolidified_turns(
        self, world_id: str, *, up_to_turn: Optional[int] = None
    ) -> List[dict]:
        """读取尚未固化进 RAG 的轮次（solidified=0，按 turn_num 升序）。

        up_to_turn 非空时只返回 <= 该轮次的记录，供固化接口按需截断批次。
        已固化的轮次不会重复出现，这是固化接口"只处理增量"的依据。
        """
        query = "SELECT * FROM recent_turns WHERE world_id = ? AND solidified = 0"
        params: List[Any] = [world_id]
        if up_to_turn is not None:
            query += " AND turn_num <= ?"
            params.append(int(up_to_turn))
        query += " ORDER BY turn_num ASC"
        with self._db.read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_decode_turn(r) for r in rows]

    def mark_turns_solidified(self, world_id: str, turn_nums: List[int]) -> int:
        """把指定轮次标记为已固化（solidified=1），返回实际更新的行数。

        固化接口在"提炼成功并写入 RAG"后调用，保证进度落库、崩溃后可续跑；
        占位符数量由内部 len(turn_nums) 生成，值全部走参数绑定，无注入风险。
        """
        nums = [int(n) for n in turn_nums]
        if not nums:
            return 0
        placeholders = ",".join("?" * len(nums))
        with self._db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE recent_turns SET solidified = 1 WHERE world_id = ? "
                f"AND turn_num IN ({placeholders})",
                [world_id, *nums],
            )
        return cur.rowcount

    def get_pending_summary_turns(self, world_id: str, before: int) -> List[dict]:
        """读取已写入 RAG、但因批中回档尚未纳入摘要的前缀。"""
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT turn_num, context_data FROM pending_summary_turns "
                "WHERE world_id = ? AND batch_end IS NULL AND turn_num < ? ORDER BY turn_num",
                (world_id, before),
            ).fetchall()
        return [
            {"turn_num": r["turn_num"], "context_data": cjson.loads_or(r["context_data"])}
            for r in rows
        ]

    def commit_consolidation(
        self,
        world_id: str,
        turn_nums: List[int],
        *,
        global_recap: str,
        table_profile: Optional[str] = None,
    ) -> int:
        """原子固化落库：记录摘要旧值快照、刷新前情提要与侧写、标记轮次已固化。

        turn_nums 为空直接返回 0，不写快照也不改世界；全部副作用在单事务内完成，
        任一失败整体回滚，避免快照/摘要与固化进度不一致。
        table_profile 为 None 时保留既有侧写不更新，返回实际标记的行数。
        """
        self._require_world(world_id)
        nums = [int(n) for n in turn_nums]
        if not nums:
            return 0
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT global_recap, table_profile FROM world_state WHERE world_id = ?",
                (world_id,),
            ).fetchone()
            prev_recap = (row["global_recap"] if row else "") or ""
            prev_profile = (row["table_profile"] if row else "") or ""
            conn.execute(
                "INSERT INTO world_summary_history "
                "(world_id, first_turn_num, last_turn_num, "
                "prev_global_recap, prev_table_profile) VALUES (?, ?, ?, ?, ?)",
                (world_id, min(nums), max(nums), prev_recap, prev_profile),
            )
            if table_profile is not None:
                conn.execute(
                    "UPDATE world_state SET global_recap = ?, table_profile = ? "
                    "WHERE world_id = ?",
                    (global_recap, table_profile, world_id),
                )
            else:
                conn.execute(
                    "UPDATE world_state SET global_recap = ? WHERE world_id = ?",
                    (global_recap, world_id),
                )
            placeholders = ",".join("?" * len(nums))
            cur = conn.execute(
                f"UPDATE recent_turns SET solidified = 1 WHERE world_id = ? "
                f"AND turn_num IN ({placeholders})",
                [world_id, *nums],
            )
            conn.execute(
                f"UPDATE pending_summary_turns SET batch_end = ? WHERE world_id = ? "
                f"AND turn_num IN ({placeholders})",
                [max(nums), world_id, *nums],
            )
        return cur.rowcount

    def undo_turn(self, world_id: str, turn_num: int) -> dict:
        """回档指定轮次：取反该轮 state_diff 原子应用，再删除该轮记录。

        返回被撤销的轮次信息；该轮已被窗口裁剪时抛 TurnNotFoundError。
        context_data 含 prev_scene_state 时同事务精确恢复旧时空坐标。
        """
        turn = self.get_turn(world_id, turn_num)
        if turn is None:
            raise TurnNotFoundError(
                f"世界 {world_id} 没有第 {turn_num} 轮记录（可能已被窗口裁剪）"
            )
        diff = turn["state_diff"] or {}
        reverse = negate_diff(diff)
        with self._db.transaction() as conn:
            self._apply_diff(conn, world_id, reverse)  # 状态：应用反向 diff
            self._rollback_storylets(conn, world_id, turn_num, exact_turn=True)  # 状态：回放切片快照
            self._restore_scene_state(conn, world_id, turn)  # 状态：精确恢复旧时空坐标
            self._restore_combat_runtime(conn, world_id, turn)  # 状态：精确恢复旧战场切片
            self._delete_created_entities(conn, world_id, turn)  # 状态：清理当轮新建实体
            self._rollback_world_summary(
                conn, world_id, int(turn_num), exact_turn=True
            )  # 状态：仅回滚覆盖该轮的最新快照
            conn.execute(  # 状态：删除已撤销轮次
                "DELETE FROM recent_turns WHERE world_id = ? AND turn_num = ?",
                (world_id, turn_num),
            )
        return turn

    def undo_from(self, world_id: str, turn_num: int) -> List[dict]:
        """撤销到第 turn_num 轮之前：单事务内倒序反转并删除 >= 该轮的全部记录。

        与 undo_turn 的单轮语义不同，本方法把「撤销 N 及之后所有轮次」作为一个
        原子单元——先校验目标轮次存在（窗口裁剪后缺失抛 TurnNotFoundError），
        再在同一事务内倒序应用各轮反向 diff 并批量删除记录，避免循环撤销中途
        失败留下部分撤销的脏状态；返回被撤销轮次（按 turn_num 升序）。
        被撤销轮次中最早一条 scene_state 变更的 prev_scene_state 即区间起点，
        据此一次性精确恢复旧时空坐标。
        """
        if self.get_turn(world_id, turn_num) is None:
            raise TurnNotFoundError(
                f"世界 {world_id} 没有第 {turn_num} 轮记录（可能已被窗口裁剪），无法撤销到此轮之前"
            )
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM recent_turns WHERE world_id = ? AND turn_num >= ? "
                "ORDER BY turn_num ASC",
                (world_id, int(turn_num)),
            ).fetchall()
        turns = [_decode_turn(r) for r in rows]
        if not turns:
            return []  # 状态：目标轮次存在但无 >= 记录（防御），无撤销动作
        # 状态：倒序撤销——从最新轮向目标轮逐轮取反，保证状态依赖顺序正确
        ordered = sorted(turns, key=lambda t: t["turn_num"], reverse=True)
        with self._db.transaction() as conn:
            for t in ordered:
                diff = t["state_diff"] or {}
                self._apply_diff(conn, world_id, negate_diff(diff))  # 状态：倒序反转
            self._rollback_storylets(
                conn, world_id, int(turn_num), exact_turn=False
            )  # 状态：回放 >= 目标轮次的切片快照
            for t in turns:  # 状态：升序找最早携带 prev_scene_state 的已撤销轮次
                if self._restore_scene_state(conn, world_id, t):
                    break
            for t in turns:  # 状态：升序找最早携带 prev_combat_runtime 的已撤销轮次
                if "prev_combat_runtime" in (t.get("context_data") or {}):
                    self._restore_combat_runtime(conn, world_id, t)
                    break
            for t in ordered:  # 状态：清理被撤销轮次当轮新建实体
                self._delete_created_entities(conn, world_id, t)
            self._rollback_world_summary(conn, world_id, int(turn_num))  # 状态：区间恢复摘要与侧写
            conn.execute(  # 状态：批量删除已撤销轮次
                "DELETE FROM recent_turns WHERE world_id = ? AND turn_num >= ?",
                (world_id, int(turn_num)),
            )
        return turns

    @staticmethod
    def _rollback_world_summary(
        conn: sqlite3.Connection,
        world_id: str,
        from_turn: int,
        *,
        exact_turn: bool = False,
    ) -> None:
        """按回档语义恢复 world_state 摘要与侧写并清理受影响快照。

        exact_turn=False 用于 undo_from：按 last_turn_num >= from_turn 的区间语义取最早
        一条快照作为区间前值写回，并删除全部受影响快照行。
        exact_turn=True 用于 undo_turn：只匹配真正覆盖该轮的快照区间；若其后已有更新批次
        叠加则不修改摘要、不删除快照，仅记 warning，避免破坏后续批次。
        """
        conn.execute(
            "DELETE FROM pending_summary_turns WHERE world_id = ? AND turn_num "
            + ("= ?" if exact_turn else ">= ?"),
            (world_id, from_turn),
        )
        if exact_turn:
            rows = conn.execute(
                "SELECT * FROM world_summary_history "
                "WHERE world_id = ? AND first_turn_num <= ? AND last_turn_num >= ? "
                "ORDER BY id ASC",
                (world_id, int(from_turn), int(from_turn)),
            ).fetchall()
            if not rows:
                return  # 状态：无覆盖该轮快照（Turn 0 或未固化轮次），保持摘要不动
            hit = rows[0]
            later = conn.execute(
                "SELECT 1 FROM world_summary_history "
                "WHERE world_id = ? AND id > ? LIMIT 1",
                (world_id, hit["id"]),
            ).fetchone()
            if later is not None:
                logger.warning(
                    "摘要快照后存在更新批次，单轮回档不改摘要 world=%s turn=%s snapshot=%s",
                    world_id, from_turn, hit["id"],
                )
                return  # 状态：后续批次叠加在其后，保留摘要与全部快照
            conn.execute(
                "UPDATE world_state SET global_recap = ?, table_profile = ? "
                "WHERE world_id = ?",
                (
                    hit["prev_global_recap"],
                    hit["prev_table_profile"],
                    world_id,
                ),
            )
            conn.execute(
                "DELETE FROM world_summary_history WHERE id = ?",
                (hit["id"],),
            )
            return
        rows = conn.execute(
            "SELECT * FROM world_summary_history "
            "WHERE world_id = ? AND last_turn_num >= ? ORDER BY id ASC",
            (world_id, int(from_turn)),
        ).fetchall()
        if not rows:
            return
        earliest = rows[0]
        conn.execute(
            "UPDATE pending_summary_turns SET batch_end = NULL "
            "WHERE world_id = ? AND batch_end >= ?",
            (world_id, from_turn),
        )
        # 已保留的向量仍有效。只暂存被整批回退的前缀，不重置 solidified。
        conn.execute(
            "INSERT OR IGNORE INTO pending_summary_turns (world_id, turn_num, context_data) "
            "SELECT world_id, turn_num, context_data FROM recent_turns "
            "WHERE world_id = ? AND turn_num >= ? AND turn_num < ? AND solidified = 1",
            (world_id, earliest["first_turn_num"], from_turn),
        )
        conn.execute(
            "UPDATE world_state SET global_recap = ?, table_profile = ? "
            "WHERE world_id = ?",
            (
                earliest["prev_global_recap"],
                earliest["prev_table_profile"],
                world_id,
            ),
        )
        conn.execute(
            "DELETE FROM world_summary_history "
            "WHERE world_id = ? AND last_turn_num >= ?",
            (world_id, int(from_turn)),
        )

    @staticmethod
    def _restore_scene_state(
        conn: sqlite3.Connection, world_id: str, turn: dict
    ) -> bool:
        """若轮次记录了 prev_scene_state，则精确回写该旧坐标并返回 True。"""
        ctx = turn.get("context_data") or {}
        if "prev_scene_state" not in ctx:
            return False
        prev_state = ctx.get("prev_scene_state")
        if not isinstance(prev_state, dict):
            return False
        conn.execute(
            "UPDATE world_state SET scene_state = ? WHERE world_id = ?",
            (cjson.dumps(prev_state), world_id),
        )
        return True

    @staticmethod
    def _restore_combat_runtime(
        conn: sqlite3.Connection, world_id: str, turn: dict
    ) -> bool:
        """若轮次记录了 prev_combat_runtime，则精确回写旧战场切片并返回 True。"""
        ctx = turn.get("context_data") or {}
        if "prev_combat_runtime" not in ctx:
            return False
        prev_combat = ctx.get("prev_combat_runtime")
        if not isinstance(prev_combat, dict):
            return False
        conn.execute(
            "UPDATE world_state SET combat_runtime = ? WHERE world_id = ?",
            (cjson.dumps(prev_combat), world_id),
        )
        return True

    @staticmethod
    def _delete_created_entities(
        conn: sqlite3.Connection, world_id: str, turn: dict
    ) -> None:
        """删除轮次 context_data.created_entity_ids 记录当轮补注册的新实体。"""
        ctx = turn.get("context_data") or {}
        created = ctx.get("created_entity_ids")
        if not isinstance(created, list) or not created:
            return
        for entity_id in created:
            conn.execute(
                "DELETE FROM entities WHERE world_id = ? AND id = ?",
                (world_id, entity_id),
            )  # 状态：当轮新建实体随回档彻底清除

    def _apply_diff(self, conn: sqlite3.Connection, world_id: str, diff: dict) -> None:
        # 数值分区：路径形如 "player_01.hp"，拆分实体与字段后增量更新
        for path, delta in (diff.get("numeric_changes") or {}).items():
            entity_id, _, field = path.partition(".")
            if not entity_id or field not in _NUMERIC_COLUMNS:
                raise StorageError(f"非法数值变更路径: {path}")
            cur = conn.execute(
                f"UPDATE entities SET {field} = {field} + ?, "
                "updated_at = datetime('now', 'localtime') "
                "WHERE world_id = ? AND id = ?",
                (delta, world_id, entity_id),
            )
            if cur.rowcount == 0:
                raise EntityNotFoundError(f"回档目标实体不存在: {world_id}/{entity_id}")
        # tags / inventory 分区：按实体分组读改写
        for group_name in ("tags", "inventory"):
            for entity_id, holder in diff.get(group_name, {}).items():
                row = conn.execute(
                    "SELECT * FROM entities WHERE world_id = ? AND id = ?",
                    (world_id, entity_id),
                ).fetchone()
                if row is None:
                    raise EntityNotFoundError(f"回档目标实体不存在: {world_id}/{entity_id}")
                current = cjson.loads_or(row[group_name]) or []
                self._apply_list_diff(current, holder, group_name)
                conn.execute(
                    f"UPDATE entities SET {group_name} = ?, "
                    "updated_at = datetime('now', 'localtime') "
                    "WHERE world_id = ? AND id = ?",
                    (cjson.dumps(current), world_id, entity_id),
                )

    @staticmethod
    def _apply_list_diff(current: list, holder: dict, group_name: str) -> None:
        # added 表示要补回，removed 表示要移除；物品按 name 匹配删除避免字典细节残留
        for item in holder.get("added", []):
            if item not in current:
                current.append(item)
        for item in holder.get("removed", []):
            if group_name == "inventory":
                current[:] = [i for i in current if i.get("name") != item.get("name")]
            else:
                if item in current:
                    current.remove(item)

    # ============================================
    # 全量历史冷备
    # ============================================

    def append_history(self, world_id: str, role: str, content: str) -> None:
        """追加一条原始对话到冷备日志。"""
        self._require_world(world_id)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO chat_history_all (world_id, role, content) VALUES (?, ?, ?)",
                (world_id, role, content),
            )

    def query_history(
        self,
        world_id: str,
        *,
        limit: Optional[int] = None,
        since_id: Optional[int] = None,
    ) -> List[dict]:
        """按时间正序查询历史，可限制条数或从某条 id 之后开始。"""
        sql = "SELECT * FROM chat_history_all WHERE world_id = ?"
        params: List[Any] = [world_id]
        if since_id is not None:
            sql += " AND id > ?"
            params.append(since_id)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._db.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


    # ============================================
    # 世界全量导出 / 导入（存档恢复）
    # ============================================

    def export_world(self, world_id: str) -> Optional[dict]:
        """导出某世界全量数据（各表原始行），供全量存档；世界不存在返回 None。

        JSON 列保持库内原始文本（player_ids/global_flags/attributes_and_skills/
        inventory/tags/background/context_data/state_diff/scene_state），
        import_world 直插即可。world_storylets 与 storylet_history 为迁移 11 新增，
        旧存档无这些键时导入按空列表降级；world_summary_history 为迁移 14 新增，
        同样兼容旧存档缺键；旧场景手记表已由迁移 13 移除不再导出，
        当前时空坐标随 world.scene_state 与切片 scope 分组一并导出。
        """
        if self.get_world(world_id) is None:
            return None
        with self._db.read() as conn:
            world = conn.execute(
                f"SELECT {', '.join(_WORLD_COLUMNS)} FROM world_state WHERE world_id = ?",
                (world_id,),
            ).fetchone()
            entities = conn.execute(
                "SELECT * FROM entities WHERE world_id = ? ORDER BY id", (world_id,)
            ).fetchall()
            turns = conn.execute(
                "SELECT * FROM recent_turns WHERE world_id = ? ORDER BY turn_num",
                (world_id,),
            ).fetchall()
            history = conn.execute(
                "SELECT * FROM chat_history_all WHERE world_id = ? ORDER BY id",
                (world_id,),
            ).fetchall()
            storylets = conn.execute(
                "SELECT * FROM world_storylets WHERE world_id = ? ORDER BY id",
                (world_id,),
            ).fetchall()
            storylet_history = conn.execute(
                "SELECT * FROM storylet_history WHERE world_id = ? ORDER BY id",
                (world_id,),
            ).fetchall()
            pending = conn.execute(
                "SELECT * FROM pending_summary_turns WHERE world_id = ? ORDER BY turn_num",
                (world_id,),
            ).fetchall()
            summary_history = conn.execute(
                "SELECT * FROM world_summary_history WHERE world_id = ? ORDER BY id",
                (world_id,),
            ).fetchall()
        return {
            "world": dict(world),
            "entities": [dict(r) for r in entities],
            "turns": [dict(r) for r in turns],
            "history": [dict(r) for r in history],
            "world_storylets": [dict(r) for r in storylets],
            "storylet_history": [dict(r) for r in storylet_history],
            "world_summary_history": [dict(r) for r in summary_history],
            "pending_summary_turns": [dict(r) for r in pending],
        }

    def import_world(self, data: dict, world_id: str) -> None:
        """把导出的世界数据重建到 world_id（目标必须不存在，调用方先删旧世界）。

        world_id 统一改写为导入目标（支持存档改名恢复）；chat_history_all 的
        AUTOINCREMENT id 不保留（重新分配，id 仅审计用）；单事务原子，失败整体回滚。
        world_storylets / storylet_history / world_summary_history 缺省为空列表，
        兼容迁移 11 前与迁移 14 前的老存档；
        旧存档多余的旧场景手记键静默忽略，缺失 scope 或 scene_state 自动补
        默认值 '全局' 与 '{}'。
        """
        if self.get_world(world_id) is not None:
            raise StorageError(f"目标世界已存在: {world_id}，请先删除")
        world = dict(data.get("world") or {})
        entities = list(data.get("entities") or [])
        turns = list(data.get("turns") or [])
        history = list(data.get("history") or [])
        # 状态：旧存档多余的旧场景手记键不再读取，静默忽略
        storylets = list(data.get("world_storylets") or [])  # 状态：旧存档无该键，按空处理
        storylet_history = list(data.get("storylet_history") or [])
        storylet_history.sort(key=lambda h: int(h.get("id", 0) or 0))
        summary_history = list(data.get("world_summary_history") or [])
        summary_history.sort(key=lambda h: int(h.get("id", 0) or 0))
        scene_state_raw = world.get("scene_state", "{}")
        if isinstance(scene_state_raw, dict):
            scene_state_raw = cjson.dumps(scene_state_raw)
        elif not isinstance(scene_state_raw, str) or not scene_state_raw.strip():
            scene_state_raw = "{}"
        else:
            parsed_state = cjson.loads_or(scene_state_raw, None)
            if not isinstance(parsed_state, dict):
                scene_state_raw = "{}"  # 状态：旧存档脏 scene_state 容错回落空坐标
        with self._db.transaction() as conn:
            # 世界行：world_id 改写，其余列保留（显式列清单，漏列会静默回落默认值）
            wcols = [
                "world_id", "player_ids", "game_phase", "global_flags", "created_at",
                "global_recap", "module_name", "status", "combat_runtime",
                "table_profile", "scene_state",
            ]
            wvals = [
                world_id,
                world.get("player_ids", "[]"),
                world.get("game_phase", "EXPLORATION"),
                world.get("global_flags", "{}"),
                world.get("created_at") or _now_iso(),
                world.get("global_recap", ""),
                world.get("module_name", ""),
                world.get("status", "ACTIVE"),
                world.get("combat_runtime", "{}"),
                world.get("table_profile", ""),
                scene_state_raw,
            ]
            conn.execute(
                f"INSERT INTO world_state ({', '.join(wcols)}) "
                f"VALUES ({', '.join('?' * len(wcols))})",
                wvals,
            )
            # 实体
            ecols = [
                "world_id", "id", "type", "name", "hp", "hp_max", "mp", "mp_max",
                "san", "san_max", "san_day_start", "san_day_loss",
                "attributes_and_skills", "inventory", "tags",
                "created_at", "updated_at", "background", "occupation",
            ]
            for e in entities:
                conn.execute(
                    f"INSERT INTO entities ({', '.join(ecols)}) "
                    f"VALUES ({', '.join('?' * len(ecols))})",
                    [
                        world_id, e.get("id", ""), e.get("type", ""), e.get("name", ""),
                        e.get("hp", 0), e.get("hp_max", 0), e.get("mp", 0),
                        e.get("mp_max", 0), e.get("san", 0), e.get("san_max", 0),
                        # 状态：迁移 16 前老存档无这两列，回落当日起始取 san、已损失取 0
                        e.get("san_day_start", e.get("san", 0)),
                        e.get("san_day_loss", 0),
                        e.get("attributes_and_skills", "{}"), e.get("inventory", "[]"),
                        e.get("tags", "[]"), e.get("created_at") or _now_iso(),
                        e.get("updated_at") or _now_iso(),
                        e.get("background", "{}"), e.get("occupation", ""),
                    ],
                )
            # 轮次
            tcols = [
                "world_id", "turn_id", "turn_num", "context_data", "state_diff",
                "created_at", "solidified",
            ]
            for t in turns:
                conn.execute(
                    f"INSERT INTO recent_turns ({', '.join(tcols)}) "
                    f"VALUES ({', '.join('?' * len(tcols))})",
                    [
                        world_id, t.get("turn_id", ""), t.get("turn_num", 0),
                        t.get("context_data", "{}"), t.get("state_diff", "{}"),
                        t.get("created_at") or _now_iso(), t.get("solidified", 0),
                    ],
                )
            # 历史冷备：不保留原 id，重新自增分配
            for h in history:
                conn.execute(
                    "INSERT INTO chat_history_all (world_id, role, content, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (world_id, h.get("role", ""), h.get("content", ""),
                     h.get("created_at") or _now_iso()),
                )
            # 旧场景手记表已移除：旧存档多余的旧场景手记键在上方静默忽略
            # 动态切片池：world_id 改写，repeatable 保持整型原文，缺省 scope 补全局
            stcols = [
                "world_id", "id", "title", "when_cond", "content", "repeatable",
                "status", "source", "updated_at_turn", "scope",
            ]
            for st in storylets:
                conn.execute(
                    f"INSERT INTO world_storylets ({', '.join(stcols)}) "
                    f"VALUES ({', '.join('?' * len(stcols))})",
                    [
                        world_id,
                        st.get("id", ""),
                        st.get("title", ""),
                        st.get("when_cond", ""),
                        st.get("content", ""),
                        1 if st.get("repeatable") else 0,
                        st.get("status", "active"),
                        st.get("source", "module"),
                        st.get("updated_at_turn", 0),
                        _normalize_scope(st.get("scope")),
                    ],
                )
            # 切片快照日志：id 不保留（重新自增），按原 id 顺序插入以保序
            shcols = ["world_id", "turn_num", "storylet_id", "prev_row_json"]
            for sh in storylet_history:
                conn.execute(
                    f"INSERT INTO storylet_history ({', '.join(shcols)}) "
                    f"VALUES ({', '.join('?' * len(shcols))})",
                    [
                        world_id,
                        sh.get("turn_num", 0),
                        sh.get("storylet_id", ""),
                        sh.get("prev_row_json"),
                    ],
                )
            conn.executemany(
                "INSERT INTO pending_summary_turns "
                "(world_id, turn_num, context_data, batch_end) VALUES (?, ?, ?, ?)",
                [(world_id, t["turn_num"], t["context_data"], t.get("batch_end"))
                 for t in data.get("pending_summary_turns") or []],
            )
            # 摘要快照：id 不保留（重新自增），按原 id 顺序插入以保回档先后
            smcols = [
                "world_id", "first_turn_num", "last_turn_num",
                "prev_global_recap", "prev_table_profile",
            ]
            for sm in summary_history:
                conn.execute(
                    f"INSERT INTO world_summary_history ({', '.join(smcols)}) "
                    f"VALUES ({', '.join('?' * len(smcols))})",
                    [
                        world_id,
                        int(sm.get("first_turn_num", 0) or 0),
                        int(sm.get("last_turn_num", 0) or 0),
                        sm.get("prev_global_recap") or "",
                        sm.get("prev_table_profile") or "",
                    ],
                )


def _now_iso() -> str:
    """本地时间 ISO 串（对齐库内 created_at 默认格式）。"""
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ============================================
# 全局单例
# ============================================

_storage: Optional[Storage] = None


def get_storage() -> Storage:
    """获取全局存储实例（懒加载单例，共用全局数据库）。"""
    global _storage
    if _storage is None:
        _storage = Storage()
    return _storage
