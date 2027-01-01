# -*- coding: utf-8 -*-
"""
@File     :   test_rule_skills.py
@Desc     :   CoC 7th 规则技能包测试：六张规则卡完整可读、目录渲染与非法 ID 拦截
@Note     :   全部读取临时目录或静态资产，不写真实数据目录，不触发任何网络或 LLM
"""

from __future__ import annotations

import pytest

from src.core.prompts import get_prompt
from src.rules import skill_loader


EXPECTED_IDS = [
    "checks_and_push",
    "investigation_social",
    "sanity_madness",
    "combat_basics",
    "wounds_healing",
    "chase_stealth",
]


def test_six_rule_skills_complete_and_readable():
    skills = skill_loader.list_rule_skills()
    assert [s["id"] for s in skills] == EXPECTED_IDS
    for meta in skills:
        assert set(meta) == {"id", "title", "when"}
        assert meta["title"].strip() and meta["when"].strip()
        card = skill_loader.read_rule_skill(meta["id"])
        assert card is not None
        assert card["id"] == meta["id"]
        assert card["title"] == meta["title"]
        assert card["when"] == meta["when"]
        body = card["content"].strip()
        assert 400 <= len(body) <= 800
        assert "# " in body


def test_skill_cards_align_confirmed_combat_and_sanity_rules():
    combat = skill_loader.read_rule_skill("combat_basics")["content"]
    assert "攻击方成功等级必须严格高于防御方才能命中" in combat
    assert "等级相同时防御方闪避成功" in combat
    assert "combat_resolve" in combat
    assert "无法闪避" in combat
    assert "主动行动" in combat
    assert "放弃下一次攻击" not in combat

    sanity = skill_loader.read_rule_skill("sanity_madness")["content"]
    assert "总结发作" in sanity and "遍体鳞伤" in sanity
    assert "check_and_update_stats" in sanity and "duration_hours" in sanity
    # 表 7 即时症状 / 表 8 总结症状 / 潜伏期与不定性疯狂均须在卡内
    for required in ("即时症状", "表 7", "总结症状", "表 8"):
        assert required in sanity
    for required in ("疯狂潜伏期", "不定性疯狂", "永久疯狂"):
        assert required in sanity
    assert "心身残疾" not in sanity

    wounds = skill_loader.read_rule_skill("wounds_healing")["content"]
    assert "按困难难度结算" not in wounds
    for required in ("常规体质检定", "倒地", "即死", "MP 透支"):
        assert required in wounds


def test_skill_cards_and_director_align_check_restraint_and_social_matching():
    checks = skill_loader.read_rule_skill("checks_and_push")
    assert "是否需要检定" in checks["when"]
    assert "被动察觉" in checks["when"]
    assert "连环刷骰" in checks["when"]
    checks_body = checks["content"]
    assert "主动检定" in checks_body and "被动检定" in checks_body
    assert "不连环刷骰" in checks_body
    assert "隐藏线索" in checks_body

    social = skill_loader.read_rule_skill("investigation_social")
    social_body = social["content"]
    assert "至少需要半小时" not in social_body
    assert "实际扮演" in social_body and "RP" in social_body
    assert "单一技能名" in social_body
    assert "不连环" in social_body

    director = get_prompt("director.system")
    assert "被动察觉" in director
    assert "不连环刷骰" in director
    assert "实际 RP 匹配" in director
    assert "单一技能名" in director


def test_render_rule_skills_catalog_nonempty():
    catalog = skill_loader.render_rule_skills_catalog()
    lines = [line for line in catalog.splitlines() if line.strip()]
    assert len(lines) == len(EXPECTED_IDS)
    for skill_id in EXPECTED_IDS:
        assert f"[{skill_id}]" in catalog


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        None,
        "no_such_skill",
        "../checks_and_push",
        "..\\checks_and_push",
        "skills/checks_and_push",
        "checks_and_push.md",
        "/etc/passwd",
    ],
)
def test_read_rule_skill_rejects_invalid_ids(bad_id):
    assert skill_loader.read_rule_skill(bad_id) is None


def test_skill_loader_whitelist_blocks_path_traversal(tmp_path, monkeypatch):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (tmp_path / "secret.md").write_text(
        "---\nid: secret\ntitle: 秘密\nwhen: 不应读取\n---\n\n机密正文",
        encoding="utf-8",
    )
    (skills_dir / "sample.md").write_text(
        "---\nid: sample_rule\ntitle: 示例规则\nwhen: 测试场景\norder: 1\n---\n\n"
        + "规则正文" * 100,
        encoding="utf-8",
    )
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(skill_loader, "_CACHE", None)
    assert [s["id"] for s in skill_loader.list_rule_skills()] == ["sample_rule"]
    assert skill_loader.read_rule_skill("sample_rule")["content"]
    assert skill_loader.read_rule_skill("../secret") is None
    assert skill_loader.read_rule_skill("secret") is None
