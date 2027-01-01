# -*- coding: utf-8 -*-
"""
@File     :   test_combat_start_tool.py
@Desc     :   主 Agent start_combat 工具测试：补注册未登记怪物、建立战斗软状态、
             战斗开场公告（分界线 + 先攻顺序）生成与 Narrator 演播兜底、单主脑连续流转
@Note     :   全程 fake LLM 零网络；验证"主 Agent 调 start_combat → combat_runtime 建立 →
             Narrator 输出战斗开始分界线 → 下一轮仍由同一个 Director 接管战斗裁决"
"""

from __future__ import annotations

import pytest

from src.agent import BATTLE_TAG, Director, NarrativeDirective
from src.agent.narrator import Narrator, build_narrator_messages
from src.agent.pipeline import run_narrated_turn
from src.core.prompts import get_prompt

BANNER = "————战斗开始————"


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


def _seed_player(storage, world_id):
    """建一个 DEX 65 的 PC，模拟 ttk 世界（怪物未登记）。"""
    storage.create_entity(
        world_id, "player_01", "PC", "洪亭",
        hp=11, hp_max=11,
        attributes_and_skills={"DEX": 65, "格斗": 80, "闪避": 60, "手枪": 50},
    )


def _start_combat_payload(monster_id="缝合胚蜕", with_spec=True, ready=None):
    args = {"participant_ids": ["player_01", monster_id]}
    if with_spec:
        args["new_entities"] = [
            {"entity_id": monster_id, "name": monster_id, "hp": 13, "dex": 40, "fight_skill": 45}
        ]
    if ready:
        args["ready_gun_ids"] = ready
    return {"id": "sc", "name": "start_combat", "arguments": args}


def _present_directive_payload(narrative="### 规则裁决\n- 战斗建立，先攻由玩家先行。"):
    return {"id": "pd", "name": "present_directive", "arguments": {"narrative_directive": narrative}}


def _combat_resolve_payload(attacker="player_01", target="缝合胚蜕"):
    return {
        "id": "cr", "name": "combat_resolve",
        "arguments": {
            "action": "strike", "attacker_id": attacker, "target_id": target,
            "attack_skill": "格斗", "defense": "none", "damage_expression": "1D8",
        },
    }


def _step_start_then_directive():
    """首轮调 start_combat（补注册怪物），回填后 present_directive 交卷。"""

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [_present_directive_payload()]}
        return {"text": None, "tool_calls": [_start_combat_payload()]}

    return step


# ============================================
# start_combat 工具：补注册 + 建立战斗 + 开场公告
# ============================================

async def test_start_combat_registers_monster_and_establishes_combat(storage, world_id, fake_llm):
    """主 Agent 调 start_combat：未登记怪物被补注册为 NPC，战斗软状态建立，生成开场公告。"""
    _seed_player(storage, world_id)
    fake_llm.set_response("smart", _step_start_then_directive())
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "我拔剑冲向怪物")

    # 怪物补注册为 NPC 实体
    monster = storage.get_entity(world_id, "缝合胚蜕")
    assert monster is not None
    assert monster["type"] == "NPC"
    assert monster["hp"] == 13
    assert monster["attributes_and_skills"]["DEX"] == 40

    # 战斗软状态建立（后续轮 pipeline 将分流 Combat Agent）
    cc = storage.get_combat_runtime(world_id)
    assert cc["in_combat"] is True
    order = [e["entity_id"] for e in cc["turn_order"]]
    assert order == ["player_01", "缝合胚蜕"]  # DEX 65 先于 DEX 40

    # 开场公告：分界线 + 先攻顺序（以实体名渲染）
    assert BANNER in directive.combat_intro
    assert "先攻" in directive.combat_intro
    assert "洪亭" in directive.combat_intro and "缝合胚蜕" in directive.combat_intro


async def test_start_combat_missing_spec_returns_error(storage, world_id, fake_llm):
    """参战者未注册且未提供面板：工具返回错误镜像，不建立战斗，怪物不落库。"""
    _seed_player(storage, world_id)

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [_present_directive_payload("### 规则裁决\n- 未建立战斗。")]}
        return {"text": None, "tool_calls": [_start_combat_payload(with_spec=False)]}

    fake_llm.set_response("smart", step)
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "我拔剑冲向怪物")

    assert storage.get_combat_runtime(world_id).get("in_combat") is not True
    assert storage.get_entity(world_id, "缝合胚蜕") is None
    assert directive.combat_intro == ""


