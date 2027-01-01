# -*- coding: utf-8 -*-
"""
@File     :   loop.py
@Desc     :   主 Agent 工具调度闭环：ToolRunner 注册分发 + run_tool_loop Function Calling 循环
@Note     :   run_tool_loop 把 tools 传给 LLM，模型返回 tool_calls 则逐个执行并回填 tool 消息，
             直到模型不再调用工具（收敛）或达到 max_iterations 触顶；调用方用 final.text
             取决策/叙事输出；world_id / turn_num 由调用方注入，模型不可见；
             state_diff 由 ToolRunner 从工具结果中抽出收集，供协调器合并提交/回档
"""

from __future__ import annotations

import inspect
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.core.log import get_logger
from src.core.prompts import get_prompt
from src.llm import LLMResult
from src.storage.diff import apply_diffs_to_entity, empty_diff, record_tag_change
from src.webui.trace_engine import (
    get_trace_bus,
    make_converge_event,
    make_llm_request_event,
    make_llm_response_event,
    make_storylets_opened_event,
    make_tool_call_event,
    make_tool_result_event,
)

logger = get_logger(__name__)


def _brief(value: Any, limit: int = 60) -> str:
    """把任意值折叠成单行短摘要（去空白 + 截断），避免长参数/叙事刷屏日志。"""
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _brief_args(arguments: Optional[dict], limit: int = 60) -> str:
    """工具参数摘要：逐键截断合并；空参数返回占位。"""
    if not arguments:
        return "(无参数)"
    return " ".join(f"{k}={_brief(v, limit)}" for k, v in arguments.items())


# 工具执行函数签名：接收模型参数 + 注入参数，返回可 JSON 序列化的 dict
ToolFunc = Callable[..., Dict[str, Any]]

# 检索类工具：信息获取型调用，反复执行易陷入"永远查不够"的循环
# query_archivist 计入收敛计数，防反复检索不交卷触顶；
# open_storylet / read_rule_skill 为明确目标直读，不纳入漫无目的检索计数
_SEARCH_TOOLS = frozenset({
    "search_module", "query_memory", "search_rule", "query_archivist",
    "list_storylets",
})

# 检索累计次数达到该阈值后，向消息流注入收敛提示，工程侧强制引导模型交卷
CONVERGE_HINT_AFTER = 4

# 收敛提示（工程侧强制引导模型交卷）；正文外置 prompts.yaml（director.converge_hint），
# import 时解析一次供导出/测试引用，运行时 _append_converge_hint 动态读取支持热重载
_CONVERGE_HINT = get_prompt("director.converge_hint")


# ====================================================================
# ToolRunner — 工具注册表与分发器
# ====================================================================


