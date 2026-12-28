# -*- coding: utf-8 -*-
"""
@File     :   insanity.py
@Desc     :   两阶段理智与疯狂内核：理智检定（SC）损失结算含大失败满损 -> 永久/不定性/临时性
             疯狂优先级链 -> 疯狂发作抽表（表 8 总结症状 / 表 7 即时症状）与硬状态 Tag 推导
@Note     :   纯函数零 LLM，所有掷骰注入 rng 保证可复现测试；只计算不落库——
             SAN/HP 变更由工具层经 _apply_numeric 记入 state_diff，Tag 落库由 Director 决策
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .checks import SUCCESS_LEVEL_LABEL, Difficulty, skill_check, stat_check
from .combat import expression_max
from .dice import roll_expression, roll_ndn
from .insanity_tables import MANIAS, PHOBIAS, REALTIME_BOUTS, SUMMARY_BOUTS

# 临时疯狂门槛：单次理智损失 >= 5 点触发（CoC 7th 官方规则，取代旧的按比例提示）
TEMPORARY_INSANITY_LOSS = 5

# 硬状态 Tag：类型（临时/不定性/永久）与阶段（发作期/潜伏期）
TAG_TEMPORARY_INSANITY = "临时性疯狂"
TAG_INDEFINITE_INSANITY = "不定性疯狂"
TAG_PERMANENT_INSANITY = "永久疯狂"
TAG_INSANITY_BOUT = "疯狂发作中"
TAG_INSANITY_UNDERLYING = "疯狂潜伏期"

# 发作抽表里会级联 1D100 的两个条目名
_PHOBIA_NAME = "恐惧症"
_MANIA_NAME = "躁狂症"
# 总结发作里唯一触发 HP 折半的条目名
_BATTERED_NAME = "遍体鳞伤"
# 遍体鳞伤对应的硬状态 Tag
_BATTERED_TAG = "状态:遍体鳞伤"


# ====================================================================
# 判定结果结构
# ====================================================================


@dataclass
class InsanityResult:
    """临时疯狂判定结果（纯计算产物，供工具层打包与叙事层透传）。

    triggered=False 时 reason 区分三种成因：
      below_threshold  单次损失不足 5 点，未达触发门槛
      no_int_stat      实体无 INT 属性，视为心智保护生效（不抛异常）
      int_protection   智力检定失败，心智封闭保持清醒
    checks 携带 INT 检定与总结发作抽表的权威副本，供工具层汇入 collected_checks；
    hp_loss 仅"遍体鳞伤"时为正（当前 HP 与目标折半 HP 之差），供工具层应用 HP 变更。
    """

    triggered: bool
    reason: str = "none"
    type: str = "NONE"  # 触发时为 "TEMPORARY" / "INDEFINITE" / "PERMANENT"
    bout_mode: str = "SUMMARY"
    bout_result: Optional[Dict[str, Any]] = None
    checks: List[Dict[str, Any]] = field(default_factory=list)
    hp_loss: int = 0
    tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """序列化为对外契约 JSON：仅含可见键，bout_result 未触发时省略。"""
        data: Dict[str, Any] = {
            "triggered": self.triggered,
            "reason": self.reason,
            "type": self.type,
            "bout_mode": self.bout_mode,
            "checks": self.checks,
        }
        if self.bout_result is not None:
            data["bout_result"] = self.bout_result
        return data


# ====================================================================
# 阶段状态与理智检定（SC）细节
# ====================================================================


def is_bout_immune(tags: Optional[List[str]]) -> bool:
    """返回是否处于疯狂发作期：发作期间免疫后续理智损失。"""
    return TAG_INSANITY_BOUT in (tags or [])


def resolve_sc_roll(
    current_san: int,
    expression: str,
    *,
    rng: Optional[object] = None,
) -> Dict[str, Any]:
    """理智检定（SC）结算：常规理智检定 -> 分档损失，大失败直接取失败档最大值。

    理智检定不吃奖惩骰；损失表达式形如 "1/1D6"，斜杠左侧为成功损失、右侧为失败损失；
    大失败时不再掷失败档骰子，避免随机数意外偏低。
    """
    parts = str(expression or "").split("/")
    if len(parts) != 2:
        raise ValueError(f"理智损失表达式缺少斜杠分隔的成功/失败两档: {expression}")
    ok_part = parts[0].strip()
    fail_part = parts[1].strip()

    result = skill_check(int(current_san), Difficulty.REGULAR, rng=rng)
    check_block = {
        "skill_or_attribute": "理智",
        "roll_value": result.roll_value,
        "threshold": result.threshold,
        "success_level": result.success_level.value,
        "success_level_label": SUCCESS_LEVEL_LABEL[result.success_level],
        "is_success": result.is_success,
        "tens_rolls": result.tens_rolls,
        "bonus_penalty_dice": 0,
        "kind": "san",
    }

    # 状态：大失败直接取失败档最大值，不掷失败档骰子
    is_fumble_max = False
    if result.is_fumble:
        loss = max(0, expression_max(fail_part))
        chosen_expr = fail_part
        is_fumble_max = True
    elif result.is_success:
        chosen_expr = ok_part
        loss = max(0, roll_expression(ok_part, rng))
    else:
        chosen_expr = fail_part
        loss = max(0, roll_expression(fail_part, rng))

    return {
        "check": result,
        "check_block": check_block,
        "loss": loss,
        "expression_used": chosen_expr,
        "is_fumble_max": is_fumble_max,
        "involuntary_action": not result.is_success,
    }


# ====================================================================
# 发作抽表与 Tag 推导（内部公共逻辑）
# ====================================================================


def _int_check_block(int_val: int, rng: Optional[object]) -> Dict[str, Any]:
    """常规智力检定并打包权威检定条目。"""
    int_result = stat_check(int_val, rng=rng)
    return {
        "skill_or_attribute": "智力",
        "roll_value": int_result.roll_value,
        "threshold": int_result.threshold,
        "success_level": int_result.success_level.value,
        "success_level_label": SUCCESS_LEVEL_LABEL[int_result.success_level],
        "is_success": int_result.is_success,
        "tens_rolls": int_result.tens_rolls,
        "bonus_penalty_dice": 0,
        "kind": "int",
    }


def _draw_bout(
    mode: str, current_hp: int, rng: Optional[object]
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], int]:
    """掷 1D10 抽发作表并级联衍生信息。

    骰序固定：抽表 1D10 -> 恐惧/躁狂级联 1D100 -> 时长 1D10；
    SUMMARY 模式走表 8（时长记小时数），REALTIME 模式走表 7（时长记轮数）。
    """
    if mode == "REALTIME":
        table = REALTIME_BOUTS
        check_label = "即时发作"
        duration_key = "duration_rounds"
    else:
        table = SUMMARY_BOUTS
        check_label = "总结发作"
        duration_key = "duration_hours"

    # 状态：掷 1D10 抽取当前模式的疯狂发作表
    bout_value = roll_ndn(1, 10, rng)[-1]
    bout = table[bout_value]
    bout_result: Dict[str, Any] = {
        "table_id": bout_value,
        "name": bout["name"],
        "narrative_hint": bout["narrate"],
        "hp_halved": bout["name"] == _BATTERED_NAME,
    }
    bout_check: Dict[str, Any] = {
        "skill_or_attribute": check_label,
        "roll_value": bout_value,
        "threshold": 10,
        "success_level_label": f"抽中：{bout['name']}",
        "kind": "bout",
    }
    extra_checks: List[Dict[str, Any]] = []
    hp_loss = 0

    # 状态：恐惧/躁狂级联掷 1D100 查表 9/10，遍体鳞伤算 HP 折半（时长最后掷，保证骰序固定）
    if bout["name"] == _PHOBIA_NAME:
        extra_value = roll_ndn(1, 100, rng)[-1]
        extra_name = PHOBIAS[extra_value]
        bout_result["extra_kind"] = _PHOBIA_NAME
        bout_result["extra_name"] = extra_name
        extra_checks.append(
            {
                "skill_or_attribute": f"抽取{_PHOBIA_NAME}",
                "roll_value": extra_value,
                "threshold": 100,
                "success_level_label": f"抽中：{extra_name}",
                "kind": "extra",
            }
        )
    elif bout["name"] == _MANIA_NAME:
        extra_value = roll_ndn(1, 100, rng)[-1]
        extra_name = MANIAS[extra_value]
        bout_result["extra_kind"] = _MANIA_NAME
        bout_result["extra_name"] = extra_name
        extra_checks.append(
            {
                "skill_or_attribute": f"抽取{_MANIA_NAME}",
                "roll_value": extra_value,
                "threshold": 100,
                "success_level_label": f"抽中：{extra_name}",
                "kind": "extra",
            }
        )
    elif bout["name"] == _BATTERED_NAME:
        # 状态：遍体鳞伤——HP 折半（至少保留 1 点），hp_loss 交工具层经 _apply_numeric 应用
        target_hp = max(1, current_hp // 2)
        hp_loss = max(0, current_hp - target_hp)

    # 状态：最后掷 1D10 确定持续时长（骰序：INT -> 抽表 -> 级联表 9/10 -> 时长）
    duration = roll_ndn(1, 10, rng)[-1]
    bout_result[duration_key] = duration
    # 状态：时长并入发作权威条目，Narrator 按【检定结果权威区】原样报幕
    bout_check[duration_key] = duration
    return bout_result, bout_check, extra_checks, hp_loss


def _triggered_result(
    *,
    mode: str,
    insanity_type: str,
    reason: str,
    current_hp: int,
    rng: Optional[object],
    leading_checks: Optional[List[Dict[str, Any]]] = None,
) -> InsanityResult:
    """抽发作表并推导硬状态 Tag：类型 Tag + 阶段 Tag + 级联额外 Tag。"""
    bout_result, bout_check, extra_checks, hp_loss = _draw_bout(mode, current_hp, rng)
    checks: List[Dict[str, Any]] = list(leading_checks or []) + [bout_check] + extra_checks

    tags: List[str] = []
    if insanity_type == "INDEFINITE":
        tags.append(TAG_INDEFINITE_INSANITY)
    elif insanity_type == "TEMPORARY":
        tags.append(TAG_TEMPORARY_INSANITY)
    # 状态：总结发作断片跳过发作期直接进入潜伏期，即时发作同时处于发作期与潜伏期
    if mode == "REALTIME":
        tags.append(TAG_INSANITY_BOUT)
        tags.append(TAG_INSANITY_UNDERLYING)
    else:
        tags.append(TAG_INSANITY_UNDERLYING)
    if bout_result.get("extra_kind") and bout_result.get("extra_name"):
        tags.append(f"{bout_result['extra_kind']}:{bout_result['extra_name']}")
    if bout_result.get("hp_halved"):
        tags.append(_BATTERED_TAG)

    return InsanityResult(
        triggered=True,
        reason=reason,
        type=insanity_type,
        bout_mode=mode,
        bout_result=bout_result,
        checks=checks,
        hp_loss=hp_loss,
        tags=tags,
    )


# ====================================================================
# 两阶段理智判定主函数
# ====================================================================


def resolve_sanity_loss(
    *,
    san_loss: int,
    current_san_after: int,
    current_hp: int,
    int_val: Optional[int] = None,
    san_day_start: Optional[int] = None,
    san_day_loss_after: Optional[int] = None,
    existing_tags: Optional[List[str]] = None,
    bout_mode: str = "SUMMARY",
    rng: Optional[object] = None,
) -> InsanityResult:
    """CoC 7th 完整疯狂判定：发作期免疫 -> SAN 归零永久 -> 不定性 -> 潜伏期再发 -> 临时性。

    优先级严格对齐《守秘人规则书》：
      发作期免疫提前返回且不消耗骰序；
      不定性疯狂看单日累计损失是否达到当日起始 SAN 的五分之一，无需 INT 检定；
      潜伏期再发时哪怕只损失 1 点 SAN 也直接再次抽发作表，跳过 5 点门槛与 INT 检定；
      临时性疯狂才需要 5 点门槛与 INT 检定保护。
    """
    mode = str(bout_mode or "SUMMARY").strip().upper()
    if mode not in ("SUMMARY", "REALTIME"):
        raise ValueError(f"未知疯狂发作模式: {bout_mode}，可选 SUMMARY/REALTIME")
    existing = list(existing_tags or [])

    # 状态：疯狂发作期间免疫后续理智损失，直接返回且不消耗骰序
    if is_bout_immune(existing):
        return InsanityResult(triggered=False, reason="bout_immune", bout_mode=mode)

    if san_loss <= 0:
        return InsanityResult(triggered=False, reason="below_threshold", bout_mode=mode)

    # 状态：SAN 归零即永久疯狂（不再抽发作表）
    if current_san_after <= 0:
        return InsanityResult(
            triggered=True,
            reason="san_zero",
            type="PERMANENT",
            bout_mode=mode,
            tags=[TAG_PERMANENT_INSANITY],
        )

    # 状态：不定性疯狂——单日累计损失达到当日起始 SAN 的五分之一，跳过 INT 检定直接发作
    if (
        san_day_start is not None
        and san_day_loss_after is not None
        and san_day_start > 0
        and san_day_loss_after >= max(1, san_day_start // 5)
        and TAG_INDEFINITE_INSANITY not in existing
    ):
        return _triggered_result(
            mode=mode,
            insanity_type="INDEFINITE",
            reason="indefinite_threshold",
            current_hp=current_hp,
            rng=rng,
        )

    # 状态：疯狂潜伏期再发——已有潜伏期/临时/不定性状态时 1 点 SAN 损失也再次发作
    if any(
        tag in existing
        for tag in (
            TAG_INSANITY_UNDERLYING,
            TAG_TEMPORARY_INSANITY,
            TAG_INDEFINITE_INSANITY,
        )
    ):
        relapse_type = (
            "INDEFINITE" if TAG_INDEFINITE_INSANITY in existing else "TEMPORARY"
        )
        return _triggered_result(
            mode=mode,
            insanity_type=relapse_type,
            reason="underlying_relapse",
            current_hp=current_hp,
            rng=rng,
        )

    if san_loss >= TEMPORARY_INSANITY_LOSS:
        if int_val is None:
            return InsanityResult(triggered=False, reason="no_int_stat", bout_mode=mode)
        int_check = _int_check_block(int_val, rng)
        if not int_check["is_success"]:
            return InsanityResult(
                triggered=False,
                reason="int_protection",
                bout_mode=mode,
                checks=[int_check],
            )
        return _triggered_result(
            mode=mode,
            insanity_type="TEMPORARY",
            reason="int_understood",
            current_hp=current_hp,
            rng=rng,
            leading_checks=[int_check],
        )

    return InsanityResult(triggered=False, reason="below_threshold", bout_mode=mode)


# ====================================================================
# 兼容入口：临时疯狂判定
# ====================================================================


def resolve_temporary_insanity(
    san_loss: int,
    int_val: Optional[int],
    current_san: int,
    current_hp: int,
    rng: Optional[object] = None,
    *,
    bout_mode: str = "SUMMARY",
) -> InsanityResult:
    """兼容入口：仅判定临时疯狂，内部委托 resolve_sanity_loss 走完整优先级链。

    current_san 视为本次损失后的 SAN（保底 1，避免误入永久疯狂分支）。
    """
    return resolve_sanity_loss(
        san_loss=san_loss,
        current_san_after=max(1, current_san),
        current_hp=current_hp,
        int_val=int_val,
        bout_mode=bout_mode,
        rng=rng,
    )
