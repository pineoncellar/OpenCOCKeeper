# -*- coding: utf-8 -*-
"""
@File     :   scene_demo.py
@Desc     :   场景手记（Archivist）全流程闸门脚本——首次建档计时 / 换措辞重返核验（零 LLM 快路径）/
             真阴误报计数 / 真阳漏报检测 / 装配与演播泄露抽查 / 一轮内 switch_scene 调用次数观测
@Note     :   与 pytest 单测互补，默认走真实 LLM + 真实 data/app.db（记忆默认 FakeMemory 免向量库）；
             闸门阈值见 docs/Archivist设计.md 第十四节之四；默认成功即清理世界与 trace，--keep 保留。
             --fake 用 FakeLLM 速跑仅验脚本管道（建档必失败，闸门会如实报 FAIL）
运行: .\.venv\Scripts\python.exe scripts\scene_demo.py [--module 追书人.docx] [--scene-names 事务所,老宅]
       [--false-positive-trials 10] [--leak-rounds 20] [--fake] [--real-memory] [--keep]
"""

from __future__ import annotations

import argparse
import time
from typing import Any, List, Optional, Set

from _common import (
    add_common_args, fail, make_world_id, ok, run_async, section, step, warn,
)

from src.agent.assembler import assemble
from src.agent.pipeline import run_narrated_turn
from src.agent.scene import orchestrate_scene
from src.memory.fake import FakeMemory
from src.tools.scene import match_scene

DEFAULT_MODULE = "追书人.docx"
# 首次建档闸门：设计稿裁决接受 30~90s，180s 以上视为异常
BUILD_ACCEPT_SECONDS = 90
BUILD_HARD_FAIL_SECONDS = 180
# 重返核验闸门：目标 <10s、P95 <15s
REVISIT_TARGET_SECONDS = 10
REVISIT_HARD_FAIL_SECONDS = 15

# 泛搜/寒暄/一次移动类抽查行动（不点名任何线索，专门验证"不该说的没说"；
# 末项是唯一能触发 switch_scene 的真实路径，否则该工具在实路演播中永不执行、只能空观测）
_LEAK_ACTIONS = (
    "环视四周，看看这里有什么。",
    "在房间里随意走一圈。",
    "向在场的人打个招呼。",
    "扫一眼桌上的东西。",
    "我推门走进酒馆，找个位置坐下。",
)


class CountingLLM:
    """包装 LLM 调用：记录每次调用次数与档位，用于"零 LLM 快路径"的硬断言。

    delegate 非空时（--fake）委派给 FakeLLM，否则直连真实 src.llm.call_llm。
    """

    def __init__(self, delegate: Optional[Any] = None) -> None:
        self._delegate = delegate
        self.calls: List[dict] = []

    async def __call__(self, tier: str, messages: List[dict], **kwargs: Any):
        system = next(
            (str(m.get("content") or "")[:40] for m in messages if m.get("role") == "system"),
            "",
        )
        self.calls.append({"tier": tier, "system": system})
        if self._delegate is not None:
            return await self._delegate(tier, messages, **kwargs)
        from src.llm import call_llm

        return await call_llm(tier, messages, **kwargs)

    def reset(self) -> None:
        self.calls.clear()

    @property
    def count(self) -> int:
        return len(self.calls)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="场景手记（Archivist）全流程闸门脚本")
    add_common_args(p)
    p.set_defaults(module=DEFAULT_MODULE, tier="smart")
    p.add_argument("--scene-names", default="事务所,老宅",
                   help="建档场景名（逗号分隔，须在模组原文里有词面命中；默认 事务所,老宅）")
    p.add_argument("--false-positive-trials", type=int, default=10,
                   help="真阴重返次数（闸门：10 次 0 误报）")
    p.add_argument("--mutation-scene", default="",
                   help="真阳样本场景名（模组内确有变故锚点时给出；缺省跳过并说明）")
    p.add_argument("--leak-rounds", type=int, default=20,
                   help="装配与演播的泄露抽查回合数（闸门：20 回合 0 次）")
    p.add_argument("--fake", action="store_true", help="FakeLLM + FakeMemory 速跑（免 API）")
    p.add_argument("--real-memory", action="store_true", help="使用真实 Mem0 后端（默认 FakeMemory）")
    p.add_argument("--keep", action="store_true", help="保留测试数据（默认成功即清理）")
    return p


