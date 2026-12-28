# -*- coding: utf-8 -*-
"""
@File     :   stats.py
@Desc     :   数值边界 clamp 与检定项解析（属性/技能/理智 别名映射）
@Note     :   clamp 返回实际生效增量，保证 state_diff 与 undo 取反精确对齐；
             属性表允许中英文并存，靠别名表归一后再查；
             技能默认值按 CoC 7th《守秘人规则书》技能列表补全，别名支持双向同义组查找
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# 属性中文 → 英文缩写（别名归一用；八属性 + 幸运）
ATTRIBUTE_ALIASES = {
    "力量": "STR",
    "体质": "CON",
    "体型": "SIZ",
    "敏捷": "DEX",
    "外貌": "APP",
    "智力": "INT",
    "意志": "POW",
    "教育": "EDU",
    "幸运": "LUCK",
}
ATTRIBUTE_CODES = frozenset(ATTRIBUTE_ALIASES.values())  # STR/CON/.../LUCK
# 理智同义词（统一归一到 "理智"，检定目标 = 当前 san 值）
SAN_ALIASES = frozenset(
    {"理智", "理智值", "SAN", "SAN值", "SANITY", "心智", "疯狂值"}
)
_INVERSE_ATTRIBUTES = {code: cn for cn, code in ATTRIBUTE_ALIASES.items()}

# CoC 7th 标准技能基础值（《守秘人规则书》技能列表）
SKILL_DEFAULTS: Dict[str, int] = {
    "会计": 5,
    "人类学": 1,
    "估价": 5,
    "考古学": 1,
    "艺术和手艺": 5,
    "表演": 5,
    "美术": 5,
    "摄影": 5,
    "伪造文书": 5,
    "取悦": 15,
    "攀爬": 20,
    "计算机使用": 5,
    "信用评级": 0,
    "克苏鲁神话": 0,
    "乔装": 5,
    "汽车驾驶": 20,
    "电气维修": 10,
    "电子学": 1,
    "话术": 5,
    "斗殴": 25,
    "斧": 15,
    "链锯": 10,
    "连枷": 10,
    "绞索": 15,
    "刀剑": 20,
    "鞭": 5,
    "矛": 20,
    "手枪": 20,
    "步枪/霰弹枪": 25,
    "步枪": 25,
    "霰弹枪": 25,
    "冲锋枪": 15,
    "弓": 15,
    "火焰喷射器": 10,
    "机枪": 10,
    "重武器": 10,
    "急救": 30,
    "历史": 5,
    "恐吓": 15,
    "跳跃": 20,
    "法律": 5,
    "图书馆使用": 20,
    "聆听": 20,
    "锁匠": 1,
    "机械维修": 10,
    "医学": 1,
    "博物学": 10,
    "导航": 10,
    "神秘学": 5,
    "操作重型机械": 1,
    "说服": 10,
    "操纵": 1,
    "精神分析": 1,
    "心理学": 10,
    "骑术": 5,
    "科学": 1,
    "数学": 10,
    "生物学": 1,
    "植物学": 1,
    "化学": 1,
    "密码学": 1,
    "司法科学": 1,
    "地质学": 1,
    "气象学": 1,
    "药学": 1,
    "物理学": 1,
    "动物学": 1,
    "天文学": 1,
    "妙手": 10,
    "侦查": 25,
    "潜行": 20,
    "生存": 10,
    "游泳": 20,
    "投掷": 20,
    "追踪": 10,
    "动物驯养": 5,
    "炮术": 1,
    "爆破": 1,
    "潜水": 1,
    "催眠": 1,
    "学识": 1,
    "读唇": 1,
    "语言": 1,
    "拉丁文": 1,
}

# 常见技能名变体 → 标准名（双向同义组查找的前提）
SKILL_ALIASES: Dict[str, str] = {
    "侦察": "侦查",
    "图书馆利用": "图书馆使用",
    "图书馆": "图书馆使用",
    "魅惑": "取悦",
    "威吓": "恐吓",
    "撬锁": "锁匠",
    "开锁": "锁匠",
    "驾车": "汽车驾驶",
    "驾驶": "汽车驾驶",
    "格斗(斗殴)": "斗殴",
    "格斗（斗殴）": "斗殴",
    "格斗": "斗殴",
    "射击(手枪)": "手枪",
    "射击（手枪）": "手枪",
    "射击(步枪/霰弹枪)": "步枪/霰弹枪",
    "射击（步枪/霰弹枪）": "步枪/霰弹枪",
    "射击(步枪)": "步枪/霰弹枪",
    "射击（步枪）": "步枪/霰弹枪",
    "射击(霰弹枪)": "步枪/霰弹枪",
    "射击（霰弹枪）": "步枪/霰弹枪",
    "格斗(刀剑)": "刀剑",
    "格斗（刀剑）": "刀剑",
    "格斗(剑)": "刀剑",
    "格斗（剑）": "刀剑",
    "剑": "刀剑",
    "剑术": "刀剑",
    "格斗(斧)": "斧",
    "格斗（斧）": "斧",
    "斧头": "斧",
    "语言(母语)": "母语",
    "语言（母语）": "母语",
    "拉丁语": "拉丁文",
    "语言(拉丁文)": "拉丁文",
    "语言（拉丁文）": "拉丁文",
    "语言(拉丁语)": "拉丁文",
    "语言（拉丁语）": "拉丁文",
    "驯兽": "动物驯养",
    "技艺": "艺术和手艺",
    "医疗": "医学",
    "潜匿": "潜行",
}

# 带专攻后缀技能的默认值前缀（括号内为具体专攻名）
_SKILL_PREFIX_DEFAULTS: Tuple[Tuple[str, int], ...] = (
    ("科学", 1),
    ("艺术和手艺", 5),
    ("技艺", 5),
    ("其他语言", 1),
    ("语言", 1),
    ("生存", 10),
    ("操纵", 1),
    ("学识", 1),
)


def _normalize_parens(name: str) -> str:
    """全角/半角括号归一，便于技能名比对。"""
    return str(name or "").strip().replace("（", "(").replace("）", ")")


# 状态：别名表键统一做括号归一，避免全角变体漏配
_NORMALIZED_ALIASES: Dict[str, str] = {
    _normalize_parens(k): v for k, v in SKILL_ALIASES.items()
}
_ALIAS_GROUPS: Dict[str, List[str]] = {}
for _alias, _canon in _NORMALIZED_ALIASES.items():
    _ALIAS_GROUPS.setdefault(_canon, []).append(_alias)


def canonical_skill_name(name: str) -> str:
    """把技能名归一到标准名（先去空白与括号归一，再查别名表）。"""
    norm = _normalize_parens(name)
    return _NORMALIZED_ALIASES.get(norm, norm)


def _skill_synonyms(name: str) -> List[str]:
    """返回与 name 同义的全部候选名（含自身、归一标准名与同组别名，去重保序）。"""
    norm = _normalize_parens(name)
    canon = canonical_skill_name(name)
    raw: List[str] = [str(name or "").strip(), norm, canon]
    raw.extend(_ALIAS_GROUPS.get(canon, []))
    synonyms: List[str] = []
    for item in raw:
        if item and item not in synonyms:
            synonyms.append(item)
    return synonyms


def _prefix_default(name: str) -> Optional[int]:
    """带专攻后缀技能按前缀取默认值（如 科学(生物学) → 1）。"""
    norm = _normalize_parens(name)
    if "(" not in norm or not norm.endswith(")"):
        return None
    for prefix, value in _SKILL_PREFIX_DEFAULTS:
        if norm.startswith(f"{prefix}("):
            return value
    return None


def _read_attribute(skills: Dict[str, int], code: str) -> Optional[int]:
    """读八属性：英文缩写优先，中文别名兜底，缺失返回 None。"""
    for candidate in (code, _INVERSE_ATTRIBUTES.get(code, "")):
        if candidate and skills.get(candidate) is not None:
            return int(skills[candidate])
    return None


# ============================================
# 数值边界
# ============================================


def clamp_stat(
    current: int,
    delta: int,
    low: int = 0,
    high: Optional[int] = None,
) -> Tuple[int, int]:
    """clamp 数值增量，返回 (实际生效增量, 新值)。

    high 为 None 或 <=0 时视为不设上界（决策 D6：*_max 未初始化放行）；
    关键语义：applied_delta 才是 state_diff 应记录的量，否则 undo 取反无法还原。
      例：current=2, delta=-5, high=12 → (-2, 0)
           current=10, delta=+5, high=12 → (+2, 12)
    """
    new_value = current + delta
    applied = delta
    if new_value < low:
        applied = low - current
        new_value = low
    elif high and high > 0 and new_value > high:
        applied = high - current
        new_value = high
    return applied, new_value


# ============================================
# 检定项解析
# ============================================


@dataclass(frozen=True)
class CheckTarget:
    """解析出的检定目标。

    kind ∈ {"san","stat","skill"}；value 为属性/技能值，san 时为 None（由调用方取实体 san）。
    """

    kind: str
    key: str
    value: Optional[int] = None


def normalize_target_name(name: str) -> Tuple[str, str]:
    """把输入名归一为 (kind, key)（不查值）。

    状态：别名归一——中文属性→缩写、理智同义词→理智、其余按技能名原样
    """
    raw = (name or "").strip()
    upper = raw.upper()
    if upper in SAN_ALIASES:
        return ("san", "理智")
    if raw in ATTRIBUTE_ALIASES:
        return ("stat", ATTRIBUTE_ALIASES[raw])
    if upper in ATTRIBUTE_CODES:
        return ("stat", upper)
    return ("skill", raw)


def resolve_check_target(skills: Dict[str, int], name: str) -> CheckTarget:
    """从 attributes_and_skills 表解析检定目标；查不到抛 KeyError（上层转 SkillNotFoundError）。

    解析顺序：先归一化别名，再按 kind 取表值；技能走
      直接命中卡上键 → 同义别名组双向查找（括号归一）→ 动态技能（闪避/母语）
      → 标准技能默认值表（含专攻前缀）→ 仍无则 KeyError。
    """
    kind, key = normalize_target_name(name)
    if kind == "san":
        return CheckTarget(kind, key)
    if kind == "stat":
        value = skills.get(key)
        if value is None:
            value = skills.get(_INVERSE_ATTRIBUTES.get(key, ""))
        if value is None:
            raise KeyError(key)
        return CheckTarget(kind, key, int(value))

    # 状态：直接命中卡上技能键优先
    if skills.get(key) is not None:
        return CheckTarget(kind, key, int(skills[key]))

    canon = canonical_skill_name(key)
    synonyms = _skill_synonyms(key)
    for syn in synonyms:
        if skills.get(syn) is not None:
            return CheckTarget(kind, key, int(skills[syn]))
    # 状态：卡上技能键做全角/半角括号归一后再比一次（如 格斗（斗殴） 对 格斗(斗殴)）
    normalized_card: Dict[str, int] = {}
    for card_key, card_val in skills.items():
        if card_val is None:
            continue
        normalized_card.setdefault(_normalize_parens(str(card_key)), card_val)
    for syn in synonyms:
        if syn in normalized_card:
            return CheckTarget(kind, key, int(normalized_card[syn]))

    # 状态：动态技能——闪避取敏捷半值、母语取教育值
    if canon == "闪避":
        dex = _read_attribute(skills, "DEX")
        if dex is not None:
            return CheckTarget(kind, key, int(dex) // 2)
    if canon == "母语":
        edu = _read_attribute(skills, "EDU")
        if edu is not None:
            return CheckTarget(kind, key, int(edu))

    # 状态：卡上无该技能时回退 CoC 7th 标准默认值表，仍无则报缺
    for candidate in synonyms:
        if candidate in SKILL_DEFAULTS:
            return CheckTarget(kind, key, int(SKILL_DEFAULTS[candidate]))
    prefix_default = _prefix_default(key)
    if prefix_default is not None:
        return CheckTarget(kind, key, prefix_default)
    raise KeyError(key)
