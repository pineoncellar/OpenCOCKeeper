# -*- coding: utf-8 -*-
"""
@File     :   test_trace_store.py
@Desc     :   TraceStore 持久化测试 — 每世界每轮 JSONL 写读回 / 世界隔离 / 分页 / 坏行容错
@Note     :   autouse 夹具把 TRACE_DIR 重定向到 tmp_path 并重置单例，杜绝污染真实 logs/traces；
             同时覆盖 TraceBus.publish 自动落盘（生产端经 publish 即持久化）
"""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from src.webui.trace_engine import (
    get_trace_bus,
    make_llm_request_event,
    make_storylets_opened_event,
    make_storylets_routed_event,
)
from src.webui.trace_store import TraceStore, get_trace_store



@pytest.fixture
def store(tmp_path):
    """指向独立临时目录的 TraceStore（不依赖全局单例）。"""
    return TraceStore(root=tmp_path / "traces")


# ====================================================================
# 写读回与轮次文件命名
# ====================================================================


async def test_append_load_roundtrip(store):
    store.append(make_llm_request_event("smart", [{"role": "user", "content": "hi"}], None,
                                        world_id="w1", turn_num=3))
    events = store.load_turn("w1", 3)
    assert len(events) == 1
    assert events[0].world_id == "w1"
    assert events[0].turn_num == 3
    assert events[0].data["messages"][0]["content"] == "hi"


def test_turn_path_uses_six_digit_name(store):
    path = store._root / "w1" / "turn-000001.jsonl"
    store.append(make_llm_request_event("smart", [], None, world_id="w1", turn_num=1))
    assert path.exists()
    assert not (store._root / "w1" / "turn-1.jsonl").exists()


async def test_append_order_preserved(store):
    # 状态：同一轮多次追加，读回保持追加顺序
    for i in range(3):
        store.append(make_llm_request_event("smart", [{"role": "user", "content": str(i)}], None,
                                            world_id="w1", turn_num=0))
    events = store.load_turn("w1", 0)
    assert [e.data["messages"][0]["content"] for e in events] == ["0", "1", "2"]


# ====================================================================
# 世界隔离与列表
# ====================================================================


async def test_world_isolation(store):
    store.append(make_llm_request_event("smart", [], None, world_id="wa", turn_num=1))
    store.append(make_llm_request_event("smart", [], None, world_id="wb", turn_num=1))
    assert sorted(store.list_world_ids()) == ["wa", "wb"]
    assert store.load_turn("wa", 1) and not store.load_turn("wa", 2)
    assert store.load_turn("wb", 1) and store.load_turn("wa", 1) != store.load_turn("wb", 1)


async def test_list_turns_desc_order_and_paging(store):
    for t in range(1, 6):
        store.append(make_llm_request_event("smart", [], None, world_id="w1", turn_num=t))
    assert store.count_turns("w1") == 5
    # 状态：倒序（最新在前）
    page1 = store.list_turns("w1", limit=2, offset=0)
    assert [m.turn_num for m in page1] == [5, 4]
    page2 = store.list_turns("w1", limit=2, offset=2)
    assert [m.turn_num for m in page2] == [3, 2]
    assert store.list_turns("w1", limit=2, offset=4)[0].turn_num == 1
    # 状态：事件数元信息
    assert page1[0].event_count == 1


async def test_world_summaries(store):
    store.append(make_llm_request_event("smart", [], None, world_id="w1", turn_num=2))
    store.append(make_llm_request_event("smart", [], None, world_id="w1", turn_num=5))
    store.append(make_llm_request_event("smart", [], None, world_id="w2", turn_num=1))
    summaries = {s["world_id"]: s for s in store.world_summaries()}
    assert summaries["w1"]["turn_count"] == 2
    assert summaries["w1"]["latest_turn"] == 5
    assert summaries["w2"]["turn_count"] == 1


# ====================================================================
# 容错
# ====================================================================