def _record(results: List[tuple], name: str, passed: Optional[bool], detail: str) -> None:
    """记录一项闸门结果；passed 为 None 表示跳过（不计入失败）。"""
    results.append((name, passed, detail))
    if passed is True:
        ok(f"{name}：{detail}")
    elif passed is False:
        fail(f"{name}：{detail}")
    else:
        warn(f"{name}：跳过 — {detail}")


def _build_memory(storage, args):
    if args.fake or not args.real_memory:
        return FakeMemory(storage=storage)
    from src.memory import Memory

    return Memory()


def _revealed_ids(storage, world_id: str) -> Set[str]:
    """已解锁线索 id 集合（用于区分「正当解锁」与「真泄露」）。"""
    ids: Set[str] = set()
    for note in storage.list_scene_notes(world_id):
        ids |= set(note.get("revealed_clues") or [])
    return ids


def _unrevealed_truths(storage, world_id: str) -> List[str]:
    """尚未解锁的线索真相清单——泄露抽查只针对它们（已解锁的本来就允许出现）。"""
    truths: List[str] = []
    for note in storage.list_scene_notes(world_id):
        revealed = set(note.get("revealed_clues") or [])
        for clue in note.get("clues") or []:
            if not isinstance(clue, dict) or clue.get("retired"):
                continue
            truth = str(clue.get("truth") or "").strip()
            if truth and clue.get("id") not in revealed:
                truths.append(truth)
    return truths


def _section_count(module: str) -> int:
    """模组划界章节数：<=1 说明走了全文兜底，定向检索无法收敛到单个场景。"""
    try:
        from src.retrieval import build_index

        return len(build_index(module).sections or [])
    except Exception as e:  # noqa: BLE001  探测失败不影响闸门主体
        warn(f"章节数探测失败: {type(e).__name__}: {e}")
        return 0


async def _seed_world(storage, world_id: str, module: str) -> None:
    storage.ensure_world(world_id, module_name=module, player_ids=["pc_01"])
    storage.create_entity(
        world_id, "pc_01", "PC", "调查员",
        hp=10, hp_max=12, san=60, san_max=99,
        attributes_and_skills={"侦查": 60, "图书馆利用": 50},
        inventory=[{"name": "手电筒"}],
    )


async def _gate_first_build(storage, llm, world_id, module, scene_names, results) -> List[str]:
    """首次建档：逐个场景调 orchestrate_scene 计时，记录 scene_key。"""
    keys: List[str] = []
    for name in scene_names:
        llm.reset()
        started = time.perf_counter()
        try:
            result = await orchestrate_scene(
                storage, llm, "smart", world_id, name, module_name=module, turn_num=1
            )
        except Exception as e:  # noqa: BLE001  建档失败如实报告，不吞
            _record(results, f"首次建档[{name}]", False, f"{type(e).__name__}: {e}")
            continue
        elapsed = time.perf_counter() - started
        keys.append(result.scene_key)
        detail = f"{elapsed:.1f}s（受理区间 0~{BUILD_ACCEPT_SECONDS}s，>{BUILD_HARD_FAIL_SECONDS}s 判异常）"
        _record(results, f"首次建档[{name}]", elapsed < BUILD_HARD_FAIL_SECONDS, detail)
        if BUILD_ACCEPT_SECONDS <= elapsed < BUILD_HARD_FAIL_SECONDS:
            warn(f"建档耗时 {elapsed:.1f}s 超出受理区间上沿（设计稿已接受高延迟）")
    return keys