async def test_start_combat_ready_gun_bonus(storage, world_id, fake_llm):
    """拔枪待击者 DEX+50 生效：敏捷更低的怪物可先行动。"""
    _seed_player(storage, world_id)

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [_present_directive_payload()]}
        return {"text": None, "tool_calls": [
            _start_combat_payload(ready=["缝合胚蜕"])]}

    fake_llm.set_response("smart", step)
    director = Director(storage, llm=fake_llm.call)
    await director.run_turn(world_id, "怪物率先扑来")
    cc = storage.get_combat_runtime(world_id)
    # 怪物拔枪待击生效 90 压过敏捷 65 的玩家
    assert [e["entity_id"] for e in cc["turn_order"]] == ["缝合胚蜕", "player_01"]


# ============================================
# 战斗横幅隔离原则：纯程序拼接，不进 Narrator 上下文
# ============================================

def test_narrator_prompt_excludes_combat_banner():
    """隔离原则：开战公告绝不进入 Narrator 上下文（防排版文本污染演播格式）。"""
    d = NarrativeDirective(
        state_changes={}, narrative_directive="战斗爆发。", turn_num=1,
        combat_intro=f"{BANNER}\n\n【先攻顺序】\n1. 洪亭（DEX 65）",
    )
    msgs = build_narrator_messages(d, combat=True)
    joined = "\n".join(m["content"] for m in msgs)
    assert "【战斗开场公告】" not in joined
    assert BANNER not in joined


async def test_narrator_does_not_emit_banner(storage, world_id, fake_llm):
    """Narrator 只产出文学演播，分界线与先攻表不由其输出（交程序横幅）。"""
    d = NarrativeDirective(
        state_changes={}, narrative_directive="战斗爆发。", turn_num=1,
        combat_intro=f"{BANNER}\n\n【先攻顺序】\n1. 洪亭（DEX 65）",
    )
    fake_llm.set_response("standard", lambda messages: "怪物嘶吼着扑来，利爪撕碎空气。")
    narrator = Narrator(llm=fake_llm.call)
    text = await narrator.narrate(d, world_id=world_id, combat=True)
    assert BANNER not in text
    assert "先攻顺序" not in text


async def test_pipeline_prepends_combat_intro_on_start_turn(storage, world_id, fake_llm):
    """开战轮：主 Agent 调 start_combat 后，开战公告由 pipeline 程序拼接在叙事之前。"""
    _seed_player(storage, world_id)
    fake_llm.set_response("smart", _step_start_then_directive())
    fake_llm.set_response("standard", lambda messages: "铁门洞开，怪物直立而起。")
    result = await run_narrated_turn(storage, world_id, "我推开铁门")
    assert BANNER in result.narration
    assert "先攻顺序" in result.narration
    # 状态：横幅在叙事之前，程序固定位置不依赖模型配合
    assert result.narration.index(BANNER) < result.narration.index("铁门洞开")


async def test_start_turn_does_not_duplicate_status_line(storage, world_id, fake_llm):
    """开战首轮已有 combat_intro 先攻表，不重复拼 combat_status_line。"""
    _seed_player(storage, world_id)
    fake_llm.set_response("smart", _step_start_then_directive())
    fake_llm.set_response("standard", lambda messages: "铁门洞开，怪物直立而起。")
    result = await run_narrated_turn(storage, world_id, "我推开铁门")
    assert result.directive.combat_intro
    assert result.directive.combat_status_line == ""
    assert "【第 1 轮｜" not in result.narration
    assert "先攻：" not in result.narration


# ============================================
# start_combat：扩展敌方面板补注册与“战斗中”Tag
# ============================================

async def test_start_combat_registers_extended_panel_and_battle_tag(storage, world_id, fake_llm):
    """new_entities 支持 armor/build/db/dodge/mov/weapon 扩展面板，
    参战实体统一经 state_diff 写入“战斗中”Tag。"""
    _seed_player(storage, world_id)
    monster_id = "深潜者"
    start_args = {
        "participant_ids": ["player_01", monster_id],
        "new_entities": [{
            "entity_id": monster_id, "name": monster_id, "hp": 16, "dex": 45,
            "fight_skill": 60, "dodge": 40, "con": 65, "armor": 3, "build": 2,
            "db": "1D4", "mov": 7, "weapon": "生锈铁钩",
        }],
    }

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [_present_directive_payload()]}
        return {"text": None, "tool_calls": [
            {"id": "sc", "name": "start_combat", "arguments": start_args}]}

    fake_llm.set_response("smart", step)
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "我举剑迎向深潜者")

    monster = storage.get_entity(world_id, monster_id)
    assert monster is not None and monster["type"] == "NPC"
    assert monster["hp"] == 16 and monster["hp_max"] == 16
    attrs = monster["attributes_and_skills"]
    assert attrs["DEX"] == 45
    assert attrs["格斗"] == 60 and attrs["闪避"] == 40
    assert attrs["CON"] == 65
    assert attrs["ARMOR"] == 3 and attrs["BUILD"] == 2 and attrs["MOV"] == 7
    assert attrs["DB"] == "1D4"
    assert monster["inventory"] == [{"name": "生锈铁钩"}]

    # “战斗中”Tag 由 start_combat 返回的 state_diff 写入，PC 与怪物同时打标
    assert BATTLE_TAG in directive.state_changes["tags"]["player_01"]["added"]
    assert BATTLE_TAG in directive.state_changes["tags"][monster_id]["added"]
    assert BATTLE_TAG in storage.get_entity(world_id, "player_01")["tags"]
    assert BATTLE_TAG in monster["tags"]


