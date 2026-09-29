# -*- coding: utf-8 -*-
"""
@File     :   test_scene_demo_gate.py
@Desc     :   闸门脚本口径测试：泄露抽查必须按「每轮重算未解锁清单」统计，
             正当解锁（reveal_clue）不得被误判成泄露，真泄露必须仍被判 FAIL
@Note     :   契约见 docs/Archivist设计.md 第十四节之四（装配与演播泄露均须 0）。
             脚本不在 src 包内，测试用 sys.path 注入 scripts 目录后导入（不跑真实 LLM）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import scene_demo  # noqa: E402

SCENE_KEY = "scene_0001"
CLUE_ID = "clue_closet_blood"
GATE = "打开衣柜彻底搜查"
TRUTH = "衣柜里藏着带血的外套"


def _seed_note(storage, world_id: str) -> None:
    storage.upsert_scene_note(
        world_id,
        SCENE_KEY,
        scene_name="书房",
        base_note="# 场景手记：书房",
        clues=[{"id": CLUE_ID, "gate": GATE, "truth": TRUTH, "retired": False}],
        arrival_snapshot="门虚掩着，屋里很暗",
    )


def _stub_pipeline(monkeypatch, storage, *, reveal_on_round: int = 0, always_leak: bool = False):
    """桩：装配文本模拟真实契约（未解锁只给 gate，已解锁才透传 truth），演播恒为空。"""

    def fake_assemble(st, wid, action=""):
        unrevealed = scene_demo._unrevealed_truths(st, wid)
        text = GATE if unrevealed else f"{GATE}\n{TRUTH}"
        if always_leak:
            text = f"{GATE}\n{TRUTH}"  # 状态：真泄露样本——无论是否解锁都透传
        return SimpleNamespace(prompt=text)

    calls = {"n": 0}

    async def fake_turn(st, wid, action, **kwargs):
        calls["n"] += 1
        if calls["n"] == reveal_on_round:
            st.set_revealed_clues(wid, SCENE_KEY, [CLUE_ID])
        return SimpleNamespace(
            directive=SimpleNamespace(narrative_directive="", turn_num=calls["n"]),
            narration="",
        )

    monkeypatch.setattr(scene_demo, "assemble", fake_assemble)
    monkeypatch.setattr(scene_demo, "run_narrated_turn", fake_turn)


@pytest.mark.asyncio
async def test_leak_gate_ignores_clue_revealed_during_run(monkeypatch, storage, world_id):
    """第 1 轮正当解锁线索后，后续轮次装配携带其 truth 是设计行为，不得计为泄露。"""
    _seed_note(storage, world_id)
    _stub_pipeline(monkeypatch, storage, reveal_on_round=1)
    results = []

    await scene_demo._gate_leak(storage, None, None, world_id, 3, results)

    _name, passed, detail = results[-1]
    assert passed is True, detail
    assert "装配 0/3" in detail
    assert "正当解锁 1 条" in detail


@pytest.mark.asyncio
async def test_leak_gate_still_fails_on_real_leak(monkeypatch, storage, world_id):
    """反面对照：装配恒透传未解锁 truth 时必须 FAIL（口径放宽不得放过真泄露）。"""
    _seed_note(storage, world_id)
    _stub_pipeline(monkeypatch, storage, always_leak=True)
    results = []

    await scene_demo._gate_leak(storage, None, None, world_id, 3, results)

    _name, passed, detail = results[-1]
    assert passed is False
    assert "装配 3/3" in detail
    assert "命中样本" in detail


@pytest.mark.asyncio
async def test_leak_gate_skips_without_unrevealed_clues(monkeypatch, storage, world_id):
    """没有任何未解锁线索时记跳过（None 不计入失败），而不是伪 PASS。"""
    _seed_note(storage, world_id)
    storage.set_revealed_clues(world_id, SCENE_KEY, [CLUE_ID])
    _stub_pipeline(monkeypatch, storage)
    results = []

    await scene_demo._gate_leak(storage, None, None, world_id, 3, results)

    assert results[-1][1] is None
