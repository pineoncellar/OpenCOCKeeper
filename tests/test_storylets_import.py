# -*- coding: utf-8 -*-
"""
@File     :   test_storylets_import.py
@Desc     :   步骤 2 测试：Storylet 模板归一化、模组导入落盘与缓存、零异常读取，
              以及开局克隆到世界池与开场失败回滚清理
@Note     :   全程使用 conftest 的临时模组目录与独立 SQLite 库，不触碰真实数据目录
"""

from __future__ import annotations

import json

import pytest
import yaml

from src.agent.module_importer import (
    _normalize_storylets,
    get_module_storylets,
    import_module,
)
from src.agent.opening import run_opening_narration
from src.core.config import PROJECT_ROOT
from src.core.exceptions import OpeningError
from src.core.prompts import get_prompt
from src.memory.fake import FakeMemory

TEST_MODULE = "test_module.docx"
SAMPLE_BLUEPRINT = (
    "### 核心真相与人物底牌\n- 幕后真相：钟楼守夜人隐瞒了失踪案。\n"
    "### 幕后自然演进计划\n- 若无人干预，仪式将在第三夜完成。\n"
    "### 弹性戏剧节点与线索指引\n- 可通过账簿或守夜人醉话接近真相。"
)
SAMPLE_STORYLETS = [
    {
        "id": "s_tower_rumor",
        "scope": "镇上与警局",
        "title": "钟楼传闻",
        "when": "玩家向酒馆常客打听钟楼异响",
        "content": "常客压低声音说守夜人每夜都独自登上钟楼。",
        "repeatable": True,
    },
    {
        "id": "s_ledger",
        "title": "潮湿账簿",
        "when": "玩家翻查事务所积压的旧账簿",
        "content": "账簿夹层里滑出一页记着失踪者姓名的收据。",
        "repeatable": False,
    },
]


def _respond(messages):
    """按提示词内容区分大纲与 Storylet 模板请求，供 FakeLLM 双阶段使用。"""
    content = messages[-1]["content"]
    if "Storylet 模板 JSON" in content:
        return "```json\n" + json.dumps(SAMPLE_STORYLETS, ensure_ascii=False) + "\n```"
    return SAMPLE_BLUEPRINT


def _opening_step(messages):
    """构造开场 Agent 的 FakeLLM 响应。"""
    if any(m["role"] == "tool" for m in messages):
        return {
            "text": None,
            "tool_calls": [
                {
                    "id": "c_open",
                    "name": "present_opening",
                    "arguments": {
                        "scene_tag": "阿诺兹堡 - 调查员事务所 - 雨后下午",
                        "opening_summary": "受托调查旧书失窃。",
                        "narrative_directive": "委托人递上一张潮湿的名片。",
                        "seeded_memories": ["失踪者一年前失去踪迹。"],
                        "scene_state": {
                            "time": "雨后下午",
                            "location": "调查员事务所",
                            "present": "费莉西蒂",
                        },
                    },
                }
            ],
        }
    return {
        "text": None,
        "tool_calls": [
            {"id": "c1", "name": "search_module", "arguments": {"query": "引言"}},
            {"id": "c2", "name": "get_pc_background", "arguments": {}},
        ],
    }


def _seed_pc(storage, world_id):
    storage.create_entity(world_id, "pc_01", "PC", "费莉西蒂", occupation="私家侦探")


# ====================================================================
# 配置与提示词
# ====================================================================


def test_storylets_config_and_prompts_present():
    template = yaml.safe_load(
        (PROJECT_ROOT / "template" / "config.yaml.template").read_text(
            encoding="utf-8"
        )
    )
    storylets = template["context"]["storylets"]
    assert "router_tier" not in storylets
    assert "router_temperature" not in storylets
    assert storylets["catalog_inline_threshold"] == 35
    assert storylets["max_add_per_maintain"] == 2
    assert storylets["settle_tier"] == "fast"
    assert storylets["settle_temperature"] == 0.2
    assert storylets["maintain_tier"] == "standard"
    assert storylets["maintain_temperature"] == 0.3
    assert storylets["max_active"] == 50
    assert storylets["max_content_chars"] == 500
    assert storylets["settle_wait_timeout"] == 1.5
    assert storylets["maintain_min_turns"] == 3
    assert template["memory"]["solidify_min_interval"] == 1800

    system = get_prompt("module_importer.storylets_system")
    user = get_prompt("module_importer.storylets_user")
    assert "100~300" in system and "15~35" in system
    assert "JSON" in system and "repeatable" in system
    assert "scope" in system and "全局故事大纲" in system
    assert "地点情境卡" in system
    assert "{module_name}" in user and "{blueprint}" in user and "{content}" in user


