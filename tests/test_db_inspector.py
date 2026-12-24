# -*- coding: utf-8 -*-
"""
@File     :   test_db_inspector.py
@Desc     :   数据剖析器 REST 层测试：世界列表与详情暴露当前时空坐标与切片统计（迁移 13）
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


async def test_api_list_worlds_includes_scene_state_and_storylet_counts(
    storage, world_id
):
    storage.set_scene_state(
        world_id,
        {"time": "夜", "location": "玛丽家", "present": "费莉西蒂"},
    )
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_visit",
                "title": "拜访玛丽家",
                "when": "玩家抵达玛丽家",
                "content": "窗帘紧闭。",
                "scope": "玛丽家",
            }
        ],
        turn_num=0,
    )

    data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in data["worlds"] if w["world_id"] == world_id)
    assert item["scene_state"] == {
        "time": "夜",
        "location": "玛丽家",
        "present": "费莉西蒂",
    }
    assert item["storylet_active_count"] == 1
    assert item["storylet_total_count"] == 1
    for legacy_key in (
        "active_scene_key",
        "scene_name",
        "scene_count",
        "scene_note",
    ):
        assert legacy_key not in item


async def test_api_list_worlds_without_scene_state(storage, world_id):
    """无时空坐标的世界：三字段给安全空串，切片统计为 0。"""
    data = await _json(await api_list_worlds(_Req(storage)))
    item = next(w for w in data["worlds"] if w["world_id"] == world_id)
    assert item["scene_state"] == {"time": "", "location": "", "present": ""}
    assert item["storylet_active_count"] == 0
    assert item["storylet_total_count"] == 0


async def test_api_get_world_includes_scene_state_and_storylets(storage, world_id):
    storage.set_scene_state(
        world_id,
        {"time": "黄昏", "location": "事务所", "present": "费莉西蒂"},
    )
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_office",
                "title": "事务所",
                "when": "玩家回到事务所",
                "content": "门廊铜牌发绿。",
                "scope": "事务所",
            }
        ],
        turn_num=0,
    )
    data = await _json(await api_get_world(_Req(storage, match_info={"id": world_id})))
    world = data["world"]
    assert "scene_notes" not in world
    assert "active_scene_key" not in world
    assert world["scene_state"] == {
        "time": "黄昏",
        "location": "事务所",
        "present": "费莉西蒂",
    }
    assert world["storylet_active_count"] == 1
    assert world["storylet_total_count"] == 1
    assert world["storylets"][0]["scope"] == "事务所"
