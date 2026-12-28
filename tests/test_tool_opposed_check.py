# -*- coding: utf-8 -*-
"""
@File     :   test_tool_opposed_check.py
@Desc     :   对抗检定工具单测：实体/临时 NPC 守方、成功等级/技能值/重掷破局、
             奖惩骰/难度/暗骰标记、参数校验与零副作用契约
@Note     :   纯计算不写库；rng 注入 SeqRng 固定骰序
"""

import pytest

from src.core.exceptions import EntityNotFoundError, SkillNotFoundError
from src.storage.diff import empty_diff
from src.tools import build_opposed_check_schema, opposed_check_tool


class SeqRng:
    """按预设队列依次返回 randint 结果的测试桩。"""

    def __init__(self, values):
        self._values = list(values)

    def randint(self, a, b):
        assert self._values, "预设骰序已耗尽"
        return self._values.pop(0)


@pytest.fixture
def actors(storage, world_id):
    attacker = storage.create_entity(
        world_id,
        "atk",
        "PC",
        "攻击者",
        hp=12,
        hp_max=12,
        attributes_and_skills={"斗殴": 60, "STR": 50, "CON": 50, "闪避": 30},
        tags=["标记"],
    )
    defender = storage.create_entity(
        world_id,
        "def",
        "NPC",
        "防守者",
        hp=12,
        hp_max=12,
        attributes_and_skills={"斗殴": 50, "闪避": 40, "手枪": 40},
        tags=[],
    )
    return attacker, defender


def _call(storage, world_id, rng=None, **kwargs):
    return opposed_check_tool(
        storage, {"world_id": world_id, **kwargs}, rng=rng
    )


# ============================================
# 实体守方与默认技能
# ============================================

