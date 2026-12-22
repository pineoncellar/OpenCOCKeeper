# -*- coding: utf-8 -*-
"""
@File     :   test_assembler.py
@Desc     :   Context Assembler 装配器单测：四段式结构 / 空世界兜底 / 轮数裁剪
@Note     :   装配器纯同步、零 LLM，直接用 storage fixture 与临时库验证，不依赖 FakeLLM
"""

from __future__ import annotations

import json

import pytest

from src.agent.assembler import (
    ContextBundle,
    DEFAULT_SYSTEM,
    assemble,
    estimate_tokens,
    render_background,
)
from src.core.exceptions import WorldNotFoundError


def _seed(storage, world_id, *, turns=3):
    """铺设调查员与近程轮次（context_data 含 user/assistant 两键，不维护场景元数据）。"""
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂",
        hp=11, hp_max=12, mp=8, mp_max=9, san=59, san_max=99,
        attributes_and_skills={"侦查": 60},
        inventory=[{"name": "左轮手枪", "ammo": 6}],
        tags=["清醒"],
    )
    for i in range(1, turns + 1):
        storage.append_turn(
            world_id, turn_num=i,
            context_data={"user": f"行动{i}", "assistant": f"回应{i}"},
        )


def test_assemble_basic(storage, world_id):
    """完整装配：四段式字段齐备，snapshot 含调查员硬数据与前情提要。"""
    storage.update_world(
        world_id,
        player_ids=["pc_01"],
        global_recap="调查员抵达阿卡姆，着手调查马车夫失踪案。",
    )
    _seed(storage, world_id)
    bundle = assemble(storage, world_id, action="搜查酒窖")
    assert isinstance(bundle, ContextBundle)
    assert bundle.system == DEFAULT_SYSTEM
    assert "总导演与规则裁决者" in bundle.system
    assert "严禁凭空脑补" in bundle.system
    assert "【前情提要】" in bundle.snapshot and "马车夫失踪案" in bundle.snapshot
    assert "费莉西蒂" in bundle.snapshot and "11/12" in bundle.snapshot
    assert "侦查60" in bundle.snapshot  # 技能表必须渲染进快照，供主 Agent 直接使用
    assert "左轮手枪×6" in bundle.snapshot
    assert "清醒" in bundle.snapshot
    assert "行动2" in bundle.recent and "回应2" in bundle.recent
    assert "【本轮行动】" in bundle.prompt and "搜查酒窖" in bundle.prompt
    assert bundle.pc_count == 1 and bundle.recent_count == 3
    assert bundle.messages[0] == {"role": "system", "content": bundle.system}
    assert bundle.messages[1] == {"role": "user", "content": bundle.prompt}


def test_assemble_empty_world(storage, world_id):
    """空世界兜底：无调查员、无轮次、空 recap 均不抛错，渲染占位文本。"""
    bundle = assemble(storage, world_id)
    assert "（暂无绑定调查员）" in bundle.snapshot
    assert "（暂无前情提要）" in bundle.snapshot
    assert "（暂无历史对话）" in bundle.recent
    assert bundle.pc_count == 0 and bundle.recent_count == 0


def test_assemble_background_not_injected(storage, world_id):
    """背景不再随快照注入：即使 PC 有完整背景，快照【调查员状态】也不含【角色背景】。
    背景为静态人物底稿，改由 get_pc_background 工具按需查询，省 token。
    """
    storage.update_world(world_id, player_ids=["pc_01"])
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂",
        background={
            "appearance_desc": "略卷的蓝褐色长发，总是绑成高马尾",
            "belief": "真正的力量，不在于驱散阴影",
            "full_backstory": "费莉西蒂·利丝的少女时代……",
        },
    )
    bundle = assemble(storage, world_id)
    # 快照仍渲染物理真相（调查员状态），但不含背景小节与背景字段文本
    assert "费莉西蒂" in bundle.snapshot
    assert "【角色背景】" not in bundle.snapshot
    assert "形象描述" not in bundle.snapshot
    assert "真正的力量" not in bundle.snapshot


def test_assemble_pc_shows_occupation(storage, world_id):
    """快照【调查员状态】随名字渲染职业（读取接口之一）。"""
    storage.update_world(world_id, player_ids=["pc_01"])
    storage.create_entity(world_id, "pc_01", "PC", "费莉西蒂", occupation="医生")
    bundle = assemble(storage, world_id)
    assert "- 费莉西蒂（pc_01）[医生]" in bundle.snapshot


