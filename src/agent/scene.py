# -*- coding: utf-8 -*-
"""
@File     :   scene.py
@Desc     :   档案官（Archivist）单步速查服务：仅保留 query_archivist 的模组原文兜底速查
@Note     :   红线：本模块不开工具闭环（单次抽取）；模组检索与长程记忆皆空即明确报空，
             不白付一次模型调用；失败一律抛 SceneError，不返回半成品
"""

from __future__ import annotations

from typing import Any, List, Optional

from ..core.config import get_settings
from ..core.exceptions import SceneError
from ..core.log import get_logger
from ..core.prompts import get_prompt
from ..retrieval import search_module_async

logger = get_logger(__name__)

DEFAULT_TIER = "smart"


# ====================================================================
# 配置与解析小工具
# ====================================================================


def _tier(tier: Optional[str]) -> str:
    """模型档位：显式传入优先，缺省读 config.context.archivist.llm_tier。"""
    if tier:
        return tier
    return str(get_settings().get("context.archivist.llm_tier", DEFAULT_TIER))


def _temperature() -> Optional[float]:
    try:
        value = get_settings().get("context.archivist.temperature", None)
        return None if value is None else float(value)
    except Exception:  # noqa: BLE001  配置缺失时走档位默认温度
        return None


async def _retrieve(
    world_id: str, module_name: str, query: str, top_k: int = 3
) -> str:
    """模组定向检索：章节命中 + 全文兜底（后者由检索层自身的空划界兑底保证）。"""
    hits = await search_module_async(
        query, module_name or None, world_id=world_id, top_k=top_k,
    )
    return "\n\n".join(
        f"【{h.section.title or '原文'}】\n{h.section.content}" for h in hits
    )


async def _ask(llm, tier: Optional[str], system_key: str, body: str) -> str:
    """单次 LLM 抽取（无工具闭环）；失败抛 SceneError，不返回半成品。"""
    messages = [
        {"role": "system", "content": get_prompt(system_key)},
        {"role": "user", "content": body},
    ]
    try:
        result = await llm(_tier(tier), messages, temperature=_temperature())
    except SceneError:
        raise
    except Exception as e:  # noqa: BLE001  模型调用异常统一转 SceneError
        raise SceneError(f"档案官调用失败：{type(e).__name__}: {e}") from e
    if not result.is_ok:
        raise SceneError(f"档案官调用失败：{result.error or '未知错误'}")
    return (result.text or "").strip()


# ====================================================================
# 单步快查（无工具闭环）
# ====================================================================


async def quick_lookup(
    storage,
    llm,
    tier: Optional[str],
    world_id: str,
    query: str,
    *,
    module_name: str = "",
    memory: Optional[Any] = None,
    turn_num: int = 0,
) -> str:
    """单步速查：模组定向检索（+ 可选长程记忆）→ 一次性抽取 100~200 字事实切片。

    严禁嵌套工具闭环；两路检索皆空即明确报空（抛 SceneError），不白付一次模型调用。
    """
    question = (query or "").strip()
    if not question:
        raise SceneError("query 不能为空")
    context = await _retrieve(world_id, module_name, question, top_k=3)
    memories: List[str] = []
    if memory is not None:
        try:
            hits = await memory.search(question, world_id, top_k=3)
            memories = [h.text for h in hits]
        except Exception as e:  # noqa: BLE001  记忆腿失败不拖垮速查
            logger.debug("query_archivist 记忆召回失败：%s", e)
    if not context and not memories:
        raise SceneError("模组与记忆中均未找到与该问题相关的内容（明确报空）")
    body = (
        f"【问题】{question}\n\n"
        f"【模组原文】\n{context or '（无命中）'}\n\n"
        f"【既有记忆】\n{chr(10).join(memories) if memories else '（无命中）'}"
    )
    fact = await _ask(llm, tier, "scene.quick_lookup", body)
    if not fact:
        raise SceneError("档案官未产出事实切片")
    return fact
