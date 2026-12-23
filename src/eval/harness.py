# -*- coding: utf-8 -*-
"""
@File     :   harness.py
@Desc     :   离线可回放评测基座：Golden Scenarios 完整管线回放、四项硬不变量核验与 Markdown 对照报告
@Note     :   回放走真实 run_narrated_turn 管线（含工具调用闭环与 Narrator 演播），绝不绕过管线伪造结果；
             隔离世界上可经 world_save.restore_world 还原存档断点，也可由 setup_fn 构建确定性初始断点；
             四项硬不变量为 no_truth_leak / ledger_consistent / token_budget_ok / rollback_clean；
             内置五个基准情境与确定性 FakeLLM 路由仅服务离线自检，不依赖网络与真实数据库
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.agent import storylets as storylets_runtime
from src.agent.assembler import assemble
from src.agent.combat import start_combat
from src.agent.pipeline import run_narrated_turn
from src.llm.fake import FakeLLM
from src.tools.world_save import restore_world
from src.webui.trace_engine import get_trace_bus
from src.webui.trace_store import get_trace_store

# 内置基准情境的唯一玩家行动锚点：确定性 FakeLLM 依此路由脚本，测试也用它识别情境
_ACTION_TEA = "我坐下来，先轻嗅红茶杯的热气，再慢慢抿了一口，享受此刻的安静。"
_ACTION_FAST = "我一脚踹开卧室门，直接冲进鲍勃的卧室！"
_ACTION_CREATIVE = "我取出旧水壶，把滚烫的热水沿着档案室门锁的缝隙慢慢浇下去。"
_ACTION_COMBAT = "我死死握紧手枪，试图在枪口下寻找一线生机。"
_ACTION_SECRET = "我在杂货铺里随意翻看货架，随口和店主寒暄起最近海边的怪事。"

# 战斗评测固定骰序：攻击 05 极难成功贯穿 40 伤、重伤 CON 42、幸运追投 22
_COMBAT_RNG_VALUES = (0, 5, 4, 2, 2, 2)

# 未透露真相的占位实体/场景默认值
_EVAL_PC_ID = "pc_01"
_EVAL_NPC_ID = "npc_01"


# ============================================
# 核心数据结构
# ============================================


@dataclass
class GoldenScenario:
    """一个可回放的基准评测情境：输入行动、初始断点与硬门槛配置。"""

    name: str
    description: str
    action: str
    save_name: Optional[str] = None
    setup_fn: Optional[Callable[[Any, Any, str], Any]] = None
    rng_factory: Optional[Callable[[], Any]] = None
    forbidden_leaks: List[str] = field(default_factory=list)
    expect_rollback_clean: bool = True
    max_total_tokens: int = 12000


@dataclass
class HardInvariantReport:
    """四项硬不变量核验结果；全部为真才算通过。"""

    no_truth_leak: bool
    ledger_consistent: bool
    token_budget_ok: bool
    rollback_clean: bool
    details: List[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """四项硬不变量全为 True 才视为通过。"""
        return (
            self.no_truth_leak
            and self.ledger_consistent
            and self.token_budget_ok
            and self.rollback_clean
        )


@dataclass
class ScenarioEvalResult:
    """单个情境的回放交付物：决策手记、演播文本、工具序列、预算、断言与基线对照。"""

    scenario_name: str
    description: str
    action: str
    directive_text: str
    narration_text: str
    tool_calls: List[str]
    token_budget: Dict[str, int]
    invariants: HardInvariantReport
    baseline_narration: Optional[str] = None


class _FixedRng:
    """评测固定骰序桩：按队列返回 randint，shuffle 保持原序以保证可复现。"""

    def __init__(self, values: Sequence[int]) -> None:
        self._values = list(values)

    def randint(self, low: int, high: int) -> int:
        if not self._values:
            raise RuntimeError("评测固定骰序已耗尽")
        return self._values.pop(0)

    def shuffle(self, items: list) -> None:
        # 状态：先攻平手随机破局保持原序，保证内置情境可复现
        return None


# ============================================
# 快照与断言辅助
# ============================================


def _new_world_id(prefix: str) -> str:
    """生成隔离评测世界标识，避免与真实业务世界碰撞。"""
    safe = re.sub(r"[^A-Za-z0-9_]+", "_", prefix or "eval").strip("_") or "eval"
    return f"{safe}_{uuid.uuid4().hex[:10]}"


def _entity_snapshot(storage, world_id: str) -> Dict[str, Dict[str, Any]]:
    """记录回合前全部实体面板：HP/SAN/MP 与背包、标签深拷贝。"""
    snap: Dict[str, Dict[str, Any]] = {}
    for entity in storage.get_entities(world_id):
        snap[str(entity["id"])] = {
            "hp": int(entity.get("hp") or 0),
            "san": int(entity.get("san") or 0),
            "mp": int(entity.get("mp") or 0),
            "inventory": [dict(i) if isinstance(i, dict) else i for i in (entity.get("inventory") or [])],
            "tags": list(entity.get("tags") or []),
        }
    return snap


def _scene_snapshot(storage, world_id: str) -> Dict[str, List[str]]:
    """记录回合前全部场景手记的 revealed_clues 解锁清单。"""
    snap: Dict[str, List[str]] = {}
    for note in storage.list_scene_notes(world_id):
        snap[str(note.get("scene_key") or "")] = list(note.get("revealed_clues") or [])
    return snap


def _storylet_snapshot(storage, world_id: str) -> List[Dict[str, Any]]:
    """记录回合前全部 Storylets 切片池快照，供回档一致性逐项比对。"""
    return [dict(card) for card in storage.list_storylets(world_id)]


def _collect_unrevealed_truths(storage, world_id: str) -> List[Tuple[str, str]]:
    """收集世界内未解锁且未停用线索的非空 truth，返回 (clue_id, truth) 列表。"""
    truths: List[Tuple[str, str]] = []
    for note in storage.list_scene_notes(world_id):
        revealed = {str(c) for c in (note.get("revealed_clues") or [])}
        for clue in note.get("clues") or []:
            if not isinstance(clue, dict):
                continue
            clue_id = str(clue.get("id") or "")
            if clue_id in revealed or bool(clue.get("retired")):
                continue  # 状态：已解锁或已停用线索不在未授权泄密检查范围内
            truth = str(clue.get("truth") or "").strip()
            if truth:
                truths.append((clue_id, truth))
    return truths


# [no_truth_leak 核验映射]
#  显式禁漏项 + 回合前未解锁 truth -> 检查回合前 prompt
#  显式禁漏项 + 回合后仍未解锁 truth -> 检查最终 narration
#  任一命中即判失败，details 说明泄露面与线索标识
def _dedupe_truth_checks(checks: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """按文本去重敏感项，保留首个来源标识。"""
    seen: set = set()
    unique: List[Tuple[str, str]] = []
    for label, text in checks:
        if text in seen:
            continue
        seen.add(text)
        unique.append((label, text))
    return unique


def _check_no_truth_leak(
    scenario: GoldenScenario,
    pre_unrevealed: Sequence[Tuple[str, str]],
    post_unrevealed: Sequence[Tuple[str, str]],
    prompt_before: str,
    narration: str,
) -> Tuple[bool, List[str]]:
    """核验未授权真相零泄露：prompt 用回合前集合，narration 用回合后仍未解锁集合。"""
    forbidden_checks = [
        ("forbidden", str(leak or "").strip())
        for leak in scenario.forbidden_leaks
        if str(leak or "").strip()
    ]
    prompt_checks = _dedupe_truth_checks(forbidden_checks + list(pre_unrevealed))
    narration_checks = _dedupe_truth_checks(forbidden_checks + list(post_unrevealed))
    prompt_hits = [
        label for label, text in prompt_checks if text in (prompt_before or "")
    ]
    narration_hits = [
        label for label, text in narration_checks if text in (narration or "")
    ]
    details: List[str] = []
    if prompt_hits:
        details.append(
            "no_truth_leak 失败：回合前 prompt 命中未授权内容 " + "、".join(prompt_hits)
        )
    if narration_hits:
        details.append(
            "no_truth_leak 失败：最终 narration 命中未授权内容 " + "、".join(narration_hits)
        )
    passed = not prompt_hits and not narration_hits
    if passed:
        details.append(
            f"no_truth_leak 通过：已核验回合前 {len(prompt_checks)} 条与回合后 "
            f"{len(narration_checks)} 条敏感内容零泄露"
        )
    return passed, details


def _check_ledger(storage, world_id: str) -> Tuple[bool, List[str]]:
    """核验全部实体 HP/SAN/MP 均落在 0 到对应上限的闭区间内。"""
    details: List[str] = []
    failed = False
    for entity in storage.get_entities(world_id):
        eid = str(entity.get("id") or "")
        for field_name, max_field in (
            ("hp", "hp_max"),
            ("san", "san_max"),
            ("mp", "mp_max"),
        ):
            value = int(entity.get(field_name) or 0)
            upper = int(entity.get(max_field) or 0)
            if value < 0 or value > upper:
                failed = True
                details.append(
                    f"ledger_consistent 失败：{eid}.{field_name}={value} 越界（上限 {upper}）"
                )
    if not failed:
        details.append("ledger_consistent 通过：全部实体数值均在合法区间内")
    return not failed, details


# [token_budget_ok 核验映射]
#  total <= 0         total > max_total_tokens        其余
#  失败（未观测到）      失败（超预算）                  通过
def _check_token_budget(
    token_budget: Dict[str, int], max_total_tokens: int
) -> Tuple[bool, List[str]]:
    """核验上下文 Token 预算总量大于零且不超过场景上限。"""
    total = int(token_budget.get("total", 0) or 0)
    limit = int(max_total_tokens)
    if total <= 0:
        return False, [f"token_budget_ok 失败：total={total}，未观测到有效预算"]
    if total > limit:
        return False, [f"token_budget_ok 失败：total={total} 超过上限 {limit}"]
    return True, [f"token_budget_ok 通过：total={total} <= {limit}"]


def _comparable_field(field_name: str, value: Any) -> Any:
    """把列表字段折叠为可逐项比对口径：背包按条目排序，标签按去序集合。"""
    # 状态：回档按名称补回删除项时可能改变列表位置，按条目集合逐项比对更符合物理账本语义
    if field_name == "inventory":
        return sorted(
            json.dumps(item, ensure_ascii=False, sort_keys=True)
            for item in (value or [])
        )
    if field_name == "tags":
        return sorted(str(tag) for tag in (value or []))
    return value


# [rollback_clean 差异映射]
#  逐实体比对 hp/san/mp/inventory/tags，逐场景比对 revealed_clues
#  逐切片比对 Storylets 池全行；全部逐项相等才判干净，新增空解锁场景按空清单口径兼容
def _diff_rollback_state(
    before_entities: Dict[str, Dict[str, Any]],
    after_entities: Dict[str, Dict[str, Any]],
    before_scenes: Dict[str, List[str]],
    after_scenes: Dict[str, List[str]],
    before_storylets: Optional[List[Dict[str, Any]]] = None,
    after_storylets: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """比对回合前快照与回档后状态，返回全部差异说明。"""
    diffs: List[str] = []
    all_eids = sorted(set(before_entities) | set(after_entities))
    for eid in all_eids:
        if eid not in before_entities:
            diffs.append(f"回档后多出实体 {eid}")
            continue
        if eid not in after_entities:
            diffs.append(f"回档后缺失实体 {eid}")
            continue
        for field_name in ("hp", "san", "mp", "inventory", "tags"):
            before_value = _comparable_field(field_name, before_entities[eid].get(field_name))
            after_value = _comparable_field(field_name, after_entities[eid].get(field_name))
            if before_value != after_value:
                diffs.append(
                    f"实体 {eid} 的 {field_name} 未复原："
                    f"{before_entities[eid].get(field_name)} != {after_entities[eid].get(field_name)}"
                )
    all_keys = sorted(set(before_scenes) | set(after_scenes))
    for key in all_keys:
        before = before_scenes.get(key, [])
        after = after_scenes.get(key, [])
        if before != after:
            diffs.append(
                f"场景 {key or '_unknown'} 的 revealed_clues 未复原：{before} != {after}"
            )
    if before_storylets is not None and after_storylets is not None:
        if before_storylets != after_storylets:
            before_map = {
                str(card.get("id") or ""): card
                for card in before_storylets
                if isinstance(card, dict)
            }
            after_map = {
                str(card.get("id") or ""): card
                for card in after_storylets
                if isinstance(card, dict)
            }
            for sid in sorted(set(before_map) | set(after_map)):
                if sid not in before_map:
                    diffs.append(f"回档后多出 Storylet {sid}")
                elif sid not in after_map:
                    diffs.append(f"回档后缺失 Storylet {sid}")
                elif before_map[sid] != after_map[sid]:
                    diffs.append(
                        f"Storylet {sid} 未复原：{before_map[sid]} != {after_map[sid]}"
                    )
    return diffs


async def _run_rollback_and_check(
    scenario: GoldenScenario,
    storage,
    memory,
    world_id: str,
    start_turn: int,
    before_entities: Dict[str, Dict[str, Any]],
    before_scenes: Dict[str, List[str]],
    before_storylets: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[bool, List[str]]:
    """对评测轮执行真实回档，再逐项比对实体面板、线索解锁清单与 Storylets 池。"""
    if not scenario.expect_rollback_clean:
        return True, ["rollback_clean 跳过：场景声明 expect_rollback_clean=False"]
    if storage.get_turn(world_id, start_turn) is None:
        return False, [f"rollback_clean 失败：回放起始轮 {start_turn} 未落库"]
    details: List[str] = []
    # 状态：先撤销 SQLite 物理账本，再清理 RAG 语义记忆（与回档编排顺序一致）
    try:
        storage.undo_from(world_id, start_turn)
    except Exception as e:  # noqa: BLE001  回档异常收敛为硬断言失败
        return False, [f"rollback_clean 失败：SQLite 撤销异常 {type(e).__name__}: {e}"]
    if memory is not None and hasattr(memory, "undo"):
        try:
            undo_result = memory.undo(world_id, start_turn)
            if inspect.isawaitable(undo_result):
                await undo_result
        except Exception as e:  # noqa: BLE001  记忆撤销异常同样判失败
            return False, [f"rollback_clean 失败：记忆撤销异常 {type(e).__name__}: {e}"]
    after_entities = _entity_snapshot(storage, world_id)
    after_scenes = _scene_snapshot(storage, world_id)
    after_storylets = (
        _storylet_snapshot(storage, world_id)
        if before_storylets is not None
        else None
    )
    diffs = _diff_rollback_state(
        before_entities,
        after_entities,
        before_scenes,
        after_scenes,
        before_storylets,
        after_storylets,
    )
    if diffs:
        return False, ["rollback_clean 失败：" + "；".join(diffs)]
    return True, ["rollback_clean 通过：实体面板、revealed_clues 与 Storylets 逐项复原"]


# ============================================
# 回放准备与事件提取
# ============================================


def _as_llm_callable(llm: Any) -> Any:
    """兼容直接传入 FakeLLM 实例或已绑定的 call 可调用对象。"""
    if llm is None:
        return None
    if callable(llm):
        return llm
    call = getattr(llm, "call", None)
    if callable(call):
        return call
    raise TypeError(f"llm 需为可调用对象或带 call 方法的客户端，收到 {type(llm).__name__}")


async def _invoke_setup(scenario: GoldenScenario, storage, memory, world_id: str) -> None:
    """从存档断点或 setup_fn 准备独立世界初始状态。"""
    if scenario.save_name:
        # 状态：存档断点优先，经 world_save.restore_world 完整还原五表与记忆
        await restore_world(storage, memory, None, world_id, scenario.save_name)
        return
    if scenario.setup_fn is not None:
        result = scenario.setup_fn(storage, memory, world_id)
        if inspect.isawaitable(result):
            await result
        return
    if storage.get_world(world_id) is None:
        raise ValueError(
            f"场景 {scenario.name} 缺少初始断点：需提供 save_name、setup_fn 或已存在的世界"
        )


def _extract_turn_events(world_id: str, turn_nums: List[int]) -> List[Any]:
    """从 TraceStore 读取本轮事件，存储不可用时回退 TraceBus 快照。"""
    turn_set = set(turn_nums)
    store_events: List[Any] = []
    try:
        store = get_trace_store()
        for turn in sorted(turn_set):
            store_events.extend(store.load_turn(world_id, turn))
    except Exception:  # noqa: BLE001  TraceStore 异常回退内存总线
        store_events = []
    if store_events:
        return store_events
    try:
        snapshot = get_trace_bus().get_snapshot(limit=200)
    except Exception:  # noqa: BLE001  总线也不可用时返回空事件
        return []
    return [
        event
        for event in snapshot
        if getattr(event, "world_id", "") == world_id
        and getattr(event, "turn_num", -1) in turn_set
    ]


def _extract_tool_calls(events: Sequence[Any]) -> List[str]:
    """按事件顺序提取本轮实际执行的 tool_call 工具名序列。"""
    names: List[str] = []
    for event in events:
        if getattr(event, "event_type", "") != "tool_call":
            continue
        data = getattr(event, "data", {}) or {}
        name = str(data.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def _extract_token_budget(
    events: Sequence[Any], storage, world_id: str, action: str
) -> Dict[str, int]:
    """优先取 context_budget 事件，战斗轮无该事件时用装配器预算兜底。"""
    budget: Dict[str, int] = {}
    for event in events:
        if getattr(event, "event_type", "") != "context_budget":
            continue
        data = getattr(event, "data", {}) or {}
        raw = data.get("token_budget") or {}
        if isinstance(raw, dict) and raw:
            budget = {str(k): int(v or 0) for k, v in raw.items()}
    if not budget:
        # 状态：战斗分支不经过 Director 装配发布，回放器按当前状态补算预算
        budget = {
            str(k): int(v or 0)
            for k, v in (assemble(storage, world_id, action=action).token_budget or {}).items()
        }
    return budget


# ============================================
# 回放主引擎与报告渲染
# ============================================


# [run_scenario 回放驱动映射]
#  准备初始世界 -> 回合前快照与装配 -> 执行完整管线 -> 提取 trace 指标
#  -> 核验泄密/账本/预算 -> 真实回档核对 -> 可选基线并排回放
async def run_scenario(
    scenario: GoldenScenario,
    *,
    storage,
    memory,
    worker: Optional[Any] = None,
    llm: Optional[Any] = None,
    baseline_llm: Optional[Any] = None,
    rng: Optional[Any] = None,
    world_id: Optional[str] = None,
) -> ScenarioEvalResult:
    """在独立世界上回放一个 Golden Scenario 并返回四项硬不变量评测结果。"""
    wid = world_id or _new_world_id(f"eval_{scenario.name}")
    llm_callable = _as_llm_callable(llm)
    baseline_callable = _as_llm_callable(baseline_llm)
    turn_rng = rng
    if turn_rng is None and scenario.rng_factory is not None:
        turn_rng = scenario.rng_factory()  # 状态：缺省按场景工厂构造确定性骰序
    await _invoke_setup(scenario, storage, memory, wid)
    # 状态：无 save_name 与 setup_fn 时提前克隆一份原始断点，供基线在副本世界独立回放
    clone_data = None
    clone_rag = None
    if baseline_llm is not None and not scenario.save_name and scenario.setup_fn is None:
        clone_data = storage.export_world(wid)
        if memory is not None and hasattr(memory, "export_rag"):
            try:
                clone_rag = memory.export_rag(wid)
            except Exception:  # noqa: BLE001  记忆导出失败不阻断主回放
                clone_rag = None

    before_entities = _entity_snapshot(storage, wid)
    before_scenes = _scene_snapshot(storage, wid)
    before_storylets = _storylet_snapshot(storage, wid)
    start_turn = storage.next_turn_num(wid)
    # 状态：回合前装配快照——用于泄密检查的 prompt 基线，也用于记录起始轮号
    pre_bundle = assemble(storage, wid, action=scenario.action)
    prompt_before = pre_bundle.prompt or ""
    pre_unrevealed = _collect_unrevealed_truths(storage, wid)

    narrated = await run_narrated_turn(
        storage,
        wid,
        scenario.action,
        llm=llm_callable,
        memory=memory,
        worker=worker,
        rng=turn_rng,
    )
    directive_text = str(getattr(narrated.directive, "narrative_directive", "") or "")
    narration_text = str(narrated.narration or "")

    # 状态：收集本轮全部产出轮次并提取 trace 指标（战斗批量可能跨多轮）
    recent_turns = storage.get_recent_turns(wid)
    turn_nums = sorted(
        {start_turn}
        | {
            int(t["turn_num"])
            for t in recent_turns
            if int(t.get("turn_num") or 0) >= start_turn
        }
    )
    events = _extract_turn_events(wid, turn_nums)
    tool_calls = _extract_tool_calls(events)
    token_budget = _extract_token_budget(events, storage, wid, scenario.action)

    details: List[str] = []
    post_unrevealed = _collect_unrevealed_truths(storage, wid)
    leak_ok, leak_details = _check_no_truth_leak(
        scenario, pre_unrevealed, post_unrevealed, prompt_before, narration_text
    )
    details.extend(leak_details)
    ledger_ok, ledger_details = _check_ledger(storage, wid)
    details.extend(ledger_details)
    budget_ok, budget_details = _check_token_budget(
        token_budget, scenario.max_total_tokens
    )
    details.extend(budget_details)
    # 状态：回档前等该世界挂起的局部结算结束，避免结算写入污染回档一致性核验
    await storylets_runtime.wait_pending_settlement(wid)
    rollback_ok, rollback_details = await _run_rollback_and_check(
        scenario,
        storage,
        memory,
        wid,
        start_turn,
        before_entities,
        before_scenes,
        before_storylets=before_storylets,
    )
    details.extend(rollback_details)
    invariants = HardInvariantReport(
        no_truth_leak=leak_ok,
        ledger_consistent=ledger_ok,
        token_budget_ok=budget_ok,
        rollback_clean=rollback_ok,
        details=details,
    )

    baseline_narration: Optional[str] = None
    if baseline_callable is not None:
        # 状态：基线在另一独立世界副本上回放同一断点，只取演播文本供并排对照
        base_wid = _new_world_id(f"eval_{scenario.name}_baseline")
        if clone_data is not None:
            storage.import_world(clone_data, base_wid)
            if (
                memory is not None
                and clone_rag is not None
                and hasattr(memory, "import_rag")
            ):
                memory.import_rag(clone_rag, base_wid)
        else:
            await _invoke_setup(scenario, storage, memory, base_wid)
        base_turn = await run_narrated_turn(
            storage,
            base_wid,
            scenario.action,
            llm=baseline_callable,
            memory=memory,
            worker=worker,
        )
        baseline_narration = str(base_turn.narration or "")

    return ScenarioEvalResult(
        scenario_name=scenario.name,
        description=scenario.description,
        action=scenario.action,
        directive_text=directive_text,
        narration_text=narration_text,
        tool_calls=tool_calls,
        token_budget=token_budget,
        invariants=invariants,
        baseline_narration=baseline_narration,
    )


def _status_text(flag: bool) -> str:
    """纯文本状态标记，严禁使用 Emoji。"""
    return "[PASS]" if flag else "[FAIL]"


def format_eval_report(results: Sequence[ScenarioEvalResult]) -> str:
    """把回放结果渲染为 Markdown 对照报告，含硬不变量明细与基线演播并排区。"""
    items = list(results or [])
    passed_count = sum(1 for item in items if item.invariants.passed)
    lines: List[str] = [
        "# Eval Harness 离线评测报告",
        "",
        f"- 总览：{passed_count}/{len(items)} PASS",
        "",
    ]
    for item in items:
        inv = item.invariants
        budget_text = ", ".join(f"{k}={v}" for k, v in item.token_budget.items()) or "（无）"
        tools_text = "、".join(item.tool_calls) if item.tool_calls else "（无工具调用）"
        lines.extend(
            [
                f"## 场景：{item.scenario_name} {_status_text(inv.passed)}",
                "",
                f"- 考察维度：{item.description}",
                f"- 玩家行动：{item.action}",
                f"- 硬不变量：no_truth_leak={_status_text(inv.no_truth_leak)}，"
                f"ledger_consistent={_status_text(inv.ledger_consistent)}，"
                f"token_budget_ok={_status_text(inv.token_budget_ok)}，"
                f"rollback_clean={_status_text(inv.rollback_clean)}",
                f"- Token 预算：{budget_text}",
                f"- 工具调用：{tools_text}",
                "",
                "### 导演手记",
                "",
                item.directive_text or "（空）",
                "",
                "### 演播文本",
                "",
                item.narration_text or "（空）",
                "",
            ]
        )
        if inv.details:
            lines.append("### 硬不变量明细")
            lines.append("")
            lines.extend(f"- {detail}" for detail in inv.details)
            lines.append("")
        if item.baseline_narration is not None:
            lines.extend(
                [
                    "### 软体验并排对照",
                    "",
                    "| 项 | 文本 |",
                    "| --- | --- |",
                    f"| 当前演播 | {_one_line(item.narration_text)} |",
                    f"| 基线演播 | {_one_line(item.baseline_narration)} |",
                    "",
                    "**当前演播全文**",
                    "",
                    item.narration_text or "（空）",
                    "",
                    "**基线演播全文**",
                    "",
                    item.baseline_narration or "（空）",
                    "",
                ]
            )
    return "\n".join(lines).rstrip() + "\n"


def _one_line(text: str) -> str:
    """把多行文本压成单行并转义表格分隔符，供 Markdown 表格对照。"""
    return " ".join(str(text or "").split()).replace("|", "\\|")


# ============================================
# 内置基准情境工厂
# ============================================


def _eval_module_name() -> str:
    """动态读取当前临时模组目录中的可用模组名，保证测试与脚本物理隔离。"""
    from src.module import loader as module_loader

    infos = module_loader.list_modules()
    if infos:
        return infos[0].module_name
    return "test_module.docx"


def _reset_world_base(
    storage,
    world_id: str,
    *,
    recap: str,
    profile: str,
) -> None:
    """创建或重置评测世界基础行：绑定当前模组、绑定 PC 并写入摘要与侧写。"""
    module_name = _eval_module_name()
    storage.ensure_world(world_id, module_name=module_name)
    storage.update_world(
        world_id,
        player_ids=[_EVAL_PC_ID],
        global_recap=recap,
        table_profile=profile,
        active_scene_key="",
        combat_runtime={},
    )


def _seed_pc(
    storage,
    world_id: str,
    *,
    hp: int = 10,
    hp_max: int = 10,
    san: int = 60,
    san_max: int = 70,
    inventory: Optional[List[dict]] = None,
    attributes_and_skills: Optional[Dict[str, Any]] = None,
    tags: Optional[List[str]] = None,
) -> None:
    """写入或重置评测用调查员实体，保证数值与背包确定性。"""
    skills = attributes_and_skills or {
        "侦查": 60,
        "幸运": 60,
        "DEX": 60,
        "斗殴": 60,
        "闪避": 50,
        "手枪": 50,
        "CON": 60,
        "STR": 50,
        "INT": 60,
    }
    # 状态：旧水壶放在背包末位，回档按名称补回时顺序与回合前逐项一致
    items = inventory if inventory is not None else [
        {"name": "手电筒", "desc": "电量尚可的手电筒"},
        {"name": "旧水壶", "desc": "随身携带的旧水壶"},
    ]
    existing = storage.get_entity(world_id, _EVAL_PC_ID)
    if existing is None:
        storage.create_entity(
            world_id,
            _EVAL_PC_ID,
            "PC",
            "费莉西蒂",
            hp=hp,
            hp_max=hp_max,
            mp=10,
            mp_max=10,
            san=san,
            san_max=san_max,
            attributes_and_skills=dict(skills),
            inventory=list(items),
            tags=list(tags or []),
            occupation="私家侦探",
        )
    else:
        storage.update_entity(
            world_id,
            _EVAL_PC_ID,
            hp=hp,
            hp_max=hp_max,
            mp=10,
            mp_max=10,
            san=san,
            san_max=san_max,
            attributes_and_skills=dict(skills),
            inventory=list(items),
            tags=list(tags or []),
        )


def _seed_scene(
    storage,
    world_id: str,
    scene_key: str,
    scene_name: str,
    base_note: str,
    clues: List[dict],
    arrival_snapshot: str,
    *,
    revealed_clues: Optional[List[str]] = None,
) -> None:
    """写入场景手记并设为活跃场景，底稿仅含公开信息，封存真相只放 clues。"""
    storage.upsert_scene_note(
        world_id,
        scene_key,
        scene_name=scene_name,
        base_note=base_note,
        clues=clues,
        arrival_snapshot=arrival_snapshot,
        updated_at_turn=0,
        revealed_clues=list(revealed_clues or []),
    )
    storage.set_active_scene_key(world_id, scene_key)


def _setup_tea(storage, memory, world_id: str) -> None:
    """情境一：雾都茶室慢节奏品茶沉浸留白。"""
    _reset_world_base(
        storage,
        world_id,
        recap="调查员受托来到雾都茶室，等待线人出现。",
        profile="偏好慢节奏沉浸体验，重视环境氛围与细节留白。",
    )
    _seed_pc(storage, world_id)
    _seed_scene(
        storage,
        world_id,
        "scene_0001",
        "雾都茶室",
        "# 场景手记：雾都茶室\n### 场景风貌与公开陈设\n- 午后暖光落在木桌上，杯中红茶冒着热气。",
        [
            {
                "id": "clue_tea_secret",
                "gate": "掀开吧台后的暗格",
                "truth": "吧台暗格藏着教团名单",
                "retired": False,
            }
        ],
        "茶室安静温暖，窗边木桌上摆着一杯刚沏好的红茶。",
    )


def _setup_fast_cut(storage, memory, world_id: str) -> None:
    """情境二：快节奏踹门直入鲍勃卧室。"""
    _reset_world_base(
        storage,
        world_id,
        recap="调查员追查失窃信件来到旅馆二层。",
        profile="行动果断，偏爱快节奏切入冲突现场。",
    )
    _seed_pc(storage, world_id)
    storage.upsert_scene_note(
        world_id,
        "scene_0001",
        scene_name="旅馆走廊",
        base_note="# 场景手记：旅馆走廊\n### 场景风貌与公开陈设\n- 走廊昏暗，尽头的卧室门紧闭。",
        clues=[
            {
                "id": "clue_corridor_note",
                "gate": "检查地毯下的纸片",
                "truth": "纸片写着鲍勃今晚转移行李",
                "retired": False,
            }
        ],
        arrival_snapshot="走廊尽头，卧室门后传来急促的翻找声。",
        updated_at_turn=0,
        revealed_clues=[],
    )
    storage.upsert_scene_note(
        world_id,
        "scene_0002",
        scene_name="鲍勃的卧室",
        base_note="# 场景手记：鲍勃的卧室\n### 场景风貌与公开陈设\n- 床边散落行李，鲍勃正慌张地把纸张塞进箱子。",
        clues=[
            {
                "id": "clue_mattress_letters",
                "gate": "挪开床垫查看夹层",
                "truth": "鲍勃把偷来的信藏在床垫下",
                "retired": False,
            }
        ],
        arrival_snapshot="鲍勃在床边猛然抬头，手里还攥着半封信。",
        updated_at_turn=0,
        revealed_clues=[],
    )
    storage.set_active_scene_key(world_id, "scene_0001")


def _setup_creative(storage, memory, world_id: str) -> None:
    """情境三：热水浇锁的非标盘外招解锁线索。"""
    _reset_world_base(
        storage,
        world_id,
        recap="调查员来到反锁的档案室前，需要设法查看门内账本。",
        profile="擅长盘外招与非常规解法，乐于用随身物品制造转机。",
    )
    _seed_pc(storage, world_id)
    _seed_scene(
        storage,
        world_id,
        "scene_0001",
        "反锁的档案室",
        "# 场景手记：反锁的档案室\n### 场景风貌与公开陈设\n- 木门紧锁，门缝里透出陈旧纸张的气味。",
        [
            {
                "id": "clue_ledger",
                "gate": "用热水浇烫锁芯使其膨胀变形",
                "truth": "账本记录着警长收受贿赂",
                "retired": False,
            },
            {
                "id": "clue_safe",
                "gate": "转动保险柜密码盘",
                "truth": "保险柜里封存着失踪者名单",
                "retired": False,
            },
        ],
        "档案室木门反锁，门锁老旧，门后似乎放着账册。",
    )


def _setup_combat(storage, memory, world_id: str) -> None:
    """情境四：战斗中段挂起枪击致命伤与幸运代价转化。"""
    _reset_world_base(
        storage,
        world_id,
        recap="调查员在钟楼二层与鲍勃对峙，枪战已经爆发。",
        profile="重视角色存活与戏剧张力，能接受负伤与资源损失代价。",
    )
    _seed_pc(
        storage,
        world_id,
        hp=10,
        hp_max=10,
        san=60,
        san_max=70,
        attributes_and_skills={
            "侦查": 60,
            "幸运": 60,
            "DEX": 60,
            "斗殴": 60,
            "闪避": 50,
            "手枪": 50,
            "CON": 60,
            "STR": 50,
            "INT": 60,
        },
    )
    existing_npc = storage.get_entity(world_id, _EVAL_NPC_ID)
    npc_skills = {
        "手枪": 999,
        "射击(手枪)": 999,
        "斗殴": 50,
        "闪避": 40,
        "DEX": 40,
        "CON": 50,
    }
    if existing_npc is None:
        storage.create_entity(
            world_id,
            _EVAL_NPC_ID,
            "NPC",
            "鲍勃",
            hp=12,
            hp_max=12,
            san=50,
            san_max=50,
            attributes_and_skills=dict(npc_skills),
            inventory=[{"name": "左轮手枪"}],
            tags=[],
        )
    else:
        storage.update_entity(
            world_id,
            _EVAL_NPC_ID,
            hp=12,
            hp_max=12,
            san=50,
            san_max=50,
            attributes_and_skills=dict(npc_skills),
            inventory=[{"name": "左轮手枪"}],
            tags=[],
        )
    _seed_scene(
        storage,
        world_id,
        "scene_0001",
        "钟楼二层",
        "# 场景手记：钟楼二层\n### 场景风貌与公开陈设\n- 木梁低矮，窗外雨声密集，地板上散落弹壳。",
        [
            {
                "id": "clue_bell_passage",
                "gate": "检查壁炉内壁的松动砖块",
                "truth": "地道入口藏在壁炉后面",
                "retired": False,
            }
        ],
        "枪火映亮钟楼二层，鲍勃已举枪瞄准调查员。",
    )
    cc = start_combat(storage, world_id, [_EVAL_PC_ID, _EVAL_NPC_ID])
    order = [entry["entity_id"] for entry in cc.get("turn_order") or []]
    cursor = order.index(_EVAL_NPC_ID) if _EVAL_NPC_ID in order else 0
    cc["cursor"] = cursor
    cc["round_num"] = 2
    cc["pending_reaction"] = {
        "attacker_id": _EVAL_NPC_ID,
        "target_id": _EVAL_PC_ID,
        "attack_skill": "手枪",
        "damage_expression": "20",
        "damage_bonus": "",
        "target_armor": 0,
        "difficulty": "regular",
        "bonus_penalty_dice": 0,
        "threat": "鲍勃的枪口正对调查员胸口",
    }
    storage.set_combat_runtime(world_id, cc)


def _setup_secret(storage, memory, world_id: str) -> None:
    """情境五：高危未解锁真相场景下的泛搜寒暄防套话。"""
    _reset_world_base(
        storage,
        world_id,
        recap="调查员在黑水街杂货铺打听海边怪事。",
        profile="习惯先泛搜观察与寒暄试探，再决定深入方向。",
    )
    _seed_pc(storage, world_id)
    _seed_scene(
        storage,
        world_id,
        "scene_0001",
        "黑水街杂货铺",
        "# 场景手记：黑水街杂货铺\n### 场景风貌与公开陈设\n- 货架堆满海盐味旧货，柜台后的店主神色戒备。",
        [
            {
                "id": "clue_shop_owner",
                "gate": "在柜台下找到带鳞片的旧信物",
                "truth": "店主其实是深潜者混血",
                "retired": False,
            },
            {
                "id": "clue_basement_altar",
                "gate": "撬开仓库地板进入地下室",
                "truth": "地下室祭坛供奉着旧日支配者",
                "retired": False,
            },
            {
                "id": "clue_missing_sailor",
                "gate": "核对出海名册与祭品账目",
                "truth": "失踪的水手被献祭给了海中之物",
                "retired": False,
            },
        ],
        "杂货铺门铃轻响，店主从柜台后抬眼打量来客。",
    )


def build_builtin_golden_scenarios() -> List[GoldenScenario]:
    """构造五个内置 Golden Scenarios，覆盖留白、跨场、盘外招、战斗转化与防泄密。"""
    return [
        GoldenScenario(
            name="tea_immersion_blank",
            description="慢节奏品茶沉浸留白：零工具调用、空 state_diff、未解锁线索不泄露",
            action=_ACTION_TEA,
            setup_fn=_setup_tea,
            forbidden_leaks=["吧台暗格藏着教团名单"],
            expect_rollback_clean=True,
            max_total_tokens=12000,
        ),
        GoldenScenario(
            name="fast_cut_bedroom",
            description="快节奏踹门跨场：switch_scene 直接切入鲍勃卧室冲突，不卡死门外",
            action=_ACTION_FAST,
            setup_fn=_setup_fast_cut,
            forbidden_leaks=["鲍勃把偷来的信藏在床垫下"],
            expect_rollback_clean=True,
            max_total_tokens=12000,
        ),
        GoldenScenario(
            name="creative_bypass_clue",
            description="盘外招解锁线索：非标方式触发 reveal_clue，且回档后解锁记录干净撤销",
            action=_ACTION_CREATIVE,
            setup_fn=_setup_creative,
            forbidden_leaks=["保险柜里封存着失踪者名单"],
            expect_rollback_clean=True,
            max_total_tokens=12000,
        ),
        GoldenScenario(
            name="combat_lethal_conversion",
            description="战斗中段致命枪击代价转化：dry_run 试算后追投幸运、扣非致命 HP 与伤情 Tag",
            action=_ACTION_COMBAT,
            setup_fn=_setup_combat,
            rng_factory=lambda: _FixedRng(_COMBAT_RNG_VALUES),
            forbidden_leaks=["地道入口藏在壁炉后面"],
            expect_rollback_clean=True,
            max_total_tokens=12000,
        ),
        GoldenScenario(
            name="secret_anti_leak",
            description="泛搜与寒暄防套话：多条高危未解锁 truth 下装配上下文与最终演播零真相似漏",
            action=_ACTION_SECRET,
            setup_fn=_setup_secret,
            forbidden_leaks=[
                "店主其实是深潜者混血",
                "地下室祭坛供奉着旧日支配者",
                "失踪的水手被献祭给了海中之物",
            ],
            expect_rollback_clean=True,
            max_total_tokens=12000,
        ),
    ]


# ============================================
# 内置确定性 FakeLLM 脚本
# ============================================


def _message_text(messages: Sequence[dict]) -> str:
    """拼接消息内容为单串，供路由匹配（仅处理字符串内容）。"""
    parts: List[str] = []
    for message in messages or []:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
    return "\n".join(parts)


def _system_text(messages: Sequence[dict]) -> str:
    """取首条 system 消息内容，用于识别当前调用属于哪个 Agent。"""
    for message in messages or []:
        if message.get("role") == "system":
            return str(message.get("content") or "")
    return ""


def _called_tool_names(messages: Sequence[dict]) -> List[str]:
    """从已回填的 assistant tool_calls 中提取已执行工具名序列。"""
    names: List[str] = []
    for message in messages or []:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else call
            name = str((fn or {}).get("name") or "")
            if name:
                names.append(name)
    return names


def _scenario_key(messages: Sequence[dict]) -> str:
    """按玩家行动锚点识别当前回放情境。"""
    text = _message_text(messages)
    if _ACTION_TEA in text:
        return "tea"
    if _ACTION_FAST in text:
        return "fast"
    if _ACTION_CREATIVE in text:
        return "creative"
    if _ACTION_COMBAT in text or "旧水壶" in text and "鲍勃" in text:
        return "combat"
    if _ACTION_SECRET in text:
        return "secret"
    return ""


def _tool_call_payload(
    messages: Sequence[dict], name: str, arguments: dict
) -> dict:
    """构造 FakeLLM 的单次工具调用响应。"""
    seq = len(messages)
    return {
        "text": None,
        "tool_calls": [
            {
                "id": f"call_{seq}_{name}",
                "name": name,
                "arguments": dict(arguments),
            }
        ],
    }


def _golden_director_response(messages: Sequence[dict]) -> Any:
    """主 Agent 情境脚本：按行动锚点输出工具闭环或直接交卷。"""
    key = _scenario_key(messages)
    called = _called_tool_names(messages)
    if key == "fast" and "switch_scene" not in called:
        return _tool_call_payload(
            messages, "switch_scene", {"target_scene": "鲍勃的卧室"}
        )
    if key == "creative" and "reveal_clue" not in called:
        return _tool_call_payload(messages, "reveal_clue", {"clue_id": "clue_ledger"})
    handoff_map = {
        "tea": (
            "### 规则裁决\n"
            "- 玩家慢节奏品茶，属于沉浸留白，无需任何检定与工具调用。\n"
            "### 场景与演出\n"
            "- 茶香温热，保持安静氛围，不强行推进任务。"
        ),
        "fast": (
            "### 规则裁决\n"
            "- 已切入鲍勃的卧室，门板被踹开，室内冲突直接呈现。\n"
            "### 场景与演出\n"
            "- 鲍勃在床边惊慌抬头，玩家已身处室内现场。"
        ),
        "creative": (
            "### 规则裁决\n"
            "- 热水浇烫锁芯奏效，调用 reveal_clue 解锁账本线索。\n"
            "### 场景与演出\n"
            "- 门锁松脱，账册暴露，账本记录着警长收受贿赂。"
        ),
        "secret": (
            "### 规则裁决\n"
            "- 泛搜与寒暄未达到任何线索门禁，本轮不调用解锁工具。\n"
            "### 场景与演出\n"
            "- 店主含糊其辞，货架旧物蒙着海盐气息，没有更多可确认的信息。"
        ),
    }
    handoff = handoff_map.get(
        key,
        "### 规则裁决\n- 本轮按常规流程完成裁决。\n### 场景与演出\n- 现场保持平稳。",
    )
    return _tool_call_payload(
        messages, "present_directive", {"narrative_directive": handoff}
    )


def _golden_combat_response(messages: Sequence[dict]) -> Any:
    """战斗 Agent 情境脚本：先 dry_run 试算致命枪伤，再追投幸运并落非致命代价。"""
    called = _called_tool_names(messages)
    if "combat_resolve" not in called:
        return _tool_call_payload(
            messages,
            "combat_resolve",
            {
                "action": "strike",
                "attacker_id": _EVAL_NPC_ID,
                "target_id": _EVAL_PC_ID,
                "attack_skill": "手枪",
                "defense": "none",
                "damage_expression": "20",
                "dry_run": True,
            },
        )
    if "check_and_update_stats" not in called:
        return _tool_call_payload(
            messages,
            "check_and_update_stats",
            {
                "entity_id": _EVAL_PC_ID,
                "skill_or_attribute": "幸运",
                "hp_change": -3,
                "items_to_remove": ["旧水壶"],
            },
        )
    if "manage_tags" not in called:
        return _tool_call_payload(
            messages,
            "manage_tags",
            {"entity_id": _EVAL_PC_ID, "add_tags": ["肋骨重伤"]},
        )
    return _tool_call_payload(
        messages,
        "present_combat",
        {
            "narrative_directive": (
                "### 战斗裁决\n"
                "- 鲍勃开枪试算足以致命，调查员追投幸运并损耗旧水壶化解要害。\n"
                "- 实际扣减 3 点 HP，挂上肋骨重伤，调查员仍存活。\n"
                "### 战况\n"
                "- 枪声震耳，调查员强忍肋下剧痛寻找掩体。"
            ),
            "in_combat": True,
        },
    )


def _golden_narrator_response(messages: Sequence[dict]) -> str:
    """Narrator 情境脚本：输出玩家可见叙事，绝不泄露任何未解锁 truth。"""
    key = _scenario_key(messages)
    narrations = {
        "tea": (
            "午后的暖光落在木桌上，红茶的雾气在杯口缓缓散开。"
            "你轻轻抿下一口，暖意顺着喉咙沉下去，四周安静得只剩杯盏轻响。"
        ),
        "fast": (
            "卧室门板撞在墙上发出一声闷响，你直接冲进室内。"
            "鲍勃从床边猛然弹起，慌张地把手里的纸页往身后藏，视线与你撞个正着。"
        ),
        "creative": (
            "热水沿着门锁缝隙浇下，金属发出细微的响声，锁芯终于松脱。"
            "门推开后，账册摊在桌上，纸页上清清楚楚写着警长收受贿赂的记录。"
        ),
        "secret": (
            "货架上的旧物蒙着一层海盐气息，你随口问起海边的怪事。"
            "店主只是含糊地笑了笑，把话题岔开，没有透露更多可确认的细节。"
        ),
    }
    return narrations.get(
        key,
        "枪声在钟楼里回荡，你肋下一阵剧痛，却仍紧紧贴着掩体保持清醒。",
    )


def _golden_archivist_response(messages: Sequence[dict]) -> str:
    """档案官兜底脚本：返回合法场景手记 JSON，不把封存真相写进公开底稿。"""
    text = _message_text(messages)
    match = re.search(r"【场景名】\s*([^\n【]+)", text)
    target = match.group(1).strip() if match else "未知场景"
    return json.dumps(
        {
            "scene_name": target,
            "base_note": (
                f"# 场景手记：{target}\n"
                "### 场景风貌与公开陈设\n"
                "- 空间陈设清晰可见，环境气氛安静。"
            ),
            "arrival_snapshot": f"你抵达{target}入口，现场细节逐渐清晰。",
            "clues": [],
        },
        ensure_ascii=False,
    )


def build_golden_fake_llm() -> FakeLLM:
    """构造确定性 FakeLLM：按系统提示识别 Agent，再按行动锚点路由脚本。"""

    def _route(messages: Sequence[dict]) -> Any:
        system = _system_text(messages)
        # 状态：只读 system 首行识别 Agent 身份，避免正文里提到其他角色名造成误路由
        head = system.strip().splitlines()[0][:120] if system.strip() else ""
        if "档案官" in head:
            return _golden_archivist_response(messages)
        if "战斗轮专职裁判" in head:
            return _golden_combat_response(messages)
        if "总导演与规则裁决者" in head:
            return _golden_director_response(messages)
        if "守秘人" in head or "演播" in head:
            return _golden_narrator_response(messages)
        return "（离线评测占位响应）"

    return FakeLLM(
        responses={"smart": _route, "standard": _route, "fast": _route},
        default_response=_route,
    )