def test_render_background_interface():
    """render_background 接口：独立拼装长文段，空/无/占位值均返回空串。"""
    assert render_background(None) == ""
    assert render_background({}) == ""
    text = render_background(
        {"appearance_desc": "蓝发", "belief": "信念", "phobias_manias": "无"}
    )
    assert text == "【形象描述】蓝发\n【思想与信念】信念"


def test_background_semantics_in_query_memory_tool(storage, world_id):
    """背景语义特别提示已从基础提示词卸载，改为并入 query_memory 工具说明（不增系统负担）。"""
    from src.agent.schemas import build_tool_schemas

    bundle = assemble(storage, world_id)
    # 基础提示词不再背负背景语义（卸载成功）
    assert "进入模组剧情之前" not in bundle.system
    # 语义作为工具说明提供给 LLM：query_memory 的 description 含背景边界
    qm = next(
        s for s in build_tool_schemas()
        if s["function"]["name"] == "query_memory"
    )
    desc = qm["function"]["description"]
    assert "进入模组剧情之前" in desc
    assert "【角色背景】" in desc
    assert "人物底稿" in desc


def test_assemble_recent_limit(storage, world_id):
    """近程轮数裁剪：limit 生效且窗口内按正序保留。"""
    storage.update_world(world_id, player_ids=["pc_01"])
    _seed(storage, world_id, turns=15)
    bundle = assemble(storage, world_id, limit=5)
    assert bundle.recent_count == 5
    assert "第 15 轮" in bundle.recent
    assert "第 10 轮" not in bundle.recent


def test_assemble_custom_system(storage, world_id):
    """自定义元认知：system 参数整体覆盖默认模板。"""
    bundle = assemble(storage, world_id, system="自定义指令")
    assert bundle.system == "自定义指令"
    assert DEFAULT_SYSTEM not in bundle.system


def test_assemble_missing_world(storage):
    """世界不存在：抛 WorldNotFoundError。"""
    with pytest.raises(WorldNotFoundError):
        assemble(storage, "world_does_not_exist")


# ====================================================================
# 场景手记与线索门禁注入（迁移 9）
# ====================================================================


def _seed_scene(storage, world_id, **note_overrides) -> str:
    note = {
        "scene_name": "玛丽家",
        "base_note": "# 场景手记：玛丽家\n### 1. 场景风貌与公开陈设\n- 环境基调：阴冷潮湿",
        "clues": [
            {"id": "clue_a", "gate": "搜查衣柜内部", "truth": "衣柜里藏着血衣", "retired": False},
            {"id": "clue_b", "gate": "侦查卧室地板", "truth": "凶手是玛丽", "retired": False},
        ],
        "arrival_snapshot": "双层木构旧宅，窗帘紧闭",
        "revealed_clues": ["clue_a"],
    }
    note.update(note_overrides)
    storage.upsert_scene_note(world_id, "scene_0001", **note)
    storage.set_active_scene_key(world_id, "scene_0001")
    return "scene_0001"


def test_assemble_injects_scene_note_and_gates(storage, world_id):
    """两段注入：底稿原样透传；门禁按 revealed_clues 打标，未解锁绝不注入 truth。"""
    _seed_scene(storage, world_id)
    bundle = assemble(storage, world_id, action="环视四周")
    assert "【场景手记：玛丽家】" in bundle.prompt
    assert "环境基调：阴冷潮湿" in bundle.prompt  # 底稿原样透传
    assert "【线索门禁】" in bundle.prompt
    assert "[已解锁] clue_a：衣柜里藏着血衣" in bundle.prompt  # 已解锁附 truth
    assert "[未解锁｜门禁：侦查卧室地板] clue_b" in bundle.prompt
    assert "凶手是玛丽" not in bundle.prompt  # 红线：未解锁真相绝不进上下文
    assert bundle.has_scene_note is True
    assert bundle.scene_key == "scene_0001"
    assert bundle.scene_name == "玛丽家"


def test_assemble_scene_gates_placed_before_recent(storage, world_id):
    """注入位置：物理快照末尾、近程对话之前。"""
    _seed_scene(storage, world_id)
    _seed(storage, world_id, turns=3)
    bundle = assemble(storage, world_id)
    assert "【线索门禁】" in bundle.snapshot  # 属于快照段
    assert "【线索门禁】" not in bundle.recent
    first_recent_line = bundle.recent.splitlines()[0]
    assert bundle.prompt.index("【线索门禁】") < bundle.prompt.index(first_recent_line)


def test_assemble_placeholder_without_active_scene(storage, world_id):
    bundle = assemble(storage, world_id)
    assert "（暂无场景手记）" in bundle.prompt
    assert bundle.has_scene_note is False
    assert bundle.scene_key == ""


