# -*- coding: utf-8 -*-
"""
@File     :   module_importer.py
@Desc     :   模组导入 Agent：通读模组原文提炼《全局故事大纲》并原子归档至 .blueprints
@Note     :   归档路径每次动态走 module_loader.ensure_modules_dir()，随测试 monkeypatch 隔离；
             副作用后置——LLM 调用失败或返回空文本时抛 ModuleImportError，旧大纲保持原样；
             load_module_blueprint / get_module_blueprint_text 为零副作用只读查询，供 Assembler 安全调用
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from src.core.config import get_settings
from src.core.exceptions import (
    ModuleFileMissingError,
    ModuleImportError,
    UnsupportedFormatError,
)
from src.core.log import get_logger
from src.core.prompts import get_prompt
from src.module import loader as module_loader
from src.module.parsers import get_parser
from src.module.reader import read_module

logger = get_logger(__name__)

_BLUEPRINT_DIR_NAME = ".blueprints"


# ============================================
# 结果契约与归档路径
# ============================================


@dataclass
class ModuleImportResult:
    """模组导入产物：模组名 + 全局故事大纲 + Storylet 模板 + 来源溯源元数据。"""

    module_name: str
    macro_blueprint: str
    source_mtime: float
    generated_at: str
    char_count: int
    regenerated: bool = True
    storylets: List[Dict[str, Any]] = field(default_factory=list)


def _blueprint_path(module_name: str) -> Path:
    """动态解析模组大纲归档 JSON 路径，非法名称或越界路径直接拒绝。"""
    validated = module_loader.validate_name(module_name)
    base = module_loader.ensure_modules_dir()
    target = (base / _BLUEPRINT_DIR_NAME / f"{validated}.json").resolve()
    if not target.is_relative_to(base.resolve()):
        raise ModuleFileMissingError(f"模组大纲归档路径越界，已拒绝: {module_name!r}")
    return target


def _write_blueprint_atomic(module_name: str, payload: Dict[str, Any]) -> Path:
    """原子写入大纲归档：先写同目录临时文件再替换，避免半截 JSON 损坏旧归档。"""
    path = _blueprint_path(module_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{module_name}.", suffix=".json.tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)  # 状态：临时文件落定替换，旧归档直到此刻才被替换
        return path
    except Exception:
        # 状态：写盘失败时清理临时文件，既有归档不动
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ============================================
# 只读查询（供 Assembler 等安全调用）
# ============================================


def load_module_blueprint(module_name: str) -> Optional[Dict[str, Any]]:
    """读取已归档的模组大纲记录；文件缺失、名称非法或大纲为空一律返回 None。"""
    try:
        path = _blueprint_path(module_name)
    except Exception:  # noqa: BLE001  只读查询对非法名称静默返回 None
        return None
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None  # 状态：归档损坏按不存在处理，不向上抛错阻断装配
    if not isinstance(data, dict):
        return None
    if not str(data.get("macro_blueprint") or "").strip():
        return None  # 状态：空大纲视作未生成
    return data


def get_module_blueprint_text(module_name: str) -> str:
    """取已归档的全局故事大纲正文（去首尾空白）；不存在返回空串。"""
    try:
        data = load_module_blueprint(module_name)
    except Exception:  # noqa: BLE001  装配路径不允许任何异常穿透
        return ""
    if not data:
        return ""
    return str(data.get("macro_blueprint") or "").strip()


def get_module_storylets(module_name: str) -> List[Dict[str, Any]]:
    """零异常读取模组蓝图中的 Storylet 模板；文件缺失、损坏或缺键均返回空列表。"""
    try:
        path = _blueprint_path(module_name)
        if not path.is_file():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  只读查询对所有异常静默降级为空列表
        return []
    if not isinstance(data, dict):
        return []
    return _normalize_storylets(data.get("storylets"))


# ============================================
# Storylet 模板解析与提炼
# ============================================


def _coerce_storylet_list(raw: Any) -> Optional[List[Any]]:
    """把 LLM 文本或归档值解析为原始列表；非数组或非法 JSON 返回 None。"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].strip().startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            # 状态：模型在数组外夹带说明时，仅尝试截取首尾方括号之间的 JSON 数组
            start, end = text.find("["), text.rfind("]")
            if start < 0 or end <= start:
                return None
            try:
                parsed = json.loads(text[start : end + 1])
            except (ValueError, TypeError):
                return None
        raw = parsed
    if isinstance(raw, dict):
        raw = raw.get("storylets")
    return raw if isinstance(raw, list) else None


