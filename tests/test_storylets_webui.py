# -*- coding: utf-8 -*-
"""
@File     :   test_storylets_webui.py
@Desc     :   步骤 4 WebUI Storylets 可视化与 Eval Harness 回归集成测试
@Note     :   覆盖世界摘要计数、世界详情切片、筛选端点与路由注册、前端渲染结构标记，
              以及 Eval Harness 回档一致性对 Storylets 池的快照比对；全部走临时库
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from src.eval.harness import (
    GoldenScenario,
    _run_rollback_and_check,
    _storylet_snapshot,
)
from src.webui.db_inspector import (
    api_get_world,
    api_list_storylets,
    api_list_worlds,
)
from src.webui.server import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]

CARDS = [
    {
        "id": "s_visit",
        "scope": "事务所",
        "title": "拜访事务所",
        "when": "玩家决定前往事务所调查",
        "content": "事务所门廊的铜牌已经发绿。",
        "repeatable": False,
    },
    {
        "id": "s_rumor",
        "scope": "酒馆",
        "title": "街头传闻",
        "when": "玩家在酒馆打听消息",
        "content": "酒保压低声音说起码头失踪案。",
        "repeatable": True,
    },
]


class _Req:
    """极简 aiohttp.request 桩：提供处理器实际读取的三个属性。"""

    def __init__(self, storage, *, query=None, match_info=None):
        self.app = {"storage": storage}
        self.query = query or {}
        self.match_info = match_info or {}


async def _json(resp) -> dict:
    return json.loads(resp.body.decode("utf-8"))


# ====================================================================
# WebUI REST 端点
# ====================================================================


async def test_api_list_worlds_includes_storylet_counts(storage, world_id):
    storage.seed_storylets(world_id, CARDS, turn_num=0)
    storage.apply_storylet_patches(
        world_id, 1, [{"op": "consume", "id": "s_visit"}]
    )
    data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in data["worlds"] if w["world_id"] == world_id)
    assert item["storylet_active_count"] == 1
    assert item["storylet_total_count"] == 2


async def test_api_get_world_includes_storylets(storage, world_id):
    storage.seed_storylets(world_id, CARDS, turn_num=0)
    data = await _json(await api_get_world(_Req(storage, match_info={"id": world_id})))
    storylets = data["world"]["storylets"]
    assert [s["id"] for s in storylets] == ["s_rumor", "s_visit"]
    assert storylets[0]["repeatable"] is True
    assert {s["id"]: s["scope"] for s in storylets} == {
        "s_visit": "事务所",
        "s_rumor": "酒馆",
    }


async def test_api_worlds_return_scene_state_and_scope(storage, world_id):
    """世界列表与详情返回 scene_state 三字段与故事切片 scope 分组。"""
    storage.set_scene_state(
        world_id,
        {"time": "夜", "location": "玛丽家", "present": "费莉西蒂"},
    )
    storage.seed_storylets(world_id, CARDS, turn_num=0)

    list_data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in list_data["worlds"] if w["world_id"] == world_id)
    assert item["scene_state"] == {
        "time": "夜",
        "location": "玛丽家",
        "present": "费莉西蒂",
    }
    for legacy_key in (
        "active_scene_key",
        "scene_name",
        "scene_count",
        "scene_note",
    ):
        assert legacy_key not in item

    detail_data = await _json(
        await api_get_world(_Req(storage, match_info={"id": world_id}))
    )
    world = detail_data["world"]
    assert "scene_notes" not in world
    assert "active_scene_key" not in world
    assert world["scene_state"] == {
        "time": "夜",
        "location": "玛丽家",
        "present": "费莉西蒂",
    }
    assert {s["id"]: s["scope"] for s in world["storylets"]} == {
        "s_visit": "事务所",
        "s_rumor": "酒馆",
    }


async def test_api_list_storylets_filters_by_status(storage, world_id):
    storage.seed_storylets(world_id, CARDS, turn_num=0)
    storage.apply_storylet_patches(
        world_id, 1, [{"op": "consume", "id": "s_visit"}]
    )
    all_data = await _json(
        await api_list_storylets(_Req(storage, match_info={"id": world_id}))
    )
    assert len(all_data["storylets"]) == 2
    active_data = await _json(
        await api_list_storylets(
            _Req(
                storage,
                query={"status": "active"},
                match_info={"id": world_id},
            )
        )
    )
    assert [s["id"] for s in active_data["storylets"]] == ["s_rumor"]
    consumed_data = await _json(
        await api_list_storylets(
            _Req(
                storage,
                query={"status": "consumed"},
                match_info={"id": world_id},
            )
        )
    )
    assert [s["id"] for s in consumed_data["storylets"]] == ["s_visit"]


async def test_api_list_storylets_missing_world_returns_404(storage):
    resp = await api_list_storylets(
        _Req(storage, match_info={"id": "world_900_missing_storylets"})
    )
    assert resp.status == 404
    data = await _json(resp)
    assert data["error"]["code"] == "WorldNotFound"


async def test_api_list_storylets_invalid_status_returns_400(storage, world_id):
    resp = await api_list_storylets(
        _Req(storage, query={"status": "bogus"}, match_info={"id": world_id})
    )
    assert resp.status == 400


def test_server_registers_storylets_route(storage):
    app = create_app(storage=storage)
    canonical_paths = {
        getattr(route.resource, "canonical", "") for route in app.router.routes()
    }
    assert "/api/worlds/{id}/storylets" in canonical_paths


# ====================================================================
# WebSocket 入站消费回归
# ====================================================================


async def test_ws_game_responds_to_ping_during_slow_turn(storage, monkeypatch):
    """慢回合处理期间 WS 读循环仍应答客户端 PING，不因无 PONG 断连。"""
    from src.adapter.web.adapter import WebAdapter

    async def _slow_handle(self, raw):
        # 状态：模拟长 LLM 回合，0.35s 内持续处理不返回
        text = json.loads(raw)["text"]
        await asyncio.sleep(0.35)
        await self._ws.send_json({"type": "system_message", "text": f"慢回合完成 {text}"})

    monkeypatch.setattr(WebAdapter, "handle_inbound", _slow_handle)
    app = create_app(storage=storage)
    async with TestClient(TestServer(app)) as client:
        ws = await client.ws_connect(
            "/ws/game?session_id=test_ping_slow",
            autoping=True,
            heartbeat=0.1,
        )
        hello = await asyncio.wait_for(ws.receive_json(), timeout=3)
        assert hello["type"] == "session_info"

        # 状态：0.35s 慢回合期间客户端每 0.1s 发 PING，服务端须即时回 PONG
        await ws.send_json({"type": "player_input", "text": "慢查询"})
        reply = await asyncio.wait_for(ws.receive_json(), timeout=3)
        assert reply["type"] == "system_message"
        assert reply["text"] == "慢回合完成 慢查询"
        assert not ws.closed
        await ws.close()


async def test_ws_game_processes_messages_strictly_fifo(storage, monkeypatch):
    """入站帧由单消费任务严格 FIFO 串行处理，慢消息先完且不重叠执行。"""
    from src.adapter.web.adapter import WebAdapter

    events: list = []

    async def _record_handle(self, raw):
        text = json.loads(raw)["text"]
        events.append(("start", text))
        # 状态：首条消息故意慢于第二条，验证消费严格 FIFO 且无并发重叠
        await asyncio.sleep(0.15 if text == "first" else 0.01)
        events.append(("end", text))
        await self._ws.send_json({"type": "system_message", "text": f"done {text}"})

    monkeypatch.setattr(WebAdapter, "handle_inbound", _record_handle)
    app = create_app(storage=storage)
    async with TestClient(TestServer(app)) as client:
        ws = await client.ws_connect("/ws/game?session_id=test_fifo")
        hello = await asyncio.wait_for(ws.receive_json(), timeout=3)
        assert hello["type"] == "session_info"

        await ws.send_json({"type": "player_input", "text": "first"})
        await ws.send_json({"type": "player_input", "text": "second"})

        first = await asyncio.wait_for(ws.receive_json(), timeout=3)
        second = await asyncio.wait_for(ws.receive_json(), timeout=3)
        assert first["text"] == "done first"
        assert second["text"] == "done second"
        assert events == [
            ("start", "first"),
            ("end", "first"),
            ("start", "second"),
            ("end", "second"),
        ]
        await ws.close()


# ====================================================================
# 前端渲染结构
# ====================================================================


def test_state_inspector_renders_storylets_panel():
    source = (PROJECT_ROOT / "webui/js/components/state_inspector.js").read_text(
        encoding="utf-8"
    )
    for token in (
        "Storylets 切片池",
        "active ${counts.active}",
        "consumed ${counts.consumed}",
        "retired ${counts.retired}",
        "全部",
        "活跃",
        "已消费",
        "已作废",
        "/storylets",
        "?status=",
        "storylet-card",
        "WHEN",
        "可重复",
        "一次性",
        "模组",
        "动态",
        "storylet-content-text",
        "scene_state",
        "当前时空",
        "时间：",
        "地点：",
        "在场：",
        "（待确立）",
        "storylet-badge scope",
        "async refresh(",
    ):
        assert token in source, f"state_inspector.js 缺少渲染标记: {token}"


def test_webui_wires_live_worlds_refresh():
    """WebUI 切回 Worlds、SSE 新世界与跑团终端会话变更均联动刷新 Worlds 面板。"""
    app_src = (PROJECT_ROOT / "webui/js/app.js").read_text(encoding="utf-8")
    game_src = (PROJECT_ROOT / "webui/js/components/game_client.js").read_text(
        encoding="utf-8"
    )
    for token in (
        "this.stateInspector.refresh(",
        "onSessionChange",
        "_onGameSessionChange",
    ):
        assert token in app_src, f"app.js 缺少 Worlds 实时刷新联动: {token}"
    assert "this.onSessionChange" in game_src


def test_trace_viewer_renders_storylets_events():
    source = (PROJECT_ROOT / "webui/js/components/trace_viewer.js").read_text(
        encoding="utf-8"
    )
    for token in (
        "case 'storylets_opened'",
        "case 'storylets_routed'",
        "case 'storylets_updated'",
        "_renderStoryletsOpened",
        "_renderStoryletsRouted",
        "_renderStoryletsUpdated",
        "opened_ids",
        "scanned_count",
        "matched_ids",
        "duration_ms",
        "phase",
        "applied",
        "skipped",
    ):
        assert token in source, f"trace_viewer.js 缺少事件渲染标记: {token}"


def test_trace_viewer_renders_llm_observability_meta():
    """LLM 响应渲染耗时与 token 用量（含缓存命中），请求头带 agent 前缀。"""
    source = (PROJECT_ROOT / "webui/js/components/trace_viewer.js").read_text(
        encoding="utf-8"
    )
    for token in (
        "_formatLlmMeta",
        "duration_ms",
        "usage",
        "prompt_tokens_details",
        "cached_tokens",
        "prompt_cache_hit_tokens",
        "event.agent",
    ):
        assert token in source, f"trace_viewer.js 缺少 LLM 观测渲染标记: {token}"


def test_storylets_styles_present():
    source = (PROJECT_ROOT / "webui/css/style.css").read_text(encoding="utf-8")
    for token in (
        ".storylet-card",
        ".storylet-badge",
        ".storylet-badge.scope",
        ".storylet-when",
        ".storylet-content-text",
        ".inspector-scene-state",
        ".chain-node.storylets-opened",
        ".chain-node.storylets-routed",
        ".chain-node.storylets-updated",
    ):
        assert token in source, f"style.css 缺少切片样式: {token}"


def test_webui_game_client_exposes_continue_observe_controls():
    game_src = (PROJECT_ROOT / "webui/js/components/game_client.js").read_text(
        encoding="utf-8"
    )
    css_src = (PROJECT_ROOT / "webui/css/style.css").read_text(encoding="utf-8")
    for token in (
        'id="game-continue"',
        "type: 'continue_turn'",
        "_setContinuePending",
        "_appendObserve",
        "（继续观察）",
        "this._wsConnected = false",
        "this._wsConnected = status === 'connected'",
        "if (!this._wsConnected)",
        "当前未连接服务器，请等待重连后再点击继续。",
        "frame.reply_to === 'continue_turn'",
    ):
        assert token in game_src, f"game_client.js 缺少继续观察前端契约: {token}"
    assert "this.inputEl.disabled = true" not in game_src
    for token in (
        ".game-btn.secondary",
        ".game-msg.player.observe",
        "border: 1px solid transparent;",
        "min-width: 0;",
    ):
        assert token in css_src, f"style.css 缺少继续观察样式: {token}"


# ====================================================================
# Eval Harness 回档一致性
# ====================================================================


async def test_eval_harness_rollback_restores_storylets(storage, world_id):
    storage.seed_storylets(world_id, CARDS, turn_num=0)
    before_storylets = _storylet_snapshot(storage, world_id)
    storage.append_turn(
        world_id,
        turn_num=1,
        context_data={"user": "调查员推门进入事务所"},
        state_diff={},
    )
    storage.apply_storylet_patches(
        world_id,
        1,
        [
            {"op": "consume", "id": "s_visit"},
            {"op": "update", "id": "s_rumor", "content": "旧传闻已过时。"},
        ],
    )
    scenario = GoldenScenario(
        name="storylets_rollback_clean",
        description="回档后 Storylets 池恢复回合前状态",
        action="调查员推门进入事务所",
    )
    ok, details = await _run_rollback_and_check(
        scenario,
        storage,
        None,
        world_id,
        1,
        {},
        before_storylets=before_storylets,
    )
    assert ok is True, details
    assert storage.get_storylet(world_id, "s_visit")["status"] == "active"
    assert (
        storage.get_storylet(world_id, "s_rumor")["content"]
        == "酒保压低声音说起码头失踪案。"
    )


async def test_eval_harness_rollback_detects_storylet_residual(
    storage, world_id, monkeypatch
):
    storage.seed_storylets(world_id, CARDS, turn_num=0)
    before_storylets = _storylet_snapshot(storage, world_id)
    storage.append_turn(
        world_id,
        turn_num=1,
        context_data={"user": "调查员推门进入事务所"},
        state_diff={},
    )
    storage.apply_storylet_patches(
        world_id, 1, [{"op": "consume", "id": "s_visit"}]
    )
    original_undo_from = storage.undo_from

    def _residual_undo(world, turn_num):
        result = original_undo_from(world, turn_num)
        if world == world_id:
            # 状态：回档后故意留下切片状态差异，验证逐项比对能捕获
            storage.apply_storylet_patches(
                world, turn_num, [{"op": "retire", "id": "s_visit"}]
            )
        return result

    monkeypatch.setattr(storage, "undo_from", _residual_undo)
    scenario = GoldenScenario(
        name="storylets_rollback_residual",
        description="回档后 Storylets 残留差异必须判失败",
        action="调查员推门进入事务所",
    )
    ok, details = await _run_rollback_and_check(
        scenario,
        storage,
        None,
        world_id,
        1,
        {},
        before_storylets=before_storylets,
    )
    assert ok is False
    assert any("Storylet" in detail for detail in details)


async def test_eval_harness_rollback_detects_scene_state_residual(
    storage, world_id, monkeypatch
):
    """回档后当前时空 scene_state 未复原时必须判失败。"""
    storage.set_scene_state(
        world_id,
        {"time": "晨", "location": "事务所", "present": "费莉西蒂"},
    )
    before_scene_state = storage.get_scene_state(world_id)
    storage.commit_turn(
        world_id,
        1,
        context_data={
            "user": "调查员离开事务所",
            "scene_state": {"location": "玛丽家"},
        },
    )
    original_undo_from = storage.undo_from

    def _residual_undo(world, turn_num):
        result = original_undo_from(world, turn_num)
        if world == world_id:
            # 状态：回档后故意残留当前时空差异，验证硬不变量能捕获
            storage.set_scene_state(world, {"location": "残留现场"})
        return result

    monkeypatch.setattr(storage, "undo_from", _residual_undo)
    scenario = GoldenScenario(
        name="scene_state_rollback_residual",
        description="回档后 scene_state 残留差异必须判失败",
        action="调查员离开事务所",
    )
    ok, details = await _run_rollback_and_check(
        scenario,
        storage,
        None,
        world_id,
        1,
        {},
        before_scene_state=before_scene_state,
    )
    assert ok is False
    assert any("scene_state" in detail for detail in details)
