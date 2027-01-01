# -*- coding: utf-8 -*-
"""
@File     :   assembler.py
@Desc     :   Context Assembler——主 Agent 确定性上下文装配器：按静态到动态四层排布
             元认知指令、全局故事大纲、演进记忆与每轮热态尾部
@Note     :   红线：零逻辑推演、零 RAG 预检索、零 LLM/网络、纯 SQLite 确定性数据；
             场景/NPC/线索一律由主 Agent 经 Function Calling 自主检索，装配器绝不预判；
             context_data 契约约定 user / assistant 两键；L4 仅渲染 2 行【当前时空】，
             模组情境目录按活跃卡数在直出与分组地图双模式间切换；
             为保证近程对话完整，主 Agent 每轮统一经 apply_turn_change 落库（空 diff 也写轮）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.agent.module_importer import get_module_blueprint_text
from src.core.config import get_settings
from src.core.exceptions import WorldNotFoundError
from src.core.prompts import get_prompt
from src.rules.derived import derive_entity_stats
from src.rules.skill_loader import render_rule_skills_catalog

# ====================================================================
# 元认知指令（System）
# ====================================================================

# 默认元认知模板：身份定位 + 知识盲区断言 + 行动铁律，可被 assemble(system=) 整体覆盖；
# 正文外置 prompts.yaml（director.system），此处 import 时解析一次供导出/测试引用；
# 运行时 assemble() 每次动态 get_prompt，保证 WebUI 热重载后立即生效
DEFAULT_SYSTEM = get_prompt("director.system")

# 占位文本：无大纲/无侧写/无历史时仍给稳定章节，避免模型误判段落缺失
_BLUEPRINT_PLACEHOLDER = "（当前模组未生成全局故事大纲）"
_PROFILE_PLACEHOLDER = "（暂无玩家风格侧写，按自然均衡节奏引导）"
_RECAP_PLACEHOLDER = "（暂无前情提要）"
_RECENT_PLACEHOLDER = "（暂无历史对话）"

# 静态目录标题：L1 规则技能目录与 L2/L3 之后的模组情境目录
_RULE_SKILLS_HEADER = "【CoC 规则技能目录】"
_STORYLETS_HEADER = "【模组情境目录（Storylets）】"
_DEFAULT_CATALOG_INLINE_THRESHOLD = 35


# ====================================================================
# 组装产物与 Token 估算
# ====================================================================


@dataclass
class ContextBundle:
    """一次装配的产出：四层结构，prompt 为可直接下发主 Agent 的完整 user 消息。"""

    system: str                         # 元认知 system 指令（L1）
    snapshot: str                       # 静态到热态的快照文本（L2 + L3 + L4 静态段）
    recent: str                         # 近程对话文本（L4 动态段）
    prompt: str                         # 完整 user 消息（snapshot + recent + 本轮行动）
    action: Optional[str] = None        # 本轮玩家行动（原样保留）
    pc_count: int = 0                   # 实际渲染的调查员数
    recent_count: int = 0               # 实际渲染的对话轮数
    has_blueprint: bool = False         # 是否读到非空全局故事大纲
    has_table_profile: bool = False     # 是否读到非空玩家风格侧写
    storylet_catalog_mode: str = "none"  # 目录模式：none / inline / grouped
    storylet_active_count: int = 0      # 当前活跃 Storylet 总数
    token_budget: Dict[str, int] = field(default_factory=dict)  # 四层 Token 估算与总计

    @property
    def messages(self) -> List[Dict[str, str]]:
        """可直接喂给 run_tool_loop 的消息列表（system + user）。"""
        return [
            {"role": "system", "content": self.system},
            {"role": "user", "content": self.prompt},
        ]


def _is_cjk_ideograph(codepoint: int) -> bool:
    """判断码位是否属于中日韩统一表意文字（含扩展区与兼容表意文字）。"""
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2EBEF
        or 0x30000 <= codepoint <= 0x323AF
    )


def estimate_tokens(text: str) -> int:
    """纯确定性 Token 估算：先计统一表意文字逐字一个，再把其余非空白字符按四字符折算。

    不依赖任何 tokenizer 或网络，结果只用于分层预算观测与相对比较。
    空串或纯空白返回 0。
    """
    if not text:
        return 0
    cjk_count = 0
    other_count = 0
    for ch in text:
        if ch.isspace():
            continue
        if _is_cjk_ideograph(ord(ch)):
            cjk_count += 1
        else:
            other_count += 1
    return cjk_count + (other_count + 3) // 4


# ====================================================================
# 渲染
# ====================================================================


def _render_item(item: Any) -> str:
    """物品渲染：字典取 name 并附可选的 ammo 计数，标量直接转文本。"""
    if isinstance(item, dict):
        name = str(item.get("name", item))
        ammo = item.get("ammo")
        return f"{name}×{ammo}" if isinstance(ammo, int) else name
    return str(item)


# ====================================================================
# 角色背景渲染
# ====================================================================

# 背景字段规范：存储键 → 展示标签（有序渲染，与 glyphkeeper Character 字段键对齐）
BACKGROUND_FIELDS: tuple[tuple[str, str], ...] = (
    ("appearance_desc", "形象描述"),
    ("belief", "思想与信念"),
    ("significant_person", "重要之人"),
    ("significant_place", "意义非凡之地"),
    ("cherished_possession", "宝贵之物"),
    ("trait", "特质"),
    ("injury_scar", "伤口和疤痕"),
    ("phobias_manias", "恐惧症和躁狂症"),
    ("full_backstory", "背景故事"),
)

# 占位/空值，渲染时整项跳过
_BACKGROUND_EMPTY = frozenset({"", "无", "暂无", "-", "—", "N/A", "None"})


def render_background(background: Optional[Dict[str, Any]]) -> str:
    """把背景 JSON 渲染为长文段（仅含非空字段，逐项【标签】分行）。

    背景语义（重要）：这是调查员进入模组剧情**之前**的故事——人物底色、动机、
    羁绊与创伤；模组内新发生的事件属剧情记忆，应走 query_memory，绝不写回背景。
    返回空串表示无可渲染内容（调用方决定是否占位）。
    """
    if not background:
        return ""
    lines: List[str] = []
    for key, label in BACKGROUND_FIELDS:
        value = background.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if not text or text in _BACKGROUND_EMPTY:
            continue
        lines.append(f"【{label}】{text}")
    return "\n".join(lines)


def _render_pc(pc: Dict[str, Any]) -> str:
    """渲染单个调查员硬数据：数值 + 技能表 + 动态 Tag + 背包物品清单。

    技能表必须渲染进快照——否则模型看不到 PC 技能值，会误用 query_memory 反复
    检索自身数据（真实链路触顶教训），浪费检索并陷入死循环。
    """
    title = f"- {pc['name']}（{pc['id']}）"
    occ = (pc.get("occupation") or "").strip()
    if occ:
        title = f"{title}[{occ}]"  # 状态：职业随名字渲染，主 Agent 每轮可见
    skills = pc.get("attributes_and_skills") or {}
    # 状态：血蓝理智行——属性齐备时附派生值（伤害加值/体格/移动），有幸运则同行追加
    vitals = (
        f"  HP {pc['hp']}/{pc['hp_max']} | SAN {pc['san']}/{pc['san_max']} | "
        f"MP {pc['mp']}/{pc['mp_max']}"
    )
    if any(k in skills for k in ("STR", "力量")) and any(
        k in skills for k in ("SIZ", "体型")
    ):
        derived = derive_entity_stats(skills)
        vitals += (
            f" | DB {derived['db']} / 体格 {derived['build']}"
            f" / 移动 {derived['mov']}"
        )
    luck_key = next((k for k in ("LUCK", "幸运") if k in skills), None)
    if luck_key is not None:
        vitals += f" | 幸运 {skills[luck_key]}"
    parts = [title, vitals]
    if skills:
        parts.append(f"  技能：{'、'.join(f'{k}{v}' for k, v in skills.items())}")
    if pc.get("tags"):
        parts.append(f"  状态：{'、'.join(pc['tags'])}")
    inv = pc.get("inventory") or []
    if inv:
        parts.append(f"  物品：{'、'.join(_render_item(i) for i in inv)}")
    return "\n".join(parts)


def _render_flags(game_phase: str, flags: Dict[str, Any]) -> str:
    """全局标志渲染：游戏阶段独立成行，其余键值平铺；全空则占位。"""
    if not flags and not game_phase:
        return "（暂无）"
    lines = []
    if game_phase:
        lines.append(f"当前阶段：{game_phase}")
    lines.extend(f"{k}={v}" for k, v in flags.items())
    return "\n".join(lines) or "（暂无）"


def _render_scene_state(world: Dict[str, Any]) -> str:
    """L4 两行【当前时空】：从 world.scene_state 渲染时间/地点/在场，全空给占位。"""
    state = world.get("scene_state")
    if not isinstance(state, dict):
        state = {}
    time_text = str(state.get("time") or "").strip()
    location_text = str(state.get("location") or "").strip()
    present_text = str(state.get("present") or "").strip()
    if not (time_text or location_text or present_text):
        return "【当前时空】\n（待确立）"
    line = (
        f"时间：{time_text or '未定'}｜地点：{location_text or '未定'}"
        f"｜在场：{present_text or '未定'}"
    )
    return f"【当前时空】\n{line}"


# ====================================================================
# 四层分段渲染
# ====================================================================


def _render_blueprint_layer(world: Dict[str, Any]) -> Tuple[str, bool]:
    """L2 单世界静态层：纯本地读取已归档的全局故事大纲，缺失时渲染占位文本。

    老模组尚未生成大纲时不得报错或触发隐式 LLM 调用，只给占位供主 Agent 感知。
    """
    module_name = str(world.get("module_name") or "")
    blueprint = get_module_blueprint_text(module_name)
    if blueprint:
        return f"【全局故事大纲】\n{blueprint}", True
    return f"【全局故事大纲】\n{_BLUEPRINT_PLACEHOLDER}", False


def _render_memory_layer(world: Dict[str, Any]) -> Tuple[str, bool]:
    """L3 低频演进记忆层：前情提要在先，玩家风格侧写紧随其后。"""
    recap = (world.get("global_recap") or "").strip() or _RECAP_PLACEHOLDER
    profile = str(world.get("table_profile") or "").strip()
    has_profile = bool(profile)
    profile_text = profile or _PROFILE_PLACEHOLDER
    block = "\n\n".join(
        [
            f"【前情提要】\n{recap}",
            f"【玩家风格侧写】\n{profile_text}",
        ]
    )
    return block, has_profile


def _catalog_inline_threshold() -> int:
    """读取直出/分组地图切换阈值（默认 35），配置异常时回落默认值。"""
    try:
        value = int(
            get_settings().get(
                "context.storylets.catalog_inline_threshold",
                _DEFAULT_CATALOG_INLINE_THRESHOLD,
            )
        )
    except (TypeError, ValueError):
        return _DEFAULT_CATALOG_INLINE_THRESHOLD
    return max(0, value)


def _storylet_scope(card: Dict[str, Any]) -> str:
    """卡片分组名：缺失或空白回落为全局。"""
    return str(card.get("scope") or "").strip() or "全局"


def _storylet_when(card: Dict[str, Any]) -> str:
    """卡片触发条件：兼容存储列 when_cond 与模板键 when。"""
    return str(card.get("when_cond") or card.get("when") or "").strip()


def _render_storylets_catalog_cards(
    cards: List[Dict[str, Any]], threshold: int
) -> Tuple[str, str]:
    """渲染活跃切片目录，返回 (目录文本, 模式 none/inline/grouped)。"""
    if not cards:
        return "", "none"
    if len(cards) <= threshold:
        # 状态：直出模式——按 scope 稳定排序，每张一行给 id/scope/title/when
        ordered = sorted(cards, key=_storylet_scope)
        lines: List[str] = []
        for card in ordered:
            sid = str(card.get("id") or "").strip()
            scope = _storylet_scope(card)
            title = str(card.get("title") or "").strip() or sid or "（无标题）"
            lines.append(f"- [{sid}] ({scope}) {title}｜{_storylet_when(card)}")
        return f"{_STORYLETS_HEADER}\n" + "\n".join(lines), "inline"
    # 状态：大模组分组地图模式——按 scope 聚合顶层地图，提示用 list_storylets 下钻
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for card in cards:
        groups.setdefault(_storylet_scope(card), []).append(card)
    lines = []
    for scope in sorted(groups):
        group_cards = groups[scope]
        titles = [
            str(card.get("title") or "").strip()
            or str(card.get("id") or "").strip()
            or "（无标题）"
            for card in group_cards[:5]
        ]
        lines.append(
            f"- {scope}（{len(group_cards)}张）：{'、'.join(titles)}…"
        )
    lines.append(
        "（活跃卡较多，已折叠为分组地图；按需调用 list_storylets(scope=...) "
        "探查局部清单后再 open_storylet。）"
    )
    return f"{_STORYLETS_HEADER}\n" + "\n".join(lines), "grouped"


def _render_storylets_catalog(storage, world_id: str) -> str:
    """读取活跃切片并渲染目录；空池返回空串不占位。"""
    cards = storage.list_storylets(world_id, status="active")
    text, _ = _render_storylets_catalog_cards(cards, _catalog_inline_threshold())
    return text


def _with_rule_skills_catalog(meta: str) -> str:
    """在 L1 系统提示末尾拼入 CoC 规则技能目录；已包含时不重复追加。"""
    if _RULE_SKILLS_HEADER in meta:
        return meta
    catalog = render_rule_skills_catalog()
    if not catalog:
        return meta
    block = f"{_RULE_SKILLS_HEADER}\n{catalog}"
    return f"{meta}\n\n{block}" if meta else block


def _render_tail_static_layer(
    world: Dict[str, Any],
    pcs: List[dict],
) -> str:
    """L4 每轮热态静态段：全局标志、调查员状态与 2 行当前时空按序拼接。"""
    flags_block = "【全局标志】\n" + _render_flags(
        world.get("game_phase") or "", world.get("global_flags") or {}
    )
    if pcs:
        pc_lines: List[str] = []
        for pc in pcs:
            pc_lines += _render_pc(pc).split("\n")
        pcs_block = "【调查员状态】\n" + "\n".join(pc_lines)
    else:
        pcs_block = "【调查员状态】\n（暂无绑定调查员）"
    return "\n\n".join([flags_block, pcs_block, _render_scene_state(world)])


def _render_combat_block(storage, world_id: str) -> str:
    """仅冲突活跃时渲染【当前冲突态势】与冲突裁决纪律；探索期返回空串零 token。"""
    from src.agent.combat import is_combat_active, read_combat, render_combat_snapshot

    cc = read_combat(storage, world_id)
    entities = {e["id"]: e for e in storage.get_entities(world_id)}
    if not is_combat_active(cc, entities):
        return ""
    snapshot_text = render_combat_snapshot(storage, world_id, cc, entities)
    if not snapshot_text:
        return ""
    guidance = (get_prompt("director.combat_guidance") or "").strip()
    if guidance:
        return f"{snapshot_text}\n\n【冲突裁决纪律】\n{guidance}"
    return snapshot_text


def _render_snapshot(
    world: Dict[str, Any],
    pcs: List[dict],
    catalog_block: str = "",
    blueprint_block: Optional[str] = None,
    memory_block: Optional[str] = None,
) -> str:
    """快照文本：全局故事大纲、前情提要与玩家风格侧写、情境目录、热态静态段。"""
    if blueprint_block is None:
        blueprint_block, _ = _render_blueprint_layer(world)
    if memory_block is None:
        memory_block, _ = _render_memory_layer(world)
    tail = _render_tail_static_layer(world, pcs)
    parts = [blueprint_block, memory_block]
    if catalog_block:
        parts.append(catalog_block)
    parts.append(tail)
    return "\n\n".join(parts)


def _render_recent(turns: List[dict]) -> tuple[str, int]:
    """近程对话文本：剥离 Tool Call 中间过程，仅保留 玩家输入 - Narrator 输出。

    返回 (文本, 实际渲染轮数)；无对话内容的轮次（纯机械轮）跳过。
    """
    parts: List[str] = []
    count = 0
    for t in turns:
        cd = t.get("context_data") or {}
        user = cd.get("user")
        assistant = cd.get("assistant")
        if not user and not assistant:  # 状态：无对话内容的轮次跳过
            continue
        count += 1
        if user:
            parts.append(f"第 {t['turn_num']} 轮 玩家：{user}")
        if assistant:
            parts.append(f"守秘人：{assistant}")
    text = "\n".join(parts)
    return text or _RECENT_PLACEHOLDER, count


# ====================================================================
# 装配入口
# ====================================================================


def _collect_pcs(storage, world_id: str, player_ids: List[str]) -> List[dict]:
    """按 world_state.player_ids 显式绑定读取调查员实体，绝不越权加载 NPC/怪物。"""
    pcs = []
    for pid in player_ids:
        entity = storage.get_entity(world_id, pid)
        if entity is not None:
            pcs.append(entity)
    return pcs


def _build_prompt(snapshot: str, recent: str, action: Optional[str]) -> str:
    """完整 user 消息：快照 + 近程对话 + 本轮行动（行动缺省则仅前两者）。"""
    parts = [snapshot, recent]
    if action:
        parts.append(f"【本轮行动】\n{action}")
    return "\n\n".join(p for p in parts if p)


def assemble(
    storage,
    world_id: str,
    *,
    action: Optional[str] = None,
    limit: Optional[int] = None,
    system: Optional[str] = None,
) -> ContextBundle:
    """装配主 Agent 初始上下文；世界不存在抛 WorldNotFoundError。

    limit 为近程对话注入轮数，缺省取 config.context.assembler.recent_turns（默认 10）；
    system 可覆盖默认元认知指令（测试与多场景定制用）；
    L1 末尾统一附加 CoC 规则技能目录，L2/L3 之后按活跃卡数注入模组情境目录，
    L4 静态段只渲染全局标志、调查员状态与 2 行当前时空。
    """
    world = storage.get_world(world_id)
    if world is None:
        raise WorldNotFoundError(f"世界不存在: {world_id}，请先 ensure_world 创建")
    # 状态：system 未显式传入时每次动态读配置（热重载生效），不再吃 import 时快照
    meta = system if system is not None else get_prompt("director.system")
    meta = _with_rule_skills_catalog(meta)
    if limit is None:
        limit = int(get_settings().get("context.assembler.recent_turns", 10))
    turns = storage.get_recent_turns(world_id, limit=limit)
    pcs = _collect_pcs(storage, world_id, world.get("player_ids") or [])
    blueprint_block, has_blueprint = _render_blueprint_layer(world)
    memory_block, has_table_profile = _render_memory_layer(world)
    storylet_cards = storage.list_storylets(world_id, status="active")
    catalog_block, catalog_mode = _render_storylets_catalog_cards(
        storylet_cards, _catalog_inline_threshold()
    )
    tail_static = _render_tail_static_layer(world, pcs)
    combat_block = _render_combat_block(storage, world_id)
    snapshot_parts = [blueprint_block, memory_block]
    if catalog_block:
        snapshot_parts.append(catalog_block)
    snapshot_parts.append(tail_static)
    if combat_block:
        snapshot_parts.append(combat_block)
    snapshot = "\n\n".join(snapshot_parts)
    recent, recent_count = _render_recent(turns)
    action_block = f"【本轮行动】\n{action}" if action else ""
    prompt = _build_prompt(snapshot, recent, action)
    l4_text = "\n\n".join(
        p for p in (catalog_block, tail_static, combat_block, recent, action_block) if p
    )
    token_budget = {
        "l1_static": estimate_tokens(meta),
        "l2_blueprint": estimate_tokens(blueprint_block),
        "l3_memory": estimate_tokens(memory_block),
        "l4_tail": estimate_tokens(l4_text),
    }
    token_budget["total"] = (
        token_budget["l1_static"]
        + token_budget["l2_blueprint"]
        + token_budget["l3_memory"]
        + token_budget["l4_tail"]
    )
    return ContextBundle(
        system=meta,
        snapshot=snapshot,
        recent=recent,
        prompt=prompt,
        action=action,
        pc_count=len(pcs),
        recent_count=recent_count,
        has_blueprint=has_blueprint,
        has_table_profile=has_table_profile,
        storylet_catalog_mode=catalog_mode,
        storylet_active_count=len(storylet_cards),
        token_budget=token_budget,
    )
