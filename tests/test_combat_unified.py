# -*- coding: utf-8 -*-
"""
@File     :   test_combat_unified.py
@Desc     :   统一战斗管线端到端测试：探索期 L4 零污染、冲突活跃期挂载与单世界视野、
             标准 CoC 7th 挂起/恢复、巧劲破局与非全灭收束、同轮消费旧挂起并生新挂起、
             旧存档 pending_reaction 兼容、单轮与多轮回档零残留、非冲突态突发冷枪
@Note     :   全程 fake LLM + 确定性 SeqRng，零网络零 LLM API；全部场景经主脑 Director
             统一裁决（start_combat / combat_resolve / present_directive），断言物理真相
             由 state_diff 与 combat_runtime 记录态共同表达并可精确回档
"""

from __future__ import annotations

import pytest

from src.agent import Director, Narrator
from src.agent.assembler import assemble
from src.agent.combat import (
    BATTLE_TAG,
    read_combat,
    render_combat_narrator_context,
    render_combat_status_line,
)
from src.agent.pipeline import run_narrated_turn
from src.core.prompts import get_prompt


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩，保证掷骰序列确定。"""

    def __init__(self, values):
        self._values = list(values)
        self.used = 0

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        self.used += 1
        return self._values.pop(0)

    def shuffle(self, items):
        # 状态：随机破局由 rng.shuffle 驱动，测试桩保持原序保证可复现断言
        pass


# ============================================
# 种子与工具
# ============================================

def _seed_pc(storage, world_id, *, hp=12, hp_max=12, tags=None, skills=None):
    """建一个 DEX 65 的调查员并绑定为世界 PC。"""
    attrs = {
        "DEX": 65, "格斗": 80, "闪避": 60, "斗殴": 60,
        "手枪": 50, "CON": 50, "STR": 50, "SIZ": 50,
    }
    attrs.update(skills or {})
    storage.update_world(
        world_id, player_ids=["player_01"],
        global_recap="调查员潜入废弃医院。",
    )
    storage.create_entity(
        world_id, "player_01", "PC", "洪亭",
        hp=hp, hp_max=hp_max,
        attributes_and_skills=attrs, tags=tags or [],
    )


def _make_npc(storage, world_id, entity_id, name, *, hp=20, skills=None, tags=None):
    """建一个敌对 NPC 实体（未挂战斗中标记，由 start_combat 或场景按需打标）。"""
    attrs = {
        "DEX": 40, "斗殴": 50, "格斗": 50, "闪避": 40,
        "CON": 50, "STR": 50, "SIZ": 50,
    }
    attrs.update(skills or {})
    return storage.create_entity(
        world_id, entity_id, "NPC", name,
        hp=hp, hp_max=hp,
        attributes_and_skills=attrs, tags=tags or [],
    )


def _call(tool_id, name, arguments):
    return {"id": tool_id, "name": name, "arguments": arguments}


def _present(narrative="### 规则裁决\n- 本轮裁决完成。", **extra):
    args = {"narrative_directive": narrative}
    args.update(extra)
    return _call("pd", "present_directive", args)


def _sequence(steps):
    """按 LLM 请求次序依次吐出预设响应，保证工具闭环确定可复现。"""
    queue = list(steps)

    def step(messages):
        assert queue, "预设 LLM 响应已耗尽"
        item = queue.pop(0)
        return {"text": None, "tool_calls": item} if isinstance(item, list) else item

    return step


async def _run_turn(storage, world_id, fake_llm, steps, action, *, rng=None):
    """执行一轮 Director 裁决：按 steps 逐次响应（最后一个应为 present_directive）。"""
    fake_llm.set_response("smart", _sequence(steps))
    director = Director(storage, llm=fake_llm.call, rng=rng)
    return await director.run_turn(world_id, action)


_MONSTER_SPEC = {
    "entity_id": "monster", "name": "缝合胚蜕", "hp": 20, "dex": 40,
    "fight_skill": 50, "dodge": 40, "armor": 0, "build": 1,
}


async def _open_and_suspend(storage, world_id, fake_llm, *, rng=None, spec=None):
    """第一轮：开战并挂起敌方攻击（不投骰、不扣血）。"""
    monster_spec = dict(_MONSTER_SPEC)
    monster_spec.update(spec or {})
    steps = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", monster_spec["entity_id"]],
            "new_entities": [monster_spec],
        })],
        [_call("c2", "combat_resolve", {
            "action": "suspend",
            "attacker_id": monster_spec["entity_id"], "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "threat": "利爪撕咬",
        })],
        [_present("### 规则裁决\n- 怪物袭来，攻击挂起等待玩家声明防御。")],
    ]
    return await _run_turn(
        storage, world_id, fake_llm, steps, "我举剑迎向怪物", rng=rng,
    )


# ============================================
# 1. 探索期 L4 零污染
# ============================================

def test_exploration_l4_has_no_combat_pollution(storage, world_id):
    """无活跃冲突时 assemble() 的 prompt 不含任何冲突段，也不泄露普通 NPC。"""
    _seed_pc(storage, world_id)
    _make_npc(
        storage, world_id, "npc_bartender", "酒保老陈",
        skills={"侦查": 55}, tags=["多疑"],
    )
    storage.set_scene_state(world_id, {
        "time": "夜", "location": "废弃医院·门厅", "present": "洪亭",
    })

    bundle = assemble(storage, world_id, action="四下打量")

    for marker in ("【当前冲突态势】", "【冲突裁决纪律】", "【待响应攻击】"):
        assert marker not in bundle.prompt
        assert marker not in bundle.snapshot
    # 普通 NPC 不在玩家绑定名单内，绝不泄露进主脑上下文
    assert "酒保老陈" not in bundle.prompt
    assert "npc_bartender" not in bundle.prompt
    assert read_combat(storage, world_id)["in_combat"] is False


# ============================================
# 2. 冲突活跃期 L4 挂载与单世界视野
# ============================================

async def test_combat_active_l4_mount_keeps_single_world_view(storage, world_id, fake_llm):
    """开战后 L4 挂载敌对硬面板/先攻参考序/便签/纪律，且保留 L2 大纲、
    Storylets 目录与【当前时空】，L1~L3 Token 预算不受影响。"""
    _seed_pc(storage, world_id)
    storage.seed_storylets(
        world_id,
        [{
            "id": "s_gate", "scope": "医院", "title": "铁门封锁",
            "when": "玩家试图推开铁门", "content": "铁门后传来抓挠声。",
            "repeatable": False,
        }],
    )
    storage.set_scene_state(world_id, {
        "time": "夜", "location": "废弃医院·走廊", "present": "洪亭",
    })
    before = assemble(storage, world_id)

    spec = {
        "entity_id": "monster", "name": "深潜者", "hp": 18, "dex": 45,
        "fight_skill": 60, "dodge": 40, "armor": 3, "build": 2,
        "db": "1D4", "mov": 7, "weapon": "生锈铁钩",
    }
    steps = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster"],
            "new_entities": [spec],
        })],
        [_present(
            "### 规则裁决\n- 深潜者堵死铁门，冲突爆发。",
            combat_state={"round_num": 1, "notes": "怪物堵死铁门"},
        )],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps, "我推开铁门", rng=SeqRng([]),
    )
    after = assemble(storage, world_id)

    snap = after.snapshot
    # 敌对硬面板：HP/护甲/DEX/DB 体格/技能/持械
    assert "【当前冲突态势】" in snap
    assert "深潜者(monster)" in snap
    assert "HP 18/18" in snap
    assert "护甲:3" in snap
    assert "DEX 45" in snap
    assert "DB 1D4/体格 2" in snap
    assert "格斗:60" in snap and "闪避:40" in snap
    assert "持械:生锈铁钩" in snap
    # 先攻参考序 / 战况便签 / 冲突裁决纪律
    assert "【先攻参考序】" in snap and "第 1 轮" in snap
    assert "洪亭" in snap and "深潜者" in snap
    assert "【战况便签】怪物堵死铁门" in snap
    assert "【冲突裁决纪律】" in snap
    assert get_prompt("director.combat_guidance") in snap
    # 单世界视野：L2 大纲、Storylets 目录、当前时空与调查员面板全部保留
    assert "【全局故事大纲】" in snap
    assert "【模组情境目录（Storylets）】" in snap
    assert "s_gate" in snap and "铁门封锁" in snap
    assert "【当前时空】" in snap and "废弃医院·走廊" in snap
    assert "【调查员状态】" in snap
    # 不改动 L1~L3 Token 预算，冲突段只落在 L4
    for layer in ("l1_static", "l2_blueprint", "l3_memory"):
        assert after.token_budget[layer] == before.token_budget[layer]
    assert after.token_budget["l4_tail"] > before.token_budget["l4_tail"]


# ============================================
# 3. 标准 CoC 7th 挂起与恢复
# ============================================

async def test_suspend_holds_attack_without_rolling_dice(storage, world_id, fake_llm):
    """敌方 suspend 只登记攻击意图：不投骰、不扣血，下一轮 L4 呈现【待响应攻击】。"""
    _seed_pc(storage, world_id)
    rng = SeqRng([])
    await _open_and_suspend(storage, world_id, fake_llm, rng=rng)

    # 挂起阶段零骰消耗、零扣血
    assert rng.used == 0
    assert storage.get_entity(world_id, "player_01")["hp"] == 12
    assert storage.get_entity(world_id, "monster")["hp"] == 20
    pending = read_combat(storage, world_id)["pending_attack"]
    assert pending["attacker_id"] == "monster"
    assert pending["target_id"] == "player_01"
    assert pending["attack_skill"] == "斗殴"
    assert pending["damage_expression"] == "1D6"
    assert pending["threat"] == "利爪撕咬"

    # 下一轮 L4 呈现【待响应攻击】等待玩家声明防御
    prompt = assemble(storage, world_id).prompt
    assert "【待响应攻击】" in prompt
    assert "缝合胚蜕(monster)" in prompt and "洪亭(player_01)" in prompt
    assert "斗殴" in prompt and "1D6" in prompt
    assert "利爪撕咬" in prompt


@pytest.mark.parametrize(
    "defense,dice,expect_hp,expect_check_count",
    [
        # 闪避失败（78 FAILURE）被命中，1D6 伤害 4
        ("dodge", [3, 2, 7, 8, 4], 8, 2),
        # 反击 05 CRITICAL 严格高于攻击 32 REGULAR → 顶掉攻击不受伤
        ("counterattack", [3, 2, 0, 5], 12, 2),
        # 硬吃不防御：仅攻击方掷骰，命中 4 点
        ("none", [3, 2, 4], 8, 1),
    ],
)
async def test_pending_attack_resolved_with_declared_defense(
    storage, world_id, fake_llm, defense, dice, expect_hp, expect_check_count,
):
    """恢复轮 Director 只声明 defense：自动沿用挂起静态武器参数，双方同时掷骰并清空挂起。"""
    _seed_pc(storage, world_id)
    await _open_and_suspend(storage, world_id, fake_llm, rng=SeqRng([]))

    steps = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": defense,
        })],
        [_present("### 规则裁决\n- 玩家的防御动作已结算。")],
    ]
    directive = await _run_turn(
        storage, world_id, fake_llm, steps, "我选择防御",
        rng=SeqRng(dice),
    )

    # 自动沿用挂起静态参数（attack_skill/damage_expression）完成结算
    assert storage.get_entity(world_id, "player_01")["hp"] == expect_hp
    assert len(directive.checks) == expect_check_count
    assert directive.checks[0]["entity_id"] == "monster"
    assert directive.checks[0]["skill_or_attribute"] == "斗殴"
    if expect_check_count == 2:
        assert directive.checks[1]["entity_id"] == "player_01"
    # 结算后 pending_attack 自动清空，冲突仍活跃
    cc = storage.get_combat_runtime(world_id)
    assert cc.get("pending_attack") is None
    assert "pending_reaction" not in cc
    assert cc["in_combat"] is True
    assert "【待响应攻击】" not in assemble(storage, world_id).prompt


# ============================================
# 4. 特殊行动巧劲破局与非全灭收束
# ============================================

async def test_clever_play_clears_pending_and_ends_combat_without_kill(storage, world_id, fake_llm):
    """玩家声明特殊行动（拉电闸）：Director 翻开 Storylet + 自由属性检定，
    经 combat_state 清挂起并可直接结束冲突——敌人未死，卸下战斗中但保留重伤。"""
    _seed_pc(storage, world_id)
    storage.seed_storylets(
        world_id,
        [{
            "id": "s_switch", "scope": "走廊", "title": "拉下电闸",
            "when": "玩家在走廊拉下电闸或砸碎绝缘瓶",
            "content": "电闸跳火，铁闸短暂通电，怪物被逼退。",
            "repeatable": False,
        }],
    )
    # 怪物此前已受重伤（持久伤情 Tag）
    _make_npc(storage, world_id, "monster", "缝合胚蜕", hp=20, tags=["重伤"])
    await _open_and_suspend(storage, world_id, fake_llm, rng=SeqRng([]))

    # 第二轮：特殊行动巧劲破局——翻卡 + 敏捷检定 + 清挂起并写便签
    steps_special = [
        [_call("c1", "open_storylet", {"ids": ["s_switch"]})],
        [_call("c2", "check_and_update_stats", {
            "entity_id": "player_01", "skill_or_attribute": "敏捷",
        })],
        [_present(
            "### 规则裁决\n- 电闸跳火，怪物被电弧逼退。",
            combat_state={
                "clear_pending_attack": True,
                "notes": "电闸跳火，怪物暂被封在走廊",
            },
        )],
    ]
    d2 = await _run_turn(
        storage, world_id, fake_llm, steps_special,
        "我扑向走廊拉下电闸", rng=SeqRng([2, 0]),
    )
    assert [c["id"] for c in d2.opened_storylets] == ["s_switch"]
    assert any(c.get("skill_or_attribute") == "敏捷" for c in d2.checks)
    cc = storage.get_combat_runtime(world_id)
    assert cc.get("pending_attack") is None
    assert cc.get("notes") == "电闸跳火，怪物暂被封在走廊"
    assert cc["in_combat"] is True
    prompt2 = assemble(storage, world_id).prompt
    assert "【待响应攻击】" not in prompt2
    assert "【战况便签】电闸跳火，怪物暂被封在走廊" in prompt2

    # 第三轮：直接收束冲突（敌人未死也能退出）
    d3 = await _run_turn(
        storage, world_id, fake_llm,
        [[_present("### 规则裁决\n- 冲突收束。", combat_state={"active": False})]],
        "我趁乱退回安全通道",
    )
    assert d3.turn_num == 3
    # 战况记录态清空、战斗中标记卸下
    assert storage.get_combat_runtime(world_id) == {}
    player = storage.get_entity(world_id, "player_01")
    monster = storage.get_entity(world_id, "monster")
    assert BATTLE_TAG not in player["tags"]
    assert BATTLE_TAG not in monster["tags"]
    # 敌人未死、持久伤情保留
    assert monster["hp"] == 20 and "重伤" in monster["tags"]
    assert read_combat(storage, world_id)["in_combat"] is False
    assert "【当前冲突态势】" not in assemble(storage, world_id).prompt


# ============================================
# 5. 同轮消费旧挂起并产生新挂起
# ============================================

async def test_same_turn_consumes_old_pending_and_keeps_new_suspend(storage, world_id, fake_llm):
    """同轮先 strike 消费 A 的挂起，再 suspend 挂起 B 的新攻击：最终落库为 B 的新挂起。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "monster_a", "缝合胚蜕A", hp=20)
    _make_npc(storage, world_id, "monster_b", "缝合胚蜕B", hp=20)

    # 第一轮：开战并挂起 A 的攻击
    steps_open = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster_a", "monster_b"],
        })],
        [_call("c2", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "monster_a", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "threat": "A 的扑击",
        })],
        [_present()],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_open, "双怪合围而至", rng=SeqRng([]),
    )
    assert read_combat(storage, world_id)["pending_attack"]["attacker_id"] == "monster_a"

    # 第二轮：先消费 A 的挂起（攻击失败未命中），再挂起 B 的新攻击
    steps_turn2 = [
        [
            _call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "monster_a", "target_id": "player_01",
                "defense": "dodge",
            }),
            _call("c2", "combat_resolve", {
                "action": "suspend",
                "attacker_id": "monster_b", "target_id": "player_01",
                "attack_skill": "斗殴", "damage_expression": "1D6",
                "threat": "B 的追击",
            }),
        ],
        [_present("### 规则裁决\n- A 的攻击被闪开，B 紧随而至。")],
    ]
    d2 = await _run_turn(
        storage, world_id, fake_llm, steps_turn2,
        "我侧身闪避后迎向 B", rng=SeqRng([5, 5, 4, 0]),
    )
    assert d2.turn_num == 2
    # A 的攻击 55 >= 斗殴 50 失手，玩家未受伤
    assert storage.get_entity(world_id, "player_01")["hp"] == 12
    # 最终落库为 B 的新挂起（不被 consumed 标志误清空）
    pending = read_combat(storage, world_id)["pending_attack"]
    assert pending is not None
    assert pending["attacker_id"] == "monster_b"
    assert pending["target_id"] == "player_01"
    assert pending["attack_skill"] == "斗殴"
    assert pending["damage_expression"] == "1D6"
    assert pending["threat"] == "B 的追击"
    assert storage.get_combat_runtime(world_id)["in_combat"] is True
    assert "【待响应攻击】" in assemble(storage, world_id).prompt