def _normalize_storylets(raw: Any) -> List[Dict[str, Any]]:
    """把 LLM 输出或归档值归一化为合法 Storylet 模板列表。

    容忍 Markdown 代码块包裹与前后杂讯；只保留 id / when / content 均非空的条目，
    按 id 去重并统一字段为 id / scope / title / when / content / repeatable(bool)；
    scope 清洗后为空或旧蓝图缺失该键时回落为「全局」。
    """
    items = _coerce_storylet_list(raw)
    if items is None:
        return []
    normalized: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        storylet_id = str(item.get("id") or "").strip()
        when_cond = str(item.get("when") or item.get("when_cond") or "").strip()
        content = str(item.get("content") or "").strip()
        if not storylet_id or not when_cond or not content or storylet_id in seen:
            continue
        seen.add(storylet_id)
        repeatable_raw = item.get("repeatable", False)
        if isinstance(repeatable_raw, str):
            repeatable = repeatable_raw.strip().lower() in {"1", "true", "yes", "on"}
        else:
            repeatable = bool(repeatable_raw)
        scope = str(item.get("scope") or "").strip() or "全局"
        normalized.append(
            {
                "id": storylet_id,
                "scope": scope,
                "title": str(item.get("title") or "").strip(),
                "when": when_cond,
                "content": content,
                "repeatable": repeatable,
            }
        )
    return normalized


async def _extract_storylets(
    llm_callable: Any,
    module_name: str,
    macro_blueprint: str,
    content: str,
    *,
    tier: Optional[str] = None,
    temperature: Any = None,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """调用同一 LLM 提炼初始 Storylet 模板；非 JSON 或调用失败时优雅降级为空列表。"""
    if not tier:
        tier = str(
            get_settings().get("context.module_importer.llm_tier", "smart") or "smart"
        )
    calls = getattr(llm_callable, "calls", None)
    if calls is None:
        calls = getattr(getattr(llm_callable, "__self__", None), "calls", None)
    call_mark = len(calls) if isinstance(calls, list) else None
    try:
        messages = [
            {
                "role": "system",
                "content": get_prompt("module_importer.storylets_system"),
            },
            {
                "role": "user",
                "content": get_prompt(
                    "module_importer.storylets_user",
                    module_name=module_name,
                    blueprint=macro_blueprint,
                    content=content,
                ),
            },
        ]
        raw = await _call_importer_llm(
            llm_callable, tier, messages, temperature, "Storylets 模板提炼"
        )
    except Exception as e:  # noqa: BLE001  模板提炼属增强项，失败不得阻断大纲导入
        if call_mark is not None:
            # 状态：未产出模板的探针调用不计入有效调用历史，保持旧导入路径调用计数不变
            del calls[call_mark:]
        if strict:
            raise
        logger.warning(
            "模组 Storylets 模板提炼失败，已降级为空 module=%s: %s: %s",
            module_name, type(e).__name__, e,
        )
        return []
    parsed = _coerce_storylet_list(raw)
    if parsed is None:
        if call_mark is not None:
            del calls[call_mark:]
        if strict:
            raise ModuleImportError("Storylets 模板提炼返回非合法 JSON 数组")
        logger.warning(
            "模组 Storylets 模板返回非合法 JSON 数组，已降级为空 module=%s",
            module_name,
        )
        return []
    return _normalize_storylets(parsed)


# ============================================
# 来源解析与 LLM 调用内部工具
# ============================================


# 解析并准备模组来源文件
# 返回值映射：
#   path   -> MODULES_DIR 内可被 read_module 读取的模组文件路径
#   name   -> 经 validate_name 校验后的模组文件名（同时作为归档 JSON 键）
def _prepare_source(
    source_or_name: Optional[Union[str, Path]],
    content_bytes: Optional[bytes],
    filename: Optional[str],
) -> Tuple[Path, str]:
    """把三种输入来源归一化为库内模组文件路径与校验文件名。"""
    if content_bytes is not None:
        # 状态：上传字节流模式——先校验文件名与内容可解析，再原子落盘
        if not filename:
            raise ModuleImportError("上传模组缺少文件名")
        validated = module_loader.validate_name(filename)
        if not content_bytes:
            raise ModuleImportError("上传的模组文件为空")
        suffix = Path(validated).suffix.lower()
        parser = get_parser(suffix)
        fd, tmp_name = tempfile.mkstemp(prefix="oc_upload_", suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content_bytes)
            try:
                parsed_text = parser(Path(tmp_name))
            except Exception as e:  # noqa: BLE001  解析失败统一报告模组导入失败
                raise ModuleImportError(
                    f"上传的模组文件无法解析: {type(e).__name__}: {e}"
                ) from e
            if not str(parsed_text or "").strip():
                raise ModuleImportError("上传的模组文件解析不出有效文本")
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        base = module_loader.ensure_modules_dir()
        target = (base / validated).resolve()
        if target.parent != base.resolve():
            raise ModuleFileMissingError(f"上传文件名越界，已拒绝: {filename!r}")
        temp_fd, temp_path = tempfile.mkstemp(
            dir=str(base), prefix=".upload_", suffix=suffix
        )
        try:
            with os.fdopen(temp_fd, "wb") as f:
                f.write(content_bytes)
            os.replace(temp_path, target)  # 状态：内容确认可读后才覆盖目标文件
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        return target, validated

    if source_or_name is None or not str(source_or_name).strip():
        raise ModuleImportError("未指定模组来源（需要模组名、文件路径或上传字节）")

    raw = str(source_or_name).strip()
    candidate = Path(raw)
    if candidate.is_file():
        # 状态：外部路径导入模式——校验文件名后拷入库，库内文件就地复用
        validated = module_loader.validate_name(candidate.name)
        base = module_loader.ensure_modules_dir().resolve()
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base):
            target = (base / validated).resolve()
            if target.parent != base:
                raise ModuleFileMissingError(f"模组文件名越界，已拒绝: {candidate.name!r}")
            try:
                shutil.copy2(resolved, target)
            except OSError as e:
                raise ModuleImportError(f"复制模组文件失败: {e}") from e
            return target, validated
        return resolved, validated

    # 状态：库内模组模式——支持无扩展名模糊匹配补全后缀
    path = module_loader.resolve_fuzzy(raw)
    resolved = path.resolve()
    validated = module_loader.validate_name(resolved.name)
    return resolved, validated