async def test_bad_line_skipped(store):
    store.append(make_llm_request_event("smart", [], None, world_id="w1", turn_num=1))
    path = store._root / "w1" / "turn-000001.jsonl"
    # 状态：手动追加一行半截 JSON（模拟写断），读取应跳过不崩溃
    with path.open("a", encoding="utf-8") as f:
        f.write('{"timestamp": "broken", "event_ty\n')
    events = store.load_turn("w1", 1)
    assert len(events) == 1
    assert events[0].event_type == "llm_request"


async def test_append_with_path_traversal_world(store):
    # 状态：world_id 含路径分隔符被清洗为安全目录名，不越界写
    evil = "../escape"
    store.append(make_llm_request_event("smart", [], None, world_id=evil, turn_num=1))
    assert store.load_turn(evil, 1)
    assert not (store._root.parent / "escape" / "turn-000001.jsonl").exists()


async def test_empty_world_id_goes_to_unknown_dir(store):
    # 状态：空 world_id（如历史 bug 的开场叙事）归 _unknown 占位目录，
    # 绝不散落 traces 根目录（根目录文件前端扫不到会丢）
    store.append(make_llm_request_event("smart", [], None, world_id="", turn_num=0))
    assert (store._root / "_unknown" / "turn-000000.jsonl").exists()
    assert not (store._root / "turn-000000.jsonl").exists()
    assert "_unknown" in store.list_world_ids()
    assert store.load_turn("", 0)


def test_load_missing_turn_returns_empty(store):
    assert store.load_turn("nope", 99) == []
    assert store.list_turns("nope") == []
    assert store.count_turns("nope") == 0


# ====================================================================
# TraceBus.publish 自动落盘（生产端经 publish 即持久化）
# ====================================================================


async def test_publish_persists_to_store(tmp_path):
    from src.webui import trace_store as trace_store_module
    from src.webui import trace_engine as trace_engine_module

    old_dir = trace_store_module.TRACE_DIR
    trace_store_module.TRACE_DIR = tmp_path / "traces"
    trace_store_module._trace_store = None
    try:
        bus = get_trace_bus()
        await bus.publish(make_llm_request_event(
            "smart", [{"role": "user", "content": "p"}], None,
            world_id="pw", turn_num=7,
        ))
        stored = get_trace_store().load_turn("pw", 7)
        assert len(stored) == 1
        assert stored[0].data["messages"][0]["content"] == "p"
    finally:
        trace_store_module.TRACE_DIR = old_dir
        trace_store_module._trace_store = None


# ====================================================================
# 删除世界（delete_world 编排联动清空 trace）
# ====================================================================


def test_delete_world_removes_turns_and_dir(store):
    """delete_world 删除该世界全部轮次文件并移除目录，不影响其他世界。"""
    for t in (0, 1, 2):
        store.append(make_llm_request_event("smart", [], None, world_id="w1", turn_num=t))
    store.append(make_llm_request_event("smart", [], None, world_id="w2", turn_num=0))
    removed = store.delete_world("w1")
    assert removed == 3
    assert store.count_turns("w1") == 0
    assert not (store._root / "w1").exists()
    assert store.count_turns("w2") == 1  # 状态：其他世界 trace 不受影响


def test_delete_world_missing_returns_zero(store):
    assert store.delete_world("no_such") == 0


def test_delete_since_removes_suffix_and_keeps_earlier(store):
    """delete_since 精准删 turn >= N 的轮次文件，保留更早轮次且不影响他世界。"""
    for turn in (0, 1, 2, 3):
        store.append(
            make_llm_request_event("smart", [], None, world_id="w1", turn_num=turn)
        )
    store.append(make_llm_request_event("smart", [], None, world_id="w2", turn_num=2))

    removed = store.delete_since("w1", 2)
    assert removed == 2
    assert [m.turn_num for m in store.list_turns("w1")] == [1, 0]
    assert store.count_turns("w2") == 1


def test_delete_since_empty_or_missing_returns_zero(store):
    """目录不存在或目录为空时 delete_since 返回 0。"""
    assert store.delete_since("missing", 0) == 0
    (store._root / "empty_world").mkdir(parents=True)
    assert store.delete_since("empty_world", 0) == 0