# ============================================
# 6. 旧存档 pending_reaction 兼容读取
# ============================================

async def test_legacy_pending_reaction_read_and_cleared_after_settlement(storage, world_id, fake_llm):
    """旧存档仅含 pending_reaction：read_combat 与恢复结算平滑兼容并在结算后清理旧键。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "monster", "缝合胚蜕", hp=20, tags=[BATTLE_TAG])
    storage.set_combat_runtime(world_id, {
        "in_combat": True,
        "round_num": 2,
        "turn_order": [
            {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
            {"entity_id": "monster", "dex": 40, "effective_dex": 40, "ready_gun": False},
        ],
        "pending_reaction": {
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "damage_bonus": "", "threat": "旧档偷袭",
        },
        "notes": "旧存档战况",
    })

    # 旧键映射为规范化 pending_attack，并进入 L4【待响应攻击】
    legacy = read_combat(storage, world_id)["pending_attack"]
    assert legacy["attacker_id"] == "monster"
    assert legacy["target_id"] == "player_01"
    assert legacy["attack_skill"] == "斗殴"
    assert legacy["damage_expression"] == "1D6"
    assert legacy["threat"] == "旧档偷袭"
    prompt = assemble(storage, world_id).prompt
    assert "【待响应攻击】" in prompt and "旧档偷袭" in prompt

    # 恢复轮沿用旧档挂起参数结算，结算后清理旧键
    steps = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": "dodge",
        })],
        [_present("### 规则裁决\n- 旧档挂起攻击已结算。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps, "我闪避来袭", rng=SeqRng([3, 2, 7, 8, 4]),
    )
    assert storage.get_entity(world_id, "player_01")["hp"] == 8
    raw = storage.get_combat_runtime(world_id)
    assert "pending_reaction" not in raw
    assert raw.get("pending_attack") is None
    assert raw["in_combat"] is True and raw["notes"] == "旧存档战况"
    assert read_combat(storage, world_id)["pending_attack"] is None


# ============================================
# 7. 完整单轮与多轮回档零残留
# ============================================

async def test_open_combat_turn_rollback_leaves_no_residue(storage, world_id, fake_llm):
    """开战轮（新建怪物 + 打标 + combat_runtime）单轮回档后零残留。"""
    _seed_pc(storage, world_id)
    steps = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster"],
            "new_entities": [dict(_MONSTER_SPEC, hp=13)],
        })],
        [_present("### 规则裁决\n- 战斗建立。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps, "我拔剑冲向怪物", rng=SeqRng([]),
    )
    assert storage.get_entity(world_id, "monster") is not None
    assert BATTLE_TAG in storage.get_entity(world_id, "player_01")["tags"]
    assert storage.get_combat_runtime(world_id)["in_combat"] is True

    storage.undo_turn(world_id, 1)

    assert storage.get_turn(world_id, 1) is None
    assert storage.get_entity(world_id, "monster") is None
    assert storage.get_combat_runtime(world_id) == {}
    assert BATTLE_TAG not in storage.get_entity(world_id, "player_01")["tags"]


async def test_multi_turn_combat_undo_from_restores_exact_states(storage, world_id, fake_llm):
    """开战/挂起/扣血/收束多轮后，undo_from 可精确复原到任意目标轮。"""
    _seed_pc(storage, world_id)

    # 第 1 轮：开战 + 挂起怪物攻击
    d1 = await _open_and_suspend(
        storage, world_id, fake_llm, rng=SeqRng([]),
        spec={"hp": 13},
    )
    assert d1.turn_num == 1
    cc1 = storage.get_combat_runtime(world_id)
    assert cc1["in_combat"] is True
    assert read_combat(storage, world_id)["pending_attack"]["attacker_id"] == "monster"
    assert BATTLE_TAG in storage.get_entity(world_id, "player_01")["tags"]
    assert BATTLE_TAG in storage.get_entity(world_id, "monster")["tags"]

    # 第 2 轮：恢复结算（玩家被命中 4 点，12 → 8）
    steps2 = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": "dodge",
        })],
        [_present("### 规则裁决\n- 玩家被利爪扫中。")],
    ]
    d2 = await _run_turn(
        storage, world_id, fake_llm, steps2, "我侧身格挡", rng=SeqRng([3, 2, 7, 8, 4]),
    )
    assert d2.turn_num == 2
    assert storage.get_entity(world_id, "player_01")["hp"] == 8
    cc2 = storage.get_combat_runtime(world_id)
    assert cc2["in_combat"] is True and cc2.get("pending_attack") is None

    # 第 3 轮：玩家反击（怪物 13 → 10）并结束冲突
    steps3 = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "player_01", "target_id": "monster",
            "attack_skill": "格斗", "defense": "none",
            "damage_expression": "1D6",
        })],
        [_present(
            "### 规则裁决\n- 玩家劈退怪物，冲突收束。",
            combat_state={"active": False},
        )],
    ]
    d3 = await _run_turn(
        storage, world_id, fake_llm, steps3, "我挥剑追斩", rng=SeqRng([5, 2, 3]),
    )
    assert d3.turn_num == 3
    assert storage.get_entity(world_id, "monster")["hp"] == 10
    assert storage.get_combat_runtime(world_id) == {}
    assert BATTLE_TAG not in storage.get_entity(world_id, "monster")["tags"]

    # 回档到第 3 轮之前：精确恢复第 2 轮后的战况与血量
    storage.undo_from(world_id, 3)
    assert storage.get_turn(world_id, 3) is None
    assert storage.get_entity(world_id, "monster")["hp"] == 13
    assert BATTLE_TAG in storage.get_entity(world_id, "monster")["tags"]
    assert storage.get_entity(world_id, "player_01")["hp"] == 8
    cc_after = storage.get_combat_runtime(world_id)
    assert cc_after["in_combat"] is True and cc_after.get("pending_attack") is None

    # 回档到第 2 轮之前：精确恢复第 1 轮后的挂起状态
    storage.undo_from(world_id, 2)
    assert storage.get_turn(world_id, 2) is None
    assert storage.get_entity(world_id, "player_01")["hp"] == 12
    cc_before = storage.get_combat_runtime(world_id)
    assert cc_before["in_combat"] is True
    assert read_combat(storage, world_id)["pending_attack"]["attacker_id"] == "monster"

    # 回档到第 1 轮之前：新怪物删除、战况清空、PC 标记复原
    storage.undo_from(world_id, 1)
    assert storage.get_turn(world_id, 1) is None
    assert storage.get_entity(world_id, "monster") is None
    assert storage.get_combat_runtime(world_id) == {}
    player = storage.get_entity(world_id, "player_01")
    assert player["hp"] == 12 and BATTLE_TAG not in player["tags"]


# ============================================
# 8. 非冲突态突发冷枪
# ============================================

async def test_sudden_ranged_strike_without_start_combat(storage, world_id, fake_llm):
    """不调 start_combat 直接远程 strike：精确扣血与重伤级联，且不误开启持久 in_combat。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "sniper", "伏击者", hp=10, skills={"手枪": 60})

    steps = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "sniper", "target_id": "player_01",
            "attack_skill": "手枪", "attack_kind": "ranged",
            "defense": "none", "damage_expression": "1D10",
        })],
        [_present("### 规则裁决\n- 冷枪命中，调查员重伤倒地。")],
    ]
    directive = await _run_turn(
        storage, world_id, fake_llm, steps, "走廊尽头忽然响起枪声",
        rng=SeqRng([5, 2, 6, 6, 6]),
    )

    player = storage.get_entity(world_id, "player_01")
    # 手枪 52/60 REGULAR 命中，1D10 伤害 6 → HP 12→6，达到半血构成重伤；
    # CON 66/50 失败 → 昏迷 + 倒地
    assert player["hp"] == 6
    assert "重伤" in player["tags"] and "倒地" in player["tags"]
    assert "昏迷" in player["tags"] and "濒死" not in player["tags"]
    assert BATTLE_TAG not in player["tags"]
    # 检定权威区含射击与重伤 CON 检定
    assert any(c.get("skill_or_attribute") == "手枪" for c in directive.checks)
    assert any(c.get("kind") == "con_check_major_wound" for c in directive.checks)
    # 未开启持久冲突态：combat_runtime 保持空，L4 无冲突污染
    assert storage.get_combat_runtime(world_id) == {}
    assert read_combat(storage, world_id)["in_combat"] is False
    assert "【当前冲突态势】" not in assemble(storage, world_id).prompt