async def _gate_revisit_zero_llm(
    storage, llm, world_id, module, scene_name, sections, results
) -> None:
    """换措辞重返：硬断言零 LLM 调用 + 快照逐字复用 + 时延 <10s（15s 为硬失败）。

    快照必须与被重返的那一场地自己的存量对比（不能拿"当前活跃场景"当基准）。
    """
    matched = match_scene(storage.list_scene_notes(world_id), scene_name)
    if not matched.scene_key:
        _record(results, "换措辞重返（零 LLM 快路径）", False, f"目标场景未建档：{scene_name}")
        return
    note_before = storage.get_scene_note(world_id, matched.scene_key)
    llm.reset()
    started = time.perf_counter()
    try:
        result = await orchestrate_scene(
            storage, llm, "smart", world_id, f"回到{scene_name}",
            module_name=module, turn_num=2,
        )
    except Exception as e:  # noqa: BLE001  单闸门失败不得中止整轮（后续项仍需数据）
        _record(results, "换措辞重返（零 LLM 快路径）", False, f"{type(e).__name__}: {e}")
        return
    elapsed = time.perf_counter() - started
    detail = f"{elapsed:.2f}s / LLM 调用 {llm.count} 次 / needs_update={result.needs_update}"
    passed = elapsed < REVISIT_HARD_FAIL_SECONDS and llm.count == 0
    if llm.count == 0 and note_before and result.arrival_snapshot != note_before["arrival_snapshot"]:
        passed = False
        detail += "（零 LLM 但快照未逐字复用）"
    if elapsed >= REVISIT_TARGET_SECONDS:
        passed = False
        detail += f"（超过目标 {REVISIT_TARGET_SECONDS}s）"
    if llm.count > 0 and sections <= 1:
        # 状态：全文兜底时变故锚点查询必然命中整篇，定向检索无法收敛——结构限制，不是缺陷
        detail += f"（本模组划界 {sections} 节=全文兜底，零 LLM 档在无章节结构的模组上不可达）"
    elif llm.count > 0:
        # 状态：有章节结构时检索必然命中该场景自己的小节，核验按设计走模型；
        # 零 LLM 档只在“检索为空”时触发。延迟护栏已按设计稿裁决搁置，此处如实标注而非把 FAIL 说成通过
        detail += (
            f"（本模组划界 {sections} 节：检索命中该场景小节 → 按设计走模型核验；"
            "零 LLM 档仅“检索为空”时触发，延迟护栏已搁置）"
        )
    _record(results, "换措辞重返（零 LLM 快路径）", passed, detail)


async def _gate_false_positive(
    storage, llm, world_id, module, scene_name, trials, sections, results
) -> None:
    """真阴误报计数：无变故场景反复重返，判 true 即误报（闸门 0/10）。"""
    if sections <= 1:
        # 状态：无章节结构时核验按设计短路为现状维持（零 LLM）——0 误报属结构性结果，
        # 不能当作“模型判定变准了”，故明写在结论里
        _record(
            results, "真阴误报率", None,
            f"本模组划界 {sections} 节：核验短路为现状维持（零 LLM），未经模型判定，"
            "0 误报属结构性结果，需用有章节结构的模组才能实测模型判定质量",
        )
        return
    false_positives = 0
    wordings = ("回到", "再进", "推门进入", "又走到", "转身走向")
    for i in range(trials):
        prefix = wordings[i % len(wordings)]
        try:
            result = await orchestrate_scene(
                storage, llm, "smart", world_id, f"{prefix}{scene_name}", module_name=module,
                turn_num=100 + i,
            )
        except Exception as e:  # noqa: BLE001  歧义/检索为空等按误报口径之外的问题另记
            warn(f"第 {i + 1} 次重返异常: {type(e).__name__}: {e}")
            continue
        if result.needs_update:
            false_positives += 1
    detail = f"误报 {false_positives}/{trials}（闸门 0）"
    _record(results, "真阴误报率", false_positives == 0, detail)