def test_assemble_placeholder_when_note_missing(storage, world_id):
    """指针指向不存在的手记：渲染占位、不抛错、不阻断回合。"""
    storage.set_active_scene_key(world_id, "scene_9999")
    bundle = assemble(storage, world_id)
    assert "（暂无场景手记）" in bundle.prompt
    assert bundle.has_scene_note is False
    assert bundle.scene_key == "scene_9999"


def test_assemble_retired_clue_not_injected(storage, world_id):
    """已停用且未解锁的线索不暴露（retired 即撤下门禁）。"""
    _seed_scene(
        storage,
        world_id,
        clues=[{"id": "clue_c", "gate": "旧门禁", "truth": "旧真相", "retired": True}],
        revealed_clues=[],
    )
    bundle = assemble(storage, world_id)
    assert "clue_c" not in bundle.prompt
    assert "旧真相" not in bundle.prompt


def test_director_system_has_scene_discipline(storage, world_id):
    """主 Agent 纪律：场景与线索段落就位，且不再直连 search_module。"""
    from src.core.prompts import get_prompt

    text = get_prompt("director.system")
    assert "【场景与线索纪律】" in text
    for token in ("switch_scene", "reveal_clue", "query_archivist", "arrival_snapshot"):
        assert token in text
    assert "search_module" not in text


# ====================================================================
# 四层稳定前缀、Token 预算与风格侧写注入
# ====================================================================


def test_estimate_tokens_deterministic():
    """Token 估算纯确定性：统一表意文字逐字计一，其余非空白字符四字符向上取整。"""
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \n\t") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
    assert estimate_tokens("你好") == 2
    assert estimate_tokens("你好abcd") == 3
    assert estimate_tokens("你好 abcd") == 3


def _write_blueprint(module_name: str, text: str) -> None:
    """直接写入临时模组目录的归档大纲，避免单测触发任何 LLM 调用。"""
    from src.module import loader as module_loader

    path = module_loader.ensure_modules_dir() / ".blueprints" / f"{module_name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "module_name": module_name,
                "macro_blueprint": text,
                "source_mtime": 0.0,
                "generated_at": "2026-01-01T00:00:00+00:00",
                "char_count": len(text),
                "regenerated": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_assemble_four_layer_order_and_budget(storage, world_id, _tmp_modules):
    """四层顺序固定：大纲先于前情提要与侧写，侧写先于调查员状态，本轮行动收尾。"""
    _write_blueprint("test_module.docx", "### 核心真相与人物底牌\n幕后真相仅此一处。")
    storage.update_world(
        world_id,
        player_ids=["pc_01"],
        global_recap="调查员抵达阿卡姆。",
        table_profile="偏好慢节奏沉浸，重视细节留白。",
    )
    _seed(storage, world_id, turns=1)
    _seed_scene(storage, world_id)
    bundle = assemble(storage, world_id, action="搜查酒窖")
    prompt = bundle.prompt
    order = [
        "【全局故事大纲】",
        "【前情提要】",
        "【玩家风格侧写】",
        "【全局标志】",
        "【调查员状态】",
        "【场景手记：玛丽家】",
        "第 1 轮 玩家：行动1",
        "【本轮行动】",
    ]
    positions = [prompt.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert prompt.rstrip().endswith("搜查酒窖")
    assert "幕后真相仅此一处" in prompt
    assert "偏好慢节奏沉浸" in prompt
    assert bundle.has_blueprint is True
    assert bundle.has_table_profile is True
    budget = bundle.token_budget
    assert set(budget) == {
        "l1_static", "l2_blueprint", "l3_memory", "l4_tail", "total",
    }
    assert all(isinstance(v, int) for v in budget.values())
    assert budget["l1_static"] == estimate_tokens(bundle.system)
    assert budget["l2_blueprint"] > 0
    assert budget["l3_memory"] > 0
    assert budget["l4_tail"] > 0
    assert budget["total"] == (
        budget["l1_static"]
        + budget["l2_blueprint"]
        + budget["l3_memory"]
        + budget["l4_tail"]
    )


def test_assemble_placeholder_layers_without_blueprint_or_profile(storage, world_id):
    """老模组无归档大纲、世界无侧写：优雅占位且标记未命中，不抛错。"""
    bundle = assemble(storage, world_id)
    assert "（当前模组未生成全局故事大纲）" in bundle.prompt
    assert "（暂无玩家风格侧写，按自然均衡节奏引导）" in bundle.prompt
    assert bundle.has_blueprint is False
    assert bundle.has_table_profile is False
    assert bundle.token_budget["total"] == sum(
        bundle.token_budget[k]
        for k in ("l1_static", "l2_blueprint", "l3_memory", "l4_tail")
    )