# ============================================
# pipeline：start_combat 后由同一个 Director 持续接管战斗
# ============================================

class CountingDirector(Director):
    """记录 run_turn 调用次数的 Director 桩——验证两轮均由同一主脑连续裁决。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.turns = 0

    async def run_turn(self, *args, **kwargs):
        self.turns += 1
        return await super().run_turn(*args, **kwargs)


async def test_pipeline_keeps_single_director_after_start_combat(storage, world_id, fake_llm):
    """第一轮 Director 调 start_combat，第二轮 run_narrated_turn 仍由同一个 Director 接管裁决：
    L4 包含【当前冲突态势】与【冲突裁决纪律】，Narrator 正确走动作演播契约。"""
    _seed_player(storage, world_id)
    director = CountingDirector(
        storage, llm=fake_llm.call, rng=SeqRng([5, 2, 4]),
    )

    # 第一轮：同一主脑调 start_combat（补注册怪物 + 建立战况记录态）
    fake_llm.set_response("smart", _step_start_then_directive())
    fake_llm.set_response("standard", lambda messages: "铁门洞开，怪物直立而起。")
    first = await run_narrated_turn(
        storage, world_id, "我拔剑冲向怪物", director=director,
    )
    assert BANNER in first.narration
    assert storage.get_combat_runtime(world_id)["in_combat"] is True

    # 第二轮：同一 Director 装配 L4 冲突块并自裁 combat_resolve，Narrator 走战斗演播
    seen = {}

    def director_round2(messages):
        if not seen:
            seen["prompt"] = str(messages[1]["content"])
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [
                _present_directive_payload("### 规则裁决\n- 玩家挥剑命中，怪物负伤。")]}
        return {"text": None, "tool_calls": [_combat_resolve_payload()]}

    fake_llm.set_response("smart", director_round2)
    fake_llm.set_response("standard", lambda messages: "剑锋与触须在冷库中绞杀。")
    second = await run_narrated_turn(
        storage, world_id, "我挥剑劈向怪物", director=director,
    )

    # 同一主脑连续裁决两轮（不再有独立 Combat Agent 分流）
    assert director.turns == 2
    # 第二轮 L4 挂载冲突态势与裁决纪律
    assert "【当前冲突态势】" in seen["prompt"]
    assert "【冲突裁决纪律】" in seen["prompt"]
    assert "缝合胚蜕" in seen["prompt"]
    # 本轮 combat_resolve 走规则内核：格斗 52 REGULAR 命中，1D8 伤害 4 → 怪物 13→9
    assert storage.get_entity(world_id, "缝合胚蜕")["hp"] == 9
    assert second.directive.combat_active is True
    # 持续冲突轮：前置拼 1 行程序状态条，正文紧随其后
    status_line = second.directive.combat_status_line
    assert status_line.startswith("【第 1 轮｜")
    assert status_line.count("\n") == 0
    assert "先攻：" in status_line
    assert second.narration == f"{status_line}\n\n剑锋与触须在冷库中绞杀。"
    # 状态条绝不进入 Narrator 上下文
    narrator_users = [
        c["messages"][1]["content"]
        for c in fake_llm.calls if c["tier"] == "standard"
    ]
    assert status_line not in narrator_users[-1]
    assert "【第 1 轮｜" not in narrator_users[-1]
    assert "【战场回合脉络】" in narrator_users[-1]

    # Narrator 走战斗动作演播契约（非探索期常规演播）
    narrator_systems = [
        c["messages"][0]["content"] for c in fake_llm.calls if c["tier"] == "standard"
    ]
    assert narrator_systems[-1] == get_prompt("narrator.combat_system")
    assert narrator_systems[-1] != get_prompt("narrator.system")
    assert storage.get_turn(world_id, 2) is not None