def test_delete_since_path_error_returns_zero(store, monkeypatch):
    """路径存在性检查抛异常时同样只告警并返回 0，不阻断回档。"""
    from pathlib import Path

    def boom(self, *args, **kwargs):
        raise OSError("path boom")

    monkeypatch.setattr(Path, "exists", boom)
    assert store.delete_since("w1", 0) == 0


# ====================================================================
# agent 字段与档案官中间态事件（迁移 9 观测面）
# ====================================================================


def test_load_turn_tolerates_legacy_jsonl_without_agent(store, tmp_path):
    """历史 JSONL 无 agent 字段时仍能加载（缺省空串）——否则旧 trace 面板会整体空白。"""
    d = tmp_path / "traces" / "world_legacy"
    d.mkdir(parents=True)
    legacy = {
        "timestamp": "2026-09-01T00:00:00.000+00:00",
        "event_type": "llm_request",
        "world_id": "world_legacy",
        "turn_num": 1,
        "data": {"tier": "smart"},
    }
    (d / "turn-000001.jsonl").write_text(
        json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
    )
    events = store.load_turn("world_legacy", 1)
    assert len(events) == 1
    assert events[0].agent == ""
    assert events[0].event_type == "llm_request"


async def test_archivist_progress_event_roundtrip(store):
    from src.webui.trace_engine import make_archivist_progress_event

    await get_trace_bus().publish(
        make_archivist_progress_event(
            "build", "档案官正在检索模组并整理场景手记…", world_id="world_progress", turn_num=1
        )
    )
    events = store.load_turn("world_progress", 1)
    assert [e.event_type for e in events] == ["archivist_progress"]
    assert events[0].agent == "archivist"
    assert events[0].data["stage"] == "build"
    assert "检索模组" in events[0].data["message"]


def test_storylets_opened_and_routed_events_roundtrip(store):
    """storylets_opened 正常落盘；历史 storylets_routed 事件仍可只读加载。"""
    store.append(
        make_storylets_opened_event(
            ["s_visit", "s_rumor"], world_id="world_opened", turn_num=2
        )
    )
    store.append(
        make_storylets_routed_event(
            ["s_legacy"],
            scanned_count=4,
            duration_ms=7,
            world_id="world_opened",
            turn_num=2,
        )
    )
    events = store.load_turn("world_opened", 2)
    assert [e.event_type for e in events] == [
        "storylets_opened",
        "storylets_routed",
    ]
    opened = events[0]
    assert opened.agent == "director"
    assert opened.data["opened_ids"] == ["s_visit", "s_rumor"]
    routed = events[1]
    assert routed.data["matched_ids"] == ["s_legacy"]
    assert routed.data["scanned_count"] == 4
    assert routed.data["duration_ms"] == 7


# ====================================================================
# LLM 观测字段（agent / model / duration_ms / usage）落盘回读
# ====================================================================


def test_llm_events_roundtrip_agent_model_duration_usage(store):
    """llm_request / llm_response 持久化并回读 agent、model、duration_ms 与 usage。"""
    from src.llm.client import LLMResult
    from src.webui.trace_engine import make_llm_response_event

    store.append(make_llm_request_event(
        "smart", [{"role": "user", "content": "hi"}], None,
        world_id="world_obs", turn_num=1, agent="director",
    ))
    result = LLMResult(
        text="ok", tier="smart", model_name="fake-smart", messages=[],
        duration_ms=42,
        usage={
            "prompt_tokens": 10, "completion_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": 3},
        },
    )
    store.append(make_llm_response_event(
        result, "smart", world_id="world_obs", turn_num=1, agent="director",
    ))
    events = store.load_turn("world_obs", 1)
    assert [e.event_type for e in events] == ["llm_request", "llm_response"]
    req, resp = events
    assert req.agent == "director"
    assert resp.agent == "director"
    assert resp.data["model"] == "fake-smart"
    assert resp.data["duration_ms"] == 42
    assert resp.data["usage"]["prompt_tokens_details"]["cached_tokens"] == 3
