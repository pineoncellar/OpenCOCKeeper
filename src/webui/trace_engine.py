#- encoding: utf-8 -#
#
# @File     :   trace_engine.py
# @Desc     :   内存 Trace 事件总线 — 桥接 llm_trace 与 WebUI SSE 的实时通道
# @Note     :   生产端（llm/client.py + agent/loop.py）通过 publish 入队，
#              消费端（SSE 端点）通过 subscribe 持续 yield；asyncio.Queue
#              解耦文件 IO 与文件锁，实现秒级实时推送。全局单例 get_trace_bus()
#

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import AsyncGenerator, List, Optional

from src.core.log import get_logger

logger = get_logger(__name__)


# ====================================================================
# TraceEvent — 一次 LLM 交互或工具调用的结构化记录
# ====================================================================


@dataclass
class TraceEvent:
    """一次 LLM 交互或工具调用的结构化记录，供 SSE 推送与前端渲染。

    event_type 取值:
      llm_request   — LLM 请求发送前（含完整 messages 与 tools）
      llm_response  — LLM 响应接收后（含 content 与 tool_calls）
      tool_call     — 工具调用前（含 name 与 arguments）
      tool_result   — 工具执行返回后（含 result 摘要）
      converge      — 闭环收敛/收尾工具命中
      directive     — Director 交卷提取的导演手记（narrative_directive）
      context_budget — Director 装配完成后的四层 Token 预算观测
      narration     — Narrator 演播的玩家可见叙事文本
      archivist_progress — 档案官中间态（建档/核验/快查进行中，供 30~90s 等待可见）
      storylets_routed — 档案官回合前切片轻量路由结果（扫描数 / 命中 id / 耗时）
      storylets_opened — 主 Agent 本轮自主翻开的 Storylet 卡片 id 列表
      storylets_updated — 档案官切片局部结算或周期维护结果（阶段 / 生效与跳过明细）
    """
    timestamp: str
    event_type: str
    world_id: str
    turn_num: int
    data: dict = field(default_factory=dict)
    # 产出该事件的 Agent（director / narrator / archivist / combat）；
    # 必须带默认值——load_turn 以 TraceEvent(**json.loads(line)) 构造，
    # 无默认字段会让历史 JSONL 全部加载失败（坏行静默跳过 → 旧 trace 面板整体空白）
    agent: str = ""


# ====================================================================
# TraceBus — 内存事件总线（asyncio.Queue 实现）
# ====================================================================


