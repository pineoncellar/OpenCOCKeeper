# -*- coding: utf-8 -*-
"""
@File     :   diff.py
@Desc     :   state_diff 原子增量 Diff 结构的构建、合并与取反（供 undo 反向撤销）
@Note     :   结构见 docs/新存储架构.md 决策 2：
             numeric_changes{点号路径: delta} + tags/inventory{键: {added, removed}} 三分区
"""

from typing import Any, Dict, List


# state_diff 的三个分区：数值增量 / 标签 / 背包
_PARTITIONS = ("numeric_changes", "tags", "inventory")


# ============================================
# 结构与基础判断
# ============================================


def empty_diff() -> dict:
    """返回一份空的 state_diff 结构（三分区全空）。"""
    return {key: {} for key in _PARTITIONS}


def is_empty(diff: dict) -> bool:
    """判断 diff 是否没有任何变更（三个分区全空）。

    分区键容错：外部写入的 diff 可能只有部分分区，缺失按空处理。
    """
    for key in _PARTITIONS:
        if diff.get(key):
            return False
    return True


def _list_change(holder: dict, value: Any, removed: bool) -> None:
    """向 holder 的 added/removed 写入一个值；同值增删互相抵消，保证 diff 最小。

    抵消的意义：同一轮内先加后删等于没变，反向撤销时不会出现先删再加的冗余操作。
    """
    if removed:
        if value in holder["added"]:
            holder["added"].remove(value)
        else:
            holder["removed"].append(value)
    else:
        if value in holder["removed"]:
            holder["removed"].remove(value)
        else:
            holder["added"].append(value)


# ============================================
# 变更记录
# ============================================


def record_numeric_change(diff: dict, path: str, delta: int) -> None:
    """累计数值增量：同一路径多次修改按 delta 求和。

    例：record_numeric_change(d, "player_01.hp", -5) 后 player_01.hp 增量记为 -5。
    """
    diff["numeric_changes"][path] = diff["numeric_changes"].get(path, 0) + delta


def record_tag_change(diff: dict, entity_id: str, tag: str, removed: bool = False) -> None:
    """记录 Tag 增删；相同 Tag 在同一 diff 内的增删自动抵消。"""
    holder = diff["tags"].setdefault(entity_id, {"added": [], "removed": []})
    _list_change(holder, tag, removed)


def record_inventory_change(diff: dict, entity_id: str, item: dict, removed: bool = False) -> None:
    """记录背包物品增删；按字典相等判断同物抵消。"""
    holder = diff["inventory"].setdefault(entity_id, {"added": [], "removed": []})
    _list_change(holder, item, removed)


def merge_diff(base: dict, other: dict) -> dict:
    """把 other 并入 base，返回 base（同一轮多次工具修改时聚合）。

    数值按增量累加，tags/inventory 走带抵消的合并，最终结构仍为最小 diff。
    分区键容错：缺失分区按空处理，避免外部写入的部分结构 diff 触发 KeyError。
    """
    for path, delta in (other.get("numeric_changes") or {}).items():
        record_numeric_change(base, path, delta)
    for entity_id, holder in (other.get("tags") or {}).items():
        for tag in holder.get("added", []):
            record_tag_change(base, entity_id, tag, removed=False)
        for tag in holder.get("removed", []):
            record_tag_change(base, entity_id, tag, removed=True)
    for entity_id, holder in (other.get("inventory") or {}).items():
        for item in holder.get("added", []):
            record_inventory_change(base, entity_id, item, removed=False)
        for item in holder.get("removed", []):
            record_inventory_change(base, entity_id, item, removed=True)
    return base


# ============================================
# 取反（撤销用）
# ============================================


def negate_diff(diff: dict) -> dict:
    """生成反向 diff 供撤销：数值取反，tags/inventory 的 added/removed 互换。

    返回结构与普通 diff 完全一致，可直接交给 apply 逻辑当作正向 diff 处理。
    分区键容错：外部写入的 diff 可能只有部分分区（如只含 numeric_changes），
    缺失分区按空处理，避免硬下标 KeyError 中断撤销。
    """
    reverse = empty_diff()
    for path, delta in (diff.get("numeric_changes") or {}).items():
        reverse["numeric_changes"][path] = -delta
    for entity_id, holder in (diff.get("tags") or {}).items():
        for tag in holder.get("added", []):
            record_tag_change(reverse, entity_id, tag, removed=True)
        for tag in holder.get("removed", []):
            record_tag_change(reverse, entity_id, tag, removed=False)
    for entity_id, holder in (diff.get("inventory") or {}).items():
        for item in holder.get("added", []):
            record_inventory_change(reverse, entity_id, item, removed=True)
        for item in holder.get("removed", []):
            record_inventory_change(reverse, entity_id, item, removed=False)
    return reverse


# ============================================
# 同回合内存叠加视图（不写库）
# ============================================


def apply_diffs_to_entity(entity: dict, diffs: List[dict]) -> dict:
    """把尚未落库的多个 diff 叠加到实体副本上，形成同回合只读叠加视图。

    不修改入参 entity：浅拷贝实体并拷贝 tags 与 inventory；
    数值钳位对齐实体上限（hp/mp/san 上限 >0 时生效，单日计数不低于 0）。
    """
    copy = dict(entity)
    copy["tags"] = list(entity.get("tags") or [])
    copy["inventory"] = [dict(item) for item in (entity.get("inventory") or [])]
    if not diffs:
        return copy
    merged = empty_diff()
    for diff in diffs:
        merge_diff(merged, diff or {})
    eid = copy.get("id")
    for path, delta in (merged.get("numeric_changes") or {}).items():
        target_id, _, field = str(path).partition(".")
        if target_id != eid or field not in copy:
            continue
        value = int(copy[field]) + int(delta)
        max_field = {"hp": "hp_max", "mp": "mp_max", "san": "san_max"}.get(field)
        if max_field is not None:
            high = int(copy.get(max_field) or 0)
            value = max(0, value) if high <= 0 else max(0, min(value, high))
        elif field in ("san_day_start", "san_day_loss"):
            value = max(0, value)
        copy[field] = value
    tag_holder = (merged.get("tags") or {}).get(eid) or {}
    for tag in tag_holder.get("added", []):
        if tag not in copy["tags"]:
            copy["tags"].append(tag)
    for tag in tag_holder.get("removed", []):
        if tag in copy["tags"]:
            copy["tags"].remove(tag)
    inv_holder = (merged.get("inventory") or {}).get(eid) or {}
    for item in inv_holder.get("added", []):
        if item not in copy["inventory"]:
            copy["inventory"].append(dict(item))
    for item in inv_holder.get("removed", []):
        name = item.get("name")
        copy["inventory"] = [i for i in copy["inventory"] if i.get("name") != name]
    return copy