class ToolRunner:
    """工具注册表：name -> 执行函数。执行时注入运行时参数并收集 state_diff。

    execute 返回给模型可见的结果；工具返回中若含 state_diff 键则抽出
    存入 collected_diffs（不回填模型），供协调器合并提交。
    """

    def __init__(self) -> None:
        self._funcs: Dict[str, ToolFunc] = {}
        # 本轮已执行工具产出的 state_diff 列表（顺序与执行一致）
        self.collected_diffs: List[dict] = []
        # 本轮已执行检定的程序权威结果（掷骰值/成功等级等），供 Narrator 演播
        self.collected_checks: List[dict] = []
        # 本轮 start_combat 建立的战况记录态，供 Director 生成战斗开场公告与落库
        self.battlefield: Optional[dict] = None
        # 本轮挂起中的 NPC 攻击（combat_resolve suspend），供恢复轮沿用攻击参数
        self.pending_attack: Optional[dict] = None
        # 轮初从战况便签预置的待响应攻击（玩家本轮声明防御时复用）
        self.initial_pending_attack: Optional[dict] = None
        # 是否已消费挂起攻击（本轮完成恢复结算）
        self.pending_attack_consumed: bool = False
        # 本轮 start_combat 补注册的新实体 ID（随 context_data 落库供回档删除）
        self.created_entity_ids: List[str] = []
        # 本轮是否调用过 combat_resolve（供战斗演播判定）
        self.combat_resolved: bool = False
        # 本轮已完成主动行动（strike/maneuver）的实体 ID，供轮次进度记录
        self.acted_in_turn: List[str] = []
        # 战斗结算的行动者白名单（已退役，保留字段兼容旧引用）
        self.actor_pool: Optional[set] = None
        # 本轮主 Agent 实际翻开的有效 Storylet 卡片（按 ID 去重），供回合后局部结算
        self.opened_storylets: List[Dict[str, Any]] = []

    def register(self, name: str, fn: ToolFunc) -> None:
        """注册工具：fn 接收 (模型参数..., **inject)，返回 dict。"""
        self._funcs[name] = fn

    def names(self) -> List[str]:
        """已注册工具名（排序），供日志与校验。"""
        return sorted(self._funcs)

    def reset_diffs(self) -> None:
        """清空本轮收集的 state_diff（新一轮决策前调用）。"""
        self.collected_diffs.clear()

    def reset_checks(self) -> None:
        """清空本轮收集的检定结果（新一轮决策前调用）。"""
        self.collected_checks.clear()

    def reset_battlefield(self) -> None:
        """清空本轮记录的战场切片（新一轮决策前调用）。"""
        self.battlefield = None

    def reset_pending_attack(self) -> None:
        """清空本轮记录的挂起攻击（新一轮决策前调用）。"""
        self.pending_attack = None

    def reset_combat_state(self) -> None:
        """一键重置本轮全部冲突记录（新回合决策前调用）。"""
        self.battlefield = None
        self.pending_attack = None
        self.initial_pending_attack = None
        self.pending_attack_consumed = False
        self.created_entity_ids = []
        self.combat_resolved = False
        self.acted_in_turn = []

    def reset_opened_storylets(self) -> None:
        """清空本轮翻开的 Storylet 卡片记录（新一轮决策前调用）。"""
        self.opened_storylets.clear()

    async def execute(self, name: str, arguments: dict, **inject) -> dict:
        """执行指定工具并返回可见结果；未知工具/执行异常返回错误镜像而非抛出。

        inject 为运行时注入参数（world_id / turn_num），与模型参数合并后传给 fn；
        模型填写的同名参数会被注入值覆盖，从根上防止越权填世界。
        """
        fn = self._funcs.get(name)
        if fn is None:
            return {"ok": False, "error": f"未知工具: {name}"}
        # 状态：agent 仅用于 trace 事件归属，先于 merged.update 弹出，避免注入工具参数
        agent = str(inject.pop("agent", "") or "")
        merged: dict = dict(arguments or {})
        merged.update(inject)
        # 状态：world_id / turn_num 提前取出，供 per-world trace 与 TraceBus 使用
        w_id = str(inject.get("world_id", ""))
        t_num = int(inject.get("turn_num", 0))
        # 状态：每调一个工具即打日志（工具名 + 参数摘要），便于 CLI/文件侧调试闭环
        logger.info("工具调用 name=%s %s", name, _brief_args(arguments))
        # 状态：发布 tool_call 事件到 TraceBus（含完整参数，供 WebUI SSE 实时消费）
        bus = get_trace_bus()
        await bus.publish(make_tool_call_event(
            name, arguments, world_id=w_id, turn_num=t_num, agent=agent,
        ))
        try:
            result = fn(**merged)
            if inspect.isawaitable(result):  # 状态：异步工具 await
                result = await result
        except Exception as e:  # noqa: BLE001  单工具失败不阻断闭环，回填错误镜像让模型自纠
            logger.warning(f"工具执行失败 name={name}: {e}")
            await bus.publish(make_tool_result_event(
                name, {"ok": False, "error": str(e)},
                world_id=w_id, turn_num=t_num, agent=agent,
            ))
            return {"ok": False, "error": str(e)}
        if not isinstance(result, dict):
            result = {"ok": True, "result": result}
        # 状态：私有追加检定键先于 Trace 发布弹出，不泄露给 TraceBus 或模型
        extra_checks = result.pop("_runner_extra_checks", None)
        # 状态：发布 tool_result 事件到 TraceBus
        await bus.publish(make_tool_result_event(
            name, result, world_id=w_id, turn_num=t_num, agent=agent,
        ))
        # 状态：抽出 state_diff，落库/回档数据不进模型上下文
        diff = result.pop("state_diff", None)
        if diff:
            self.collected_diffs.append(diff)
        # 状态：额外保留检定结果权威副本（仍回填模型用于写手记，但 Narrator
        # 以本副本为准，杜绝模型改写/遗漏骰值与成功等级）；暗骰不进权威区；
        # 主检定在前，追加检定在后
        check = result.get("check")
        if check and not check.get("secret"):
            self.collected_checks.append(check)
        for extra in extra_checks or []:
            if extra and not extra.get("secret"):
                self.collected_checks.append(extra)
        logger.debug(
            "工具返回 name=%s ok=%s diff=%s check=%s",
            name, result.get("ok"), bool(diff), bool(check),
        )
        return result


# ====================================================================
# 默认工具实现（挂接原子工具门面）
# ====================================================================


