# -*- coding: utf-8 -*-
"""
@File     :   test_director.py
@Desc     :   主 Agent（Director）回合编排测试：交卷收敛 / 文本降级 / 统一落库 / 回档 / 轮次自增
@Note     :   全程 fake LLM 零网络；state_changes 由工具执行 diff 程序合并，模型不可见
"""

from __future__ import annotations

import pytest
import yaml

from src.agent import Director, NarrativeDirective
from src.agent.assembler import estimate_tokens
from src.agent.directive import extract_hidden_notes, extract_scene_state
from src.core.exceptions import AgentLoopError
from src.core.prompts import PROMPTS_FILE, get_prompt
from src.storage.diff import empty_diff
from src.webui.trace_store import get_trace_store


def _seed_pc(storage, world_id, hp=10, san=58):
    storage.update_world(
        world_id, player_ids=["pc_01"], global_recap="调查员抵达阿卡姆。"
    )
    storage.create_entity(
        world_id, "pc_01", "PC", "费莉西蒂",
        hp=hp, hp_max=12, san=san, san_max=70,
        attributes_and_skills={"侦查": 60},
    )


def _step_stats_then_directive(narrative="### 规则裁决\n- 侦查成功（18/60）"):
    """首轮调用 check_and_update_stats（含检定）扣血，回填后调用 present_directive 交卷。"""

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [
                {"id": "c2", "name": "present_directive",
                 "arguments": {"narrative_directive": narrative}}]}
        return {"text": None, "tool_calls": [
            {"id": "c1", "name": "check_and_update_stats",
             "arguments": {"entity_id": "pc_01", "skill_or_attribute": "侦查", "hp_change": -3}}]}

    return step


async def test_run_turn_converges_and_persists(storage, world_id, fake_llm):
    """正常交卷：契约含程序合并的 state_changes，落库后 undo 可回档。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _step_stats_then_directive())
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "调查员试图撬开暗门")
    assert isinstance(directive, NarrativeDirective)
    assert directive.turn_num == 1
    assert directive.converged is True
    assert directive.narrative_directive.startswith("### 规则裁决")
    # state_changes 程序权威（模型不可见）
    assert directive.state_changes["numeric_changes"] == {"pc_01.hp": -3}
    # 检定结果权威副本：掷骰值 / 成功等级 / 实体标识保留并透传 Narrator
    assert len(directive.checks) == 1
    check = directive.checks[0]
    assert check["entity_id"] == "pc_01"
    assert check["success_level"] in {"CRITICAL", "EXTREME", "HARD", "REGULAR", "FAILURE", "FUMBLE"}
    assert check["success_level_label"]
    assert isinstance(check["roll_value"], int)
    # 落库轮次：对话 + diff + 检定结果（审计/日志留存）
    turn = storage.get_turn(world_id, 1)
    assert turn["context_data"]["user"] == "调查员试图撬开暗门"
    assert turn["context_data"]["assistant"] == directive.narrative_directive
    assert turn["context_data"]["checks"] == directive.checks
    assert storage.get_entity(world_id, "pc_01")["hp"] == 7
    # 回档可逆
    storage.undo_turn(world_id, 1)
    assert storage.get_entity(world_id, "pc_01")["hp"] == 10
    assert storage.get_turn(world_id, 1) is None


async def test_run_turn_text_fallback(storage, world_id, fake_llm):
    """模型直接文本收敛（未调收尾工具）：以最终文本为导演手记降级，converged=False。"""
    _seed_pc(storage, world_id)

    def step(messages):
        if any(m["role"] == "tool" for m in messages):
            return "降级叙事文本"
        return {"text": None, "tool_calls": [
            {"id": "c1", "name": "manage_tags",
             "arguments": {"entity_id": "pc_01", "add_tags": ["流血"]}}]}

    fake_llm.set_response("smart", step)
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "确认伤口")
    assert directive.converged is False
    assert directive.narrative_directive == "降级叙事文本"
    assert "流血" in directive.state_changes["tags"]["pc_01"]["added"]
    assert storage.get_entity(world_id, "pc_01")["tags"] == ["流血"]


async def test_run_turn_empty_diff_persists_dialogue(storage, world_id, fake_llm):
    """空 diff 纯叙事轮：仍落库一对话轮，state_changes 为空结构。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", lambda messages: "观察四周，并无异样。")
    director = Director(storage, llm=fake_llm.call)
    directive = await director.run_turn(world_id, "观察四周")
    # 对齐 empty_diff() 而非字面 dict：日后新增 diff 分区不需连带改测试
    assert directive.state_changes == empty_diff()
    turn = storage.get_turn(world_id, 1)
    assert turn is not None
    assert turn["context_data"]["assistant"] == "观察四周，并无异样。"


