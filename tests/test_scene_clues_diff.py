# -*- coding: utf-8 -*-
"""
@File     :   test_scene_clues_diff.py
@Desc     :   state_diff 第四分区 scene_clues 测试：结构容错、合并取反、落库应用与跨场景回档
@Note     :   契约见 docs/Archivist设计.md 第七节——只有 revealed_clues 的增量进 state_diff，
             active_scene_key / base_note / clues 为软状态与客观资料，不进 diff、不参与取反
"""

from __future__ import annotations

from src.storage.diff import (
    empty_diff,
    is_empty,
    merge_diff,
    negate_diff,
    record_scene_clue_change,
)

SCENE_A = "scene_0001"
SCENE_B = "scene_0002"


def _clue(clue_id: str) -> dict:
    return {"id": clue_id, "gate": "搜查衣柜内部", "truth": "衣柜里藏着血衣", "retired": False}


# ====================================================================
# 结构：四分区与容错
# ====================================================================


def test_empty_diff_has_four_partitions():
    diff = empty_diff()
    assert set(diff) == {"numeric_changes", "tags", "inventory", "scene_clues"}
    assert is_empty(diff) is True


def test_is_empty_tolerates_partial_diff():
    """外部写入的部分结构 diff（只含一个分区）不得触发 KeyError。"""
    assert is_empty({"numeric_changes": {}}) is True
    assert is_empty({"scene_clues": {}}) is True
    assert (
        is_empty({"scene_clues": {SCENE_A: {"added": ["clue_a"], "removed": []}}}) is False
    )


def test_merge_diff_tolerates_partial_scene_clues():
    """只含 scene_clues 的 diff 直接合并不得 KeyError（merge_diff 曾对三分区硬下标）。"""
    merged = merge_diff(
        empty_diff(), {"scene_clues": {SCENE_A: {"added": ["clue_a"], "removed": []}}}
    )
    assert merged["scene_clues"] == {SCENE_A: {"added": ["clue_a"], "removed": []}}


def test_merge_diff_accumulates_and_cancels_scene_clues():
    diff = empty_diff()
    record_scene_clue_change(diff, SCENE_A, "clue_a")
    record_scene_clue_change(diff, SCENE_A, "clue_b")
    assert diff["scene_clues"][SCENE_A]["added"] == ["clue_a", "clue_b"]
    record_scene_clue_change(diff, SCENE_A, "clue_a", removed=True)  # 同轮先加后删 → 抵消
    assert diff["scene_clues"][SCENE_A] == {"added": ["clue_b"], "removed": []}


def test_negate_diff_keeps_scene_clues_partition():
    """negate_diff 只遍历已知分区，未知分区会被静默丢弃——scene_clues 必须入列。"""
    diff = empty_diff()
    record_scene_clue_change(diff, SCENE_A, "clue_a")
    reverse = negate_diff(diff)
    assert reverse["scene_clues"] == {SCENE_A: {"added": [], "removed": ["clue_a"]}}
    # 反向 diff 并回原 diff → 增删互相抵消，holder 回到全空（撤销语义成立）
    merged = merge_diff(diff, reverse)
    assert merged["scene_clues"][SCENE_A] == {"added": [], "removed": []}


# ====================================================================
# 落库应用与回档
# ====================================================================


def test_commit_turn_applies_scene_clues(storage, world_id):
    storage.upsert_scene_note(world_id, SCENE_A, scene_name="玛丽家", clues=[_clue("clue_a")])
    diff = empty_diff()
    record_scene_clue_change(diff, SCENE_A, "clue_a")
    storage.commit_turn(world_id, 1, state_diff=diff)
    assert storage.get_scene_note(world_id, SCENE_A)["revealed_clues"] == ["clue_a"]


def test_apply_diff_removes_scene_clues(storage, world_id):
    storage.upsert_scene_note(world_id, SCENE_A, revealed_clues=["clue_a", "clue_b"])
    diff = empty_diff()
    record_scene_clue_change(diff, SCENE_A, "clue_a", removed=True)
    storage.commit_turn(world_id, 1, state_diff=diff)
    assert storage.get_scene_note(world_id, SCENE_A)["revealed_clues"] == ["clue_b"]


def test_apply_diff_missing_scene_skips_without_error(storage, world_id):
    """目标场景行不存在（手记被清理或 key 笔误）时记日志跳过，绝不中断整轮回档。"""
    diff = empty_diff()
    record_scene_clue_change(diff, "scene_9999", "clue_x")
    turn = storage.commit_turn(world_id, 1, state_diff=diff)
    assert turn is not None
    assert storage.get_turn(world_id, 1) is not None


def test_undo_turn_reverses_scene_clues_across_scenes(storage, world_id):
    """跨场景回档：撤销该轮后两处解锁记录与撤销前一致（设计稿第七节测试要求）。"""
    for key in (SCENE_A, SCENE_B):
        storage.upsert_scene_note(world_id, key, revealed_clues=["clue_base"])
    diff = empty_diff()
    record_scene_clue_change(diff, SCENE_A, "clue_a")
    record_scene_clue_change(diff, SCENE_B, "clue_b")
    storage.commit_turn(world_id, 1, state_diff=diff)
    assert storage.get_scene_note(world_id, SCENE_A)["revealed_clues"] == ["clue_base", "clue_a"]
    assert storage.get_scene_note(world_id, SCENE_B)["revealed_clues"] == ["clue_base", "clue_b"]

    storage.undo_turn(world_id, 1)
    assert storage.get_scene_note(world_id, SCENE_A)["revealed_clues"] == ["clue_base"]
    assert storage.get_scene_note(world_id, SCENE_B)["revealed_clues"] == ["clue_base"]
    assert storage.get_turn(world_id, 1) is None


def test_active_scene_key_not_in_diff_and_survives_rollback(storage, world_id):
    """active_scene_key 是程序权威软状态：不进 diff、不参与取反（对齐 combat_runtime）。"""
    storage.set_active_scene_key(world_id, SCENE_A)
    storage.upsert_scene_note(world_id, SCENE_A, clues=[_clue("clue_a")])
    diff = empty_diff()
    record_scene_clue_change(diff, SCENE_A, "clue_a")
    assert "active_scene_key" not in diff
    storage.commit_turn(world_id, 1, state_diff=diff)
    storage.undo_turn(world_id, 1)
    assert storage.get_active_scene_key(world_id) == SCENE_A  # 回档不抹软状态