async def _run_search_tool(**kwargs: Any) -> dict:
    """search_module 工具实现：按 world_id 解析绑定模组，返回原文命中切片。

    async 版本——运行中事件循环内首次划界走 search_module_async，
    避免 delineate_sync 的 asyncio.run 冲突；主 Agent 与开场 Agent 共用。
    """
    from src.retrieval import search_module_async as _search_module

    hits = await _search_module(
        kwargs.get("query") or "",
        world_id=kwargs["world_id"],
        top_k=int(kwargs.get("top_k") or 2),
    )
    return {
        "ok": True,
        "hits": [
            {
                "title": h.section.title,
                "source_location": h.section.source_location,
                "content": h.section.content,
                "score": h.score,
            }
            for h in hits
        ],
    }


def _run_pc_background_tool(storage, **kwargs: Any) -> dict:
    """get_pc_background 工具实现：按需查 PC 入模组前背景（只读，无 state_diff）。

    storage 为存储门面（唯一外部依赖），主 Agent 与开场 Agent 共用。
    """
    from src.tools.get_pc_background import get_pc_background as _bg

    result = _bg(storage, kwargs)
    return {
        "ok": result["ok"],
        "backgrounds": result["backgrounds"],
        "summary": result["summary_for_agent"],
    }


async def _run_search_rule_tool(**kwargs: Any) -> dict:
    """search_rule 工具实现：固定检索 data/rules 规则库，返回未加工的规则原文切片。

    纯只读工具——不返回 state_diff、不写 SQLite、不依赖 world_id，
    仅把检索到的规则段落打包为 tool_response 送回主 Agent 循环。
    """
    from src.retrieval import search_rule_async as _search_rule

    hits = await _search_rule(
        kwargs.get("query") or "",
        top_k=int(kwargs.get("top_k") or 3),
    )
    return {
        "ok": True,
        "hits": [
            {
                "source": h.section.source_location,
                "title": h.section.title,
                "content": h.section.content,
                "score": h.score,
            }
            for h in hits
        ],
    }


def _storylet_card_payload(card: Dict[str, Any], *, with_content: bool = False) -> dict:
    """把存储行的 Storylet 归一为工具返回卡片：when 字段对齐模型契约。"""
    payload = {
        "id": str(card.get("id") or ""),
        "scope": str(card.get("scope") or "全局"),
        "title": str(card.get("title") or ""),
        "when": str(card.get("when_cond") or card.get("when") or ""),
        "repeatable": bool(card.get("repeatable")),
    }
    if with_content:
        payload["content"] = str(card.get("content") or "")
    return payload