async def test_run_turn_increments_turn_num(storage, world_id, fake_llm):
    """连续两轮：turn_num 单调自增（1 -> 2）。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", lambda messages: "回应")
    director = Director(storage, llm=fake_llm.call)
    d1 = await director.run_turn(world_id, "第一轮行动")
    d2 = await director.run_turn(world_id, "第二轮行动")
    assert d1.turn_num == 1 and d2.turn_num == 2


async def test_run_turn_llm_failure_raises(storage, world_id, fake_llm):
    """LLM 请求失败：抛 AgentLoopError，回合中断。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", RuntimeError("boom"))
    director = Director(storage, llm=fake_llm.call)
    with pytest.raises(AgentLoopError):
        await director.run_turn(world_id, "行动")


async def test_run_turn_publishes_context_budget(storage, world_id, fake_llm):
    """装配完成向 TraceStore 发布 context_budget 事件，供 WebUI 观测 Token 预算。"""
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", lambda messages: "回应")
    director = Director(storage, llm=fake_llm.call)
    await director.run_turn(world_id, "观察四周")
    events = get_trace_store().load_turn(world_id, 1)
    budgets = [e for e in events if e.event_type == "context_budget"]
    assert budgets, "Director 应发布 context_budget trace 事件"
    assert budgets[0].data["token_budget"]


async def test_run_turn_default_llm_reaches_query_archivist(
    storage, world_id, fake_llm
):
    """不传 llm 时动态解析默认 call_llm，query_archivist 正常返回而非未配置。"""
    _seed_pc(storage, world_id)

    def step(messages):
        joined = "\n".join(str(m.get("content") or "") for m in messages)
        if "【模组原文】" in joined:
            # 状态：档案官单步速查请求，返回事实切片
            return "速查事实：测试模组正文内容。"
        if any(m["role"] == "tool" for m in messages):
            return {"text": None, "tool_calls": [
                {"id": "c2", "name": "present_directive",
                 "arguments": {"narrative_directive": "### 规则裁决\n- 速查完成"}}]}
        return {"text": None, "tool_calls": [
            {"id": "c1", "name": "query_archivist",
             "arguments": {"query": "测试模组"}}]}

    fake_llm.set_response("smart", step)
    director = Director(storage)
    directive = await director.run_turn(world_id, "查阅模组背景")
    assert directive.converged is True
    tool_payloads = [
        str(m.get("content") or "")
        for call in fake_llm.calls
        for m in call["messages"]
        if m.get("role") == "tool"
    ]
    assert tool_payloads, "query_archivist 应产生工具回填"
    assert "未配置 LLM" not in "\n".join(tool_payloads)
    assert any("速查事实" in text for text in tool_payloads)


# ====================================================================
# 提示词瘦身与契约提取
# ====================================================================