# ============================================
# 9. 记录态先攻进度与行动次序提示
# ============================================

async def test_snapshot_marks_turn_progress_and_pending_wording(storage, world_id, fake_llm):
    """L4 先攻序标当前回合/已行动，追加【当前回合】提示，待响应攻击文案纠偏。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "monster", "缝合胚蜕", hp=20)

    # 第 1 轮：开战——先攻序首位（PC）为当前回合
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "start_combat", {
                "participant_ids": ["player_01", "monster"],
            })],
            [_present("### 规则裁决\n- 冲突爆发。", combat_state={"notes": "走廊遭遇"})],
        ],
        "我拔剑迎上去", rng=SeqRng([]),
    )
    cc1 = read_combat(storage, world_id)
    assert cc1["acted_ids"] == []
    assert cc1["current_actor"] == "player_01"
    prompt1 = assemble(storage, world_id).prompt
    assert "洪亭（◀ 当前回合）" in prompt1
    assert "【当前回合】轮到 洪亭(player_01) 行动。" in prompt1

    # 第 2 轮：PC 主动出手，行动后轮到怪物
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "player_01", "target_id": "monster",
                "attack_skill": "格斗", "defense": "none",
                "damage_expression": "1D6",
            })],
            [_present("### 规则裁决\n- 长剑砍中怪物。")],
        ],
        "我挥剑砍向怪物", rng=SeqRng([5, 2, 3]),
    )
    cc2 = read_combat(storage, world_id)
    assert cc2["acted_ids"] == ["player_01"]
    assert cc2["current_actor"] == "monster"
    prompt2 = assemble(storage, world_id).prompt
    assert "洪亭（已行动）" in prompt2
    assert "缝合胚蜕（◀ 当前回合）" in prompt2
    assert "【当前回合】轮到 缝合胚蜕(monster) 行动。" in prompt2

    # 第 3 轮：怪物挂起攻击——文案纠偏，不再出现“或采取特殊行动”
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "combat_resolve", {
                "action": "suspend",
                "attacker_id": "monster", "target_id": "player_01",
                "attack_skill": "斗殴", "damage_expression": "1D6",
                "threat": "利爪撕咬",
            })],
            [_present("### 规则裁决\n- 怪物扑来，攻击挂起。")],
        ],
        "我盯着扑来的怪物", rng=SeqRng([]),
    )
    prompt3 = assemble(storage, world_id).prompt
    assert "【待响应攻击】" in prompt3
    assert "或采取特殊行动" not in prompt3
    assert "此刻为 缝合胚蜕(monster) 的攻击回合（非 洪亭(player_01) 的主动回合）" in prompt3
    assert "仅等待玩家对本次攻击做出应对" in prompt3
    # 挂起期间不渲染【当前回合】主动提示
    assert "【当前回合】" not in prompt3


async def test_reaction_round_marks_only_enemy_and_round_rolls_over(storage, world_id, fake_llm):
    """反应轮只将敌方记为已行动，不吞玩家回合；整轮可行动者均动完自动回卷。"""
    _seed_pc(storage, world_id)
    await _open_and_suspend(storage, world_id, fake_llm, rng=SeqRng([]))
    cc1 = read_combat(storage, world_id)
    assert cc1["acted_ids"] == []
    assert cc1["current_actor"] == "monster"

    # 第 2 轮：玩家声明闪避——只消费敌方挂起攻击，敌方计为已行动
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "monster", "target_id": "player_01",
                "defense": "dodge",
            })],
            [_present("### 规则裁决\n- 玩家勉强避开利爪。")],
        ],
        "我往侧面扑开", rng=SeqRng([3, 2, 7, 8, 4]),
    )
    cc2 = read_combat(storage, world_id)
    assert cc2["acted_ids"] == ["monster"]
    assert cc2["current_actor"] == "player_01"
    assert cc2["round_num"] == 1

    # 第 3 轮：PC 出手，整轮可行动者全数动完 → 自动回卷到第 2 轮
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "player_01", "target_id": "monster",
                "attack_skill": "格斗", "defense": "none",
                "damage_expression": "1D6",
            })],
            [_present("### 规则裁决\n- 玩家反击得手。")],
        ],
        "我反手劈向怪物", rng=SeqRng([5, 2, 3]),
    )
    cc3 = read_combat(storage, world_id)
    assert cc3["round_num"] == 2
    assert cc3["acted_ids"] == []
    assert cc3["current_actor"] == "player_01"


async def test_explicit_round_num_does_not_double_increment_on_rollover(
    storage, world_id, fake_llm,
):
    """第 1 轮末位行动完毕且 Director 显式传 round_num=2 时，落库准确为 2 不跳到 3。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "monster", "缝合胚蜕", hp=20)

    # 第 1 轮：开战，PC 先攻位当前回合
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "start_combat", {
                "participant_ids": ["player_01", "monster"],
            })],
            [_present("### 规则裁决\n- 冲突爆发。")],
        ],
        "我拔剑迎上去", rng=SeqRng([]),
    )

    # 第 2 轮：PC 出手，记为已行动，轮到怪物
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "player_01", "target_id": "monster",
                "attack_skill": "格斗", "defense": "none",
                "damage_expression": "1D6",
            })],
            [_present("### 规则裁决\n- 长剑砍中怪物。")],
        ],
        "我挥剑砍向怪物", rng=SeqRng([5, 2, 3]),
    )
    cc2 = read_combat(storage, world_id)
    assert cc2["round_num"] == 1
    assert cc2["acted_ids"] == ["player_01"]

    # 第 3 轮：怪物末位行动完毕（整轮可行动者全动完），Director 显式升轮为 2
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "monster", "target_id": "player_01",
                "attack_skill": "斗殴", "defense": "none",
                "damage_expression": "1D6",
            })],
            [_present(
                "### 规则裁决\n- 怪物利爪扫中玩家，第 1 轮结束。",
                combat_state={"round_num": 2},
            )],
        ],
        "我硬吃这一击", rng=SeqRng([3, 2, 4]),
    )
    cc3 = read_combat(storage, world_id)
    assert cc3["round_num"] == 2
    assert cc3["acted_ids"] == []