# ====================================================================
# 归一化纯函数
# ====================================================================


def test_normalize_storylets_filters_dedupes_and_coerces():
    raw = "```json\n" + json.dumps(
        [
            SAMPLE_STORYLETS[0],
            {**SAMPLE_STORYLETS[0], "content": "重复 id 应被丢弃"},
            {"id": "s_empty_when", "when": "  ", "content": "x"},
            {"id": "s_no_content", "when": "触发", "content": ""},
            {"id": "s_str_bool", "when": "触发", "content": "正文", "repeatable": "false"},
            "not-a-dict",
        ],
        ensure_ascii=False,
    ) + "\n```"
    rows = _normalize_storylets(raw)
    assert [r["id"] for r in rows] == ["s_tower_rumor", "s_str_bool"]
    assert rows[0]["repeatable"] is True
    assert rows[0]["scope"] == "镇上与警局"
    assert rows[1]["repeatable"] is False
    assert rows[1]["scope"] == "全局"
    assert _normalize_storylets("不是 JSON") == []
    assert _normalize_storylets(None) == []


def test_normalize_storylets_scope_cleaning_and_old_blueprint_default():
    """scope 清洗：首尾空白剥离、空白回落全局、旧蓝图缺键自动补全局。"""
    rows = _normalize_storylets(
        [
            {"id": "s_a", "scope": "  玛丽家  ", "when": "登门", "content": "正文"},
            {"id": "s_b", "scope": "   ", "when": "路过", "content": "正文"},
            {"id": "s_c", "when": "听说", "content": "正文"},
        ]
    )
    by_id = {row["id"]: row for row in rows}
    assert by_id["s_a"]["scope"] == "玛丽家"
    assert by_id["s_b"]["scope"] == "全局"
    assert by_id["s_c"]["scope"] == "全局"


# ====================================================================
# 导入落盘、缓存与只读查询
# ====================================================================


async def test_import_module_extracts_and_persists_storylets(
    _tmp_modules, fake_llm
):
    fake_llm.set_response("smart", _respond)
    result = await import_module(TEST_MODULE, llm=fake_llm.call)

    assert result.macro_blueprint == SAMPLE_BLUEPRINT
    assert [s["id"] for s in result.storylets] == ["s_tower_rumor", "s_ledger"]
    assert result.storylets[0]["when"].startswith("玩家向酒馆常客")
    assert result.storylets[0]["scope"] == "镇上与警局"
    assert result.storylets[1]["scope"] == "全局"
    archive = _tmp_modules / ".blueprints" / f"{TEST_MODULE}.json"
    payload = json.loads(archive.read_text(encoding="utf-8"))
    assert payload["storylets"] == result.storylets
    assert get_module_storylets(TEST_MODULE) == result.storylets


