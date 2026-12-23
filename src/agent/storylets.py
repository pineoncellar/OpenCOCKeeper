# -*- coding: utf-8 -*-
"""
@File     :   storylets.py
@Desc     :   档案官（Archivist）Storylets 运行时服务：回合前轻量路由、回合后异步局部结算与周期全局维护
@Note     :   空池零 LLM 快路径；路由 / 结算 / 维护异常一律只记 warning 并优雅降级，绝不阻断主回合或主记忆固化；
             同一世界结算任务登记至 _PENDING_SETTLE 串行执行，路由前短暂等待避免读写竞态；
             动态变更一律经受控 Patch 写入 SQLite 并留快照日志，可随回档精确复原
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, Dict, List, Optional

from src.core.config import get_settings
from src.core.log import get_logger
from src.core.prompts import get_prompt
from src.webui.trace_engine import (
    get_trace_bus,
    make_storylets_routed_event,
    make_storylets_updated_event,
)

logger = get_logger(__name__)

# 同一世界的后台局部结算任务注册表：新任务串行等待前序任务完成
_PENDING_SETTLE: Dict[str, asyncio.Task] = {}


# ============================================
# 配置、结果与解析辅助
# ============================================


def _empty_patch_result() -> Dict[str, list]:
    """构造空 Patch 结果，避免调用方共享可变字典。"""
    return {"applied": [], "skipped": []}


def _cfg(key: str, default: Any) -> Any:
    """读取 context.storylets 配置，配置缺失或异常时回退默认值。"""
    try:
        return get_settings().get(f"context.storylets.{key}", default)
    except Exception:  # noqa: BLE001  配置异常不阻断降级
        return default


def _resolve_llm(llm: Optional[Any]) -> Optional[Any]:
    """运行时解析 LLM 入口：显式注入优先，缺省动态取 src.llm.call_llm。"""
    if llm is not None:
        return llm
    try:
        from src import llm as llm_module

        return getattr(llm_module, "call_llm", None)
    except Exception:  # noqa: BLE001
        return None


def _extract_text(result: Any) -> Optional[str]:
    """从 LLM 结果提取文本；失败态返回 None，便于上层统一降级。"""
    if result is None:
        return None
    if isinstance(result, str):
        return result
    is_ok = getattr(result, "is_ok", None)
    if isinstance(is_ok, bool) and not is_ok:
        return None
    if getattr(result, "success", True) is False and not getattr(result, "text", None):
        return None
    text = getattr(result, "text", None)
    return "" if text is None else str(text)


async def _invoke_llm(
    llm,
    tier: str,
    messages: List[dict],
    *,
    temperature: Optional[float],
    world_id: str,
    turn_num: int,
) -> Any:
    """调用 LLM 并尽量屏蔽注入函数的签名差异（仅透传其声明支持的 kwargs）。"""
    kwargs = {
        "temperature": temperature,
        "world_id": world_id,
        "turn_num": int(turn_num or 0),
    }
    try:
        sig = inspect.signature(llm)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values()
        )
        if not has_var_kw:
            kwargs = {
                k: v for k, v in kwargs.items() if k in sig.parameters
            }
    except (TypeError, ValueError):
        pass  # 状态：无法取签名时按标准 call_llm 契约透传
    return await llm(tier, messages, **kwargs)


def _load_json(text: str) -> Any:
    """宽松解析模型输出 JSON：容忍 ``` 围栏与前后缀说明，失败返回 None。"""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        pass
    # 状态：模型夹带说明文本时，按对象优先、数组次之截取首尾括弧间内容
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        end = raw.rfind(closer)
        if start >= 0 and end > start:
            try:
                return json.loads(raw[start : end + 1])
            except (ValueError, TypeError):
                continue
    return None


def _world_snapshot(storage, world_id: str) -> Dict[str, Any]:
    """读取世界行用于路由/维护提示词；读取失败按空字典处理。"""
    try:
        world = storage.get_world(world_id)
    except Exception:  # noqa: BLE001
        return {}
    return world if isinstance(world, dict) else {}


def _scene_excerpt(storage, world_id: str, world: Dict[str, Any]) -> str:
    """渲染当前场景摘要（场景名 + 手记底稿截断），供路由判断语义。"""
    key = str(world.get("active_scene_key") or "").strip()
    if not key:
        return "（暂无场景）"
    try:
        note = storage.get_scene_note(world_id, key)
    except Exception:  # noqa: BLE001
        note = None
    if not note:
        return key
    name = str(note.get("scene_name") or key).strip() or key
    base = str(note.get("base_note") or "").strip()
    if base:
        return f"{name}\n{base[:300]}"
    return name


def _render_flags(world: Dict[str, Any]) -> str:
    """渲染简要世界标志：当前阶段 + 扁平键值。"""
    lines: List[str] = []
    phase = str(world.get("game_phase") or "").strip()
    if phase:
        lines.append(f"当前阶段：{phase}")
    flags = world.get("global_flags") or {}
    if isinstance(flags, dict):
        lines.extend(f"{k}={v}" for k, v in flags.items())
    return "\n".join(lines) or "（暂无）"


def _render_cards(cards: List[Dict[str, Any]], *, include_content: bool = False) -> str:
    """渲染切片清单：路由只给 id + title + when，结算/维护附正文与触发类型。"""
    lines: List[str] = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        sid = str(card.get("id") or "").strip()
        title = str(card.get("title") or "").strip() or "（无标题）"
        when = str(card.get("when_cond") or card.get("when") or "").strip()
        line = f"- [{sid}] {title}｜when: {when}"
        if include_content:
            content = str(card.get("content") or "").strip()
            trigger = "可重复" if card.get("repeatable") else "一次性"
            line += f"\n  触发类型：{trigger}\n  内容：{content or '（空）'}"
        lines.append(line)
    return "\n".join(lines) or "（无）"


def _render_recent(recent: List[Dict[str, Any]]) -> str:
    """把近程轮次渲染为对话摘要文本；无对话内容返回空串。"""
    parts: List[str] = []
    for turn in recent or []:
        if not isinstance(turn, dict):
            continue
        cd = turn.get("context_data") or {}
        user = cd.get("user")
        assistant = cd.get("assistant")
        if not user and not assistant:
            continue
        if user:
            parts.append(f"第 {turn.get('turn_num', '?')} 轮 玩家：{user}")
        if assistant:
            parts.append(f"守秘人：{assistant}")
    return "\n".join(parts)


def _latest_turn_num(recent: List[Dict[str, Any]], storage, world_id: str) -> int:
    """推断维护写入使用的轮次号：优先近期最后一轮，否则取存储当前轮次。"""
    if recent:
        nums = []
        for turn in recent:
            if isinstance(turn, dict):
                try:
                    nums.append(int(turn.get("turn_num", 0) or 0))
                except (TypeError, ValueError):
                    continue
        if nums:
            return max(nums)
    try:
        return max(0, int(storage.next_turn_num(world_id)) - 1)
    except Exception:  # noqa: BLE001
        return 0


# ============================================
# 后台结算任务与等待
# ============================================


def _on_settle_done(world_id: str, task: asyncio.Task) -> None:
    """后台结算任务完成回调：清理注册表并记录未捕获异常。"""
    if _PENDING_SETTLE.get(world_id) is task:
        _PENDING_SETTLE.pop(world_id, None)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception:  # noqa: BLE001
        exc = None
    if exc is not None:
        logger.warning(
            "Storylet 局部结算后台任务异常 world=%s: %s", world_id, exc
        )


async def wait_pending_settlement(
    world_id: str, timeout: Optional[float] = None
) -> None:
    """等待该世界后台局部结算完成；超时或异常仅记日志，绝不阻塞主链路。"""
    task = _PENDING_SETTLE.get(world_id)
    if task is None or task.done():
        return
    if timeout is None:
        try:
            timeout = float(_cfg("settle_wait_timeout", 1.5))
        except (TypeError, ValueError):
            timeout = 1.5
    if timeout <= 0:
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        logger.debug(
            "Storylet 局部结算未在 %.2fs 内完成，放行本轮路由 world=%s",
            timeout, world_id,
        )
    except asyncio.CancelledError:
        # 状态：前序结算任务被取消时不影响当前路由；当前任务自身取消则继续传播
        current = asyncio.current_task()
        if current is not None and current.cancelled():
            raise
        logger.debug("Storylet 前序局部结算已取消 world=%s", world_id)
    except Exception as e:  # noqa: BLE001
        logger.debug("等待 Storylet 局部结算异常 world=%s: %s", world_id, e)


async def cancel_pending_settlement(world_id: str) -> None:
    """回档前取消该世界挂起的局部结算并等待其彻底结束，杜绝撤销后补写孤儿历史。"""
    task = _PENDING_SETTLE.get(world_id)
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        # 状态：子任务因取消抛出的异常在此吞掉；当前任务自身取消则继续传播
        current = asyncio.current_task()
        if current is not None and current.cancelled():
            raise
    except Exception as e:  # noqa: BLE001  结算失败已在任务回调记日志，这里不阻断回档
        logger.debug("取消待结算任务时收到异常 world=%s: %s", world_id, e)
    finally:
        if _PENDING_SETTLE.get(world_id) is task:
            _PENDING_SETTLE.pop(world_id, None)


# ============================================
# 回合前轻量路由
# ============================================


async def route_storylets(
    storage,
    world_id: str,
    action: str,
    *,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
    turn_num: int = 0,
) -> List[Dict[str, Any]]:
    """回合前轻量路由：返回本轮命中的活跃切片（最多 3 张）。

    空池直接返回空列表且零 LLM 调用；任何异常只记 warning 并降级为空列表，
    绝不阻断主回合。命中结果附挂到装配器 L4 与 NarrativeDirective。
    """
    try:
        # 状态：路由前短暂等待同一世界的后台结算，避免刚消费/改写的卡片被重复命中
        await wait_pending_settlement(world_id)
        active = storage.list_storylets(world_id, status="active")
        if not active:
            return []  # 状态：空池快路径，零 LLM 调用
        llm_fn = _resolve_llm(llm)
        if llm_fn is None:
            logger.warning(
                "Storylet 路由缺少 LLM 入口 world=%s turn=%s，降级为空命中",
                world_id, turn_num,
            )
            return []
        active_by_id = {
            str(card.get("id")): card
            for card in active
            if isinstance(card, dict) and card.get("id")
        }
        world = _world_snapshot(storage, world_id)
        messages = [
            {"role": "system", "content": get_prompt("storylets.router_system")},
            {
                "role": "user",
                "content": get_prompt(
                    "storylets.router_user",
                    scene=_scene_excerpt(storage, world_id, world),
                    flags=_render_flags(world),
                    action=action or "",
                    cards=_render_cards(active),
                ),
            },
        ]
        router_tier = str(tier or _cfg("router_tier", "fast"))
        try:
            temperature = float(_cfg("router_temperature", 0.1))
        except (TypeError, ValueError):
            temperature = 0.1
        started = time.perf_counter()
        result = await _invoke_llm(
            llm_fn,
            router_tier,
            messages,
            temperature=temperature,
            world_id=world_id,
            turn_num=turn_num,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        text = _extract_text(result)
        if text is None:
            logger.warning(
                "Storylet 路由 LLM 失败 world=%s turn=%s，降级为空命中",
                world_id, turn_num,
            )
            return []
        data = _load_json(text)
        if isinstance(data, dict):
            raw_ids = data.get("matched_ids")
        elif isinstance(data, list):
            raw_ids = data
        else:
            raw_ids = None
        if not isinstance(raw_ids, list):
            logger.warning(
                "Storylet 路由输出无法解析 world=%s turn=%s: %r",
                world_id, turn_num, (text or "")[:120],
            )
            return []
        matched: List[Dict[str, Any]] = []
        seen = set()
        for raw_id in raw_ids:
            sid = str(raw_id or "").strip()
            if not sid or sid in seen or sid not in active_by_id:
                continue  # 状态：非活跃池内的 id 一律丢弃，防模型幻觉
            seen.add(sid)
            matched.append(active_by_id[sid])
            if len(matched) >= 3:
                break
        await get_trace_bus().publish(
            make_storylets_routed_event(
                [str(card.get("id")) for card in matched],
                scanned_count=len(active),
                duration_ms=duration_ms,
                world_id=world_id,
                turn_num=int(turn_num or 0),
            )
        )
        return matched
    except Exception as e:  # noqa: BLE001  路由失败绝不阻断主回合
        logger.warning(
            "Storylet 路由异常已降级 world=%s turn=%s: %s",
            world_id, turn_num, e,
        )
        return []


# ============================================
# 回合后局部结算
# ============================================


async def settle_storylets(
    storage,
    world_id: str,
    turn_num: int,
    matched_cards: List[Dict[str, Any]],
    directive_text: str,
    state_diff: Optional[dict] = None,
    *,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
) -> dict:
    """回合后异步局部结算：只允许修改本轮命中的切片，产出 Patch 落库。

    检定失败等未真正落地的情形由结算模型保持原状；任何异常只记 warning
    并返回空结果，绝不阻断主流程。
    """
    if not matched_cards:
        return _empty_patch_result()
    try:
        cards = [
            card
            for card in matched_cards
            if isinstance(card, dict) and card.get("id")
        ]
        if not cards:
            return _empty_patch_result()
        allowed_ids = {str(card.get("id")) for card in cards}
        llm_fn = _resolve_llm(llm)
        if llm_fn is None:
            logger.warning(
                "Storylet 局部结算缺少 LLM 入口 world=%s turn=%s，跳过",
                world_id, turn_num,
            )
            return _empty_patch_result()
        try:
            diff_text = json.dumps(state_diff or {}, ensure_ascii=False)
        except (TypeError, ValueError):
            diff_text = str(state_diff or {})
        if len(diff_text) > 2000:
            diff_text = diff_text[:2000] + "..."
        messages = [
            {"role": "system", "content": get_prompt("storylets.settle_system")},
            {
                "role": "user",
                "content": get_prompt(
                    "storylets.settle_user",
                    cards=_render_cards(cards, include_content=True),
                    directive=directive_text or "",
                    state_diff=diff_text,
                ),
            },
        ]
        settle_tier = str(tier or _cfg("settle_tier", "fast"))
        try:
            temperature = float(_cfg("settle_temperature", 0.2))
        except (TypeError, ValueError):
            temperature = 0.2
        result = await _invoke_llm(
            llm_fn,
            settle_tier,
            messages,
            temperature=temperature,
            world_id=world_id,
            turn_num=turn_num,
        )
        text = _extract_text(result)
        if text is None:
            logger.warning(
                "Storylet 局部结算 LLM 失败 world=%s turn=%s，跳过",
                world_id, turn_num,
            )
            return _empty_patch_result()
        data = _load_json(text)
        if isinstance(data, dict):
            patches = data.get("patches")
        elif isinstance(data, list):
            patches = data
        else:
            patches = None
        if not isinstance(patches, list):
            logger.warning(
                "Storylet 局部结算输出无法解析 world=%s turn=%s: %r",
                world_id, turn_num, (text or "")[:120],
            )
            return _empty_patch_result()
        applied = storage.apply_storylet_patches(
            world_id,
            int(turn_num or 0),
            patches,
            allowed_ids=allowed_ids,
            max_active=int(_cfg("max_active", 50)),
            max_content_chars=int(_cfg("max_content_chars", 500)),
            require_turn_exists=True,
        )
        if not isinstance(applied, dict):
            applied = _empty_patch_result()
        await get_trace_bus().publish(
            make_storylets_updated_event(
                "settle",
                applied.get("applied", []),
                applied.get("skipped", []),
                world_id=world_id,
                turn_num=int(turn_num or 0),
            )
        )
        return applied
    except Exception as e:  # noqa: BLE001  局部结算失败绝不阻断主流程
        logger.warning(
            "Storylet 局部结算异常已跳过 world=%s turn=%s: %s",
            world_id, turn_num, e,
        )
        return _empty_patch_result()


def schedule_storylet_settlement(
    storage,
    world_id: str,
    turn_num: int,
    matched_cards: List[Dict[str, Any]],
    directive_text: str,
    state_diff: Optional[dict] = None,
    *,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
) -> Optional[asyncio.Task]:
    """在当前事件循环挂接后台局部结算任务；同一世界串行等待前序任务完成。"""
    if not matched_cards:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning(
            "Storylet 局部结算无运行中事件循环，已跳过 world=%s turn=%s",
            world_id, turn_num,
        )
        return None
    previous = _PENDING_SETTLE.get(world_id)

    async def _runner() -> dict:
        # 状态：同一世界前序任务存在时先等其结束，保证结算写入按轮次串行
        if previous is not None and not previous.done():
            await asyncio.gather(previous, return_exceptions=True)
        return await settle_storylets(
            storage,
            world_id,
            turn_num,
            matched_cards,
            directive_text,
            state_diff=state_diff,
            llm=llm,
            tier=tier,
        )

    task = loop.create_task(_runner())
    _PENDING_SETTLE[world_id] = task
    task.add_done_callback(lambda t: _on_settle_done(world_id, t))
    return task


# ============================================
# 周期全局维护
# ============================================


async def maintain_storylets(
    storage,
    world_id: str,
    *,
    turn_num: Optional[int] = None,
    recent_turns: Optional[List[dict]] = None,
    llm: Optional[Any] = None,
    tier: Optional[str] = None,
) -> dict:
    """周期全局维护：结合前情提要与近期对话新增、作废或更新动态切片。

    世界无任何卡片且近期对话为空时跳过（零 LLM）；异常只记 warning 并
    返回空结果，绝不回滚或阻断主记忆固化。
    """
    try:
        # 状态：先等该世界挂起的局部结算落库，避免维护读到过期切片快照
        await wait_pending_settlement(world_id)
        all_cards = storage.list_storylets(world_id)
        active = [
            card for card in all_cards
            if isinstance(card, dict) and card.get("status") == "active"
        ]
        if recent_turns is None:
            try:
                recent = storage.get_recent_turns(world_id, limit=10)
            except Exception:  # noqa: BLE001
                recent = []
        else:
            recent = list(recent_turns)
        recent_text = _render_recent(recent)
        if not all_cards and not recent_text.strip():
            return _empty_patch_result()  # 状态：无卡片且无近期对话，跳过维护
        llm_fn = _resolve_llm(llm)
        if llm_fn is None:
            logger.warning(
                "Storylet 周期维护缺少 LLM 入口 world=%s，跳过", world_id
            )
            return _empty_patch_result()
        world = _world_snapshot(storage, world_id)
        recap = str(world.get("global_recap") or "").strip() or "（暂无前情提要）"
        max_add = int(_cfg("max_add_per_maintain", 3))
        max_active = int(_cfg("max_active", 50))
        max_content_chars = int(_cfg("max_content_chars", 500))
        effective_turn = (
            int(turn_num)
            if turn_num is not None
            else _latest_turn_num(recent, storage, world_id)
        )
        messages = [
            {"role": "system", "content": get_prompt("storylets.maintain_system")},
            {
                "role": "user",
                "content": get_prompt(
                    "storylets.maintain_user",
                    recap=recap,
                    recent=recent_text or "（暂无近期对话）",
                    cards=_render_cards(active, include_content=True),
                    max_add=max_add,
                ),
            },
        ]
        maintain_tier = str(tier or _cfg("maintain_tier", "standard"))
        try:
            temperature = float(_cfg("maintain_temperature", 0.3))
        except (TypeError, ValueError):
            temperature = 0.3
        result = await _invoke_llm(
            llm_fn,
            maintain_tier,
            messages,
            temperature=temperature,
            world_id=world_id,
            turn_num=effective_turn,
        )
        text = _extract_text(result)
        if text is None:
            logger.warning(
                "Storylet 周期维护 LLM 失败 world=%s，跳过", world_id
            )
            return _empty_patch_result()
        data = _load_json(text)
        if isinstance(data, dict):
            patches = data.get("patches")
        elif isinstance(data, list):
            patches = data
        else:
            patches = None
        if not isinstance(patches, list):
            logger.warning(
                "Storylet 周期维护输出无法解析 world=%s: %r",
                world_id, (text or "")[:120],
            )
            return _empty_patch_result()
        applied = storage.apply_storylet_patches(
            world_id,
            effective_turn,
            patches,
            max_active=max_active,
            max_add=max_add,
            max_content_chars=max_content_chars,
        )
        if not isinstance(applied, dict):
            applied = _empty_patch_result()
        await get_trace_bus().publish(
            make_storylets_updated_event(
                "maintain",
                applied.get("applied", []),
                applied.get("skipped", []),
                world_id=world_id,
                turn_num=effective_turn,
            )
        )
        return applied
    except Exception as e:  # noqa: BLE001  维护失败绝不阻断主记忆固化
        logger.warning(
            "Storylet 周期维护异常已跳过 world=%s: %s", world_id, e
        )
        return _empty_patch_result()