def _normalize_storylet_ids(raw: Any, limit: int = 5) -> List[str]:
    """去重并截断切片 ID 列表：容忍单字符串输入，最多保留 limit 个。"""
    if raw is None:
        items: List[Any] = []
    elif isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = [raw]
    ordered: List[str] = []
    seen: set = set()
    for item in items:
        sid = str(item or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        ordered.append(sid)
        if len(ordered) >= limit:
            break
    return ordered


def _run_list_storylets(storage, **kwargs: Any) -> dict:
    """list_storylets 工具实现：本地检索活跃切片目录，仅返回元数据不含正文。"""
    world_id = str(kwargs.get("world_id") or "")
    scope = str(kwargs.get("scope") or "").strip() or None
    query = str(kwargs.get("query") or "").strip() or None
    cards = storage.search_storylets(
        world_id, scope=scope, query=query, status="active", limit=30
    )
    items = [_storylet_card_payload(card) for card in cards]
    return {"ok": True, "count": len(items), "cards": items}


async def _run_open_storylet(storage, runner, **kwargs: Any) -> dict:
    """open_storylet 工具实现：按 ID 翻开活跃切片正文并记录本轮实际翻开卡片。"""
    world_id = str(kwargs.get("world_id") or "")
    turn_num = int(kwargs.get("turn_num") or 0)
    ids = _normalize_storylet_ids(kwargs.get("ids"))
    if not ids:
        return {
            "ok": False,
            "error": "ids 不能为空，请提供 1~5 个切片 ID",
            "cards": [],
            "missing_ids": [],
        }
    found = storage.get_storylets_by_ids(world_id, ids)
    active_by_id = {
        str(card.get("id")): card
        for card in found
        if card.get("status") == "active"
    }
    missing = [sid for sid in ids if sid not in active_by_id]
    opened = [active_by_id[sid] for sid in ids if sid in active_by_id]
    # 状态：只登记本轮实际翻开的有效卡片，按 ID 去重供回合后局部结算
    recorded_ids = {
        str(card.get("id"))
        for card in runner.opened_storylets
        if isinstance(card, dict) and card.get("id")
    }
    for card in opened:
        cid = str(card.get("id") or "")
        if cid and cid not in recorded_ids:
            runner.opened_storylets.append(card)
            recorded_ids.add(cid)
    await get_trace_bus().publish(
        make_storylets_opened_event(
            [str(card.get("id") or "") for card in opened],
            world_id=world_id,
            turn_num=turn_num,
        )
    )
    return {
        "ok": True,
        "cards": [_storylet_card_payload(card, with_content=True) for card in opened],
        "missing_ids": missing,
    }


def _run_read_rule_skill(**kwargs: Any) -> dict:
    """read_rule_skill 工具实现：从本地规则技能包读取指定卡全文。"""
    from src.rules import skill_loader

    skill_id = str(kwargs.get("skill_id") or "").strip()
    data = skill_loader.read_rule_skill(skill_id)
    if data is None:
        available = [item["id"] for item in skill_loader.list_rule_skills()]
        return {
            "ok": False,
            "error": f"未知规则技能: {skill_id or '(空)'}",
            "available_ids": available,
        }
    return {
        "ok": True,
        "id": data["id"],
        "title": data["title"],
        "when": data["when"],
        "content": data["content"],
    }


_NEW_ENTITY_INT_FIELDS = (
    ("fight_skill", "格斗"),
    ("shoot_skill", "射击"),
    ("dodge", "闪避"),
    ("con", "CON"),
    ("armor", "ARMOR"),
    ("build", "BUILD"),
    ("mov", "MOV"),
)


def _run_start_combat(storage, view, runner, **kwargs: Any) -> dict:
    """start_combat 工具实现：补注册未登记怪物 → 构造战况记录态 → 回填切片与标记 diff。

    participant_ids 为参战实体 ID（须已注册）；new_entities 用于把未登记怪物补注册
    为 NPC 实体（可选 con/armor/build/db/dodge/mov/weapon 面板写入属性表与首件持械）。
    战况记录态写入 runner.battlefield 由 Director 同事务落库，不在此绕过事务写 world_state。
    """
    from src.agent.combat import (
        BATTLE_TAG,
        build_combat_runtime,
        render_combat_order,
    )

    world_id = kwargs.get("world_id")
    participant_ids = [
        str(p).strip()
        for p in (kwargs.get("participant_ids") or [])
        if str(p).strip()
    ]
    if not participant_ids:
        return {"ok": False, "error": "participant_ids 不能为空，请列出全部参战者实体 ID"}
    specs = {
        str(s.get("entity_id")).strip(): s
        for s in (kwargs.get("new_entities") or [])
        if isinstance(s, dict) and s.get("entity_id")
    }
    existing = {e["id"] for e in storage.get_entities(world_id)}
    registered: List[str] = []
    for eid in participant_ids:
        if eid in existing:
            continue
        spec = specs.get(eid)
        if spec is None:
            return {
                "ok": False,
                "error": f"参战者未注册且未提供面板: {eid}；请在 new_entities 中提供其 entity_id/name/hp/dex",
            }
        hp = int(spec.get("hp") or 1)
        attrs: Dict[str, Any] = {"DEX": int(spec.get("dex") or 0)}
        for field, key in _NEW_ENTITY_INT_FIELDS:
            value = spec.get(field)
            if value is None or value == "":
                continue
            try:
                attrs[key] = int(value)
            except (TypeError, ValueError):
                pass
        db_value = str(spec.get("db") or "").strip()
        if db_value:
            attrs["DB"] = db_value
        weapon = str(spec.get("weapon") or "").strip()
        storage.create_entity(
            world_id, eid, "NPC", str(spec.get("name") or eid),
            hp=hp, hp_max=hp,
            attributes_and_skills=attrs,
            inventory=[{"name": weapon}] if weapon else None,
        )
        existing.add(eid)
        registered.append(eid)
        if eid not in runner.created_entity_ids:
            runner.created_entity_ids.append(eid)
    ranged = bool(kwargs.get("ranged"))
    ready = [
        str(x).strip()
        for x in (kwargs.get("ready_gun_ids") or [])
        if str(x).strip()
    ]
    cc = build_combat_runtime(
        view, world_id, participant_ids, ranged=ranged, ready_gun_ids=ready
    )
    # 状态：战况记录态由 Director 统一同事务落库，避免绕过事务写 world_state
    runner.battlefield = cc
    diff = empty_diff()
    for eid in participant_ids:
        entity = view.get_entity(world_id, eid)
        if entity is None:
            continue
        if BATTLE_TAG not in (entity.get("tags") or []):
            record_tag_change(diff, eid, BATTLE_TAG, removed=False)
    return {
        "ok": True,
        "in_combat": True,
        "round_num": cc.get("round_num"),
        "turn_order": cc.get("turn_order"),
        "registered_entities": registered,
        "order_summary": render_combat_order(storage, world_id, cc),
        "state_diff": diff,
        "note": "战斗轮已建立：本轮可继续调用 combat_resolve 结算攻防，或按战况裁决后 present_directive 交卷（写明先攻顺序与当前战况）。",
    }


# ====================================================================
# 档案官单步速查工具
# ====================================================================


async def _run_query_archivist(
    storage,
    memory: Optional[Any] = None,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
    **kwargs: Any,
) -> dict:
    """query_archivist 工具实现：单步速查切片目录未覆盖的冷门事实（无嵌套工具闭环）。"""
    if llm is None:
        return {"ok": False, "error": "query_archivist 未配置 LLM（单步抽取需要模型）"}
    from src.agent.scene import quick_lookup

    world = storage.get_world(kwargs["world_id"]) or {}
    fact = await quick_lookup(
        storage,
        llm,
        tier,
        kwargs["world_id"],
        kwargs.get("query") or "",
        module_name=world.get("module_name") or "",
        memory=memory,
        turn_num=int(kwargs.get("turn_num") or 0),
    )
    return {"ok": True, "fact": fact}


class _OverlayStorage:
    """同回合只读叠加代理：读实体时叠加未提交 diff，写操作透明委派底层 storage。"""

    def __init__(self, storage, runner: "ToolRunner") -> None:
        self._storage = storage
        self._runner = runner

    def get_entity(self, world_id: str, entity_id: str) -> Optional[dict]:
        """读取底层实体后叠加本轮已收集但未提交的 diff，不提前写库。"""
        entity = self._storage.get_entity(world_id, entity_id)
        if entity is None:
            return None
        if not self._runner.collected_diffs:
            return entity
        return apply_diffs_to_entity(entity, self._runner.collected_diffs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._storage, name)


def build_default_runner(
    storage,
    memory: Optional[Any] = None,
    rng: Optional[object] = None,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
) -> ToolRunner:
    """构造注册主 Agent 工具的 ToolRunner。

    storage: Storage 门面；memory: Memory 门面（query_memory 用，可为 None）；
    rng: 测试注入的确定骰序（透传给 check_and_update_stats）；
    llm / tier: query_archivist 单步速查所需模型与档位，由 Director 透传；
    缺省 None 时该工具回可读错误镜像。
    除 search_module/query_memory/search_rule/query_archivist 外均为纯计算不写库，
    state_diff 收集在 runner.collected_diffs；search_rule 为纯只读零副作用。
    search_module 仍注册但不在主 Agent schema 内（见 schemas._MAIN_AGENT_EXCLUDED）——
    它只服务开场 Agent 与既有检索回归用例，Director 侧改由模组情境目录与 query_archivist 承担。
    """
    from src.tools.check_and_update_stats import check_and_update_stats as _stats
    from src.tools.manage_tags import manage_tags as _tags

    runner = ToolRunner()
    # 状态：同回合只读叠加视图，连续工具调用可读到前序未提交变更
    view = _OverlayStorage(storage, runner)

    async def _run_query_memory(**kwargs: Any) -> dict:
        """query_memory：多变体语义召回，返回记忆命中文本。"""
        if memory is None:
            return {"ok": False, "error": "query_memory 未配置记忆后端"}
        hits = await memory.query_memory(kwargs.get("queries") or [], kwargs["world_id"])
        return {
            "ok": True,
            "hits": [
                {
                    "text": h.text,
                    "turn_num": h.turn_num,
                    "location": h.location,
                    "score": h.score,
                }
                for h in hits
            ],
        }

    def _run_stats(**kwargs: Any) -> dict:
        """check_and_update_stats：三段式检定/数值/背包，回填摘要，diff 由 runner 抽走。"""
        result = _stats(view, kwargs, rng=rng)
        check = result["check"]
        if check is not None:
            # 状态：检定结果补上实体标识，Narrator 可区分"谁的检定"
            check = {**check, "entity_id": kwargs.get("entity_id")}
        # 状态：疯狂链路追加检定（智力/总结发作/级联抽取）交 ToolRunner 在主 check
        # 之后入队，暗骰过滤统一由 ToolRunner 按暗骰规则处理
        extra_checks = [
            {**extra, "entity_id": kwargs.get("entity_id")}
            for extra in (result.get("extra_checks") or [])
        ]
        return {
            "ok": result["ok"],
            "summary": result["summary_for_agent"],
            "check": check,
            "stats_changed": result["stats_changed"],
            "inventory_changed": result["inventory_changed"],
            "insanity": result["insanity"],
            "suggested_tags": result["suggested_tags"],
            "rule_hints": result["rule_hints"],
            "wound_cascade": result.get("wound_cascade"),
            "treatment_result": result.get("treatment_result"),
            "state_diff": result["state_diff"],
            "_runner_extra_checks": extra_checks or None,
        }

    def _run_opposed_check(**kwargs: Any) -> dict:
        """opposed_check：对抗检定，主检定由 ToolRunner 按暗骰规则收集，避免重复入账。"""
        from src.tools.opposed_check import opposed_check_tool as _opposed

        result = _opposed(view, kwargs, rng=rng)
        # 状态：守方检定块交 ToolRunner 在主 check 之后按暗骰规则入队
        return {
            "ok": result["ok"],
            "summary": result["summary_for_agent"],
            "check": result["check"],
            "extra_checks": result["extra_checks"],
            "outcome": result["outcome"],
            "state_diff": result["state_diff"],
            "_runner_extra_checks": result.get("extra_checks") or None,
        }

    def _run_tags(**kwargs: Any) -> dict:
        """manage_tags：增删动态状态标签，回填摘要，diff 由 runner 抽走。"""
        result = _tags(view, kwargs)
        return {
            "ok": result["ok"],
            "summary": result["summary_for_agent"],
            "tags_changed": result["tags_changed"],
            "state_diff": result["state_diff"],
        }

    pending_strike_keys = (
        "attacker_id", "target_id", "attack_skill", "damage_expression",
        "damage_bonus", "target_armor", "difficulty", "bonus_penalty_dice",
        "attack_kind", "damage_type", "malfunction", "shots", "surprise",
        "outnumbered", "defense_bonus_penalty_dice",
    )

    def _run_combat_resolve(**kwargs: Any) -> dict:
        """combat_resolve：挂起攻击参数自动补齐与消费，主检定/额外检定交 ToolRunner 收集。"""
        from src.tools.combat_resolve import combat_resolve as _resolve

        payload = dict(kwargs)
        action = str(payload.get("action") or "").strip().lower()
        used_pending = False
        if action == "strike":
            pending = runner.pending_attack
            if pending is None and not runner.pending_attack_consumed:
                pending = runner.initial_pending_attack
            if pending:
                attacker_ok = (
                    not payload.get("attacker_id")
                    or str(payload.get("attacker_id")) == str(pending.get("attacker_id"))
                )
                target_ok = (
                    not payload.get("target_id")
                    or str(payload.get("target_id")) == str(pending.get("target_id"))
                )
                if attacker_ok and target_ok:
                    # 状态：调用方显式改写了不同于挂起原值的伤害公式时，不再叠回旧 damage_bonus
                    raw_expr = str(payload.get("damage_expression") or "").strip()
                    pending_expr = str(pending.get("damage_expression") or "").strip()
                    expr_overridden = (
                        bool(raw_expr) and raw_expr.upper() != pending_expr.upper()
                    )
                    for key in pending_strike_keys:
                        if key == "damage_bonus" and expr_overridden:
                            continue
                        if payload.get(key) is None or payload.get(key) == "":
                            if pending.get(key) is not None:
                                payload[key] = pending.get(key)
                    used_pending = True
        result = _resolve(view, payload, rng=rng)
        runner.combat_resolved = True
        if action == "suspend" and isinstance(result.get("suspend"), dict):
            runner.pending_attack = dict(result["suspend"])
        if used_pending and result.get("ok"):
            runner.pending_attack_consumed = True
            runner.pending_attack = None
        # 状态：仅记录已结算的主动行动者，软记录不拦截任何后续调用
        if (
            action in ("strike", "maneuver")
            and not result.get("dry_run")
            and not payload.get("is_counterattack")
            and result.get("ok")
        ):
            actor = str(payload.get("attacker_id") or "").strip()
            if actor and actor not in runner.acted_in_turn:
                runner.acted_in_turn.append(actor)
        main_check = result.get("check")
        extras = [
            c for c in (result.get("extra_checks") or []) if c is not main_check
        ]
        return {
            "ok": bool(result.get("ok")),
            "summary": result.get("summary_for_agent", ""),
            "check": main_check,
            "extra_checks": extras,
            "outcome": result.get("outcome"),
            "damage": result.get("damage"),
            "physical": result.get("physical"),
            "build": result.get("build"),
            "is_success": result.get("is_success"),
            "suspend": result.get("suspend"),
            "shot_results": result.get("shot_results"),
            "dry_run": bool(result.get("dry_run", False)),
            "state_diff": result.get("state_diff", {}),
            "_runner_extra_checks": extras or None,
        }

    runner.register("search_module", _run_search_tool)
    runner.register("query_memory", _run_query_memory)
    runner.register("check_and_update_stats", _run_stats)
    runner.register("opposed_check", _run_opposed_check)
    runner.register("manage_tags", _run_tags)
    runner.register("get_pc_background", lambda **kw: _run_pc_background_tool(storage, **kw))
    runner.register("search_rule", _run_search_rule_tool)
    runner.register("list_storylets", lambda **kw: _run_list_storylets(storage, **kw))
    runner.register(
        "open_storylet", lambda **kw: _run_open_storylet(storage, runner, **kw)
    )
    runner.register("read_rule_skill", _run_read_rule_skill)
    runner.register("start_combat", lambda **kw: _run_start_combat(storage, view, runner, **kw))
    runner.register("combat_resolve", _run_combat_resolve)
    runner.register(
        "query_archivist",
        lambda **kw: _run_query_archivist(
            storage, memory=memory, llm=llm, tier=tier, **kw
        ),
    )
    return runner


# ====================================================================
# Function Calling 闭环
# ====================================================================


@dataclass
class ToolLoopResult:
    """一次 Function Calling 闭环的产出。"""

    final: LLMResult                # 收敛轮（无 tool_calls）的最终结果
    tool_calls: List[dict] = field(default_factory=list)  # 全链路执行记录
    iterations: int = 0             # 实际请求轮数
    converged: bool = False         # 是否在轮数内收敛（False 表示触顶中止）
    stop_call: Optional[dict] = None  # 命中 stop_tool_name 的收尾调用（name+arguments）


def _append_converge_hint(messages: List[dict]) -> List[dict]:
    """把收敛提示并入消息流首条 system 的末尾；无 system 时降级追加一条 system。

    实测教训：在 tool 结果之后新增独立的中间 system 消息，会让部分模型把它误读为
    对话末尾待续写内容，直接复读提示开头几个字（如'信息'/'若'）就收敛，产生残缺大纲。
    因此提示必须并进首条 system，保持在标准位置。
    """
    merged = list(messages)
    hint = get_prompt("director.converge_hint")  # 状态：每次动态读配置（热重载生效）
    for i, m in enumerate(merged):
        if m.get("role") == "system":
            base = str(m.get("content") or "")
            content = f"{base}\n\n{hint}" if base else hint
            merged[i] = {**m, "content": content}
            return merged
    merged.append({"role": "system", "content": hint})
    return merged


def _build_assistant_tool_message(
    tool_calls: List[dict],
    content: Optional[str] = None,
    reasoning_content: Optional[str] = None,
) -> dict:
    """把归一化的 tool_calls 拼回 OpenAI 传输格式的 assistant 消息。

    content 传模型当步思考正文（ReAct 思考流）：保留原文回填，使思考在下一轮
    上下文延续推演；模型未输出思考（None）时维持空，符合 Function Calling 协议。

    reasoning_content 为推理模型（DeepSeek 官方推理模式等）的思考字段：
    非空时原样带回 assistant 消息——DeepSeek 官方 API 要求多轮回传时必须携带
    该字段，缺失即拒绝请求（invalid_request_error: reasoning_content must be
    passed back to the API）；非推理模型不返回则不加，避免画蛇添足。
    """
    msg = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": tc["id"],
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                },
            }
            for tc in tool_calls
        ],
    }
    if reasoning_content:  # 状态：仅当模型确实返回思考内容才带回，维持对非推理模型的零侵入
        msg["reasoning_content"] = reasoning_content
    return msg