class TraceBus:
    """内存事件总线：生产者入队，消费者出队，多路广播。

    使用 asyncio.Queue 解耦文件 IO，生产端 publish 不阻塞，消费端
    subscribe 可同时被多个 SSE 连接消费（各连接独立迭代器）。
    maxsize 防内存堆积，超限丢弃最早事件。
    """

    def __init__(self, maxsize: int = 500) -> None:
        self._queue: asyncio.Queue[TraceEvent] = asyncio.Queue(maxsize)
        self._snapshot: List[TraceEvent] = []  # 状态：非破坏性快照，供初始加载
        self._max_snapshot: int = 200

    async def publish(self, event: TraceEvent) -> None:
        """发布事件：持久化落盘 + 入队 + 写入快照环；队列满时丢弃最早事件。

        写路径统一在此触发——生产端只经 get_trace_bus().publish 发布，
        自动获得 TraceStore 持久化（重启可读历史），无需生产端感知。
        """
        # 状态：持久化到每世界每轮 JSONL（延迟导入避免循环依赖），失败仅记日志
        try:
            from src.webui.trace_store import get_trace_store

            get_trace_store().append(event)
        except Exception as e:  # noqa: BLE001  trace 属辅助，写失败不阻断主流程
            logger.warning(
                "TraceStore 落盘失败 world=%s turn=%s type=%s: %s",
                event.world_id, event.turn_num, event.event_type, e,
            )
        self._snapshot.append(event)
        if len(self._snapshot) > self._max_snapshot:
            self._snapshot = self._snapshot[-self._max_snapshot:]
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            # 状态：队列满，丢弃最早一条腾空间
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(event)
            except asyncio.QueueEmpty:
                pass

    async def subscribe(
        self, stop_event: Optional[asyncio.Event] = None
    ) -> AsyncGenerator[TraceEvent, None]:
        """持续 yield 新事件，队列为空时 await；传入 stop_event 时可响应停机立即退出。"""
        if stop_event is None:
            while True:
                yield await self._queue.get()
            return

        stop_task = asyncio.create_task(stop_event.wait())
        try:
            while not stop_event.is_set():
                get_task = asyncio.create_task(self._queue.get())
                done, _ = await asyncio.wait(
                    (get_task, stop_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done:
                    get_task.cancel()
                    try:
                        await get_task
                    except asyncio.CancelledError:
                        pass
                    break
                yield get_task.result()
        finally:
            if not stop_task.done():
                stop_task.cancel()
                try:
                    await stop_task
                except asyncio.CancelledError:
                    pass

    def get_snapshot(self, limit: int = 200) -> List[TraceEvent]:
        """获取当前快照（非破坏性读取），供前端初始加载历史事件。"""
        return self._snapshot[-limit:]


# 全局单例
_TRACE_BUS: Optional[TraceBus] = None


def get_trace_bus() -> TraceBus:
    """获取全局 TraceBus 单例（惰性初始化）。"""
    global _TRACE_BUS
    if _TRACE_BUS is None:
        _TRACE_BUS = TraceBus()
    return _TRACE_BUS


# ====================================================================
# 便捷工厂
# ====================================================================


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def make_llm_request_event(
    tier: str, messages: list, tools: Optional[list],
    world_id: str = "", turn_num: int = 0,
    agent: str = "",
) -> TraceEvent:
    """构造 LLM 请求事件：记录完整 messages 与 tools 清单。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="llm_request",
        world_id=world_id,
        turn_num=turn_num,
        data={
            "tier": tier,
            "messages": messages,
            "tool_names": [t.get("function", {}).get("name", "") for t in tools]
            if tools else None,
        },
        agent=agent,
    )


def make_llm_response_event(
    result, tier: str,
    world_id: str = "", turn_num: int = 0,
    *, duration_ms: Optional[int] = None, agent: str = "",
) -> TraceEvent:
    """构造 LLM 响应事件：记录响应摘要与 tool_calls。"""
    # 状态：耗时优先取调用方传入值，否则回退 LLMResult 自带的 duration_ms
    resolved_duration = (
        int(duration_ms) if duration_ms is not None
        else int(getattr(result, "duration_ms", 0) or 0)
    )
    raw_usage = getattr(result, "usage", None)
    return TraceEvent(
        timestamp=_now(),
        event_type="llm_response",
        world_id=world_id,
        turn_num=turn_num,
        data={
            "tier": tier,
            "success": result.success,
            "content": result.text,
            "reasoning_content": result.reasoning_content,  # 状态：推理模式思考字段（可复盘）
            "tool_calls": result.tool_calls,
            "error": result.error,
            "model": getattr(result, "model_name", "") or "",
            "duration_ms": resolved_duration,
            "usage": raw_usage if isinstance(raw_usage, dict) else None,
        },
        agent=agent,
    )


def make_tool_call_event(
    name: str, arguments: dict,
    world_id: str = "", turn_num: int = 0,
    agent: str = "",
) -> TraceEvent:
    """构造工具调用事件：记录工具名与参数。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="tool_call",
        world_id=world_id,
        turn_num=turn_num,
        data={"name": name, "arguments": arguments},
        agent=agent,
    )


def make_tool_result_event(
    name: str, result: dict,
    world_id: str = "", turn_num: int = 0,
    agent: str = "",
) -> TraceEvent:
    """构造工具返回事件：记录执行结果摘要。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="tool_result",
        world_id=world_id,
        turn_num=turn_num,
        data={"name": name, "ok": result.get("ok"), "result": result},
        agent=agent,
    )


def make_converge_event(
    reason: str, tool_calls_count: int,
    world_id: str = "", turn_num: int = 0,
    agent: str = "",
) -> TraceEvent:
    """构造收敛事件：记录收敛原因与工具调用总数。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="converge",
        world_id=world_id,
        turn_num=turn_num,
        data={"reason": reason, "tool_calls_count": tool_calls_count},
        agent=agent,
    )


