# -*- coding: utf-8 -*-
"""
@File     :   scene.py
@Desc     :   档案官（Archivist）场景服务：首次建档 / 重返核验 / 单步快查 三条互不干扰的路径
@Note     :   红线：本模块不开工具闭环（快查为单次抽取）；active_scene_key 与 base_note/clues 是
             程序权威软状态与客观资料，绝不进 state_diff——只有 revealed_clues 增量走第四分区；
             建档失败一律抛 SceneError（不写半截手记、不切指针，可干净重试）；
             重返核验先做定向检索，检索为空即判现状维持 → 零 LLM 快路径
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, List, Optional

from ..core.config import get_settings
from ..core.exceptions import SceneError
from ..core.log import get_logger
from ..core.prompts import get_prompt
from ..retrieval import search_module_async
from ..tools.scene import SceneMatch, match_scene, normalize_scene_name
from ..webui.trace_engine import get_trace_bus, make_archivist_progress_event

logger = get_logger(__name__)

DEFAULT_TIER = "smart"
# 定向检索红线：Query 必须聚焦变故语义，只捞分支触发句，不得重读整章
_CHANGE_QUERY_SUFFIX = "变故 触发 之后 再次 变化 死亡 破坏"
# 旧手记喂给核验时的截断长度（核验是轻量判断，不需要整篇底稿）
_NOTE_EXCERPT = 800
_DELTA_EXCERPT = 400


@dataclass
class SceneSwitchResult:
    """一次 switch_scene 的产出：入口快照 + 是否建档 + 是否发生变故。"""

    scene_key: str
    scene_name: str
    arrival_snapshot: str
    needs_update: bool = False
    created: bool = False
    candidates: List[str] = field(default_factory=list)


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


def _parse_json(text: str) -> dict:
    """抽取模型输出里的 JSON 对象（容忍 ``` 包裹与前后缀说明）；不合法即抛 SceneError。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw[:4].lower() == "json":
            raw = raw[4:].strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start : end + 1]
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as e:
        raise SceneError(f"档案官输出不是合法 JSON：{e}") from None
    if not isinstance(data, dict):
        raise SceneError("档案官输出不是 JSON 对象")
    return data


def _clean_clues(raw: Any) -> List[dict]:
    """归一化模型产出的线索数组：只留有 id 的项，补齐 gate/truth/retired 字段。"""
    out: List[dict] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        clue_id = str(item.get("id") or "").strip()
        if not clue_id:
            continue
        out.append(
            {
                "id": clue_id,
                "gate": str(item.get("gate") or "").strip(),
                "truth": str(item.get("truth") or "").strip(),
                "retired": bool(item.get("retired", False)),
            }
        )
    return out


def merge_clues(old: List[dict], new: List[dict]) -> List[dict]:
    """线索保留合并：既有 clue_id 一律不删，只接受新增 id 与字段更新（设计稿第十节）。

    删除须显式 retired: true；模型漏填的空 gate/truth 不覆盖既有值（防重审把门禁抹白）。
    """
    merged = [dict(c) for c in (old or []) if isinstance(c, dict) and c.get("id")]
    by_id = {c["id"]: c for c in merged}
    for item in new or []:
        clue_id = str(item.get("id") or "").strip()
        if not clue_id:
            continue
        incoming = {
            "id": clue_id,
            "gate": str(item.get("gate") or "").strip(),
            "truth": str(item.get("truth") or "").strip(),
            "retired": bool(item.get("retired", False)),
        }
        current = by_id.get(clue_id)
        if current is None:
            merged.append(incoming)
            by_id[clue_id] = incoming
            continue
        if incoming["gate"]:
            current["gate"] = incoming["gate"]
        if incoming["truth"]:
            current["truth"] = incoming["truth"]
        if incoming["retired"]:
            current["retired"] = True  # 状态：退役标记只增不减，避免误复活
    return merged


def _next_scene_key(storage, world_id: str) -> str:
    """程序生成 scene_key：递增编号且永久稳定（改名只改 scene_name，key 绝不跟着变）。"""
    used = {n["scene_key"] for n in storage.list_scene_notes(world_id)}
    index = 1
    while f"scene_{index:04d}" in used:
        index += 1
    return f"scene_{index:04d}"


def _mentions(hit, name: str) -> bool:
    """命中片段（标题或正文）是否真的提到该场景名（规范化后子串包含）。

    用于卡住"只靠泛词重叠就建手记"的路径——拿无关段落当该场景的证据，
    等于逼着模型拿不相干的原文写场景手记。
    """
    needle = normalize_scene_name(name)
    if not needle:
        return True
    text = f"{hit.section.title or ''}\n{hit.section.content or ''}"
    return needle in normalize_scene_name(text)


async def _retrieve(
    world_id: str, module_name: str, query: str, top_k: int = 3, require_name: str = ""
) -> str:
    """模组定向检索：章节命中 + 全文兜底（后者由检索层自身的空划界兑底保证）。

    require_name 非空时只保留"确实提到该场景"的片段；因为还要先过滤再取，
    此处把 top_k 放宽到至少 5，避免目标场景落在原始 top_k 之外被误判为查空。
    """
    hits = await search_module_async(
        query, module_name or None, world_id=world_id,
        top_k=max(top_k, 5) if require_name else top_k,
    )
    if require_name:
        hits = [h for h in hits if _mentions(h, require_name)]
    return "\n\n".join(
        f"【{h.section.title or '原文'}】\n{h.section.content}" for h in hits
    )


async def _publish(stage: str, message: str, world_id: str, turn_num: int) -> None:
    """发一条档案官中间态事件：让首次建档的 30~90s 等待对玩家可见。"""
    await get_trace_bus().publish(
        make_archivist_progress_event(stage, message, world_id=world_id, turn_num=turn_num)
    )


async def _ask(llm, tier: Optional[str], system_key: str, body: str) -> str:
    """单次 LLM 抽取（无工具闭环）；失败抛 SceneError，不返回半成品。"""
    messages = [
        {"role": "system", "content": get_prompt(system_key)},
        {"role": "user", "content": body},
    ]
    result = await llm(_tier(tier), messages, temperature=_temperature())
    if not result.is_ok:
        raise SceneError(f"档案官调用失败：{result.error or '未知错误'}")
    return (result.text or "").strip()


# ====================================================================
# 三条路径
# ====================================================================


async def orchestrate_scene(
    storage,
    llm,
    tier: Optional[str],
    world_id: str,
    target_scene: str,
    *,
    module_name: str = "",
    turn_num: int = 0,
) -> SceneSwitchResult:
    """switch_scene 的服务入口：未建档则建档，已建档则轻量核验（二值 needs_update）。"""
    target = (target_scene or "").strip()
    if not target:
        raise SceneError("target_scene 不能为空")
    match: SceneMatch = match_scene(storage.list_scene_notes(world_id), target)
    if match.ambiguous:
        raise SceneError(
            f"场景名存在歧义：{target}（候选：{'、'.join(match.candidates)}），请用更明确的说法重新指定"
        )
    if match.scene_key:
        return await _revisit(
            storage, llm, tier, world_id, match.scene_key, module_name, turn_num
        )
    return await _build(storage, llm, tier, world_id, target, module_name, turn_num)


async def _build(
    storage, llm, tier, world_id: str, target: str, module_name: str, turn_num: int
) -> SceneSwitchResult:
    """首次建档：定向检索模组 → 生成底稿/门禁/入口快照 → 落库并切换活跃场景。"""
    # 状态：检索前先发中间态——首次对无缓存模组检索会先付一次划界调用，那段等待也要可见
    await _publish(
        "build", f"档案官正在检索模组，整理「{target}」的场景手记…", world_id, turn_num
    )
    context = await _retrieve(
        world_id, module_name, f"{target} 场景 描写 环境 陈设 入口 外观",
        top_k=3, require_name=target,
    )
    if not context:
        raise SceneError(f"模组中未找到场景「{target}」的相关内容（检索为空）")
    body = f"{get_prompt('scene.orchestrate')}\n\n【场景名】{target}\n\n【模组原文】\n{context}"
    data = _parse_json(await _ask(llm, tier, "scene.system", body))

    base_note = str(data.get("base_note") or "").strip()
    snapshot = str(data.get("arrival_snapshot") or "").strip()
    scene_name = str(data.get("scene_name") or target).strip() or target
    if not base_note or not snapshot:
        # 状态：空底稿/空快照拒绝落库——写进去只会让后续回合丢掉环境约束
        raise SceneError("档案官产出为空（base_note / arrival_snapshot 缺失），已拒绝落库")

    scene_key = _next_scene_key(storage, world_id)
    storage.upsert_scene_note(
        world_id,
        scene_key,
        scene_name=scene_name,
        base_note=base_note,
        clues=merge_clues([], _clean_clues(data.get("clues"))),
        arrival_snapshot=snapshot,
        updated_at_turn=int(turn_num),
    )
    storage.set_active_scene_key(world_id, scene_key)
    logger.info(
        "场景建档 world=%s key=%s name=%s", world_id, scene_key, scene_name
    )
    return SceneSwitchResult(
        scene_key=scene_key,
        scene_name=scene_name,
        arrival_snapshot=snapshot,
        needs_update=False,
        created=True,
    )


async def _is_unscoped(module_name: str) -> bool:
    """模组是否没有章节结构（划界 <=1 节 = 全文兑底）。

    全文兑底时定向检索实际返回整篇原文，变故锚点对该场景**没有作用域**：
    实测这种模组上核验误报率约 27%（模组满篇都是死亡与变故，模型被问就倾向判 true），
    故 _revisit 直接短路为现状维持（零 LLM）。探测失败时按"有结构"处理，
    不因探测失败而悄悄改变核验语义。
    """
    if not module_name:
        return False
    try:
        from ..retrieval import build_index_async

        index = await build_index_async(module_name)
        return len(index.sections or []) <= 1
    except Exception as e:  # noqa: BLE001
        logger.warning("模组章节数探测失败，按有结构处理: %s: %s", type(e).__name__, e)
        return False


async def _revisit(
    storage, llm, tier, world_id: str, scene_key: str, module_name: str, turn_num: int
) -> SceneSwitchResult:
    """重返核验：先定向检索变故锚点；检索为空即现状维持（零 LLM），命中才请模型判定。"""
    note = storage.get_scene_note(world_id, scene_key)
    if note is None:
        raise SceneError(f"场景手记不存在：{scene_key}")
    scene_name = note["scene_name"] or scene_key

    if await _is_unscoped(module_name):
        # 状态：无章节结构 —— 锚点无作用域，不猜（零 LLM、零检索），直接现状维持
        storage.set_active_scene_key(world_id, scene_key)
        logger.info(
            "重返核验：模组无章节结构（全文兑底），按现状维持处理（零 LLM）world=%s key=%s",
            world_id, scene_key,
        )
        return SceneSwitchResult(
            scene_key=scene_key,
            scene_name=scene_name,
            arrival_snapshot=note["arrival_snapshot"],
            needs_update=False,
            created=False,
        )

    await _publish(
        "precheck", f"档案官正在核验「{scene_name}」是否有阶段变故…", world_id, turn_num
    )
    anchor = await _retrieve(
        world_id, module_name, f"{scene_name} {_CHANGE_QUERY_SUFFIX}",
        top_k=2, require_name=scene_name,
    )
    if not anchor:
        storage.set_active_scene_key(world_id, scene_key)
        logger.info("重返核验现状维持（零 LLM）world=%s key=%s", world_id, scene_key)
        return SceneSwitchResult(
            scene_key=scene_key,
            scene_name=scene_name,
            arrival_snapshot=note["arrival_snapshot"],
            needs_update=False,
            created=False,
        )

    delta = (storage.get_world(world_id) or {}).get("global_recap") or "（暂无）"
    body = (
        f"{get_prompt('scene.precheck')}\n\n"
        f"【场景名】{scene_name}\n\n"
        f"【旧手记底稿】\n{note['base_note'][:_NOTE_EXCERPT]}\n\n"
        f"【既有线索门禁】\n{json.dumps(note['clues'], ensure_ascii=False)}\n\n"
        f"【已解锁线索】\n{json.dumps(note['revealed_clues'], ensure_ascii=False)}\n\n"
        f"【离场期间前情提要】\n{delta[:_DELTA_EXCERPT]}\n\n"
        f"【模组变故锚点】\n{anchor}"
    )
    data = _parse_json(await _ask(llm, tier, "scene.system", body))
    if not data.get("needs_update"):
        storage.set_active_scene_key(world_id, scene_key)
        logger.info("重返核验现状维持（模型判定）world=%s key=%s", world_id, scene_key)
        return SceneSwitchResult(
            scene_key=scene_key,
            scene_name=scene_name,
            arrival_snapshot=note["arrival_snapshot"],
            needs_update=False,
            created=False,
        )

    base_note = str(data.get("base_note") or "").strip()
    snapshot = str(data.get("arrival_snapshot") or "").strip()
    if not base_note or not snapshot:
        raise SceneError("重返核验判定需更新，但未产出修订后的底稿 / 入口快照，已拒绝落库")
    storage.upsert_scene_note(
        world_id,
        scene_key,
        scene_name=scene_name,
        base_note=base_note,
        clues=merge_clues(note["clues"], _clean_clues(data.get("clues"))),
        arrival_snapshot=snapshot,
        updated_at_turn=int(turn_num),
    )  # revealed_clues 不传 → 既有解锁记录原样保留
    storage.set_active_scene_key(world_id, scene_key)
    logger.info("重返核验状态突变 world=%s key=%s", world_id, scene_key)
    return SceneSwitchResult(
        scene_key=scene_key,
        scene_name=scene_name,
        arrival_snapshot=snapshot,
        needs_update=True,
        created=False,
    )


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
    await _publish("lookup", f"档案官正在速查：{question}", world_id, turn_num)
    body = (
        f"{get_prompt('scene.quick_lookup')}\n\n"
        f"【问题】{question}\n\n"
        f"【模组原文】\n{context or '（无命中）'}\n\n"
        f"【既有记忆】\n{chr(10).join(memories) if memories else '（无命中）'}"
    )
    fact = await _ask(llm, tier, "scene.system", body)
    if not fact:
        raise SceneError("档案官未产出事实切片")
    return fact