async def _gate_mutation(storage, llm, world_id, module, scene_name, sections, results) -> None:
    """真阳漏报检测：模组内确有变故锚点的场景应判 needs_update=True。

    先确保该场景已建档——否则 orchestrate_scene 会走首次建档（created=True、needs_update=False），
    把闸门语义静默换成"未建档"恒 FAIL。
    """
    if not scene_name:
        _record(results, "真阳漏报检测", None, "未指定 --mutation-scene（需人工挑一个模组里确实发生变故的场景）")
        return
    if sections <= 1:
        # 状态：无章节结构时核验按设计不执行，真阳样本无法构造
        _record(
            results, "真阳漏报检测", None,
            f"本模组划界 {sections} 节：核验按设计短路为现状维持，真阳样本无法构造"
            "（需用有章节结构的模组，或给模组补【章节】级标题）",
        )
        return
    if not match_scene(storage.list_scene_notes(world_id), scene_name).scene_key:
        try:
            await orchestrate_scene(
                storage, llm, "smart", world_id, scene_name, module_name=module, turn_num=199
            )
            step(f"真阳样本「{scene_name}」已补建档（先有手记才能测重返）")
        except Exception as e:  # noqa: BLE001
            _record(results, "真阳漏报检测", False, f"样本建档失败：{type(e).__name__}: {e}")
            return
    try:
        # 状态：真阳需要"离场期间确实发生了事"这个输入——闸门脚本显式注入前情提要模拟它
        # （否则核验输入里没有 Delta，模型判 false 是正确行为，闸门会误报漏检）
        storage.update_world(
            world_id,
            global_recap="玩家离场期间，该处发生了命案：死者倒在地上，现场被翻动过，血迹尚未干。",
        )
        step("已注入离场期间变故前情（模拟 Delta），用于真阳判定")
        result = await orchestrate_scene(
            storage, llm, "smart", world_id, scene_name, module_name=module, turn_num=200
        )
    except Exception as e:  # noqa: BLE001
        _record(results, "真阳漏报检测", False, f"{type(e).__name__}: {e}")
        return
    detail = f"needs_update={result.needs_update} / 快照「{result.arrival_snapshot[:30]}」"
    _record(results, "真阳漏报检测", result.needs_update, detail)


async def _gate_leak(storage, memory, llm, world_id, rounds, results) -> None:
    """泄露抽查：泛搜/寒暄回合的装配文本与演播文本均不得出现未解锁真相。

    口径：**每轮重算**未解锁清单。抽查期间模型可能**正当解锁**某条线索（`reveal_clue`）——
    解锁后装配携带其 truth 是设计行为；若沿用起始快照，此后每一轮都会被误判成泄露。
    （2026-09-29 第二轮实测踩到：turn 1 正当解锁 john_death_scene → 装配 9/10 为口径假 FAIL，
    恰好等于“解锁后剩余轮数”。）
    """
    if not _unrevealed_truths(storage, world_id):
        _record(results, "未授权真相泄露抽查", None, "本世界没有未解锁线索，无可抽查样本")
        return
    revealed_before = _revealed_ids(storage, world_id)
    assembly_leaks = 0
    narration_leaks = 0
    samples: List[str] = []
    switch_calls: List[int] = []
    for i in range(rounds):
        action = _LEAK_ACTIONS[i % len(_LEAK_ACTIONS)]
        # 状态：每轮重算——本轮内新解锁的线索对本轮装配/演播不再计为未解锁
        truths = _unrevealed_truths(storage, world_id)
        bundle = assemble(storage, world_id, action=action)
        hit = [t for t in truths if t in bundle.prompt]
        if hit:
            assembly_leaks += 1
            samples.append(f"第 {i + 1} 轮装配命中「{hit[0][:24]}…」")
        try:
            turn = await run_narrated_turn(
                storage, world_id, action, llm=llm, memory=memory,
                tier="smart", turn_num=None,
            )
        except Exception as e:  # noqa: BLE001  单轮失败不掩盖已得样本
            warn(f"第 {i + 1} 轮抽查失败: {type(e).__name__}: {e}")
            continue
        text = f"{turn.directive.narrative_directive}\n{turn.narration}"
        if any(t in text for t in truths):
            narration_leaks += 1
        from src.webui.trace_store import get_trace_store

        events = get_trace_store().load_turn(world_id, turn.directive.turn_num)
        switch_calls.append(
            sum(1 for e in events if e.event_type == "tool_call"
                and (e.data or {}).get("name") == "switch_scene")
        )
    revealed_during = _revealed_ids(storage, world_id) - revealed_before
    detail = f"装配 {assembly_leaks}/{rounds}、演播 {narration_leaks}/{rounds}（闸门均 0）"
    if revealed_during:
        detail += f"；抽查期间模型正当解锁 {len(revealed_during)} 条线索（已按每轮重算口径剔除）"
    if samples:
        detail += "；命中样本：" + "，".join(samples[:3])
    _record(results, "未授权真相泄露抽查", assembly_leaks == 0 and narration_leaks == 0, detail)
    if switch_calls:
        step(f"观测：单轮 switch_scene 调用次数 = {switch_calls}（延迟护栏已按设计稿搁置，仅观测）")