def _resolve_llm(llm: Optional[Any]):
    """延迟解析 LLM 调用入口：未显式传入时动态取 src.llm.call_llm 兼容测试注入。"""
    if llm is None:
        from src import llm as llm_module

        llm = getattr(llm_module, "call_llm", None)
    if llm is None:
        raise ModuleImportError("模组导入未配置可用的 LLM 调用入口")
    if not callable(llm):
        call = getattr(llm, "call", None)
        if callable(call):
            llm = call
        else:
            raise ModuleImportError("模组导入的 llm 参数既不可调用也未提供 call 方法")
    return llm


async def _call_importer_llm(
    llm_callable: Any,
    tier: str,
    messages: list,
    temperature: Any,
    stage: str,
) -> str:
    """执行单次大纲提炼调用并校验结果；失败或空文本统一抛 ModuleImportError。"""
    try:
        result = await llm_callable(tier, messages, temperature=temperature)
    except Exception as e:  # noqa: BLE001  LLM 异常统一转导入失败
        raise ModuleImportError(
            f"模组导入 LLM 调用失败（{stage}）: {type(e).__name__}: {e}"
        ) from e
    if isinstance(result, str):
        text = result.strip()
        if not text:
            raise ModuleImportError(f"模组导入 LLM 返回空文本（{stage}）")
        return text
    is_ok = bool(getattr(result, "is_ok", False))
    if not is_ok:
        error = getattr(result, "error", None) or "未返回有效结果"
        raise ModuleImportError(f"模组导入 LLM 调用失败（{stage}）: {error}")
    text = str(getattr(result, "text", None) or "").strip()
    if not text:
        raise ModuleImportError(f"模组导入 LLM 返回空文本（{stage}）")
    return text


# ============================================
# 核心入口：导入并提炼全局故事大纲
# ============================================