def test_entity_defender_uses_attacker_skill_by_default(storage, world_id, actors):
    # 攻方 30 HARD(60，≤ 半值 30)，守方 55 FAILURE(50) → 攻方按成功等级胜
    out = _call(
        storage,
        world_id,
        rng=SeqRng([3, 0, 5, 5]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_id="def",
    )
    assert out["ok"] is True
    assert out["check"]["entity_id"] == "atk"
    assert out["check"]["roll_value"] == 30
    assert out["check"]["threshold"] == 60
    assert out["check"]["success_level"] == "HARD"
    def_block = out["extra_checks"][0]
    assert def_block["entity_id"] == "def"
    assert def_block["skill_or_attribute"] == "斗殴"
    assert def_block["roll_value"] == 55
    assert def_block["threshold"] == 50
    assert def_block["success_level"] == "FAILURE"
    assert out["outcome"] == {
        "winner": "a",
        "winner_entity_id": "atk",
        "tiebreak": "level",
        "reroll_a": None,
        "reroll_b": None,
    }
    assert out["state_diff"] == empty_diff()


def test_entity_defender_explicit_skill_and_difficulty(storage, world_id, actors):
    # 守方闪避 40 取困难阈值 20；掷 15 达成 HARD 成功，攻方 10 EXTREME 更高胜出
    out = _call(
        storage,
        world_id,
        rng=SeqRng([1, 0, 1, 5]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_id="def",
        defender_skill="闪避",
        defender_difficulty="hard",
    )
    assert out["check"]["success_level"] == "EXTREME"
    def_block = out["extra_checks"][0]
    assert def_block["skill_or_attribute"] == "闪避"
    assert def_block["threshold"] == 20
    assert def_block["difficulty"] == "hard"
    assert def_block["success_level"] == "HARD"
    assert out["outcome"]["winner"] == "a"


# ============================================
# 临时 NPC 守方
# ============================================

def test_temporary_defender_value_and_custom_label(storage, world_id, actors):
    # 攻方 20 HARD(60)，守方 40 REGULAR(45) → 攻方胜
    out = _call(
        storage,
        world_id,
        rng=SeqRng([2, 0, 4, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_value=45,
        defender_skill="格挡",
    )
    assert out["check"]["success_level"] == "HARD"
    def_block = out["extra_checks"][0]
    assert def_block["entity_id"] == "NPC"
    assert def_block["skill_or_attribute"] == "格挡"
    assert def_block["threshold"] == 45
    assert def_block["success_level"] == "REGULAR"
    assert out["defender_id"] is None
    assert out["outcome"]["winner"] == "a"
    assert out["outcome"]["winner_entity_id"] == "atk"


def test_temporary_defender_default_skill_label(storage, world_id, actors):
    out = _call(
        storage,
        world_id,
        rng=SeqRng([2, 0, 4, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_value=40,
    )
    assert out["extra_checks"][0]["skill_or_attribute"] == "对抗"


def test_defender_wins(storage, world_id, actors):
    # 攻方 99 失败，守方 41 REGULAR(50) → 守方胜
    out = _call(
        storage,
        world_id,
        rng=SeqRng([9, 9, 4, 1]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_id="def",
    )
    assert out["outcome"]["winner"] == "b"
    assert out["outcome"]["winner_entity_id"] == "def"
    assert "防守者胜出" in out["summary_for_agent"]


def test_both_fail_no_winner(storage, world_id, actors):
    out = _call(
        storage,
        world_id,
        rng=SeqRng([9, 9, 8, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_value=50,
    )
    assert out["outcome"]["winner"] == "none"
    assert out["outcome"]["winner_entity_id"] is None
    assert out["outcome"]["tiebreak"] == ""
    assert "均失败" in out["summary_for_agent"]


# ============================================
# 破局：技能值 / 重掷 / 僵局
# ============================================

def test_tiebreak_by_skill_value(storage, world_id, actors):
    # 双方同为 REGULAR：61? 攻方 51≤60，守方 41≤50 → 攻方技能值 60 > 50 胜
    out = _call(
        storage,
        world_id,
        rng=SeqRng([5, 1, 4, 1]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_value=50,
    )
    assert out["outcome"]["winner"] == "a"
    assert out["outcome"]["tiebreak"] == "skill_value"
    assert out["outcome"]["reroll_a"] is None


def test_tiebreak_by_reroll(storage, world_id, actors):
    # 双方技能值同为 60、同级 REGULAR → 重掷 1D100：攻 02 < 守 05 → 攻方胜
    out = _call(
        storage,
        world_id,
        rng=SeqRng([3, 0, 3, 0, 0, 2, 0, 5]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_value=60,
    )
    assert out["outcome"]["winner"] == "a"
    assert out["outcome"]["tiebreak"] == "reroll"
    assert out["outcome"]["reroll_a"] == 2
    assert out["outcome"]["reroll_b"] == 5


def test_allow_reroll_false_yields_stalemate(storage, world_id, actors):
    out = _call(
        storage,
        world_id,
        rng=SeqRng([3, 0, 3, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_value=60,
        allow_reroll=False,
    )
    assert out["outcome"]["winner"] == "tie"
    assert out["outcome"]["tiebreak"] == "stalemate"
    assert out["outcome"]["winner_entity_id"] is None
    assert out["outcome"]["reroll_a"] is None


# ============================================
# 奖惩骰与暗骰标记
# ============================================

def test_attacker_bonus_penalty_dice_applied(storage, world_id, actors):
    # 攻方 2 奖励骰：候选十位 5/1/0 配个位 4 → 取 04 极难成功
    out = _call(
        storage,
        world_id,
        rng=SeqRng([5, 4, 1, 0, 9, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        attacker_bonus_penalty_dice=2,
        defender_value=10,
    )
    assert out["check"]["roll_value"] == 4
    assert out["check"]["bonus_penalty_dice"] == 2
    assert out["check"]["success_level"] == "EXTREME"
    assert out["extra_checks"][0]["bonus_penalty_dice"] == 0


def test_attacker_hard_difficulty_fails_below_required_level(storage, world_id, actors):
    # 困难阈值 30：掷 40 仅 REGULAR 达成，低于 HARD → 判失败
    out = _call(
        storage,
        world_id,
        rng=SeqRng([4, 0, 9, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        attacker_difficulty="hard",
        defender_value=10,
    )
    assert out["check"]["threshold"] == 30
    assert out["check"]["success_level"] == "FAILURE"
    assert out["check"]["is_success"] is False
    assert out["outcome"]["winner"] == "none"


def test_secret_marks_both_blocks(storage, world_id, actors):
    out = _call(
        storage,
        world_id,
        rng=SeqRng([2, 0, 4, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_id="def",
        secret=True,
    )
    assert out["check"]["secret"] is True
    assert out["extra_checks"][0]["secret"] is True


# ============================================
# 参数校验与异常
# ============================================

def test_defender_required(storage, world_id, actors):
    with pytest.raises(ValueError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
        )


def test_defender_id_and_value_are_exclusive(storage, world_id, actors):
    with pytest.raises(ValueError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
            defender_id="def",
            defender_value=40,
        )


def test_required_fields_validation(storage, world_id, actors):
    with pytest.raises(ValueError):
        _call(storage, world_id, rng=SeqRng([]), attacker_skill="斗殴", defender_value=40)
    with pytest.raises(ValueError):
        _call(storage, world_id, rng=SeqRng([]), attacker_id="atk", defender_value=40)


@pytest.mark.parametrize("bad", [201, -1, True, "abc", 40.5])
def test_invalid_defender_value_raises(storage, world_id, actors, bad):
    with pytest.raises(ValueError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
            defender_value=bad,
        )


def test_invalid_difficulty_raises(storage, world_id, actors):
    with pytest.raises(ValueError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
            attacker_difficulty="legendary",
            defender_value=40,
        )
    with pytest.raises(ValueError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
            defender_difficulty="legendary",
            defender_value=40,
        )


def test_missing_entities_raise(storage, world_id, actors):
    with pytest.raises(EntityNotFoundError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="ghost",
            attacker_skill="斗殴",
            defender_value=40,
        )
    with pytest.raises(EntityNotFoundError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
            defender_id="ghost",
        )


def test_unknown_skills_raise(storage, world_id, actors):
    with pytest.raises(SkillNotFoundError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="御剑术",
            defender_value=40,
        )
    with pytest.raises(SkillNotFoundError):
        _call(
            storage,
            world_id,
            rng=SeqRng([]),
            attacker_id="atk",
            attacker_skill="斗殴",
            defender_id="def",
            defender_skill="御剑术",
        )


# ============================================
# Schema 与零副作用契约
# ============================================

def test_schema_shape_and_no_injected_world_id():
    schema = build_opposed_check_schema()
    props = schema["properties"]
    assert schema["type"] == "object"
    assert "world_id" not in props
    assert schema["required"] == ["attacker_id", "attacker_skill"]
    assert props["defender_value"]["minimum"] == 0
    assert props["defender_value"]["maximum"] == 200
    assert props["attacker_difficulty"]["enum"] == ["regular", "hard", "extreme"]
    assert props["defender_difficulty"]["enum"] == ["regular", "hard", "extreme"]
    assert props["allow_reroll"]["type"] == "boolean"
    assert props["secret"]["type"] == "boolean"
    for key, value in props.items():
        assert isinstance(value.get("description"), str) and value["description"]


def test_tool_never_writes_db(storage, world_id, actors):
    attacker, defender = actors
    _call(
        storage,
        world_id,
        rng=SeqRng([2, 0, 4, 0]),
        attacker_id="atk",
        attacker_skill="斗殴",
        defender_id="def",
    )
    fresh_atk = storage.get_entity(world_id, attacker["id"])
    fresh_def = storage.get_entity(world_id, defender["id"])
    assert fresh_atk["hp"] == 12 and fresh_atk["tags"] == ["标记"]
    assert fresh_def["hp"] == 12 and fresh_def["tags"] == []
