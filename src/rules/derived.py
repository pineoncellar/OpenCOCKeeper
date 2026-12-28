# -*- coding: utf-8 -*-
"""
@File     :   derived.py
@Desc     :   衍生属性纯函数：伤害加值/体格查表、移动力、HP/MP/SAN 上限与实体衍生汇总
@Note     :   严格按 CoC 7th《守秘人规则书》表与公式实现，零 IO 无副作用；
             属性键兼容英文缩写与中文别名，供角色卡导入与运行期派生共用
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# 属性英文缩写与中文别名（衍生计算读表用）
_DERIVED_STAT_ALIASES = {
    "STR": ("STR", "力量"),
    "CON": ("CON", "体质"),
    "SIZ": ("SIZ", "体型"),
    "DEX": ("DEX", "敏捷"),
    "POW": ("POW", "意志"),
    "EDU": ("EDU", "教育"),
}

# 克苏鲁神话技能名的常见写法
_MYTHOS_KEYS = ("克苏鲁神话", "克苏鲁神话技能", "CM", "Cthulhu Mythos")


# ============================================
# 伤害加值与体格（表 1）
# ============================================


def calc_damage_bonus_and_build(str_val: int, siz_val: int) -> Tuple[str, int]:
    """按 STR+SIZ 总和查《守秘人规则书》表 1，返回 (伤害加值字符串, 体格值)。

    状态：<=204 走固定档位查表；>=205 每 80 点递增一档 +1D6 且体格同步 +1
    """
    total = int(str_val) + int(siz_val)
    if total <= 64:
        return ("-2", -2)
    if total <= 84:
        return ("-1", -1)
    if total <= 124:
        return ("0", 0)
    if total <= 164:
        return ("+1D4", 1)
    if total <= 204:
        return ("+1D6", 2)
    dice_n = (total - 205) // 80 + 2
    return (f"+{dice_n}D6", dice_n + 1)


# ============================================
# 移动力
# ============================================


def calc_mov(
    str_val: int,
    dex_val: int,
    siz_val: int,
    *,
    age: Optional[int] = None,
) -> int:
    """计算移动力 MOV：STR/DEX 与 SIZ 的大小关系定基础值，年龄再作扣减，下限 1。

    状态：基础值 —— 力量与敏捷均低于体型为 7、均高于体型为 9、其余为 8
    """
    s, d, z = int(str_val), int(dex_val), int(siz_val)
    if s < z and d < z:
        mov = 7
    elif s > z and d > z:
        mov = 9
    else:
        mov = 8
    if age is not None:
        a = int(age)
        if a >= 80:
            mov -= 5
        elif a >= 70:
            mov -= 4
        elif a >= 60:
            mov -= 3
        elif a >= 50:
            mov -= 2
        elif a >= 40:
            mov -= 1
    return max(1, mov)


# ============================================
# HP / MP / SAN 上限
# ============================================


def calc_hp_max(con_val: int, siz_val: int) -> int:
    """最大生命值：(CON + SIZ) // 10。"""
    return (int(con_val) + int(siz_val)) // 10


def calc_mp_max(pow_val: int) -> int:
    """最大魔法值：max(1, POW // 5)。"""
    return max(1, int(pow_val) // 5)


def calc_san_max(cthulhu_mythos: int = 0) -> int:
    """理智上限：99 减去克苏鲁神话技能值，下限 0。"""
    return max(0, 99 - max(0, int(cthulhu_mythos)))


# ============================================
# 实体衍生汇总
# ============================================


def _read_stat(skills: Dict[str, Any], code: str) -> int:
    """按英文缩写优先、中文别名兜底读取属性值，缺失记 0。"""
    for alias in _DERIVED_STAT_ALIASES.get(code, (code,)):
        value = skills.get(alias)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


def _read_mythos(skills: Dict[str, Any]) -> int:
    """读取克苏鲁神话技能值，缺失记 0。"""
    for key in _MYTHOS_KEYS:
        if key in skills and skills[key] is not None:
            try:
                return max(0, int(skills[key]))
            except (TypeError, ValueError):
                return 0
    for key, value in skills.items():
        if value is not None and "克苏鲁神话" in str(key):
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return 0
    return 0


def derive_entity_stats(
    skills: Dict[str, Any], *, age: Optional[int] = None
) -> Dict[str, Any]:
    """由属性技能表派生实体关键数值，返回 hp_max/mp_max/san_start/san_max/db/build/mov。

    状态：初始理智 = POW 且不得超过理智上限；db/build 查表、mov 含年龄修正
    """
    str_val = _read_stat(skills, "STR")
    con_val = _read_stat(skills, "CON")
    siz_val = _read_stat(skills, "SIZ")
    dex_val = _read_stat(skills, "DEX")
    pow_val = _read_stat(skills, "POW")
    mythos = _read_mythos(skills)
    db, build = calc_damage_bonus_and_build(str_val, siz_val)
    san_max = calc_san_max(mythos)
    return {
        "hp_max": calc_hp_max(con_val, siz_val),
        "mp_max": calc_mp_max(pow_val),
        "san_start": min(max(0, pow_val), san_max),
        "san_max": san_max,
        "db": db,
        "build": build,
        "mov": calc_mov(str_val, dex_val, siz_val, age=age),
    }
