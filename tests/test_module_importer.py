# -*- coding: utf-8 -*-
"""
@File     :   test_module_importer.py
@Desc     :   模组导入 Agent 与大纲归档测试：三种来源、分块汇总、缓存、失败保护与管理接口
@Note     :   全程用 conftest 临时模组目录与 FakeLLM；WebUI 经 aiohttp TestClient 走真实路由
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from docx import Document

from src.adapter.web.adapter import WebAdapter
from src.adapter.protocol import InboundMessage, MessageType
from src.agent.module_importer import (
    ModuleImportResult,
    get_module_blueprint_text,
    import_module,
    load_module_blueprint,
)
from src.core.exceptions import (
    ModuleFileMissingError,
    ModuleImportError,
    UnsupportedFormatError,
)
from src.webui.server import create_app

TEST_MODULE = "test_module.docx"
SAMPLE_BLUEPRINT = (
    "### 核心真相与人物底牌\n- 幕后真相：钟楼守夜人隐瞒了失踪案。\n"
    "### 幕后自然演进计划\n- 若无人干预，仪式将在第三夜完成。\n"
    "### 弹性戏剧节点与线索指引\n- 可通过账簿或守夜人醉话接近真相。"
)


def _make_docx(path: Path, body: str, title: str = "测试模组") -> Path:
    """生成一份最小合法 docx，供导入与上传用例使用。"""
    doc = Document()
    doc.add_heading(title, level=1)
    doc.add_paragraph(body)
    doc.save(path)
    return path


# ============================================
# 核心导入与只读查询
# ============================================


async def test_import_library_module_writes_blueprint(_tmp_modules, fake_llm):
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    result = await import_module(TEST_MODULE, llm=fake_llm.call)

    assert isinstance(result, ModuleImportResult)
    assert result.module_name == TEST_MODULE
    assert result.macro_blueprint == SAMPLE_BLUEPRINT
    assert result.char_count == len(SAMPLE_BLUEPRINT)
    assert result.regenerated is True
    assert result.generated_at
    archive = _tmp_modules / ".blueprints" / f"{TEST_MODULE}.json"
    assert archive.is_file()
    assert json.loads(archive.read_text(encoding="utf-8"))["macro_blueprint"] == SAMPLE_BLUEPRINT
    # 状态：大纲归档位于隐藏目录，不进入可用模组列表
    from src.module.loader import list_modules

    assert [m.module_name for m in list_modules()] == [TEST_MODULE]
    assert get_module_blueprint_text(TEST_MODULE) == SAMPLE_BLUEPRINT
    assert fake_llm.calls[-1]["tier"] == "smart"
    assert "测试模组" in fake_llm.calls[-1]["messages"][-1]["content"]


async def test_import_external_path_copies_into_modules(_tmp_modules, tmp_path, fake_llm):
    src = _make_docx(tmp_path / "外部模组.docx", "钟楼下的旧档案。")
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    result = await import_module(str(src), llm=fake_llm.call)

    assert result.module_name == "外部模组.docx"
    assert (_tmp_modules / "外部模组.docx").is_file()
    assert load_module_blueprint("外部模组.docx")["module_name"] == "外部模组.docx"


async def test_import_uploaded_bytes(_tmp_modules, tmp_path, fake_llm):
    src = _make_docx(tmp_path / "upload_src.docx", "上传字节里的模组正文。")
    data = src.read_bytes()
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    result = await import_module(
        content_bytes=data, filename="uploaded.docx", llm=fake_llm.call
    )

    assert result.module_name == "uploaded.docx"
    assert (_tmp_modules / "uploaded.docx").is_file()
    assert get_module_blueprint_text("uploaded.docx") == SAMPLE_BLUEPRINT


async def test_import_upload_rejects_traversal_and_bad_format(_tmp_modules, fake_llm):
    with pytest.raises(ModuleFileMissingError):
        await import_module(content_bytes=b"x", filename="../evil.docx", llm=fake_llm.call)
    with pytest.raises(UnsupportedFormatError):
        await import_module(content_bytes=b"x", filename="evil.txt", llm=fake_llm.call)
    with pytest.raises(ModuleImportError):
        await import_module(content_bytes=b"", filename="empty.docx", llm=fake_llm.call)
    assert not (_tmp_modules / "empty.docx").exists()


async def test_import_long_text_chunks_then_summarizes(_tmp_modules, tmp_path, fake_llm):
    src = _make_docx(tmp_path / "long_module.docx", "甲" * 25000)

    def _respond(messages):
        content = messages[-1]["content"]
        if "分块内容" in content:
            return "分块摘要"
        return SAMPLE_BLUEPRINT

    fake_llm.set_response("smart", _respond)
    result = await import_module(str(src), llm=fake_llm.call)

    assert result.macro_blueprint == SAMPLE_BLUEPRINT
    assert len(fake_llm.calls) == 4  # 状态：3 块浓缩 + 1 次汇总
    assert "分块摘要" in fake_llm.calls[-1]["messages"][-1]["content"]


async def test_import_cache_skip_and_force_regenerate(_tmp_modules, fake_llm):
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    first = await import_module(TEST_MODULE, regenerate=False, llm=fake_llm.call)
    assert first.regenerated is True
    assert len(fake_llm.calls) == 1

    fake_llm.set_response("smart", "新版本大纲")
    cached = await import_module(TEST_MODULE, regenerate=False, llm=fake_llm.call)
    assert cached.regenerated is False
    assert cached.macro_blueprint == SAMPLE_BLUEPRINT
    assert len(fake_llm.calls) == 1  # 状态：缓存命中零 LLM 调用

    forced = await import_module(TEST_MODULE, regenerate=True, llm=fake_llm.call)
    assert forced.regenerated is True
    assert forced.macro_blueprint == "新版本大纲"
    assert len(fake_llm.calls) == 2


@pytest.mark.parametrize("bad_reply", [Exception("boom"), "", "   "])
async def test_llm_failure_never_overwrites_old_blueprint(
    _tmp_modules, fake_llm, bad_reply
):
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    await import_module(TEST_MODULE, llm=fake_llm.call)
    archive = _tmp_modules / ".blueprints" / f"{TEST_MODULE}.json"
    before = archive.read_text(encoding="utf-8")

    fake_llm.set_response("smart", bad_reply)
    with pytest.raises(ModuleImportError):
        await import_module(TEST_MODULE, regenerate=True, llm=fake_llm.call)

    assert archive.read_text(encoding="utf-8") == before
    assert get_module_blueprint_text(TEST_MODULE) == SAMPLE_BLUEPRINT


async def test_llm_failure_on_upload_keeps_old_blueprint(_tmp_modules, tmp_path, fake_llm):
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    await import_module(TEST_MODULE, llm=fake_llm.call)
    before = (_tmp_modules / ".blueprints" / f"{TEST_MODULE}.json").read_text(encoding="utf-8")

    src = _make_docx(tmp_path / "replacement.docx", "新的模组正文。")
    fake_llm.set_response("smart", Exception("network"))
    with pytest.raises(ModuleImportError):
        await import_module(
            content_bytes=src.read_bytes(), filename=TEST_MODULE, llm=fake_llm.call
        )
    assert (_tmp_modules / ".blueprints" / f"{TEST_MODULE}.json").read_text(encoding="utf-8") == before


def test_readonly_blueprint_queries_are_safe(_tmp_modules):
    assert load_module_blueprint("") is None
    assert load_module_blueprint("../evil.docx") is None
    assert load_module_blueprint("missing.docx") is None
    assert get_module_blueprint_text("missing.docx") == ""
    bad_dir = _tmp_modules / ".blueprints"
    bad_dir.mkdir()
    (bad_dir / f"{TEST_MODULE}.json").write_text("{not json", encoding="utf-8")
    assert load_module_blueprint(TEST_MODULE) is None
    assert get_module_blueprint_text(TEST_MODULE) == ""


# ============================================
# 适配器 /module 命令
# ============================================


async def test_adapter_module_commands(storage, _tmp_modules, fake_llm):
    adapter = WebAdapter(storage=storage, llm=fake_llm.call)

    listed = await adapter.handle(InboundMessage.system_cmd("/module list", session_id="s"))
    assert listed.type == MessageType.SYSTEM_MSG
    assert "[未生成大纲]" in listed.text

    shown = await adapter.handle(
        InboundMessage.system_cmd("/module show test", session_id="s")
    )
    assert "/module import" in shown.text

    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    imported = await adapter.handle(
        InboundMessage.system_cmd(f"/module import {TEST_MODULE}", session_id="s")
    )
    assert imported.type == MessageType.SYSTEM_MSG
    assert TEST_MODULE in imported.text
    assert str(len(SAMPLE_BLUEPRINT)) in imported.text
    assert "核心真相与人物底牌" in imported.text

    listed2 = await adapter.handle(InboundMessage.system_cmd("/module ls", session_id="s"))
    assert "[已生成大纲]" in listed2.text

    shown2 = await adapter.handle(
        InboundMessage.system_cmd("/module show test", session_id="s")
    )
    assert SAMPLE_BLUEPRINT in shown2.text

    blueprint = await adapter.handle(
        InboundMessage.system_cmd("/module blueprint test", session_id="s")
    )
    assert SAMPLE_BLUEPRINT in blueprint.text

    fake_llm.set_response("smart", Exception("fail"))
    failed = await adapter.handle(
        InboundMessage.system_cmd(f"/module regenerate {TEST_MODULE}", session_id="s")
    )
    assert failed.data["level"] == "error"
    assert "模组大纲生成失败" in failed.text


# ============================================
# WebUI 模组管理 REST 路由
# ============================================


async def test_webui_module_routes(storage, _tmp_modules, tmp_path, fake_llm):
    app = create_app(storage=storage, llm=fake_llm.call)
    assert app["llm"] is fake_llm.call or callable(app["llm"])
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/modules")
        assert resp.status == 200
        data = await resp.json()
        item = next(m for m in data["modules"] if m["module_name"] == TEST_MODULE)
        assert item["has_blueprint"] is False
        assert item["format"] == "docx"
        assert item["blueprint_preview"] == ""

        missing = await client.get(f"/api/modules/{TEST_MODULE}/blueprint")
        assert missing.status == 404

        # 状态：JSON 导入库内模组 -> 生成大纲
        resp = await client.post(
            "/api/modules/import",
            json={"module_name": TEST_MODULE, "regenerate": True},
        )
        assert resp.status == 200
        imported = await resp.json()
        assert imported["module_name"] == TEST_MODULE
        assert imported["macro_blueprint"] == SAMPLE_BLUEPRINT

        resp = await client.get(f"/api/modules/{TEST_MODULE}/blueprint")
        assert resp.status == 200
        detail = await resp.json()
        assert detail["macro_blueprint"] == SAMPLE_BLUEPRINT
        assert detail["blueprint"]["macro_blueprint"] == SAMPLE_BLUEPRINT

        resp = await client.get("/api/modules")
        item = next(
            m for m in (await resp.json())["modules"] if m["module_name"] == TEST_MODULE
        )
        assert item["has_blueprint"] is True
        assert item["generated_at"]
        assert "核心真相" in item["blueprint_preview"]

        # 状态：multipart 上传新模组文件
        src = _make_docx(tmp_path / "upload_route.docx", "通过网页上传的模组正文。")
        form = FormData()
        form.add_field(
            "file",
            src.read_bytes(),
            filename="upload_route.docx",
            content_type="application/octet-stream",
        )
        resp = await client.post("/api/modules/import", data=form)
        assert resp.status == 200
        uploaded = await resp.json()
        assert uploaded["module_name"] == "upload_route.docx"
        assert (_tmp_modules / "upload_route.docx").is_file()

        # 状态：非法上传文件名拒绝为 400
        form = FormData()
        form.add_field(
            "file",
            src.read_bytes(),
            filename="../escape.docx",
            content_type="application/octet-stream",
        )
        resp = await client.post("/api/modules/import", data=form)
        assert resp.status == 400

        # 状态：上传缺少文件名按参数错误返回 400
        form = FormData()
        form.add_field(
            "file",
            src.read_bytes(),
            filename="",
            content_type="application/octet-stream",
        )
        resp = await client.post("/api/modules/import", data=form)
        assert resp.status == 400

        # 状态：上传空字节流按参数错误返回 400
        form = FormData()
        form.add_field(
            "file",
            b"",
            filename="empty_route.docx",
            content_type="application/octet-stream",
        )
        resp = await client.post("/api/modules/import", data=form)
        assert resp.status == 400

        # 状态：JSON source_path 外部路径导入
        ext = _make_docx(tmp_path / "外部路径.docx", "外部路径模组正文。")
        resp = await client.post(
            "/api/modules/import", json={"source_path": str(ext)}
        )
        assert resp.status == 200
        assert (await resp.json())["module_name"] == "外部路径.docx"

        # 状态：一键重生成
        resp = await client.post(f"/api/modules/{TEST_MODULE}/regenerate")
        assert resp.status == 200
        assert (await resp.json())["module_name"] == TEST_MODULE

        # 状态：LLM 失败映射 500 且旧归档不被覆盖
        fake_llm.set_response("smart", Exception("down"))
        resp = await client.post(f"/api/modules/{TEST_MODULE}/regenerate")
        assert resp.status == 500
        assert get_module_blueprint_text(TEST_MODULE) == SAMPLE_BLUEPRINT

        resp = await client.get("/api/modules/no_such_module.docx/blueprint")
        assert resp.status == 404
