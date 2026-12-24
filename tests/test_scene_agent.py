# -*- coding: utf-8 -*-
"""
@File     :   test_scene_agent.py
@Desc     :   档案官单步速查测试：query_archivist 底层 quick_lookup 正常抽取与空命中报空
@Note     :   全程 FakeLLM + 真实 Storage（tmp 库），零网络；场景建档与重返核验已随场景手记下线
"""

from __future__ import annotations

import pytest

from src.agent.scene import quick_lookup
from src.core.exceptions import SceneError
from src.llm.fake import FakeLLM

TIER = "smart"


async def test_quick_lookup_returns_fact(storage, world_id):
    fake = FakeLLM(responses={TIER: "署名是约翰·迪伊，1577 年发表于伦敦。"})
    fact = await quick_lookup(
        storage, fake.call, TIER, world_id, "测试模组 古籍署名", module_name="test_module.docx"
    )
    assert "约翰·迪伊" in fact
    assert len(fake.calls) == 1


async def test_quick_lookup_reports_empty(storage, world_id):
    fake = FakeLLM(responses={TIER: "不该被调用"})
    with pytest.raises(SceneError):
        await quick_lookup(
            storage, fake.call, TIER, world_id, "北极冰盖远古真菌孢子", module_name="test_module.docx"
        )
    assert fake.calls == []  # 检索与记忆皆空：明确报空，不白付一次调用


async def test_quick_lookup_wraps_llm_exception_as_scene_error(storage, world_id, fake_llm):
    fake_llm.set_response(TIER, RuntimeError("llm down"))
    with pytest.raises(SceneError, match="档案官调用失败"):
        await quick_lookup(
            storage,
            fake_llm.call,
            TIER,
            world_id,
            "测试模组 古籍署名",
            module_name="test_module.docx",
        )