def make_player_input_event(
    action: str,
    world_id: str = "", turn_num: int = 0,
) -> TraceEvent:
    """构造玩家输入事件：记录本轮玩家行动原文（每轮 trace 的输入锚点）。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="player_input",
        world_id=world_id,
        turn_num=turn_num,
        data={"action": action},
    )


def make_directive_event(
    directive: str,
    world_id: str = "", turn_num: int = 0,
    agent: str = "director",
) -> TraceEvent:
    """构造导演手记事件：记录 Director 交卷提取的叙事决策大纲（Markdown 自由文本）。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="directive",
        world_id=world_id,
        turn_num=turn_num,
        data={"directive": directive},
        agent=agent,
    )


def make_context_budget_event(
    token_budget: dict,
    *,
    scene_key: str = "",
    has_blueprint: bool = False,
    has_table_profile: bool = False,
    world_id: str = "",
    turn_num: int = 0,
) -> TraceEvent:
    """构造上下文 Token 预算事件：记录四层估算、总计与静态层命中标记。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="context_budget",
        world_id=world_id,
        turn_num=turn_num,
        data={
            "token_budget": dict(token_budget),
            "scene_key": scene_key,
            "has_blueprint": bool(has_blueprint),
            "has_table_profile": bool(has_table_profile),
        },
        agent="director",
    )


def make_narration_event(
    narration: str,
    world_id: str = "", turn_num: int = 0,
) -> TraceEvent:
    """构造演播文本事件：记录 Narrator 输出的玩家可见叙事（终局/常规通用）。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="narration",
        world_id=world_id,
        turn_num=turn_num,
        data={"narration": narration},
        agent="narrator",
    )


def make_archivist_progress_event(
    stage: str,
    message: str,
    world_id: str = "", turn_num: int = 0,
) -> TraceEvent:
    """构造档案官中间态事件（stage: build / precheck / lookup）。

    Archivist 的模型调用不经 run_tool_loop（请求/响应事件由上层发布），
    故首次建档 30~90s 的等待必须在模块内显式发布，否则前端全程无提示。
    """
    return TraceEvent(
        timestamp=_now(),
        event_type="archivist_progress",
        world_id=world_id,
        turn_num=turn_num,
        data={"stage": stage, "message": message},
        agent="archivist",
    )


def make_storylets_routed_event(
    matched_ids,
    *,
    scanned_count: int = 0,
    duration_ms: int = 0,
    world_id: str = "",
    turn_num: int = 0,
) -> TraceEvent:
    """构造切片路由事件：记录扫描张数、命中卡片 id 列表与路由耗时。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="storylets_routed",
        world_id=world_id,
        turn_num=turn_num,
        data={
            "matched_ids": list(matched_ids or []),
            "scanned_count": int(scanned_count or 0),
            "duration_ms": int(duration_ms or 0),
        },
        agent="archivist",
    )


def make_storylets_opened_event(
    opened_ids,
    world_id: str = "",
    turn_num: int = 0,
) -> TraceEvent:
    """构造切片翻开事件：记录主 Agent 本轮自主 open_storylet 取回的有效卡片 id。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="storylets_opened",
        world_id=world_id,
        turn_num=turn_num,
        data={"opened_ids": list(opened_ids or [])},
        agent="director",
    )


def make_storylets_updated_event(
    phase: str,
    applied,
    skipped,
    *,
    world_id: str = "",
    turn_num: int = 0,
) -> TraceEvent:
    """构造切片更新事件：phase 为 settle（局部结算）或 maintain（周期维护）。"""
    return TraceEvent(
        timestamp=_now(),
        event_type="storylets_updated",
        world_id=world_id,
        turn_num=turn_num,
        data={
            "phase": phase,
            "applied": list(applied or []),
            "skipped": list(skipped or []),
        },
        agent="archivist",
    )