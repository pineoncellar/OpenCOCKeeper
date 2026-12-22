# -*- coding: utf-8 -*-
"""
@File     :   module_manager.py
@Desc     :   WebUI 模组管理 API 处理器 — 模组列表、大纲查询、导入上传与一键重生成
@Note     :   storage 不需要注入；导入与重生成走 src.agent.module_importer.import_module，
             归档路径随 module_loader.ensure_modules_dir() 动态隔离，绝不误触真实 data/modules；
             统一从 request.app.get("llm") 取可选 LLM 注入，失败按错误类型映射 400/404/500
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Dict, Optional

from aiohttp import web

from src.agent.module_importer import (
    ModuleImportResult,
    import_module,
    load_module_blueprint,
)
from src.core.exceptions import (
    ModuleFileMissingError,
    ModuleImportError,
    UnsupportedFormatError,
)
from src.core.log import get_logger
from src.module import loader as module_loader
from src.webui.config_manager import _err

logger = get_logger(__name__)


# ============================================
# 内部工具：布尔解析与结果序列化
# ============================================


def _parse_bool(value: Any, default: bool = True) -> bool:
    """把 JSON / 表单里的布尔值归一化为 bool。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return default
        return text not in ("0", "false", "no", "off")
    return bool(value)


def _result_payload(result: ModuleImportResult) -> Dict[str, Any]:
    """把导入结果序列化为兼容顶层字段与 result 子对象的 JSON 载荷。"""
    data = asdict(result)
    return {"ok": True, **data, "result": data}


def _import_error_response(exc: Exception) -> web.Response:
    """导入接口异常映射：非法文件名/格式 400，LLM 与归档失败 500。"""
    if isinstance(exc, (ModuleFileMissingError, UnsupportedFormatError, ValueError)):
        return _err(400, type(exc).__name__, str(exc))
    if isinstance(exc, ModuleImportError):
        logger.error("模组导入失败: %s", exc)
        return _err(500, "ModuleImportError", str(exc))
    logger.error("模组导入异常: %s: %s", type(exc).__name__, exc)
    return _err(500, type(exc).__name__, str(exc))


# ============================================
# 模组列表与大纲查询
# ============================================


async def api_list_modules(request: web.Request) -> web.Response:
    """列出库内模组并附带全局故事大纲归档状态与预览。"""
    items = []
    for mod in module_loader.list_modules():
        blueprint = load_module_blueprint(mod.module_name) or {}
        text = str(blueprint.get("macro_blueprint") or "").strip()
        items.append(
            {
                "module_name": mod.module_name,
                "format": mod.format,
                "size": mod.size,
                "mtime": mod.mtime,
                "has_blueprint": bool(text),
                "generated_at": str(blueprint.get("generated_at") or "") if text else "",
                "blueprint_preview": text[:120],
            }
        )
    return web.json_response({"modules": items})


async def api_get_module_blueprint(request: web.Request) -> web.Response:
    """返回单个模组的完整归档大纲信息；模组或大纲缺失返回 404。"""
    name = request.match_info.get("name", "")
    try:
        path = module_loader.resolve_fuzzy(name)
    except Exception as exc:  # noqa: BLE001  模组不存在或非法名统一 404
        return _err(404, "ModuleNotFound", f"模组不存在或文件名非法: {name} ({exc})")
    blueprint = load_module_blueprint(path.name)
    if blueprint is None:
        # 状态：模组存在但尚未提炼大纲
        return _err(
            404,
            "BlueprintNotFound",
            f"模组 {path.name} 尚未生成全局故事大纲，请先执行导入或重新生成",
        )
    data = dict(blueprint)
    data["module_name"] = str(data.get("module_name") or path.name)
    data["has_blueprint"] = True
    return web.json_response({**data, "blueprint": data})


# ============================================
# 模组导入与重生成
# ============================================


async def api_import_module(request: web.Request) -> web.Response:
    """导入模组：兼容 multipart/form-data 上传文件与 JSON 路径/库内模组导入。"""
    content_type = str(getattr(request, "content_type", "") or "").lower()
    llm = request.app.get("llm")

    if content_type.startswith("multipart/"):
        try:
            reader = await request.multipart()
        except Exception as exc:  # noqa: BLE001  请求体非合法 multipart
            return _err(400, "BadRequest", f"multipart 解析失败: {exc}")
        content: Optional[bytes] = None
        filename = ""
        source_path = ""
        module_name = ""
        regenerate = True
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                # 状态：文件字段——读取原始字节与浏览器提供文件名
                filename = part.filename or filename
                content = await part.read(decode=False)
            elif part.name == "source_path":
                source_path = (await part.text()).strip()
            elif part.name == "module_name":
                module_name = (await part.text()).strip()
            elif part.name == "filename":
                filename = (await part.text()).strip()
            elif part.name == "regenerate":
                regenerate = _parse_bool(await part.text(), True)
            else:
                await part.read()  # 状态：未知字段也读尽，避免阻塞后续 part
        if content is None:
            if source_path:
                arg = source_path
            elif module_name:
                arg = module_name
            else:
                return _err(400, "BadRequest", "multipart 请求需包含 file 字段")
            try:
                result = await import_module(
                    arg, regenerate=regenerate, llm=llm
                )
            except Exception as exc:  # noqa: BLE001
                return _import_error_response(exc)
        else:
            if not filename:
                return _err(400, "BadRequest", "上传模组缺少文件名")
            if not content:
                return _err(400, "BadRequest", "上传的模组文件为空")
            try:
                result = await import_module(
                    content_bytes=content,
                    filename=filename,
                    regenerate=regenerate,
                    llm=llm,
                )
            except Exception as exc:  # noqa: BLE001
                return _import_error_response(exc)
        return web.json_response(_result_payload(result), status=200)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001  非 JSON 请求体按空处理
        body = None
    if not isinstance(body, dict):
        return _err(400, "BadRequest", "请求体需为 JSON 对象或 multipart/form-data")
    source_path = str(body.get("source_path") or "").strip()
    module_name = str(body.get("module_name") or "").strip()
    regenerate = _parse_bool(body.get("regenerate", True), True)
    if source_path:
        arg = source_path
    elif module_name:
        arg = module_name
    else:
        return _err(400, "BadRequest", "JSON 请求需含 source_path 或 module_name")
    try:
        result = await import_module(arg, regenerate=regenerate, llm=llm)
    except Exception as exc:  # noqa: BLE001
        return _import_error_response(exc)
    return web.json_response(_result_payload(result), status=200)


async def api_regenerate_module_blueprint(request: web.Request) -> web.Response:
    """管理员一键重新生成指定库内模组的全局故事大纲。"""
    name = request.match_info.get("name", "")
    llm = request.app.get("llm")
    try:
        result = await import_module(name, regenerate=True, llm=llm)
    except ModuleFileMissingError as exc:
        return _err(404, "ModuleNotFound", str(exc))
    except UnsupportedFormatError as exc:
        return _err(400, "UnsupportedFormatError", str(exc))
    except ModuleImportError as exc:
        logger.error("模组大纲重生成失败 module=%s: %s", name, exc)
        return _err(500, "ModuleImportError", str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.error("模组大纲重生成异常 module=%s: %s", name, exc)
        return _err(500, type(exc).__name__, str(exc))
    return web.json_response(_result_payload(result), status=200)