def test_director_system_compact_and_prompts_yaml_clean():
    """director.system 估算 tokens 不超过硬上限，prompts.yaml 合法且废旧键已清理。"""
    text = get_prompt("director.system")
    assert estimate_tokens(text) <= 1100
    for token in (
        "list_storylets", "open_storylet", "read_rule_skill", "query_archivist",
        "scene_state", "hidden_notes", "present_directive", "start_combat",
    ):
        assert token in text
    data = yaml.safe_load(PROMPTS_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "system" not in data["scene"]
    assert "orchestrate" not in data["scene"]
    assert "precheck" not in data["scene"]
    assert "switch_scene" not in data["tools"]
    assert "switch_scene" not in data["params"]
    assert "router_system" not in data["storylets"]
    assert "router_user" not in data["storylets"]
    assert "scene_name" not in data["opening"]["params"]
    assert "scene_state" in data["opening"]["params"]
    assert "scene_state" in data["directive"]["params"]
    assert "hidden_notes" in data["directive"]["params"]


def test_prompts_align_world_pacing_and_observe_continue():
    """任务卡当底牌而非清单：静态留步/动态施压/沉默观察续推与部分披露结算口径齐备。"""
    data = yaml.safe_load(PROMPTS_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    director = get_prompt("director.system")
    assert estimate_tokens(director) <= 1100
    assert "渐进披露" in director
    assert "并非本轮必须倒空的任务清单" in director
    assert "静态探索留步" in director and "动态危机施压" in director
    assert "严禁跨时间轴快进" in director

    present = get_prompt("directive.present_directive")
    assert "翻开卡片仅作底牌" in present
    assert "绝不意味着必须单轮倒空" in present
    assert "严禁跨时间轴快进成过场" in present
    assert "动态危机与高紧迫遭遇则按世界客观流速主动施压" in present
    assert "保持沉默观察" in present and "自然续推下一拍" in present
    assert "允许透露的 1~2 个简短信息点" not in present
    directive_param = get_prompt("directive.params.narrative_directive")
    assert "允许透露的 1~2 个简短信息点" not in directive_param
    assert "导演手记" in directive_param
    assert "以工具说明为准" in directive_param
    assert "严禁跨时间轴快进" not in directive_param

    narrator = get_prompt("narrator.system")
    assert "跨拍快进" in narrator
    assert "若【本轮玩家行动】缺失（如开场 Turn 0 玩家尚未行动）" in narrator
    assert "保持沉默观察" in narrator and "并非开场 Turn 0" in narrator
    assert "绝不替玩家补写动作、台词或心理" in narrator

    settle = get_prompt("storylets.settle_system")
    assert "【已披露】" in settle and "【未披露】" in settle
    assert "严禁提前 consume" in settle
    assert "严禁附带或篡改 repeatable" in settle
    assert "供后续回合承接并在剩余部分披露完毕后 consume" in settle
    assert "以本轮玩家实际看到的演播叙事为准" in settle
    assert '{"op": "update", "id": "...", "content": "新正文"}' in settle
    settle_user = get_prompt("storylets.settle_user")
    assert "本轮玩家实际看到的演播叙事" in settle_user

    maintain = get_prompt("storylets.maintain_system")
    assert "【已披露】/【未披露】" in maintain
    assert "不得丢失已披露边界" in maintain

    continue_action = get_prompt("pipeline.continue_action")
    assert continue_action.strip()
    assert "沉默观察" in continue_action


def test_extract_scene_state_and_hidden_notes_normalize():
    """scene_state 仅保留三字段非空值，hidden_notes 仅接受文本并去空白。"""
    assert extract_scene_state(None) is None
    assert extract_scene_state({}) is None
    assert extract_scene_state({"scene_state": "bad"}) is None
    assert extract_scene_state({"scene_state": {"time": " ", "extra": "x"}}) is None
    assert extract_scene_state({
        "scene_state": {"time": " 夜 ", "location": "", "present": 3, "extra": "x"}
    }) == {"time": "夜"}
    assert extract_scene_state({
        "scene_state": {
            "time": ["黄昏", " "],
            "location": ["事务所", "书房"],
            "present": ["费莉西蒂", " 乔纳森 ", ""],
        }
    }) == {
        "time": "黄昏",
        "location": "事务所、书房",
        "present": "费莉西蒂、乔纳森",
    }
    assert extract_scene_state({"scene_state": {"present": [" ", ""]}}) is None
    assert extract_hidden_notes(None) == ""
    assert extract_hidden_notes({"hidden_notes": " 玛丽暗中记仇 "}) == "玛丽暗中记仇"
    assert extract_hidden_notes({"hidden_notes": 123}) == ""


# ====================================================================
# 无前置路由与主 Agent 自主翻书闭环
# ====================================================================


async def test_run_turn_skips_pre_route_and_waits_before_assemble(
    storage, world_id, fake_llm, monkeypatch
):
    """回合前不调用 route_storylets，仅等待前序结算后再装配上下文。"""
    import src.agent.director as director_module

    _seed_pc(storage, world_id)
    events = []

    async def _wait(wid):
        events.append(("wait", wid))

    async def _route(*args, **kwargs):
        raise AssertionError("route_storylets 不应被回合前调用")

    original_assemble = director_module.assemble

    def _assemble(*args, **kwargs):
        events.append(("assemble", args[1]))
        return original_assemble(*args, **kwargs)

    monkeypatch.setattr(
        director_module.storylets_runtime, "wait_pending_settlement", _wait
    )
    monkeypatch.setattr(
        director_module.storylets_runtime, "route_storylets", _route, raising=False
    )
    monkeypatch.setattr(director_module, "assemble", _assemble)
    fake_llm.set_response("smart", lambda messages: "观察四周")
    directive = await Director(storage, llm=fake_llm.call).run_turn(world_id, "观察")
    assert directive.converged is False
    assert events == [("wait", world_id), ("assemble", world_id)]


async def test_run_turn_storylet_read_loop_scene_state_and_hidden_notes(
    storage, world_id, fake_llm
):
    """主 Agent 自主翻卡后交卷：opened_storylets、scene_state 与 hidden_notes 均正确落库。"""
    _seed_pc(storage, world_id)
    storage.seed_storylets(
        world_id,
        [
            {
                "id": "s_lock",
                "scope": "档案室",
                "title": "热水浇锁",
                "when": "玩家用热水浇烫门锁",
                "content": "热水让老旧锁芯松动。",
                "repeatable": False,
            }
        ],
    )
    state = {"time": "夜", "location": "档案室", "present": "调查员"}
    hidden = "看守发现有人潜入，暗中记仇，下次遭遇会报警。"

    def step(messages):
        tool_count = sum(1 for m in messages if m.get("role") == "tool")
        if tool_count == 0:
            return {"text": None, "tool_calls": [
                {"id": "c1", "name": "open_storylet", "arguments": {"ids": ["s_lock"]}}
            ]}
        return {"text": None, "tool_calls": [
            {"id": "c2", "name": "present_directive", "arguments": {
                "narrative_directive": "### 规则裁决\n- 门锁松脱",
                "scene_state": state,
                "hidden_notes": hidden,
            }}
        ]}

    fake_llm.set_response("smart", step)
    directive = await Director(storage, llm=fake_llm.call).run_turn(
        world_id, "用热水浇烫门锁"
    )
    assert [c["id"] for c in directive.opened_storylets] == ["s_lock"]
    assert directive.narrative_directive == "### 规则裁决\n- 门锁松脱"
    assert "记仇" not in directive.narrative_directive
    assert directive.scene_state == state
    assert directive.hidden_notes == hidden
    assert storage.get_scene_state(world_id) == state
    turn = storage.get_turn(world_id, 1)
    assert turn["context_data"]["scene_state"] == state
    assert turn["context_data"]["prev_scene_state"] == {}
    assert turn["context_data"]["hidden_notes"] == hidden
    assert "记仇" not in turn["context_data"]["assistant"]


async def test_run_turn_scene_state_multi_turn_undo_precise(storage, world_id, fake_llm):
    """连续两轮更新 scene_state：每轮记录 prev_scene_state，倒序 undo 精确回档。"""
    _seed_pc(storage, world_id)
    state1 = {"time": "夜", "location": "档案室", "present": "玛丽"}

    def _present(arguments):
        return {"text": None, "tool_calls": [
            {"id": "c_end", "name": "present_directive", "arguments": arguments}
        ]}

    fake_llm.set_response("smart", lambda messages: _present({
        "narrative_directive": "### 规则裁决\n- 进入档案室",
        "scene_state": state1,
    }))
    director = Director(storage, llm=fake_llm.call)
    d1 = await director.run_turn(world_id, "进入档案室")
    assert storage.get_scene_state(world_id) == state1
    turn1 = storage.get_turn(world_id, d1.turn_num)
    assert turn1["context_data"]["prev_scene_state"] == {}

    fake_llm.set_response("smart", lambda messages: _present({
        "narrative_directive": "### 规则裁决\n- 转入地下室",
        "scene_state": {"location": "地下室"},
    }))
    d2 = await director.run_turn(world_id, "走向地下室")
    merged = {"time": "夜", "location": "地下室", "present": "玛丽"}
    assert storage.get_scene_state(world_id) == merged
    turn2 = storage.get_turn(world_id, d2.turn_num)
    assert turn2["context_data"]["prev_scene_state"] == state1

    storage.undo_turn(world_id, d2.turn_num)
    assert storage.get_scene_state(world_id) == state1
    storage.undo_turn(world_id, d1.turn_num)
    assert storage.get_scene_state(world_id) == {}
