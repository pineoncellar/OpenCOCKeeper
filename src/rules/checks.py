# -*- coding: utf-8 -*-
"""
@File     :   checks.py
@Desc     :   检定内核：成功等级判定、难度阈值、技能/属性检定、对抗检定、组合检定与孤注一掷守卫
@Note     :   100% 确定性无 LLM；属性检定目标 = 属性值本身（CoC 7th 属性即百分比，非 ×5）；
             成功等级按《守秘人规则书》先判大成功/大失败，再按原技能值逐档换算，避免难度阈值二次除法
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from .dice import roll_d100, roll_with_bonus_penalty
from .stats import canonical_skill_name, normalize_target_name


class SuccessLevel(Enum):
    """成功等级（按判定优先级从高到低）。"""

    CRITICAL = "CRITICAL"  # 大成功：骰出 01
    EXTREME = "EXTREME"  # 极难成功：≤ 技能值 / 5
    HARD = "HARD"  # 困难成功：≤ 技能值 / 2
    REGULAR = "REGULAR"  # 常规成功：≤ 技能值
    FAILURE = "FAILURE"  # 失败
    FUMBLE = "FUMBLE"  # 大失败：100，或技能值 < 50 时骰出 96-100


class Difficulty(Enum):
    REGULAR = "REGULAR"
    HARD = "HARD"
    EXTREME = "EXTREME"


# 成功等级排位（从高到低）：平局/胜负比较用此序——
# CRITICAL 5 > EXTREME 4 > HARD 3 > REGULAR 2 > FAILURE 1 > FUMBLE 0
LEVEL_RANK: Dict[SuccessLevel, int] = {
    SuccessLevel.CRITICAL: 5,
    SuccessLevel.EXTREME: 4,
    SuccessLevel.HARD: 3,
    SuccessLevel.REGULAR: 2,
    SuccessLevel.FAILURE: 1,
    SuccessLevel.FUMBLE: 0,
}

# 各难度所需的最低成功等级
_REQUIRED_LEVEL: Dict[Difficulty, SuccessLevel] = {
    Difficulty.REGULAR: SuccessLevel.REGULAR,
    Difficulty.HARD: SuccessLevel.HARD,
    Difficulty.EXTREME: SuccessLevel.EXTREME,
}

# 成功等级中文标签，供 summary_for_agent 直接拼装  # 状态：展示映射
SUCCESS_LEVEL_LABEL = {
    SuccessLevel.CRITICAL: "大成功",
    SuccessLevel.EXTREME: "极难成功",
    SuccessLevel.HARD: "困难成功",
    SuccessLevel.REGULAR: "常规成功",
    SuccessLevel.FAILURE: "失败",
    SuccessLevel.FUMBLE: "大失败",
}


@dataclass
class CheckResult:
    """检定结果：成功等级、判定点数、生效阈值、原始目标值与十位骰明细。"""

    success_level: SuccessLevel
    roll_value: int
    threshold: int
    skill_value: int
    tens_rolls: List[int] = field(default_factory=list)
    difficulty: Difficulty = Difficulty.REGULAR
    achieved_level: Optional[SuccessLevel] = None

    def __post_init__(self) -> None:
        # 状态：未显式传入达成等级时默认与生效成功等级一致
        if self.achieved_level is None:
            self.achieved_level = self.success_level

    @property
    def is_success(self) -> bool:
        return self.success_level in (
            SuccessLevel.REGULAR,
            SuccessLevel.HARD,
            SuccessLevel.EXTREME,
            SuccessLevel.CRITICAL,
        )

    @property
    def is_critical(self) -> bool:
        return self.success_level is SuccessLevel.CRITICAL

    @property
    def is_fumble(self) -> bool:
        return self.success_level is SuccessLevel.FUMBLE


# ============================================
# 难度与成功等级
# ============================================


def parse_difficulty(value) -> Difficulty:
    """把字符串/枚举归一为 Difficulty；非法值抛 ValueError。

    工具层输入为 "regular"/"hard"/"extreme"，先经此归一再进规则内核。
    """
    if isinstance(value, Difficulty):
        return value
    name = str(value).strip().upper()
    try:
        return Difficulty[name]
    except KeyError:
        raise ValueError(f"未知难度: {value}，可选 regular/hard/extreme") from None


def get_difficulty_threshold(skill_value: int, difficulty: Difficulty) -> int:
    """难度换算后的通过阈值。  # 状态：阈值换算
    REGULAR → skill ; HARD → skill//2 ; EXTREME → skill//5，向下取整且至少为 1。
    """
    if difficulty is Difficulty.HARD:
        return max(1, skill_value // 2)
    if difficulty is Difficulty.EXTREME:
        return max(1, skill_value // 5)
    return skill_value


def compare_success_levels(left: SuccessLevel, right: SuccessLevel) -> int:
    """两个成功等级相对高低：left 高于 right 回 1、相等回 0、低于回 -1。"""
    lr, rr = LEVEL_RANK[left], LEVEL_RANK[right]
    return (lr > rr) - (lr < rr)


def determine_success_level(
    skill_value: int,
    roll_value: int,
    *,
    required_threshold: Optional[int] = None,
) -> SuccessLevel:
    """按《守秘人规则书》判定成功等级（skill_value 为原始技能/属性值）。

    判定顺序：01 大成功 → 大失败（100，或基准值 < 50 时 96-100）→ 技能值 <= 0 失败
    → 极难（原值 // 5）→ 困难（原值 // 2）→ 常规（原值）→ 失败。
    required_threshold 仅用于大失败基准（难度阈值 < 50 时 96-100 升格为大失败），
    不再参与极难/困难/常规的二次除法。
    """
    if roll_value == 1:
        return SuccessLevel.CRITICAL
    fumble_basis = skill_value if required_threshold is None else required_threshold
    if roll_value == 100 or (fumble_basis < 50 and roll_value >= 96):
        return SuccessLevel.FUMBLE
    if skill_value <= 0:
        return SuccessLevel.FAILURE
    if roll_value <= skill_value // 5:
        return SuccessLevel.EXTREME
    if roll_value <= skill_value // 2:
        return SuccessLevel.HARD
    if roll_value <= skill_value:
        return SuccessLevel.REGULAR
    return SuccessLevel.FAILURE


# ============================================
# 检定入口
# ============================================


def _check(
    skill_value: int,
    difficulty: Difficulty,
    bonus: int,
    penalty: int,
    rng,
) -> CheckResult:
    roll = roll_with_bonus_penalty(bonus, penalty, rng)
    threshold = get_difficulty_threshold(skill_value, difficulty)
    achieved = determine_success_level(
        skill_value, roll.total, required_threshold=threshold
    )
    # 状态：按达成等级比较所需难度等级，未达标且非大失败时降级为失败
    passed = (
        achieved is not SuccessLevel.FUMBLE
        and achieved is not SuccessLevel.FAILURE
        and compare_success_levels(achieved, _REQUIRED_LEVEL[difficulty]) >= 0
    )
    effective = (
        achieved
        if (passed or achieved is SuccessLevel.FUMBLE)
        else SuccessLevel.FAILURE
    )
    return CheckResult(
        success_level=effective,
        roll_value=roll.total,
        threshold=threshold,
        skill_value=skill_value,
        tens_rolls=roll.tens_rolls,
        difficulty=difficulty,
        achieved_level=achieved,
    )


def skill_check(
    skill_value: int,
    difficulty: Difficulty = Difficulty.REGULAR,
    bonus: int = 0,
    penalty: int = 0,
    rng: Optional[object] = None,
) -> CheckResult:
    """技能检定：掷 d100（含奖惩骰）→ 难度换算阈值 → 判定成功等级。"""
    difficulty = parse_difficulty(difficulty)
    return _check(skill_value, difficulty, bonus, penalty, rng)


def stat_check(
    stat_value: int,
    difficulty: Difficulty = Difficulty.REGULAR,
    bonus: int = 0,
    penalty: int = 0,
    rng: Optional[object] = None,
) -> CheckResult:
    """属性检定：目标 = 属性值本身（CoC 7th 属性已是百分比，无需 ×5），支持奖惩骰。"""
    # 状态：兼容旧版第三位置参数传 rng 的调用形式（rng 对象具备 randint 方法）
    if rng is None and hasattr(bonus, "randint"):
        rng = bonus
        bonus = 0
    difficulty = parse_difficulty(difficulty)
    return _check(stat_value, difficulty, bonus, penalty, rng)


# ============================================
# 对抗检定
# ============================================


@dataclass
class OpposedCheckResult:
    """对抗检定结果：双方检定明细、胜者与破局方式。"""

    a_check: CheckResult
    b_check: CheckResult
    winner: str  # "a" / "b" / "tie" / "none"
    tiebreak: str = ""  # "level" / "skill_value" / "reroll" / "stalemate" / ""
    reroll_a: Optional[int] = None
    reroll_b: Optional[int] = None
    a_entity_id: str = ""
    b_entity_id: str = ""
    a_label: str = ""
    b_label: str = ""


def opposed_check(
    a_skill: int,
    b_skill: int,
    *,
    a_difficulty: Difficulty = Difficulty.REGULAR,
    b_difficulty: Difficulty = Difficulty.REGULAR,
    a_bonus: int = 0,
    a_penalty: int = 0,
    b_bonus: int = 0,
    b_penalty: int = 0,
    a_label: str = "",
    b_label: str = "",
    a_entity_id: str = "",
    b_entity_id: str = "",
    allow_reroll: bool = True,
    rng: Optional[object] = None,
) -> OpposedCheckResult:
    """对抗检定：双方各掷一次，均失败无胜者，否则成功等级高者胜。

    破局顺序：成功等级 → 原始 skill_value → 允许重掷时双方各掷 1D100 低者胜
    → 仍平则 stalemate；allow_reroll 为假时同级同值直接判平。
    """
    a_check = skill_check(
        a_skill, parse_difficulty(a_difficulty), a_bonus, a_penalty, rng
    )
    b_check = skill_check(
        b_skill, parse_difficulty(b_difficulty), b_bonus, b_penalty, rng
    )
    result = OpposedCheckResult(
        a_check=a_check,
        b_check=b_check,
        winner="none",
        tiebreak="",
        a_entity_id=a_entity_id,
        b_entity_id=b_entity_id,
        a_label=a_label,
        b_label=b_label,
    )
    if not a_check.is_success and not b_check.is_success:
        return result
    cmp = compare_success_levels(a_check.success_level, b_check.success_level)
    if cmp > 0:
        result.winner, result.tiebreak = "a", "level"
        return result
    if cmp < 0:
        result.winner, result.tiebreak = "b", "level"
        return result
    # 状态：成功等级相同（且双方均成功）时先比原始技能值
    if int(a_skill) != int(b_skill):
        result.winner = "a" if int(a_skill) > int(b_skill) else "b"
        result.tiebreak = "skill_value"
        return result
    if not allow_reroll:
        result.winner, result.tiebreak = "tie", "stalemate"
        return result
    # 状态：原值仍同则双方各掷一次 1D100，低者胜；仍平判僵局
    result.reroll_a = roll_d100(rng).total
    result.reroll_b = roll_d100(rng).total
    if result.reroll_a < result.reroll_b:
        result.winner, result.tiebreak = "a", "reroll"
    elif result.reroll_b < result.reroll_a:
        result.winner, result.tiebreak = "b", "reroll"
    else:
        result.winner, result.tiebreak = "tie", "stalemate"
    return result


# ============================================
# 组合技能检定
# ============================================


@dataclass
class CombinedCheckResult:
    """组合技能检定结果：一次掷骰、逐项明细与整体成败。"""

    mode: str
    difficulty: Difficulty
    roll_value: int
    tens_rolls: List[int]
    entries: List[Dict[str, Any]]
    is_success: bool


def combined_skill_check(
    targets: List[Tuple[str, int]],
    *,
    mode: str = "all",
    difficulty: Difficulty = Difficulty.REGULAR,
    bonus: int = 0,
    penalty: int = 0,
    rng: Optional[object] = None,
) -> CombinedCheckResult:
    """组合技能检定：只掷一次 d100（含奖惩骰），逐项按各自技能值判定。

    mode="all" 要求全部通过，mode="any" 任一通过即整体成功。
    """
    mode_norm = str(mode).strip().lower()
    if mode_norm not in ("all", "any"):
        raise ValueError(f"未知组合模式: {mode}，可选 all/any")
    diff = parse_difficulty(difficulty)
    roll = roll_with_bonus_penalty(bonus, penalty, rng)
    entries: List[Dict[str, Any]] = []
    for name, value in targets:
        threshold = get_difficulty_threshold(int(value), diff)
        achieved = determine_success_level(
            int(value), roll.total, required_threshold=threshold
        )
        passed = (
            achieved is not SuccessLevel.FUMBLE
            and achieved is not SuccessLevel.FAILURE
            and compare_success_levels(achieved, _REQUIRED_LEVEL[diff]) >= 0
        )
        effective = (
            achieved
            if (passed or achieved is SuccessLevel.FUMBLE)
            else SuccessLevel.FAILURE
        )
        entries.append(
            {
                "name": name,
                "value": int(value),
                "threshold": threshold,
                "achieved_level": achieved,
                "success_level": effective,
                "is_success": effective
                in (
                    SuccessLevel.REGULAR,
                    SuccessLevel.HARD,
                    SuccessLevel.EXTREME,
                    SuccessLevel.CRITICAL,
                ),
            }
        )
    if mode_norm == "all":
        overall = bool(entries) and all(e["is_success"] for e in entries)
    else:
        overall = any(e["is_success"] for e in entries)
    return CombinedCheckResult(
        mode=mode_norm,
        difficulty=diff,
        roll_value=roll.total,
        tens_rolls=roll.tens_rolls,
        entries=entries,
        is_success=overall,
    )


# ============================================
# 孤注一掷守卫与群体幸运
# ============================================


# 不可孤注一掷的战斗技能（含 格斗()/射击() 变体由前缀判定覆盖）
_COMBAT_SKILLS = frozenset(
    {
        "斗殴",
        "格斗",
        "射击",
        "闪避",
        "手枪",
        "步枪/霰弹枪",
        "步枪",
        "霰弹枪",
        "冲锋枪",
        "刀剑",
        "斧",
        "矛",
        "弓",
        "鞭",
        "链锯",
        "连枷",
        "绞索",
        "机枪",
        "重武器",
        "火焰喷射器",
        "炮术",
        "投掷",
    }
)


def can_push_check(
    kind: str,
    skill_name: str,
    *,
    prev_level: Optional[SuccessLevel] = None,
) -> Tuple[bool, str]:
    """判断一次检定能否孤注一掷（CoC 7th 规则）。

    拒绝：理智检定、幸运检定、战斗技能、以及前次已大失败的检定。
    返回 (allowed, reason)。
    """
    kind_norm = str(kind or "").strip().lower()
    raw_name = str(skill_name or "").strip()
    target_kind, target_key = normalize_target_name(raw_name)
    canon = canonical_skill_name(raw_name)
    if kind_norm in ("san", "sanity", "理智") or target_kind == "san":
        return (False, "理智检定不可孤注一掷")
    if (
        kind_norm in ("luck", "幸运")
        or (target_kind == "stat" and target_key == "LUCK")
    ):
        return (False, "幸运检定不可孤注一掷")
    if (
        canon in _COMBAT_SKILLS
        or canon.startswith("格斗(")
        or canon.startswith("射击(")
    ):
        return (False, "战斗技能不可孤注一掷")
    if prev_level is SuccessLevel.FUMBLE:
        return (False, "前次检定大失败，不可孤注一掷")
    return (True, "允许孤注一掷")


def _extract_luck(entity: dict) -> Optional[int]:
    """从实体属性表读取 LUCK/幸运，缺失或非数值返回 None。"""
    containers = [entity.get("attributes_and_skills"), entity]
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("LUCK", "幸运", "luck"):
            value = container.get(key)
            if value is None or isinstance(value, bool):
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


def select_group_luck_entity(entities: List[dict]) -> Optional[dict]:
    """群体幸运检定的代表：从实体列表选出 LUCK/幸运 最低者（无有效值返回 None）。"""
    best: Optional[dict] = None
    best_luck: Optional[int] = None
    for entity in entities or []:
        if not isinstance(entity, dict):
            continue
        luck = _extract_luck(entity)
        if luck is None:
            continue
        if best_luck is None or luck < best_luck:
            best = entity
            best_luck = luck
    return best