async def run_tool_loop(
    llm,
    tier: str,
    messages: List[dict],
    tools: List[dict],
    runner: ToolRunner,
    *,
    world_id: str,
    turn_num: int,
    max_iterations: int = 8,
    temperature: Optional[float] = None,
    stop_tool_name: Optional[str] = None,
    hint_after: int = CONVERGE_HINT_AFTER,
    agent: str = "",
) -> ToolLoopResult:
    """执行 Function Calling 闭环，返回收敛后的最终 LLMResult 与工具调用记录。

    llm 为可调用对象（对齐 call_llm 签名，测试可注入 fake）：
    await llm(tier, messages, tools=tools, temperature=temperature)

    循环：传 tools 请求 → 模型返回 tool_calls 则执行并回填 → 再次请求，
    直到模型不再调用工具（收敛）或达到 max_iterations；收敛后 final.text
    即主 Agent 的决策/叙事输出。工具执行失败不中断，以错误镜像回填让模型自纠。

    stop_tool_name 非空时，模型一旦调用该工具即视为"交卷"，不执行该工具也不回填，
    收敛返回并把调用参数写入 result.stop_call（供调用方提取契约）。
    """
    if llm is None:
        from src import llm as llm_module

        llm = getattr(llm_module, "call_llm", None)
    if llm is None:
        raise RuntimeError("run_tool_loop 需要可用的 llm 可调用对象")

    current: List[dict] = list(messages)
    executed: List[dict] = []
    search_count = 0
    hinted = False
    for i in range(1, max_iterations + 1):
        # 状态：检索次数超阈值后把收敛提示并入首条 system，强制引导模型收尾
        if not hinted and search_count >= hint_after:
            current = _append_converge_hint(current)
            hinted = True
        logger.debug("工具闭环 LLM 请求 第 %d/%d 轮 tier=%s", i, max_iterations, tier)
        # 状态：发布 llm_request 事件到 TraceBus（含完整 messages 与 tools 清单）
        bus = get_trace_bus()
        await bus.publish(make_llm_request_event(
            tier, current, tools,
            world_id=world_id, turn_num=turn_num, agent=agent,
        ))
        # 状态：按单调时钟计时一次 LLM 往返（失败路径同样记录）
        started_at = time.monotonic()
        result = await llm(tier, current, tools=tools, temperature=temperature,
                           world_id=world_id, turn_num=turn_num)
        elapsed_ms = max(0, int((time.monotonic() - started_at) * 1000))
        # 状态：发布 llm_response 事件到 TraceBus
        await bus.publish(make_llm_response_event(
            result, tier,
            world_id=world_id, turn_num=turn_num,
            duration_ms=getattr(result, "duration_ms", 0) or elapsed_ms,
            agent=agent,
        ))
        if not result.is_ok:
            return ToolLoopResult(
                final=result, tool_calls=executed, iterations=i, converged=False
            )
        if not result.tool_calls:
            # 状态：模型不再调用工具，收敛
            logger.info(
                "工具闭环收敛 world=%s turn=%s 轮数=%d 工具调用=%d",
                world_id, turn_num, i, len(executed),
            )
            await bus.publish(make_converge_event(
                "模型收敛，不再调用工具", len(executed),
                world_id=world_id, turn_num=turn_num, agent=agent,
            ))
            return ToolLoopResult(
                final=result, tool_calls=executed, iterations=i, converged=True
            )
        # 状态：命中收尾工具（如 present_directive）立即交卷收敛，
        # 不执行该工具也不回填，由调用方从 stop_call 提取交卷参数
        if stop_tool_name:
            stop_calls = [
                tc for tc in result.tool_calls if tc["name"] == stop_tool_name
            ]
            if stop_calls:
                stop = stop_calls[0]
                logger.info(
                    "工具闭环收尾工具命中 world=%s turn=%s name=%s 轮数=%d 工具调用=%d",
                    world_id, turn_num, stop["name"], i, len(executed),
                )
                await bus.publish(make_converge_event(
                    f"收尾工具 {stop['name']} 命中", len(executed),
                    world_id=world_id, turn_num=turn_num, agent=agent,
                ))
                return ToolLoopResult(
                    final=result,
                    tool_calls=executed,
                    iterations=i,
                    converged=True,
                    stop_call={
                        "name": stop["name"],
                        "arguments": stop.get("arguments") or {},
                    },
                )
        # 状态：回填 assistant tool_calls 消息 + 各工具结果消息
        logger.info(
            "工具闭环 第 %d/%d 轮返回 %d 个工具调用 world=%s turn=%s",
            i, max_iterations, len(result.tool_calls), world_id, turn_num,
        )
        # 状态：把模型当步思考正文 + 推理模式思考字段一并回填，让 ReAct 思考流在下一轮
        # 上下文延续；reasoning_content 必须原样带回，否则 DeepSeek 官方拒绝后续请求
        current.append(_build_assistant_tool_message(
            result.tool_calls,
            content=result.text,
            reasoning_content=result.reasoning_content,
        ))
        for tc in result.tool_calls:
            if tc["name"] in _SEARCH_TOOLS:  # 状态：累计检索次数用于触发收敛提示
                search_count += 1
            out = await runner.execute(
                tc["name"], tc["arguments"],
                world_id=world_id, turn_num=turn_num, agent=agent,
            )
            current.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id") or "",
                    "content": json.dumps(out, ensure_ascii=False),
                }
            )
            executed.append(
                {"name": tc["name"], "arguments": tc["arguments"], "output": out}
            )
    # 状态：达到最大轮数仍未收敛，返回失败结果
    logger.warning(
        f"工具循环触顶未收敛 (tier={tier}, world={world_id}, 轮数={max_iterations})"
    )
    return ToolLoopResult(
        final=LLMResult(
            text=None, tier=tier, model_name="", messages=current,
            success=False,
            error=f"工具循环超过 {max_iterations} 轮未收敛",
        ),
        tool_calls=executed, iterations=max_iterations, converged=False,
    )
