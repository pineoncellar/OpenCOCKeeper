# -*- coding: utf-8 -*-
"""
@File     :   test_rule_skills.py
@Desc     :   CoC 7th 规则技能包测试：六张规则卡完整可读、目录渲染与非法 ID 拦截
@Note     :   全部读取临时目录或静态资产，不写真实数据目录，不触发任何网络或 LLM
"""

from __future__ import annotations

import pytest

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

    sanity = skill_loader.read_rule_skill("sanity_madness")["content"]
    assert "总结发作" in sanity and "遍体鳞伤" in sanity
    assert "check_and_update_stats" in sanity and "duration_hours" in sanity
    for obsolete in ("心身残疾", "偏执妄想", "人际依赖", "歇斯底里"):
        assert obsolete not in sanity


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
