# -*- coding: utf-8 -*-
"""
@File     :   director.py
@Desc     :   主 Agent（Director）编排器：装配 → Function Calling 闭环 → 契约化 → 统一落库
@Note     :   run_turn 是唯一回合入口——assemble 产出 bundle.messages 喂 run_tool_loop，
             模型调用 present_directive 交卷（或直接文本降级）后，state_changes 由
             runner.collected_diffs 程序合并（不信任模型重报，杜绝幻觉扣血/扣 Tag），
             最后统一走 apply_turn_change 落库（空 diff 也写轮，保证近程对话连续）；
             默认模型档位取 config.context.director（缺省 smart），temperature 不设则
             不覆盖模型档位默认（可用 0.3~0.4 提升决策稳定性）
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from src.agent.assembler import assemble
from src.agent import storylets as storylets_runtime
from src.agent.combat import (
    BATTLE_TAG,
    read_combat,
    render_combat_intro,
    render_combat_narrator_context,
    render_combat_status_line,
    sync_round_progress,
)
from src.agent.loop import _brief, build_default_runner, run_tool_loop
from src.core.config import get_settings
from src.core.log import get_logger
from src.agent.directive import (
    NarrativeDirective,
    PRESENT_DIRECTIVE_NAME,
    extract_combat_state,
    extract_ending,
    extract_hidden_notes,
    extract_narrative_directive,
    extract_scene_state,
)
from src.agent.schemas import build_main_agent_schemas
from src.core.exceptions import AgentLoopError
from src.storage.diff import apply_diffs_to_entity, empty_diff, record_tag_change
from src.tools.commit import apply_turn_change
from src.webui.trace_engine import (
    get_trace_bus,
    make_context_budget_event,
    make_directive_event,
)

logger = get_logger(__name__)

# llm 可调用签名：await llm(tier, messages, tools=..., temperature=...)
LLMCallable = Callable[..., Awaitable[Any]]

# 默认裁决模型档位（可被 config.context.director / 构造参数覆盖）
DEFAULT_TIER = "smart"


def _accept_directive(**kwargs: Any) -> dict:
    """present_directive 的兜底 handler：正常路径由 stop 收敛拦截，此函数仅防 stop 失效。"""
    return {
        "ok": True,
        "accepted": True,
        "directive": kwargs.get("narrative_directive", ""),
    }


class Director:
    """主 Agent 编排器：把装配、闭环决策、契约化与落库串成一轮回合。"""

    def __init__(
        self,
        storage,
        *,
        memory: Optional[Any] = None,
        llm: Optional[LLMCallable] = None,
        tier: Optional[str] = None,
        temperature: Optional[float] = None,
        rng: Optional[object] = None,
    ) -> None:
        self._storage = storage
        self._memory = memory
        self._llm = llm
        settings = get_settings()
        # 状态：消费方自读默认档位（对齐 Narrator），显式传入优先
        self._tier = tier or str(settings.get("context.director.llm_tier", DEFAULT_TIER))
        self._temperature = (
            temperature
            if temperature is not None
            else settings.get("context.director.temperature", None)
        )
        self._rng = rng

    def _resolve_llm(self):
        """运行时解析 LLM 入口：显式注入优先，缺省动态取 src.llm.call_llm 保留 monkeypatch。"""
        if self._llm is not None:
            return self._llm
        from src import llm as llm_module

        return getattr(llm_module, "call_llm", None)

    async def run_turn(
        self,
        world_id: str,
        action: str,
        *,
        turn_num: Optional[int] = None,
    ) -> NarrativeDirective:
        """执行一轮完整回合，返回《叙事决策大纲》；LLM 失败抛 AgentLoopError。

        turn_num 缺省取 storage.next_turn_num（单调自增）；
        流程：装配 bundle → 闭环决策（按需调用目录/切片/规则技能/检定工具 + present_directive 交卷）→
        契约化（state_changes 合并 collected_diffs）→ apply_turn_change 统一落库。
        """
        turn = (
            turn_num if turn_num is not None else self._storage.next_turn_num(world_id)
        )
        # 状态：回合开始读取原始战况与规范化记录态，供挂起攻击预置与战况变更判定
        raw_prev_combat = dict(self._storage.get_combat_runtime(world_id) or {})
        prev_combat = read_combat(self._storage, world_id)
        logger.info(
            "回合开始 world=%s turn=%s action=%s", world_id, turn, _brief(action)
        )
        # 状态：装配前仅等待前序后台局部结算，确保拿到最新活跃切片目录（零前置 LLM）
        await storylets_runtime.wait_pending_settlement(world_id)
        bundle = assemble(self._storage, world_id, action=action)
        # 状态：装配完成即发布四层 Token 预算事件，供 WebUI 观测上下文膨胀来源
        await get_trace_bus().publish(make_context_budget_event(
            bundle.token_budget,
            has_blueprint=bundle.has_blueprint,
            has_table_profile=bundle.has_table_profile,
            world_id=world_id,
            turn_num=turn,
        ))
        llm_fn = self._resolve_llm()
        # 状态：解析后的 llm 同时注入 runner 与工具闭环，档案官速查与主循环共用同一入口
        runner = build_default_runner(
            self._storage, memory=self._memory, rng=self._rng,
            llm=llm_fn, tier=self._tier,
        )
        # 状态：注册收尾工具兜底 handler（stop 收敛失效时的无害落点）
        runner.register(PRESENT_DIRECTIVE_NAME, _accept_directive)
        runner.reset_diffs()
        runner.reset_checks()
        runner.reset_combat_state()
        runner.reset_opened_storylets()
        # 状态：轮初将上一轮待响应攻击预置入 runner，玩家本轮声明防御时自动补齐静态参数
        if prev_combat.get("pending_attack"):
            runner.initial_pending_attack = dict(prev_combat["pending_attack"])
        result = await run_tool_loop(
            llm_fn,
            self._tier,
            bundle.messages,
            build_main_agent_schemas(),
            runner,
            world_id=world_id,
            turn_num=turn,
            temperature=self._temperature,
            stop_tool_name=PRESENT_DIRECTIVE_NAME,
            agent="director",
        )
        # 状态：LLM 失败或触顶未收敛 → 回合失败，抛错由上层处理
        if not result.final.is_ok:
            raise AgentLoopError(
                f"主 Agent 决策失败: {result.final.error or '未知错误'}"
            ) from None
        scene_state: Optional[dict] = None
        hidden_notes = ""
        combat_state: Optional[dict] = None
        if result.stop_call:
            # 状态：经 present_directive 正常交卷，提取导演手记（缺失时降级用最终文本）
            narrative = extract_narrative_directive(
                result.stop_call["arguments"],
                fallback=(result.final.text or "").strip(),
            )
            # 状态：终局信号（is_ending / ending_type）为模型权威的叙事字段，提取并归一化
            is_ending, ending_type = extract_ending(result.stop_call["arguments"])
            # 状态：时空坐标与隐性后果仅存契约与库，hidden_notes 绝不拼入手记
            scene_state = extract_scene_state(result.stop_call["arguments"])
            hidden_notes = extract_hidden_notes(result.stop_call["arguments"])
            combat_state = extract_combat_state(result.stop_call["arguments"])
            converged = True
        elif result.final.text:
            # 状态：模型直接文本收敛（未调收尾工具），以最终文本为导演手记降级
            narrative = result.final.text.strip()
            converged = False
            is_ending, ending_type = False, ""
        else:
            raise AgentLoopError("主 Agent 未产出任何决策文本")
        # 状态：统一落库（空 diff 也写轮，保证近程对话连续），state_diff 为程序权威
        context_data: dict = {
            "user": action,
            "assistant": narrative,
            "checks": runner.collected_checks,
        }
        if scene_state:  # 状态：携带 scene_state 触发 commit_turn 记录 prev_scene_state 并更新坐标
            context_data["scene_state"] = scene_state
        if hidden_notes:  # 状态：隐性后果入库供动态切片维护，绝不给 Narrator
            context_data["hidden_notes"] = hidden_notes
        if is_ending:  # 状态：终局轮持久化终局字段，供收尾管线与审计回查
            context_data["is_ending"] = True
            context_data["ending_type"] = ending_type
        # 状态：统一计算本轮最终战况记录态与脱战卸标 diff（同事务落 combat_runtime）
        if combat_state and combat_state.get("active") is False:
            next_combat_runtime: dict = {}
            off_diff = empty_diff()
            for entity in self._storage.get_entities(world_id):
                view_entity = apply_diffs_to_entity(entity, runner.collected_diffs)
                if BATTLE_TAG in (view_entity.get("tags") or []):
                    record_tag_change(off_diff, entity["id"], BATTLE_TAG, removed=True)
            if off_diff["tags"]:
                runner.collected_diffs.append(off_diff)
        else:
            base = runner.battlefield if runner.battlefield else raw_prev_combat
            next_combat_runtime = dict(base or {})
            if combat_state and combat_state.get("active") is True:
                next_combat_runtime["in_combat"] = True
            if runner.pending_attack:
                next_combat_runtime["in_combat"] = True
                next_combat_runtime["pending_attack"] = dict(runner.pending_attack)
                next_combat_runtime.pop("pending_reaction", None)
            elif runner.pending_attack_consumed or (
                combat_state and combat_state.get("clear_pending_attack")
            ):
                next_combat_runtime["pending_attack"] = None
                next_combat_runtime.pop("pending_reaction", None)
            if combat_state:
                if "round_num" in combat_state:
                    next_combat_runtime["round_num"] = combat_state["round_num"]
                if "notes" in combat_state:
                    next_combat_runtime["notes"] = combat_state["notes"]
            if next_combat_runtime.get("in_combat"):
                # 状态：叠加态实体表供本轮进度同步判定失能与行动顺位
                view_entities = {
                    entity["id"]: apply_diffs_to_entity(
                        entity, runner.collected_diffs
                    )
                    for entity in self._storage.get_entities(world_id)
                }
                newly_acted = []
                prev_actor = str(prev_combat.get("current_actor") or "").strip()
                # 状态：主动回合的 PC 非 combat_resolve 行动先于本轮后续敌方工具调用
                if (
                    prev_combat.get("in_combat")
                    and not prev_combat.get("pending_attack")
                    and prev_actor
                    and (view_entities.get(prev_actor) or {}).get("type") == "PC"
                    and prev_actor not in runner.acted_in_turn
                ):
                    newly_acted.append(prev_actor)
                newly_acted.extend(runner.acted_in_turn)
                if combat_state and combat_state.get("acted_ids"):
                    newly_acted.extend(combat_state["acted_ids"])
                next_combat_runtime = sync_round_progress(
                    next_combat_runtime,
                    view_entities,
                    newly_acted=newly_acted,
                    explicit_current=(combat_state or {}).get("current_actor"),
                    round_advanced=bool(
                        combat_state
                        and "round_num" in combat_state
                        and int(combat_state["round_num"])
                        > int(prev_combat.get("round_num") or 1)
                    ),
                )
        if next_combat_runtime != raw_prev_combat:
            context_data["combat_runtime"] = next_combat_runtime
        if runner.created_entity_ids:
            context_data["created_entity_ids"] = list(runner.created_entity_ids)
        record = apply_turn_change(
            self._storage,
            world_id,
            turn,
            diffs=runner.collected_diffs,
            context_data=context_data,
        )
        logger.info(
            "回合裁决完成 world=%s turn=%s converged=%s 工具调用=%d diffs=%d "
            "checks=%d is_ending=%s",
            world_id, turn, converged, len(result.tool_calls),
            len(runner.collected_diffs), len(runner.collected_checks), is_ending,
        )
        # 状态：发布导演手记事件到 TraceBus，供 WebUI 双 Agent 对比区实时渲染
        await get_trace_bus().publish(make_directive_event(
            narrative, world_id=world_id, turn_num=turn, agent="director",
        ))
        # 状态：本轮若调用了 start_combat，程序生成战斗开场公告（分界线 + 先攻顺序），
        # 透传 Narrator 在演播末尾正式宣告战斗开始
        combat_intro = ""
        if runner.battlefield:
            combat_intro = render_combat_intro(
                self._storage, world_id, runner.battlefield
            )
        # 状态：落库后读取最终战况与最新实体表，组装本轮回合脉络与状态条
        final_combat = read_combat(self._storage, world_id)
        latest_entities = {
            entity["id"]: entity for entity in self._storage.get_entities(world_id)
        }
        combat_ended = bool(
            prev_combat.get("in_combat") and not final_combat.get("in_combat")
        )
        combat_context = render_combat_narrator_context(
            self._storage, world_id, prev_combat, final_combat, latest_entities
        )
        combat_active = bool(
            runner.battlefield
            or runner.combat_resolved
            or raw_prev_combat.get("in_combat")
            or next_combat_runtime.get("in_combat")
        )
        # 状态：开战首轮已有 combat_intro 先攻表，不重复拼状态条
        combat_status_line = "" if combat_intro else render_combat_status_line(
            self._storage, world_id, final_combat, latest_entities
        )
        return NarrativeDirective(
            state_changes=record["state_diff"],
            narrative_directive=narrative,
            turn_num=turn,
            converged=converged,
            checks=runner.collected_checks,
            is_ending=is_ending,
            ending_type=ending_type,
            combat_intro=combat_intro,
            scene_state=scene_state,
            hidden_notes=hidden_notes,
            opened_storylets=list(runner.opened_storylets),
            combat_active=combat_active,
            combat_state=combat_state,
            combat_context=combat_context,
            combat_status_line=combat_status_line,
            combat_ended=combat_ended,
        )