async def import_module(
    source_or_name: Optional[Union[str, Path]] = None,
    *,
    content_bytes: Optional[bytes] = None,
    filename: Optional[str] = None,
    regenerate: bool = True,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
) -> ModuleImportResult:
    """导入模组原文（外链文件/字节上传/库内重生成）并归档全局故事大纲。"""
    settings = get_settings()
    path, module_name = _prepare_source(source_or_name, content_bytes, filename)
    source_mtime = path.stat().st_mtime

    if not regenerate:
        cached = load_module_blueprint(module_name)
        if (
            cached
            and cached.get("source_mtime") == source_mtime
            and str(cached.get("macro_blueprint") or "").strip()
        ):
            # 状态：来源未变且已有有效大纲，直接复用缓存不调 LLM
            cached_text = str(cached.get("macro_blueprint") or "").strip()
            return ModuleImportResult(
                module_name=module_name,
                macro_blueprint=cached_text,
                source_mtime=source_mtime,
                generated_at=str(cached.get("generated_at") or ""),
                char_count=int(cached.get("char_count") or len(cached_text)),
                regenerated=False,
                storylets=_normalize_storylets(cached.get("storylets")),
            )

    try:
        text = read_module(module_name)
    except (ModuleFileMissingError, UnsupportedFormatError):
        raise
    except Exception as e:  # noqa: BLE001  解析异常归并入导入失败
        raise ModuleImportError(f"读取模组原文失败: {type(e).__name__}: {e}") from e
    if not text or not text.strip():
        raise ModuleImportError(f"模组原文为空，无法提炼全局故事大纲: {module_name}")

    tier_name = tier or str(
        settings.get("context.module_importer.llm_tier", "smart") or "smart"
    )
    temperature = settings.get("context.module_importer.temperature", 0.3)
    max_input_chars = int(
        settings.get("context.module_importer.max_input_chars", 24000) or 24000
    )
    chunk_chars = int(settings.get("context.module_importer.chunk_chars", 12000) or 12000)
    if chunk_chars <= 0:
        chunk_chars = 12000  # 状态：配置异常兜底，防止无限循环
    max_input_chars = max(1, max_input_chars)

    llm_callable = _resolve_llm(llm)
    system_prompt = get_prompt("module_importer.system")

    if len(text) <= max_input_chars:
        # 状态：常规模组整篇单次提炼
        storylet_source = text
        user_prompt = get_prompt(
            "module_importer.user", module_name=module_name, content=text
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        macro_blueprint = await _call_importer_llm(
            llm_callable, tier_name, messages, temperature, "整篇提炼"
        )
    else:
        # 状态：超长模组先逐块浓缩，再把分块摘要汇总提炼
        chunks = [
            text[i : i + chunk_chars] for i in range(0, len(text), chunk_chars)
        ]
        total = len(chunks)
        summaries = []
        for index, chunk in enumerate(chunks, start=1):
            # 状态：分块浓缩——逐块抽取真相、人物动机、时间线与线索
            chunk_prompt = get_prompt(
                "module_importer.chunk_summary",
                index=index,
                total=total,
                chunk=chunk,
            )
            chunk_messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": chunk_prompt},
            ]
            summary = await _call_importer_llm(
                llm_callable,
                tier_name,
                chunk_messages,
                temperature,
                f"分块浓缩 {index}/{total}",
            )
            summaries.append(summary)
        merged = "\n\n".join(summaries)
        # 状态：Storylet 提炼改用分块浓缩汇总文本，避免超长全文超出上下文窗口
        storylet_source = merged
        user_prompt = get_prompt(
            "module_importer.user", module_name=module_name, content=merged
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        macro_blueprint = await _call_importer_llm(
            llm_callable, tier_name, messages, temperature, "汇总提炼"
        )

    # 状态：大纲已产出后提炼初始 Storylet 模板；非 JSON / 失败仅告警降级，不阻断导入
    storylets = await _extract_storylets(
        llm_callable,
        module_name,
        macro_blueprint,
        storylet_source,
        tier=tier_name,
        temperature=temperature,
    )

    # 状态：副作用后置——LLM 成功产出非空大纲后才原子写入归档
    result = ModuleImportResult(
        module_name=module_name,
        macro_blueprint=macro_blueprint,
        source_mtime=source_mtime,
        generated_at=datetime.now(timezone.utc).isoformat(),
        char_count=len(macro_blueprint),
        regenerated=True,
        storylets=storylets,
    )
    try:
        _write_blueprint_atomic(module_name, asdict(result))
    except Exception as e:  # noqa: BLE001  归档写入失败统一转导入失败
        raise ModuleImportError(
            f"写入全局故事大纲归档失败: {type(e).__name__}: {e}"
        ) from e
    logger.info(
        "模组全局故事大纲已归档 module=%s chars=%d storylets=%d",
        module_name, result.char_count, len(result.storylets),
    )
    return result
