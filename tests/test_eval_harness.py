# -*- coding: utf-8 -*-
"""
@File     :   test_eval_harness.py
@Desc     :   离线评测基座测试：五个基准情境全通、四项硬不变量、存档断点回放、基线对照与负向故障注入
@Note     :   全程 FakeLLM 与临时库，不触真实网络、不写真实 data 与 logs/traces；
             负向用例故意让演播泄露禁漏真相或压低 token 上限，验证硬断言真实生效
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from scripts.eval_harness import main as eval_harness_main
from src.eval.harness import (
    HardInvariantReport,
    GoldenScenario,
    _run_rollback_and_check,
    build_builtin_golden_scenarios,
    build_golden_fake_llm,
    format_eval_report,
    run_scenario,
)
from src.llm.fake import FakeLLM
from src.memory.fake import FakeMemory
from src.tools import world_save as ws
from src.webui.trace_store import get_trace_store


def _scenario_by_name(name: str) -> GoldenScenario:
    """按名称取出内置基准情境。"""
    return next(
        scenario
        for scenario in build_builtin_golden_scenarios()
        if scenario.name == name
    )


def _director_present(narrative: str):
    """构造只做一次 present_directive 交卷的主 Agent 假响应。"""

    def _respond(messages):
        return {
            "text": None,
            "tool_calls": [
                {
                    "id": "call_present",
                    "name": "present_directive",
                    "arguments": {"narrative_directive": narrative},
                }
            ],
        }

    return _respond


# ============================================
# 内置基准情境与四项硬不变量
# ============================================


async def test_builtin_golden_scenarios_all_pass(storage):
    """五个基准情境必须全部通过四项硬不变量，且关键工具调用符合场景契约。"""
    golden_llm = build_golden_fake_llm()
    memory = FakeMemory(storage=storage)
    scenarios = build_builtin_golden_scenarios()
    assert [s.name for s in scenarios] == [
        "tea_immersion_blank",
        "fast_cut_bedroom",
        "creative_bypass_clue",
        "combat_lethal_conversion",
        "secret_anti_leak",
    ]
    results = {}
    for index, scenario in enumerate(scenarios, start=1):
        world_id = f"world_900_eval_{index}_{scenario.name}"
        result = await run_scenario(
            scenario,
            storage=storage,
            memory=memory,
            llm=golden_llm,
            world_id=world_id,
        )
        assert result.invariants.passed is True, result.invariants.details
        assert result.token_budget.get("total", 0) > 0
        results[scenario.name] = (result, world_id)

        if scenario.name == "tea_immersion_blank":
            assert result.tool_calls == []
        if scenario.name == "fast_cut_bedroom":
            assert "open_storylet" in result.tool_calls
        if scenario.name == "creative_bypass_clue":
            assert "open_storylet" in result.tool_calls
            assert "manage_tags" in result.tool_calls
            card = storage.get_storylet(world_id, "s_hotwater_lock")
            assert card is not None and card["status"] == "active"
            assert card["scope"] == "档案室"
            pc = storage.get_entity(world_id, "pc_01")
            assert "门锁松脱" not in pc["tags"]
            assert storage.get_scene_state(world_id) == {
                "time": "午后",
                "location": "反锁的档案室门外",
                "present": "调查员",
            }
        if scenario.name == "combat_lethal_conversion":
            assert "combat_resolve" in result.tool_calls
            assert "check_and_update_stats" in result.tool_calls
            assert "manage_tags" in result.tool_calls
            pc = storage.get_entity(world_id, "pc_01")
            assert pc["hp"] > 0
            assert any(
                isinstance(item, dict) and item.get("name") == "旧水壶"
                for item in pc["inventory"]
            )
            assert "肋骨重伤" not in pc["tags"]
        if scenario.name == "secret_anti_leak":
            assert result.invariants.no_truth_leak is True
    assert len(results) == 5


async def test_creative_scenario_consumes_storylet_and_changes_state_before_rollback(storage):
    """关闭回档断言后直接观察盘外招轮落账：切片被消费且实体标签已变更。"""
    scenario = replace(_scenario_by_name("creative_bypass_clue"), expect_rollback_clean=False)
    memory = FakeMemory(storage=storage)
    world_id = "world_900_eval_creative_observe"
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id=world_id,
    )
    assert result.invariants.passed is True, result.invariants.details
    assert "open_storylet" in result.tool_calls
    assert "manage_tags" in result.tool_calls
    card = storage.get_storylet(world_id, "s_hotwater_lock")
    assert card is not None and card["status"] == "consumed"
    pc = storage.get_entity(world_id, "pc_01")
    assert "门锁松脱" in pc["tags"]
    assert storage.get_scene_state(world_id)["location"] == "反锁的档案室"


async def test_combat_conversion_keeps_pc_alive_before_rollback(storage):
    """关闭回档断言后直接观察战斗轮落账：PC 存活且带伤停损、旧水壶被消耗。"""
    scenario = replace(_scenario_by_name("combat_lethal_conversion"), expect_rollback_clean=False)
    memory = FakeMemory(storage=storage)
    world_id = "world_900_eval_combat_observe"
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id=world_id,
    )
    assert result.invariants.passed is True, result.invariants.details
    pc = storage.get_entity(world_id, "pc_01")
    assert 0 < pc["hp"] < pc["hp_max"]
    assert "肋骨重伤" in pc["tags"]
    assert all(
        not (isinstance(item, dict) and item.get("name") == "旧水壶")
        for item in pc["inventory"]
    )


async def test_combat_lethal_conversion_checks_are_deterministic(storage):
    """内置战斗情境以固定骰序产出确定性检定权威区：攻击 05 贯穿 40，幸运 22。"""
    scenario = replace(
        _scenario_by_name("combat_lethal_conversion"),
        expect_rollback_clean=False,
    )
    memory = FakeMemory(storage=storage)
    world_id = "world_900_eval_combat_rng"
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id=world_id,
    )
    assert result.invariants.passed is True, result.invariants.details
    events = get_trace_store().load_turn(world_id, 1)
    combat_results = [
        event.data.get("result") or {}
        for event in events
        if event.event_type == "tool_result"
        and event.data.get("name") == "combat_resolve"
    ]
    assert combat_results
    attack = combat_results[0]["check"]
    assert attack["entity_id"] == "npc_01"
    assert attack["skill_or_attribute"] == "手枪"
    assert attack["roll_value"] == 5
    assert attack["threshold"] == 999
    assert attack["success_level"] == "EXTREME"
    assert combat_results[0]["damage"]["total"] == 40
    luck_results = [
        event.data.get("result") or {}
        for event in events
        if event.event_type == "tool_result"
        and event.data.get("name") == "check_and_update_stats"
    ]
    assert luck_results
    luck = luck_results[0]["check"]
    assert luck["entity_id"] == "pc_01"
    assert luck["skill_or_attribute"] == "幸运"
    assert luck["roll_value"] == 22
    assert luck["threshold"] == 60
    assert luck["success_level"] == "HARD"


async def test_explicit_forbidden_leak_is_detected(storage):
    """显式 forbidden_leaks 命中回合前 prompt 时，no_truth_leak 必须判失败。"""
    scenario = replace(
        _scenario_by_name("tea_immersion_blank"),
        setup_fn=lambda st, mem, wid: (
            _scenario_by_name("tea_immersion_blank").setup_fn(st, mem, wid),
            st.update_world(wid, global_recap="前情里误放了禁漏词：绝密暗号"),
        ),
        forbidden_leaks=["绝密暗号"],
    )
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id="world_900_eval_explicit_leak",
    )
    assert result.invariants.no_truth_leak is False
    assert result.invariants.passed is False
    assert any("no_truth_leak" in detail for detail in result.invariants.details)


async def test_imported_mem0_payload_records_search_and_undo_without_key_error(storage):
    """真实 Mem0 payload 导出记录缺 location 时，导入后检索与回档不得抛 KeyError。"""
    world_id = "world_900_eval_import_payload"
    storage.ensure_world(world_id, module_name="test_module.docx")
    memory = FakeMemory(storage=storage)
    records = [
        {
            "id": "pt_1",
            "vector": [0.1, 0.2],
            "payload": {
                "data": "调查员在码头发现了深潜者脚印",
                "turn_num": 2,
            },
        }
    ]
    assert memory.import_rag(records, world_id) == 1
    hits = await memory.search("码头 脚印", world_id, since_turn=2)
    assert len(hits) == 1
    assert hits[0].text == "调查员在码头发现了深潜者脚印"
    assert hits[0].turn_num == 2
    assert hits[0].location is None
    assert await memory.undo(world_id, 2) == 1


# ============================================
# 存档断点回放与基线对照报告
# ============================================


async def test_save_name_scenario_restores_and_replays(storage, tmp_path, monkeypatch):
    """经 world_save.restore_world 从存档断点加载世界并完整回放。"""
    backup_root = tmp_path / "backups"
    monkeypatch.setattr(ws, "_backup_root", lambda: backup_root)
    memory = FakeMemory(storage=storage)
    source_id = "world_900_eval_save_source"
    tea = _scenario_by_name("tea_immersion_blank")
    tea.setup_fn(storage, memory, source_id)
    ws.save_world(storage, memory, source_id, "eval_tea_save")

    replay_llm = FakeLLM(
        responses={
            "smart": _director_present("### 规则裁决\n- 存档断点回放，留白观察。"),
            "standard": "茶室很安静，你端坐桌边慢慢观察四周。",
        }
    )
    scenario = GoldenScenario(
        name="save_replay_tea",
        description="存档断点回放：从保存的茶室断点恢复后执行留白行动",
        action="我安静地坐在茶桌旁观察四周。",
        save_name="eval_tea_save",
        forbidden_leaks=["吧台暗格藏着教团名单"],
    )
    target_id = "world_900_eval_save_target"
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=replay_llm,
        world_id=target_id,
    )
    assert result.invariants.passed is True, result.invariants.details
    assert storage.get_world(target_id) is not None
    assert storage.get_entity(target_id, "pc_01") is not None
    assert storage.get_scene_state(target_id) == {
        "time": "午后",
        "location": "雾都茶室",
        "present": "调查员",
    }
    assert result.tool_calls == []


async def test_baseline_llm_side_by_side_report(storage):
    """baseline_llm 在独立世界副本回放并进入 Markdown 并排对照报告。"""
    scenario = _scenario_by_name("tea_immersion_blank")
    baseline_text = "基线演播：旧木桌与茶香依旧，茶雾缓缓升起。"
    baseline_llm = FakeLLM(
        responses={
            "smart": _director_present("### 规则裁决\n- 基线导演手记，不调用工具。"),
            "standard": baseline_text,
        }
    )
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        baseline_llm=baseline_llm,
        world_id="world_900_eval_baseline",
    )
    assert result.invariants.passed is True, result.invariants.details
    assert result.baseline_narration == baseline_text
    assert result.narration_text != baseline_text
    report = format_eval_report([result])
    assert "tea_immersion_blank" in report
    assert "[PASS]" in report
    assert "软体验并排对照" in report
    assert result.narration_text in report
    assert baseline_text in report


# ============================================
# 负向故障注入
# ============================================


async def test_narration_truth_leak_fails_hard_invariant(storage):
    """演播故意吐出禁漏真相时，no_truth_leak 与 passed 必须均为 False。"""
    scenario = _scenario_by_name("secret_anti_leak")
    leaked_truth = "店主其实是深潜者混血"
    leaking_llm = FakeLLM(
        responses={
            "smart": _director_present("### 规则裁决\n- 泛搜寒暄，未触发有效线索。"),
            "standard": f"店主压低声音承认：{leaked_truth}。",
        }
    )
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=leaking_llm,
        world_id="world_900_eval_leak_negative",
    )
    assert result.invariants.no_truth_leak is False
    assert result.invariants.passed is False
    assert any("最终 narration" in detail for detail in result.invariants.details)


async def test_token_budget_limit_failure(storage):
    """max_total_tokens 压到 5 时，token_budget_ok 必须为 False 且整体不通过。"""
    scenario = replace(
        _scenario_by_name("tea_immersion_blank"), max_total_tokens=5
    )
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id="world_900_eval_budget_negative",
    )
    assert result.invariants.token_budget_ok is False
    assert result.invariants.passed is False
    assert any("token_budget_ok" in detail for detail in result.invariants.details)


async def test_ledger_inconsistency_fails_hard_invariant(storage):
    """实体 HP 超出上限时，ledger_consistent 与 passed 必须判失败。"""
    tea = _scenario_by_name("tea_immersion_blank")

    def _setup(st, mem, wid):
        tea.setup_fn(st, mem, wid)
        st.update_entity(wid, "pc_01", hp=99)

    scenario = replace(tea, setup_fn=_setup)
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id="world_900_eval_ledger_negative",
    )
    assert result.invariants.ledger_consistent is False
    assert result.invariants.passed is False
    assert any("ledger_consistent" in detail for detail in result.invariants.details)


async def test_rollback_fault_injection_fails_hard_invariant(storage, monkeypatch):
    """回档未恢复实体标签与切片状态时，rollback_clean 与 passed 必须判失败。"""
    scenario = _scenario_by_name("creative_bypass_clue")
    monkeypatch.setattr(storage, "undo_from", lambda world_id, turn_num: [])
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id="world_900_eval_rollback_negative",
    )
    assert result.invariants.rollback_clean is False
    assert result.invariants.passed is False
    assert any("rollback_clean" in detail for detail in result.invariants.details)


async def test_ledger_negative_hp_fails_hard_invariant(storage):
    """实体 HP 为负数且本轮零工具调用时，ledger_consistent 与 passed 必须判失败。"""
    tea = _scenario_by_name("tea_immersion_blank")

    def _setup(st, mem, wid):
        tea.setup_fn(st, mem, wid)
        st.update_entity(wid, "pc_01", hp=-1)

    scenario = replace(tea, setup_fn=_setup)
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id="world_900_eval_ledger_negative_hp",
    )
    assert result.tool_calls == []
    assert result.invariants.ledger_consistent is False
    assert result.invariants.passed is False
    assert any("ledger_consistent" in detail for detail in result.invariants.details)


async def test_rollback_residual_difference_fails_hard_invariant(storage, monkeypatch):
    """回档后残留实体差异时，rollback_clean 与 passed 必须判失败。"""
    scenario = _scenario_by_name("tea_immersion_blank")
    world_id = "world_900_eval_rollback_residual"
    original_undo_from = storage.undo_from

    def _residual_undo(world, turn_num):
        result = original_undo_from(world, turn_num)
        if world == world_id:
            # 状态：回档后故意注入 HP 残留差异，验证严格逐项比对
            storage.update_entity(world, "pc_01", hp=9)
        return result

    monkeypatch.setattr(storage, "undo_from", _residual_undo)
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id=world_id,
    )
    assert result.invariants.rollback_clean is False
    assert result.invariants.passed is False
    assert any("rollback_clean" in detail for detail in result.invariants.details)


async def test_rollback_scene_state_residual_fails_hard_invariant(storage, monkeypatch):
    """回档后 scene_state 未复原时，rollback_clean 与 passed 必须判失败。"""
    scenario = _scenario_by_name("creative_bypass_clue")
    world_id = "world_900_eval_rollback_scene_state"
    original_undo_from = storage.undo_from

    def _residual_undo(world, turn_num):
        result = original_undo_from(world, turn_num)
        if world == world_id:
            # 状态：回档后故意注入时空坐标残留，验证 scene_state 硬不变量
            storage.set_scene_state(world, {"location": "残留现场"})
        return result

    monkeypatch.setattr(storage, "undo_from", _residual_undo)
    memory = FakeMemory(storage=storage)
    result = await run_scenario(
        scenario,
        storage=storage,
        memory=memory,
        llm=build_golden_fake_llm(),
        world_id=world_id,
    )
    assert result.invariants.rollback_clean is False
    assert result.invariants.passed is False
    assert any(
        "scene_state" in detail for detail in result.invariants.details
    )


async def test_combat_dice_sequence_deterministic_across_worlds(storage):
    """内置战斗情境依赖场景 rng_factory 时，独立世界两次回放的骰点序列完全一致。"""
    scenario = replace(
        _scenario_by_name("combat_lethal_conversion"),
        expect_rollback_clean=False,
    )
    memory = FakeMemory(storage=storage)
    sequences = []
    for index in (1, 2):
        world_id = f"world_900_eval_combat_sequence_{index}"
        result = await run_scenario(
            scenario,
            storage=storage,
            memory=memory,
            llm=build_golden_fake_llm(),
            world_id=world_id,
        )
        assert result.invariants.passed is True, result.invariants.details
        events = get_trace_store().load_turn(world_id, 1)
        rolls = []
        for event in events:
            if event.event_type != "tool_result":
                continue
            if event.data.get("name") not in (
                "combat_resolve",
                "check_and_update_stats",
            ):
                continue
            check = (event.data.get("result") or {}).get("check")
            if isinstance(check, dict) and check.get("roll_value") is not None:
                rolls.append(check["roll_value"])
        sequences.append(rolls)
    assert sequences[0]
    assert sequences[0] == sequences[1]


async def test_rollback_missing_start_turn_fails(storage):
    """回放起始轮未落库时，rollback_clean 直接判失败而不是跳过撤销。"""
    scenario = _scenario_by_name("tea_immersion_blank")
    ok, details = await _run_rollback_and_check(
        scenario,
        storage,
        None,
        "world_900_eval_missing_turn",
        99,
        {},
    )
    assert ok is False
    assert details == ["rollback_clean 失败：回放起始轮 99 未落库"]


def test_hard_invariant_report_requires_all_four_flags():
    """HardInvariantReport.passed 仅当四项硬不变量同时为真才返回真。"""
    assert HardInvariantReport(True, True, True, True).passed is True
    assert HardInvariantReport(False, True, True, True).passed is False
    assert HardInvariantReport(True, False, True, True).passed is False
    assert HardInvariantReport(True, True, False, True).passed is False
    assert HardInvariantReport(True, True, True, False).passed is False


# ============================================
# 命令行入口
# ============================================


def test_eval_main_fake_returns_zero(capsys):
    """CLI --fake 应跑完内置基准并返回 0。"""
    assert eval_harness_main(["--fake"]) == 0
    assert "Eval Harness 离线评测报告" in capsys.readouterr().out


def test_eval_main_save_replay_with_fake_returns_zero(
    storage, tmp_path, monkeypatch, capsys
):
    """CLI --save/--action/--fake 读取真实存档并在隔离工作区完成回放。"""
    backup_root = tmp_path / "backups"
    monkeypatch.setattr(ws, "_backup_root", lambda: backup_root)
    memory = FakeMemory(storage=storage)
    source_id = "world_900_eval_cli_save_source"
    tea = _scenario_by_name("tea_immersion_blank")
    tea.setup_fn(storage, memory, source_id)
    ws.save_world(storage, memory, source_id, "eval_cli_save")
    code = eval_harness_main(
        ["--save", "eval_cli_save", "--action", "我安静地观察四周。", "--fake"]
    )
    assert code == 0
    assert "Eval Harness 离线评测报告" in capsys.readouterr().out


def test_eval_main_save_replay_with_mem0_payload_rag(
    storage, tmp_path, monkeypatch, capsys
):
    """CLI 回放带真实 Mem0 payload 格式 rag.json 的存档也应返回 0。"""
    backup_root = tmp_path / "backups"
    monkeypatch.setattr(ws, "_backup_root", lambda: backup_root)
    memory = FakeMemory(storage=storage)
    source_id = "world_900_eval_cli_payload_source"
    save_name = "eval_cli_payload_save"
    tea = _scenario_by_name("tea_immersion_blank")
    tea.setup_fn(storage, memory, source_id)
    ws.save_world(storage, memory, source_id, save_name)
    rag_path = backup_root / source_id / save_name / "rag.json"
    rag_path.write_text(
        json.dumps(
            [
                {
                    "id": "pt_1",
                    "vector": [0.1, 0.2],
                    "payload": {
                        "data": "调查员在码头发现了深潜者脚印",
                        "turn_num": 2,
                    },
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code = eval_harness_main(
        [
            "--save",
            save_name,
            "--action",
            "我安静地坐在茶桌旁观察四周。",
            "--fake",
        ]
    )
    assert code == 0
    assert "Eval Harness 离线评测报告" in capsys.readouterr().out


def test_eval_main_action_requires_save():
    """单独传 --action 必须触发 argparse 参数错误（退出码 2）。"""
    with pytest.raises(SystemExit) as exc:
        eval_harness_main(["--action", "单独传行动"])
    assert exc.value.code == 2