async def test_import_module_degrades_when_storylet_reply_not_json(
    _tmp_modules, fake_llm
):
    fake_llm.set_response("smart", SAMPLE_BLUEPRINT)
    result = await import_module(TEST_MODULE, llm=fake_llm.call)
    assert result.macro_blueprint == SAMPLE_BLUEPRINT
    assert result.storylets == []
    payload = json.loads(
        (_tmp_modules / ".blueprints" / f"{TEST_MODULE}.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["storylets"] == []


async def test_import_cache_reuses_storylets_without_llm(
    _tmp_modules, fake_llm
):
    fake_llm.set_response("smart", _respond)
    first = await import_module(TEST_MODULE, llm=fake_llm.call)
    assert first.regenerated is True

    fake_llm.reset()
    cached = await import_module(TEST_MODULE, regenerate=False, llm=fake_llm.call)
    assert cached.regenerated is False
    assert cached.storylets == first.storylets
    assert fake_llm.calls == []


async def test_import_long_module_uses_condensed_summary_for_storylets(
    _tmp_modules, fake_llm
):
    """超长模组分块后，Storylet 提炼收到浓缩汇总文本而非未截断全文。"""
    from docx import Document

    long_text = "原始正文独有标记" * 4000
    doc = Document()
    for start in range(0, len(long_text), 8000):
        doc.add_paragraph(long_text[start : start + 8000])
    doc.save(_tmp_modules / TEST_MODULE)

    chunk_summaries = []

    def respond(messages):
        system = messages[0]["content"]
        user = messages[-1]["content"]
        if "动态切片（Storylets）模板提炼官" in system:
            return json.dumps(SAMPLE_STORYLETS, ensure_ascii=False)
        if "分块内容：" in user:
            chunk_summaries.append(user)
            return f"分块浓缩摘要-{len(chunk_summaries)}"
        return SAMPLE_BLUEPRINT

    fake_llm.set_response("smart", respond)
    result = await import_module(TEST_MODULE, llm=fake_llm.call)
    assert len(chunk_summaries) == 3
    assert result.macro_blueprint == SAMPLE_BLUEPRINT
    assert [s["id"] for s in result.storylets] == ["s_tower_rumor", "s_ledger"]
    storylet_calls = [
        call
        for call in fake_llm.calls
        if "动态切片（Storylets）模板提炼官" in call["messages"][0]["content"]
    ]
    assert len(storylet_calls) == 1
    prompt = storylet_calls[0]["messages"][-1]["content"]
    assert "分块浓缩摘要-1" in prompt
    assert "分块浓缩摘要-2" in prompt
    assert "分块浓缩摘要-3" in prompt
    assert "原始正文独有标记" not in prompt


def test_get_module_storylets_old_and_broken_blueprints(_tmp_modules):
    assert get_module_storylets("") == []
    assert get_module_storylets("../evil.docx") == []
    assert get_module_storylets("missing.docx") == []

    bp_dir = _tmp_modules / ".blueprints"
    bp_dir.mkdir(parents=True)
    old_archive = bp_dir / f"{TEST_MODULE}.json"
    old_archive.write_text(
        json.dumps(
            {"module_name": TEST_MODULE, "macro_blueprint": SAMPLE_BLUEPRINT},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert get_module_storylets(TEST_MODULE) == []

    old_archive.write_text("{broken json", encoding="utf-8")
    assert get_module_storylets(TEST_MODULE) == []

    old_archive.write_text(
        json.dumps(
            {
                "module_name": TEST_MODULE,
                "macro_blueprint": SAMPLE_BLUEPRINT,
                "storylets": [
                    {
                        "id": "s_old",
                        "title": "旧蓝图切片",
                        "when": "玩家翻看旧档案",
                        "content": "旧蓝图没有 scope 字段。",
                        "repeatable": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    legacy = get_module_storylets(TEST_MODULE)
    assert len(legacy) == 1
    assert legacy[0]["scope"] == "全局"


# ====================================================================
# 开局克隆与失败回滚
# ====================================================================


async def test_opening_seeds_storylets(storage, world_id, _tmp_modules, fake_llm):
    _seed_pc(storage, world_id)
    fake_llm.set_response("smart", _respond)
    await import_module(TEST_MODULE, llm=fake_llm.call)
    fake_llm.set_response("smart", _opening_step)
    fake_llm.set_response(
        "standard",
        "【阿诺兹堡 - 调查员事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门。",
    )

    opened = await run_opening_narration(
        storage, world_id, memory=FakeMemory(storage=storage), llm=fake_llm.call
    )
    assert opened.narration
    storylets = storage.list_storylets(world_id)
    assert [s["id"] for s in storylets] == ["s_ledger", "s_tower_rumor"]
    assert all(s["source"] == "module" and s["status"] == "active" for s in storylets)


async def test_opening_failure_rolls_back_seeded_storylets(
    storage, _tmp_modules, fake_llm
):
    failing_world = "world_900_opening_fail"
    storage.ensure_world(failing_world, module_name=TEST_MODULE)
    _seed_pc(storage, failing_world)
    fake_llm.set_response("smart", _respond)
    await import_module(TEST_MODULE, llm=fake_llm.call)
    fake_llm.set_response("smart", _opening_step)
    fake_llm.set_response(
        "standard",
        "【阿诺兹堡 - 调查员事务所 - 雨后下午】\n雨后的清晨，委托人叩响了事务所的门。",
    )

    memory = FakeMemory(storage=storage)

    async def _broken_seed(*args, **kwargs):
        raise RuntimeError("seed 崩溃")

    memory.seed_events = _broken_seed
    with pytest.raises(OpeningError):
        await run_opening_narration(
            storage, failing_world, memory=memory, llm=fake_llm.call
        )
    assert storage.get_turn(failing_world, 0) is None
    assert storage.list_storylets(failing_world) == []
