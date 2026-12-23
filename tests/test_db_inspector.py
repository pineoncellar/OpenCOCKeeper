# -*- coding: utf-8 -*-
"""
@File     :   test_db_inspector.py
@Desc     :   数据剖析器 REST 层测试：世界列表与详情暴露场景手记（迁移 9 观测面）
@Note     :   直接调用 aiohttp 处理器（用极简 request 桩提供 app["storage"]/query/match_info），
             不起 HTTP 服务；数据走 conftest 独立临时库
"""

from __future__ import annotations

import json

from src.webui.db_inspector import api_get_world, api_list_worlds


class _Req:
    """极简 aiohttp.request 桩：只提供处理器实际读取的三个属性。"""

    def __init__(self, storage, *, query=None, match_info=None):
        self.app = {"storage": storage}
        self.query = query or {}
        self.match_info = match_info or {}


async def _json(resp) -> dict:
    return json.loads(resp.body.decode("utf-8"))


async def test_api_list_worlds_includes_scene_fields(storage, world_id):
    storage.upsert_scene_note(
        world_id,
        "scene_0001",
        scene_name="玛丽家",
        base_note="# 场景手记：玛丽家\n### 1. 场景风貌与公开陈设\n- 环境基调：阴冷潮湿",
    )
    storage.set_active_scene_key(world_id, "scene_0001")

    data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in data["worlds"] if w["world_id"] == world_id)
    assert item["active_scene_key"] == "scene_0001"
    assert item["scene_name"] == "玛丽家"
    assert item["scene_count"] == 1
    assert "阴冷潮湿" in item["scene_note"]


async def test_api_list_worlds_without_scene(storage, world_id):
    """无场景的世界：三个字段给安全缺省，不报错。"""
    data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in data["worlds"] if w["world_id"] == world_id)
    assert item["active_scene_key"] == ""
    assert item["scene_name"] == ""
    assert item["scene_count"] == 0
    assert item["scene_note"] == ""


async def test_api_get_world_includes_scene_notes(storage, world_id):
    storage.upsert_scene_note(
        world_id, "scene_0001", scene_name="玛丽家", base_note="阴冷潮湿的旧宅",
    )
    data = await _json(await api_get_world(_Req(storage, match_info={"id": world_id})))
    notes = data["world"]["scene_notes"]
    assert len(notes) == 1
    assert notes[0]["scene_name"] == "玛丽家"
    assert notes[0]["base_note"] == "阴冷潮湿的旧宅"
    assert set(notes[0]) == {
        "world_id",
        "scene_key",
        "scene_name",
        "base_note",
        "arrival_snapshot",
        "updated_at_turn",
    }