async def test_special_action_counts_as_acted_and_rollback_restores_progress(
    storage, world_id, fake_llm,
):
    """玩家主动回合的非 combat_resolve 特殊行动计入 acted_ids；单轮回档精确复原进度。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "monster", "缝合胚蜕", hp=20)
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "start_combat", {
                "participant_ids": ["player_01", "monster"],
            })],
            [_present("### 规则裁决\n- 冲突爆发。", combat_state={"notes": "走廊遭遇"})],
        ],
        "我拔剑迎上去", rng=SeqRng([]),
    )

    # 第 2 轮：玩家拉电闸（非 combat_resolve）——自动记为已行动
    await _run_turn(
        storage, world_id, fake_llm,
        [
            [_call("c1", "check_and_update_stats", {
                "entity_id": "player_01", "skill_or_attribute": "敏捷",
            })],
            [_present(
                "### 规则裁决\n- 电闸跳火。",
                combat_state={"notes": "电闸跳火，怪物被封在走廊"},
            )],
        ],
        "我扑向走廊拉下电闸", rng=SeqRng([2, 0]),
    )
    cc2 = read_combat(storage, world_id)
    assert cc2["acted_ids"] == ["player_01"]
    assert cc2["current_actor"] == "monster"

    # 单轮回档：精确复原 acted_ids 与 current_actor
    storage.undo_turn(world_id, 2)
    cc_back = read_combat(storage, world_id)
    assert cc_back["acted_ids"] == []
    assert cc_back["current_actor"] == "player_01"
    assert cc_back["round_num"] == 1


# ============================================
# 10. 公开状态展示：零敌方暗数值泄露
# ============================================

# 敌方暗数据哨兵值：选用与轮次/骰值不重叠的数字，便于断言零泄露
_LEAK_HP = "27"
_LEAK_DEX = "43"
_LEAK_SKILL = "61"


def test_public_combat_renderers_never_leak_enemy_hidden_stats(storage, world_id):
    """状态条与回合脉络只用公开名称与公开状态，绝不泄露敌方 HP/护甲/DEX/技能值或实体 ID。"""
    _seed_pc(storage, world_id)
    _make_npc(
        storage, world_id, "monster", "缝合胚蜕", hp=int(_LEAK_HP),
        skills={
            "DEX": int(_LEAK_DEX), "格斗": int(_LEAK_SKILL), "斗殴": int(_LEAK_SKILL),
            "ARMOR": 6, "护甲": 6, "闪避": 47,
        },
    )
    storage.set_combat_runtime(world_id, {
        "in_combat": True,
        "round_num": 3,
        "turn_order": [
            {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
            {"entity_id": "monster", "dex": int(_LEAK_DEX),
             "effective_dex": int(_LEAK_DEX), "ready_gun": False},
        ],
        "acted_ids": ["player_01"],
        "current_actor": "monster",
        "pending_attack": {
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D4",
            "threat": "利爪撕咬",
        },
    })
    entities = {e["id"]: e for e in storage.get_entities(world_id)}
    cc = read_combat(storage, world_id)
    line = render_combat_status_line(storage, world_id, cc, entities)
    ctx = render_combat_narrator_context(storage, world_id, {}, cc, entities)

    assert line.startswith("【第 3 轮｜等待应对：缝合胚蜕的攻击】")
    assert "先攻：" in line and "洪亭" in line and "缝合胚蜕" in line
    assert "第 3 轮先攻现状：" in ctx
    assert "利爪撕咬" in ctx
    # 状态：绝不含横幅排版符与敌方隐藏数值
    assert "————" not in ctx
    for text in (line, ctx):
        assert text != ""
        for leaked in (
            _LEAK_HP, _LEAK_DEX, _LEAK_SKILL, "47", "HP", "护甲", "ARMOR",
            "DEX", "格斗", "斗殴", "闪避", "monster", "player_01", "1D4",
        ):
            assert leaked not in text


def test_status_line_marks_public_order_and_switches_header(storage, world_id):
    """状态条头部区分玩家回合与等待应对，先攻序标注 ◀ / 已倒下，非冲突态返回空串。"""
    _seed_pc(storage, world_id)
    _make_npc(storage, world_id, "monster", "缝合胚蜕", hp=0)
    entities = {e["id"]: e for e in storage.get_entities(world_id)}
    order = [
        {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
        {"entity_id": "monster", "dex": 40, "effective_dex": 40, "ready_gun": False},
    ]
    storage.set_combat_runtime(world_id, {
        "in_combat": True, "round_num": 2, "turn_order": order,
        "acted_ids": [], "current_actor": "player_01",
    })
    line = render_combat_status_line(
        storage, world_id, read_combat(storage, world_id), entities,
    )
    assert line.startswith("【第 2 轮｜洪亭的回合】")
    assert "洪亭（◀）" in line and "缝合胚蜕（已倒下）" in line

    # 挂起攻击时头部切换为等待应对
    storage.set_combat_runtime(world_id, {
        "in_combat": True, "round_num": 2, "turn_order": order,
        "acted_ids": ["player_01"], "current_actor": "monster",
        "pending_attack": {
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D4",
        },
    })
    line2 = render_combat_status_line(
        storage, world_id, read_combat(storage, world_id), entities,
    )
    assert line2.startswith("【第 2 轮｜等待应对：缝合胚蜕的攻击】")
    assert "洪亭（已行动）" in line2

    # 非冲突态不输出状态条
    storage.set_combat_runtime(world_id, {})
    assert render_combat_status_line(
        storage, world_id, read_combat(storage, world_id), entities,
    ) == ""


# ============================================
# 11. 管线状态条 / 冲突收束横幅
# ============================================

async def test_pipeline_status_line_outro_and_resume_exploration(
    storage, world_id, fake_llm,
):
    """持续冲突轮前置 1 行状态条且不入 Narrator 上下文；收束轮末尾拼冲突结束横幅；
    下一探索轮恢复常规演播、无状态条。"""
    _seed_pc(storage, world_id)
    # 骰序：第 3 轮 怪物 32 命中 + 玩家 78 闪避失败 + 1D6 伤害 4；第 4 轮 玩家 52 命中 + 1D6 伤害 3
    director = Director(
        storage, llm=fake_llm.call, rng=SeqRng([3, 2, 7, 8, 4, 5, 2, 3]),
    )
    narrator = Narrator(llm=fake_llm.call)

    # 第 1 轮：开战（仅拼开场公告，不重复拼状态条）
    fake_llm.set_response("smart", _sequence([
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster"],
            "new_entities": [dict(_MONSTER_SPEC)],
        })],
        [_present("### 规则裁决\n- 冲突爆发。")],
    ]))
    fake_llm.set_response("standard", "怪物从阴影里直起。")
    t1 = await run_narrated_turn(
        storage, world_id, "我拔剑迎上", director=director, narrator=narrator,
    )
    assert t1.directive.combat_intro
    assert t1.directive.combat_status_line == ""
    assert t1.narration == f"{t1.directive.combat_intro}\n\n怪物从阴影里直起。"

    # 第 2 轮：怪物挂起攻击 → 状态条为“等待应对”
    fake_llm.set_response("smart", _sequence([
        [_call("c1", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "threat": "利爪撕咬",
        })],
        [_present("### 规则裁决\n- 怪物扑来，攻击挂起。")],
    ]))
    fake_llm.set_response("standard", "利爪破空而至。")
    t2 = await run_narrated_turn(
        storage, world_id, "我紧盯扑来的怪物", director=director, narrator=narrator,
    )
    status2 = t2.directive.combat_status_line
    assert status2.startswith("【第 1 轮｜等待应对：缝合胚蜕的攻击】")
    assert status2.count("\n") == 0 and "先攻：" in status2
    assert t2.narration == f"{status2}\n\n利爪破空而至。"
    user2 = [
        c["messages"][1]["content"] for c in fake_llm.calls if c["tier"] == "standard"
    ][-1]
    # 状态：状态条绝不进 Narrator 上下文，脉络只给公开语义事实
    assert status2 not in user2
    assert "【第 1 轮｜" not in user2
    assert "【战场回合脉络】" in user2
    assert _LEAK_HP not in user2 and _LEAK_DEX not in user2 and _LEAK_SKILL not in user2

    # 第 3 轮：玩家声明闪避 → 状态条切换为玩家回合
    fake_llm.set_response("smart", _sequence([
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": "dodge",
        })],
        [_present("### 规则裁决\n- 玩家勉强避开利爪。")],
    ]))
    fake_llm.set_response("standard", "你侧身滚开，利爪擦过肩头。")
    t3 = await run_narrated_turn(
        storage, world_id, "我向侧方扑开", director=director, narrator=narrator,
    )
    assert storage.get_entity(world_id, "player_01")["hp"] == 8
    status3 = t3.directive.combat_status_line
    # 第 2 轮：整轮可行动者已全部动完，自动回卷到下一轮并轮到玩家
    assert status3.startswith("【第 2 轮｜洪亭的回合】")
    assert "洪亭（◀）" in status3
    assert t3.narration == f"{status3}\n\n你侧身滚开，利爪擦过肩头。"

    # 第 4 轮：玩家反击并收束冲突 → 演播末尾拼冲突结束横幅
    fake_llm.set_response("smart", _sequence([
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "player_01", "target_id": "monster",
            "attack_skill": "格斗", "defense": "none",
            "damage_expression": "1D6",
        })],
        [_present(
            "### 规则裁决\n- 怪物退去，冲突收束。",
            combat_state={"active": False},
        )],
    ]))
    fake_llm.set_response("standard", "剑锋逼退怪物，走廊安静下来。")
    t4 = await run_narrated_turn(
        storage, world_id, "我挥剑逼退怪物", director=director, narrator=narrator,
    )
    assert t4.directive.combat_ended is True
    assert t4.directive.combat_status_line == ""
    assert t4.narration == (
        "剑锋逼退怪物，走廊安静下来。\n\n————冲突结束————"
    )
    assert storage.get_combat_runtime(world_id) == {}

    # 第 5 轮：探索轮恢复常规演播，无状态条与横幅
    fake_llm.set_response("smart", _sequence([
        [_present("### 规则裁决\n- 走廊重归寂静。")],
    ]))
    fake_llm.set_response("standard", "[废弃医院 - 走廊 - 深夜] 你扶着墙慢慢喘气。")
    t5 = await run_narrated_turn(
        storage, world_id, "我靠着墙喘气", director=director, narrator=narrator,
    )
    assert t5.directive.combat_status_line == ""
    assert t5.directive.combat_ended is False
    assert t5.narration == "[废弃医院 - 走廊 - 深夜] 你扶着墙慢慢喘气。"
    assert "————冲突结束————" not in t5.narration


async def test_pipeline_pending_status_line_never_enters_narrator_context(
    storage, world_id, fake_llm,
):
    """挂起等待应对的持续冲突轮同样只前置 1 行状态条，且不入 Narrator 上下文。"""
    _seed_pc(storage, world_id)
    director = Director(storage, llm=fake_llm.call, rng=SeqRng([]))
    narrator = Narrator(llm=fake_llm.call)

    # 第 1 轮：开战 + 挂起（本轮只拼开场公告）
    fake_llm.set_response("smart", _sequence([
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster"],
            "new_entities": [dict(_MONSTER_SPEC)],
        })],
        [_call("c2", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "threat": "利爪撕咬",
        })],
        [_present("### 规则裁决\n- 怪物袭来，攻击挂起。")],
    ]))
    fake_llm.set_response("standard", "怪物嘶吼着扑来。")
    t1 = await run_narrated_turn(
        storage, world_id, "我举剑迎向怪物", director=director, narrator=narrator,
    )
    assert t1.directive.combat_intro and t1.directive.combat_status_line == ""

    # 第 2 轮：玩家声明防御 → 敌方挂起结算后仍活跃，前置状态条拼在叙事之前
    fake_llm.set_response("smart", _sequence([
        [_call("c1", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "threat": "再次扑咬",
        })],
        [_present("### 规则裁决\n- 怪物再度扑咬，攻击挂起。")],
    ]))
    fake_llm.set_response("standard", "利爪再度扫来。")
    t2 = await run_narrated_turn(
        storage, world_id, "我侧身周旋", director=director, narrator=narrator,
    )
    assert t2.directive.combat_status_line.startswith(
        "【第 1 轮｜等待应对：缝合胚蜕的攻击】"
    )
    assert t2.narration == f"{t2.directive.combat_status_line}\n\n利爪再度扫来。"
    user2 = [
        c["messages"][1]["content"] for c in fake_llm.calls if c["tier"] == "standard"
    ][-1]
    assert t2.directive.combat_status_line not in user2
    assert "当前等待：缝合胚蜕的攻击回合（再次扑咬）" in user2


# ============================================
# 12. 跨轮挂起自动回卷与 PC 回合保护
# ============================================

async def test_cross_round_suspend_clears_stale_acted_ids_and_preserves_pc_turn(
    storage, world_id, fake_llm,
):
    """复现旧轮末挂起跨入新轮：清旧轮 acted_ids、补齐 attack_kind 并保住 PC 主动回合。"""
    _seed_pc(storage, world_id, skills={"手枪": 60}, tags=[BATTLE_TAG])
    _make_npc(
        storage, world_id, "bruno", "布鲁诺", hp=14,
        skills={"DEX": 70, "射击": 50}, tags=[BATTLE_TAG],
    )
    _make_npc(
        storage, world_id, "karl", "卡尔", hp=12,
        skills={"DEX": 40, "CON": 50}, tags=[BATTLE_TAG],
    )
    storage.set_combat_runtime(world_id, {
        "in_combat": True,
        "round_num": 1,
        "turn_order": [
            {"entity_id": "bruno", "dex": 70, "effective_dex": 70, "ready_gun": False},
            {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
            {"entity_id": "karl", "dex": 40, "effective_dex": 40, "ready_gun": False},
        ],
        "acted_ids": ["bruno"],
        "current_actor": "player_01",
        "pending_attack": None,
    })

    # 状态：手枪 52 命中，1D10 伤害 8 令卡尔 HP 4/12 重伤，CON 88 失败昏迷倒地
    steps_turn3 = [
        [
            _call("c1", "combat_resolve", {
                "action": "strike",
                "attacker_id": "player_01", "target_id": "karl",
                "attack_skill": "手枪", "attack_kind": "ranged",
                "defense": "none", "damage_expression": "1D10",
            }),
            _call("c2", "combat_resolve", {
                "action": "suspend",
                "attacker_id": "bruno", "target_id": "player_01",
                "attack_skill": "射击", "damage_expression": "1D10",
                "threat": "布鲁诺再次扣动扳机",
            }),
        ],
        [_present(
            "### 规则裁决\n- 卡尔中弹昏迷倒地，布鲁诺再次举枪。",
            combat_state={"round_num": 2, "notes": "卡尔倒地，第2轮布鲁诺开枪"},
        )],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_turn3,
        "我朝卡尔开枪后掩护自己", rng=SeqRng([5, 2, 8, 8, 8]),
    )

    karl = storage.get_entity(world_id, "karl")
    assert karl["hp"] == 4
    assert {"重伤", "倒地", "昏迷"} <= set(karl["tags"])
    cc3 = storage.get_combat_runtime(world_id)
    assert cc3["round_num"] == 2
    assert cc3["acted_ids"] == []
    assert cc3["current_actor"] == "bruno"
    assert cc3["pending_attack"]["attacker_id"] == "bruno"
    assert cc3["pending_attack"]["attack_kind"] == "ranged"
    prompt3 = assemble(storage, world_id).prompt
    assert "洪亭" in prompt3
    assert "洪亭（已行动）" not in prompt3

    # 状态：远程新口径下不改闪避，直接 defense=none 结算第 2 轮射击：82 > 50 失手
    steps_turn4 = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "bruno", "target_id": "player_01",
            "defense": "none",
        })],
        [_present("### 规则裁决\n- 玩家压低身形，子弹从头顶掠过。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_turn4,
        "我压低身形躲避射击", rng=SeqRng([8, 2]),
    )
    assert storage.get_entity(world_id, "player_01")["hp"] == 12
    cc4 = storage.get_combat_runtime(world_id)
    assert cc4["round_num"] == 2
    assert cc4["acted_ids"] == ["bruno"]
    assert cc4["current_actor"] == "player_01"
    assert cc4["pending_attack"] is None


async def test_cross_round_suspend_auto_rolls_over_without_explicit_round_num(
    storage, world_id, fake_llm,
):
    """未显式传 round_num 时，整轮走完或旧轮已行动者再次挂起都自动回卷到下一轮。"""
    _seed_pc(storage, world_id, tags=[BATTLE_TAG])
    _make_npc(
        storage, world_id, "bruno", "布鲁诺", hp=12,
        skills={"DEX": 70, "射击": 50}, tags=[BATTLE_TAG],
    )
    storage.set_combat_runtime(world_id, {
        "in_combat": True,
        "round_num": 1,
        "turn_order": [
            {"entity_id": "bruno", "dex": 70, "effective_dex": 70, "ready_gun": False},
            {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
        ],
        "acted_ids": ["bruno", "player_01"],
        "current_actor": "bruno",
        "pending_attack": None,
    })

    # 状态：全部可动者已动完，首位布鲁诺再次挂起射击且不显式给 round_num
    steps = [
        [_call("c1", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "bruno", "target_id": "player_01",
            "attack_skill": "射击", "damage_expression": "1D10",
            "threat": "布鲁诺再次扣动扳机",
        })],
        [_present(
            "### 规则裁决\n- 布鲁诺再度开枪。",
            combat_state={"notes": "第2轮布鲁诺开枪"},
        )],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps,
        "我盯着布鲁诺的枪口", rng=SeqRng([]),
    )
    cc = read_combat(storage, world_id)
    assert cc["round_num"] == 2
    assert cc["acted_ids"] == []
    assert cc["current_actor"] == "bruno"

    # 状态：旧轮仍有未失能未动者，但已行动过的挂起方再次挂起即自动回卷
    from src.agent.combat import sync_round_progress

    order = [
        {"entity_id": "bruno", "dex": 70, "effective_dex": 70, "ready_gun": False},
        {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
        {"entity_id": "karl", "dex": 40, "effective_dex": 40, "ready_gun": False},
    ]
    entities = {
        "bruno": {"id": "bruno", "hp": 12, "tags": [BATTLE_TAG]},
        "player_01": {"id": "player_01", "hp": 12, "tags": [BATTLE_TAG]},
        "karl": {"id": "karl", "hp": 12, "tags": [BATTLE_TAG]},
    }
    out = sync_round_progress(
        {
            "in_combat": True,
            "round_num": 1,
            "turn_order": order,
            "acted_ids": ["bruno"],
            "current_actor": "player_01",
            "pending_attack": {
                "attacker_id": "bruno", "target_id": "player_01",
                "attack_skill": "射击", "damage_expression": "1D10",
            },
        },
        entities,
        round_advanced=False,
    )
    assert out["round_num"] == 2
    assert out["acted_ids"] == []
    assert out["current_actor"] == "bruno"


async def test_cross_round_pc_special_action_preserves_new_round_npc_acted(
    storage, world_id, fake_llm,
):
    """旧轮末 PC 走特殊行动触发回卷时，新轮 NPC 的已行动记录不被误清。"""
    _seed_pc(storage, world_id, tags=[BATTLE_TAG])
    _make_npc(
        storage, world_id, "npc1", "敌手甲", hp=20,
        skills={"DEX": 75}, tags=[BATTLE_TAG],
    )
    _make_npc(
        storage, world_id, "npc2", "敌手乙", hp=20,
        skills={"DEX": 70}, tags=[BATTLE_TAG],
    )
    storage.set_combat_runtime(world_id, {
        "in_combat": True,
        "round_num": 1,
        "turn_order": [
            {"entity_id": "npc1", "dex": 75, "effective_dex": 75, "ready_gun": False},
            {"entity_id": "npc2", "dex": 70, "effective_dex": 70, "ready_gun": False},
            {"entity_id": "player_01", "dex": 65, "effective_dex": 65, "ready_gun": False},
        ],
        "acted_ids": ["npc1", "npc2"],
        "current_actor": "player_01",
        "pending_attack": None,
    })

    # 状态：PC 特殊行动触发回卷后，npc1 的新轮出手记录须保留
    steps = [
        [_call("c1", "check_and_update_stats", {
            "entity_id": "player_01", "skill_or_attribute": "敏捷",
        })],
        [_call("c2", "combat_resolve", {
            "action": "strike",
            "attacker_id": "npc1", "target_id": "npc2",
            "attack_skill": "斗殴", "defense": "none",
            "damage_expression": "1D6",
        })],
        [_call("c3", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "npc2", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "threat": "敌手乙扑向调查员",
        })],
        [_present(
            "### 规则裁决\n- 敌方攻势再起。",
            combat_state={"notes": "第2轮敌手压上"},
        )],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps,
        "我翻滚寻找掩体", rng=SeqRng([2, 0, 5, 5]),
    )
    cc = read_combat(storage, world_id)
    assert cc["round_num"] == 2
    assert cc["acted_ids"] == ["npc1"]
    assert cc["current_actor"] == "npc2"


async def test_start_combat_new_entity_con_triggers_major_wound_check(
    storage, world_id, fake_llm,
):
    """start_combat 补注册实体的 con 面板参与重伤 CON 检定，失败落库昏迷标签。"""
    _seed_pc(storage, world_id)
    steps_open = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster"],
            "new_entities": [{
                "entity_id": "monster", "name": "缝合胚蜕", "hp": 12,
                "dex": 40, "fight_skill": 50, "con": 50,
            }],
        })],
        [_present("### 规则裁决\n- 战斗爆发。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_open,
        "我举剑迎向怪物", rng=SeqRng([]),
    )
    assert storage.get_entity(world_id, "monster")["attributes_and_skills"]["CON"] == 50

    # 状态：格斗 52 命中，1D10 伤害 8 触发重伤；CON 88 失败落库昏迷
    steps_strike = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "player_01", "target_id": "monster",
            "attack_skill": "格斗", "defense": "none",
            "damage_expression": "1D10",
        })],
        [_present("### 规则裁决\n- 怪物被重创倒地。")],
    ]
    directive = await _run_turn(
        storage, world_id, fake_llm, steps_strike,
        "我挥剑重劈怪物", rng=SeqRng([5, 2, 8, 8, 8]),
    )
    con_checks = [
        c for c in directive.checks if c.get("kind") == "con_check_major_wound"
    ]
    assert len(con_checks) == 1
    assert con_checks[0]["is_success"] is False
    monster = storage.get_entity(world_id, "monster")
    assert monster["hp"] == 4
    assert "昏迷" in monster["tags"]


async def test_suspend_preserves_defense_bonus_penalty_dice_on_melee_recovery(
    storage, world_id, fake_llm,
):
    """挂起登记时记下的防御奖惩骰，恢复轮不重传也须原样透传参与防守检定。"""
    _seed_pc(storage, world_id)
    monster = dict(_MONSTER_SPEC)
    monster["fight_skill"] = 70
    steps_open = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", monster["entity_id"]],
            "new_entities": [monster],
        })],
        [_call("c2", "combat_resolve", {
            "action": "suspend",
            "attacker_id": monster["entity_id"], "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D6",
            "defense_bonus_penalty_dice": 1,
            "threat": "铁管横扫",
        })],
        [_present("### 规则裁决\n- 怪物抡起铁管横扫而来。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_open,
        "我举剑迎向怪物", rng=SeqRng([]),
    )
    pending = read_combat(storage, world_id)["pending_attack"]
    assert pending["defense_bonus_penalty_dice"] == 1

    # 状态：恢复轮只声明 defense=dodge，挂起的 +1 奖励骰仍生效：怪物 35 HARD、闪避 82/12 取小 12 EXTREME 闪开
    steps_recover = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": "dodge",
        })],
        [_present("### 规则裁决\n- 玩家侧身闪过铁管横扫。")],
    ]
    directive = await _run_turn(
        storage, world_id, fake_llm, steps_recover,
        "我侧身闪避铁管",
        rng=SeqRng([3, 5, 8, 2, 1]),
    )
    assert storage.get_entity(world_id, "player_01")["hp"] == 12
    def_block = [c for c in directive.checks if c["entity_id"] == "player_01"][0]
    assert def_block["bonus_penalty_dice"] == 1
    assert def_block["roll_value"] == 12


async def test_pending_strike_override_damage_expression_does_not_double_add_db(
    storage, world_id, fake_llm,
):
    """恢复轮改写伤害公式时不叠回旧 damage_bonus；原样复述时照常继承成对生效。"""
    # 状态：最大 HP 16 使 7 点伤害不达重伤阈值，避免 CON 检定额外消耗骰序
    _seed_pc(storage, world_id, hp=12, hp_max=16)

    # 状态：场景 A——第 1 轮挂起 1D8+1D4，第 2 轮改写为 1D8+1D4 且不传 damage_bonus
    steps_open = [
        [_call("c1", "start_combat", {
            "participant_ids": ["player_01", "monster"],
            "new_entities": [dict(_MONSTER_SPEC)],
        })],
        [_call("c2", "combat_resolve", {
            "action": "suspend",
            "attacker_id": "monster", "target_id": "player_01",
            "attack_skill": "斗殴", "damage_expression": "1D8",
            "damage_bonus": "1D4",
            "threat": "利爪撕咬",
        })],
        [_present("### 规则裁决\n- 怪物扑击，攻击挂起等待防御。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_open,
        "我举剑迎向怪物", rng=SeqRng([]),
    )
    assert read_combat(storage, world_id)["pending_attack"]["damage_bonus"] == "1D4"

    steps_override = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": "none",
            "damage_expression": "1D8+1D4",
        })],
        [_present("### 规则裁决\n- 怪物利爪撕裂调查员。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_override,
        "我咬牙硬吃利爪", rng=SeqRng([3, 2, 5, 2]),
    )
    # 状态：仅 1D8+1D4 = 5 + 2 = 7，不重复叠加挂起的旧 damage_bonus
    assert storage.get_entity(world_id, "player_01")["hp"] == 5

    # 状态：场景 B——单轮回档回第 1 轮挂起态，原样复述 damage_expression 继承旧 damage_bonus
    storage.undo_turn(world_id, 2)
    assert storage.get_entity(world_id, "player_01")["hp"] == 12
    assert read_combat(storage, world_id)["pending_attack"]["damage_bonus"] == "1D4"

    steps_inherit = [
        [_call("c1", "combat_resolve", {
            "action": "strike",
            "attacker_id": "monster", "target_id": "player_01",
            "defense": "none",
            "damage_expression": "1D8",
        })],
        [_present("### 规则裁决\n- 怪物利爪撕裂调查员。")],
    ]
    await _run_turn(
        storage, world_id, fake_llm, steps_inherit,
        "我咬牙硬吃利爪", rng=SeqRng([3, 2, 5, 2]),
    )
    # 状态：1D8 骰 5 + 继承 1D4 骰 2 = 7
    assert storage.get_entity(world_id, "player_01")["hp"] == 5

