# -*- coding: utf-8 -*-
"""
@File     :   server.py
@Desc     :   WebUI 统一启动入口 — aiohttp.web 应用
@Note     :   支持两种启动方式：独立入口（uv run python -m src.webui.server）与
             后台嵌入（start_background 被 runtime 调用，与 CLI 同事件循环共存）。
             config 配置段为 webui.enabled / webui.host / webui.port / webui.static_dir
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

from aiohttp import WSMsgType, web

from src.core.config import PROJECT_ROOT, get_settings
from src.core.log import get_logger

from .config_manager import (
    api_get_config,
    api_get_config_raw,
    api_save_config,
    api_validate_config,
)
from .prompt_manager import (
    api_get_prompts,
    api_get_prompts_raw,
    api_reload_prompts,
    api_save_prompts,
    api_save_prompts_raw,
    api_validate_prompts,
)
from .module_manager import (
    api_get_module_blueprint,
    api_import_module,
    api_list_modules,
    api_regenerate_module_blueprint,
)
from .db_inspector import (
    api_delete_world,
    api_get_turn,
    api_get_world,
    api_list_entities,
    api_list_storylets,
    api_list_turns,
    api_list_worlds,
    api_rollback,
    api_search_memories,
)
from .routes import (
    api_trace_turn,
    api_trace_turns,
    api_trace_worlds,
    health,
    trace_stream,
)

logger = get_logger(__name__)

# 全局 runner 引用，供后台 shutdown 时优雅停止
_runner: Optional[web.AppRunner] = None
# 活动 WebSocket 连接集合：stop_background 时先关闭，避免 cleanup 等待浏览器长连接
_active_ws: set = set()


# ====================================================================
# WebSocket 游戏数据面
# ====================================================================


async def ws_game(request: web.Request) -> web.WebSocketResponse:
    """WebSocket 游戏端点：浏览器 <-> WebAdapter <-> 核心管线。

    每个连接一个 WebAdapter 实例（窗口 id 仅存在于连接内），逐消息调
    handle_inbound 直驱；落库后经 _on_turn_committed 广播 state_diff 刷新
    角色面板。连接断开即清理适配器。
    """
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    # 状态：登记活动连接，供 stop_background 主动关闭（否则 cleanup 阻塞等浏览器断开）
    _active_ws.add(ws)

    from src.adapter.web.adapter import WebAdapter

    storage = request.app.get("storage")
    if storage is None:
        await ws.send_json({"type": "system_message", "text": "存储未初始化", "level": "error"})
        await ws.close()
        _active_ws.discard(ws)
        return ws

    session_id = str(request.query.get(
        "session_id",
        get_settings().get("adapter.web.session_id", "web-default"),
    ))
    adapter = WebAdapter(
        storage=storage,
        memory=request.app.get("memory"),
        worker=request.app.get("worker"),
        llm=request.app.get("llm"),
        session_id=session_id,
        ws=ws,
    )

    # 状态：初始推送会话状态（当前世界 + 角色快照，供前端渲染面板）
    await ws.send_json(
        {"type": "session_info", "data": adapter.world_status(), "session_id": session_id}
    )
    logger.info("Web 玩家接入 session=%s", session_id)

    # 状态：入站队列解耦读循环与消息处理，长回合不再阻塞 WS 心跳应答
    inbound_queue: asyncio.Queue = asyncio.Queue()

    async def _consume_inbound() -> None:
        """单连接串行消费入站帧：严格 FIFO，单条异常不中断循环。"""
        while True:
            raw = await inbound_queue.get()
            try:
                await adapter.handle_inbound(raw)
            except Exception as e:  # noqa: BLE001  单条消息失败不中断连接
                logger.error(f"Web 消息处理异常: {e}", exc_info=True)
            if adapter._quit:
                # 状态：/quit 处理后主动关闭连接并退出消费循环
                if not ws.closed:
                    await ws.close()
                break

    consumer = asyncio.create_task(_consume_inbound())

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                inbound_queue.put_nowait(msg.data)
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        if not consumer.done():
            consumer.cancel()
            try:
                await consumer
            except asyncio.CancelledError:
                pass
        _active_ws.discard(ws)
        adapter.close_connection()
        logger.info("Web 玩家断开 session=%s", session_id)
    return ws


# ====================================================================
# 应用工厂
# ====================================================================


def create_app(
    storage: Any = None,
    memory: Any = None,
    worker: Any = None,
    llm: Any = None,
) -> web.Application:
    """构造 aiohttp.web 应用，注册路由与静态文件服务。

    storage / memory / worker / llm 注入到 app 状态（app["storage"] 等），
    供 db_inspector 与 module_manager 处理器取用；缺省 None 时相应 API 返回明确错误。
    """
    app = web.Application()
    # 状态：依赖注入到 app 状态，处理器经 request.app 访问
    app["storage"] = storage
    app["memory"] = memory
    app["worker"] = worker
    app["llm"] = llm
    # 状态：停机信号，通知 SSE 等长连接处理器主动结束，避免 shutdown 干等超时
    app["shutdown_event"] = asyncio.Event()
    app.on_shutdown.append(_on_app_shutdown)

    # 状态：根路由 — 直接返回 index.html，避免 aiohttp 目录列表
    static_dir = _resolve_static_dir()
    index_path = static_dir / "index.html"
    if index_path.exists():
        async def _index(request: web.Request) -> web.FileResponse:
            return web.FileResponse(index_path)
        app.router.add_get("/", _index)
    # 状态：静态文件服务 — css/js 等资源文件
    if static_dir.exists():
        app.router.add_static("/", static_dir, show_index=False)
        logger.info("WebUI 静态文件目录: %s", static_dir)
    else:
        logger.warning("WebUI 静态文件目录不存在: %s，仅提供 API", static_dir)

    # 状态：健康检查与 SSE Trace（实时增量）
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/trace/stream", trace_stream)
    # 状态：Trace 历史 REST（持久化读取，供前端世界/轮次树与翻页）
    app.router.add_get("/api/trace/worlds", api_trace_worlds)
    app.router.add_get("/api/trace/worlds/{id}/turns", api_trace_turns)
    app.router.add_get("/api/trace/worlds/{id}/turns/{num}", api_trace_turn)

    # 状态：Phase 2 数据底座 API
    app.router.add_get("/api/worlds", api_list_worlds)
    app.router.add_get("/api/worlds/{id}", api_get_world)
    app.router.add_get("/api/worlds/{id}/entities", api_list_entities)
    app.router.add_get("/api/worlds/{id}/storylets", api_list_storylets)
    app.router.add_get("/api/worlds/{id}/turns", api_list_turns)
    app.router.add_get("/api/worlds/{id}/turns/{num}", api_get_turn)
    app.router.add_get("/api/worlds/{id}/memories", api_search_memories)
    app.router.add_post("/api/worlds/{id}/rollback", api_rollback)
    app.router.add_delete("/api/worlds/{id}", api_delete_world)

    # 状态：Phase 3 配置管理 API
    app.router.add_get("/api/config", api_get_config)
    app.router.add_get("/api/config/raw", api_get_config_raw)
    app.router.add_post("/api/config/validate", api_validate_config)
    app.router.add_post("/api/config/save", api_save_config)

    # 状态：模组管理 API（导入、列表、大纲查看与一键重生成）
    app.router.add_get("/api/modules", api_list_modules)
    app.router.add_get("/api/modules/{name}/blueprint", api_get_module_blueprint)
    app.router.add_post("/api/modules/import", api_import_module)
    app.router.add_post(
        "/api/modules/{name}/regenerate", api_regenerate_module_blueprint
    )

    # 状态：Phase 3.5 提示词管理 API（保存即热重载，与 config 的"重启生效"不同）
    app.router.add_get("/api/prompts", api_get_prompts)
    app.router.add_get("/api/prompts/raw", api_get_prompts_raw)
    app.router.add_post("/api/prompts/validate", api_validate_prompts)
    app.router.add_post("/api/prompts/save", api_save_prompts)
    app.router.add_post("/api/prompts/save_raw", api_save_prompts_raw)
    app.router.add_post("/api/prompts/reload", api_reload_prompts)

    # 状态：Phase 4 游戏数据面 — WebSocket 跑团终端
    app.router.add_get("/ws/game", ws_game)

    return app


def _resolve_static_dir() -> Path:
    """从 config 取静态目录（webui.static_dir），缺省为项目根下的 webui/。"""
    settings = get_settings()
    custom = settings.get("webui.static_dir")
    if custom:
        return Path(custom)
    return PROJECT_ROOT / "webui"


# ====================================================================
# 后台启动（供 runtime.py 调用，与适配器同事件循环共存）
# ====================================================================


async def start_background(
    storage: Any = None,
    memory: Any = None,
    worker: Any = None,
    llm: Any = None,
) -> bool:
    """在后台启动 WebUI 服务，与当前事件循环共存。

    先读 config.webui.enabled 判断是否启用，再读 host/port 启动；
    storage / memory / worker / llm 注入数据底座 API 与模组导入；
    返回 True 表示已启动，False 表示未启用。
    """
    settings = get_settings()
    if not settings.get("webui.enabled", True):
        return False

    host = str(settings.get("webui.host", "127.0.0.1"))
    port = int(settings.get("webui.port", 8080))

    app = create_app(storage=storage, memory=memory, worker=worker, llm=llm)
    global _runner
    _runner = web.AppRunner(app, shutdown_timeout=3.0)
    await _runner.setup()
    site = web.TCPSite(_runner, host, port)
    await site.start()

    logger.info("WebUI 后台服务已启动 http://%s:%d", host, port)
    print(f"\n  WebUI 控制台: http://{host}:{port}")
    print(f"  SSE 调试端点: http://{host}:{port}/api/trace/stream\n")
    return True


async def _on_app_shutdown(app: web.Application) -> None:
    """aiohttp 停机钩子：唤醒 SSE 长连接并关闭活动 WebSocket，防止退出卡住。"""
    shutdown_event = app.get("shutdown_event")
    if isinstance(shutdown_event, asyncio.Event):
        shutdown_event.set()
    for ws in list(_active_ws):
        try:
            await ws.close(code=1001, message=b"server shutdown")
        except Exception as e:  # noqa: BLE001  单条关闭失败不阻断整体
            logger.debug(f"关闭 WebSocket 失败: {e}")


async def stop_background() -> None:
    """优雅停止后台 WebUI 服务：先通知 SSE/WebSocket 长连接退场，再清理 runner。

    不先结束长连接时，AppRunner.cleanup 会等待全部 handler 自然结束（默认 60s），
    而浏览器挂载的 /ws/game 与 /api/trace/stream 会一直阻塞导致 Ctrl-C 假死。
    """
    global _runner
    if _runner is not None:
        await _on_app_shutdown(_runner.app)
        # 状态：短暂让出事件循环，让 SSE / WebSocket 处理器完成收尾后再 cleanup
        await asyncio.sleep(0.05)
        await _runner.cleanup()
        _runner = None
        logger.info("WebUI 后台服务已停止")


# ====================================================================
# 独立启动入口
# ====================================================================


def main() -> None:
    """WebUI 独立入口：解析配置，构建真实存储/记忆门面，启动 aiohttp 服务。"""
    settings = get_settings()
    host = str(settings.get("webui.host", "127.0.0.1"))
    port = int(settings.get("webui.port", 8080))

    # 状态：独立模式构建真实运行时（数据底座剖析/回档需要）
    from src.memory.interface import Memory
    from src.storage.storage import Storage

    app = create_app(storage=Storage(), memory=Memory())
    logger.info("WebUI 启动 %s:%d", host, port)
    print(f"\n  WebUI 启动: http://{host}:{port}")
    print(f"  Trace 面板: http://{host}:{port}/")
    print(f"  SSE 端点:   http://{host}:{port}/api/trace/stream")
    print()

    web.run_app(app, host=host, port=port)


if __name__ == "__main__":
    main()