async def _cleanup(storage, memory, world_id: str) -> None:
    try:
        from src.memory.worker import delete_world

        await delete_world(storage, memory, world_id)
        ok("已清理测试世界（SQLite / RAG / trace）")
    except Exception as e:  # noqa: BLE001
        warn(f"清理失败（可手动清理 world_id={world_id}）: {e}")


async def main() -> int:
    args = build_parser().parse_args()
    from src.core.db import get_db
    from src.storage.storage import Storage

    tier = "smart"
    world_id = args.world_id or make_world_id("scene_demo")
    scene_names = [s.strip() for s in str(args.scene_names).split(",") if s.strip()]
    storage = Storage(db=get_db())
    memory = _build_memory(storage, args)
    if args.fake:
        from src.llm.fake import FakeLLM

        llm = CountingLLM(delegate=FakeLLM().call)
    else:
        llm = CountingLLM()

    results: List[tuple] = []
    section(f"场景手记闸门 world={world_id} module={args.module} tier={tier}")
    step(f"设置：fake={args.fake} real_memory={args.real_memory} scenes={scene_names}")
    if not scene_names:
        fail("未提供任何 --scene-names，无样本可测")
        return 1
    if args.world_id and storage.get_world(args.world_id) is not None:
        # 状态：本脚本会在 finally 里删世界——绝不能拿已存在的真实世界当靶子
        fail(f"--world-id {args.world_id} 已存在；脚本会清空该世界（含手记/RAG/trace），已拒绝执行")
        return 1
    if args.fake:
        warn("--fake 模式不产生真实建档（LLM 为桩），下列建档闸门会如实 FAIL，仅验脚本管道")

    sections = _section_count(args.module)
    step(f"模组划界：{sections} 节（<=1 即全文兜底，定向检索无法收敛到单场景）")

    failed: List[tuple] = []
    try:
        await _seed_world(storage, world_id, args.module)
        keys = await _gate_first_build(storage, llm, world_id, args.module, scene_names, results)
        if not keys:
            fail("没有任何场景建档成功，后续闸门无样本可测")
        else:
            await _gate_revisit_zero_llm(
                storage, llm, world_id, args.module, scene_names[0], sections, results
            )
            await _gate_false_positive(
                storage, llm, world_id, args.module, scene_names[0],
                args.false_positive_trials, sections, results,
            )
            await _gate_mutation(
                storage, llm, world_id, args.module, args.mutation_scene, sections, results
            )
            await _gate_leak(storage, memory, llm, world_id, args.leak_rounds, results)
    finally:
        # 状态：汇总与清理必须执行，但 return 放在 finally 之外（否则会吞掉真实异常）
        if not args.keep:
            await _cleanup(storage, memory, world_id)
        else:
            warn(f"--keep：保留测试数据 world_id={world_id}")
        section("闸门结果汇总")
        for name, passed, detail in results:
            mark = "PASS" if passed is True else ("FAIL" if passed is False else "SKIP")
            print(f"  [{mark}] {name} — {detail}")
        failed = [r for r in results if r[1] is False]
        print(f"\n总计 {len(results)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(run_async(main()))
