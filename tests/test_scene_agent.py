# -*- coding: utf-8 -*-
"""
@File     :   test_scene_agent.py
@Desc     :   场景服务与场景匹配测试：同名分级匹配（含歧义）、首次建档与全文兜底、
             重返核验现状维持零 LLM / 状态突变增量修订且保留解锁记录、空产出拒绝落库、单步快查
@Note     :   契约见 docs/Archivist设计.md 第八（key 与消歧）、十（clue_id 保留合并）、
             十二（重返核验协议）节；全程 FakeLLM + 真实 Storage（tmp 库），零网络
"""

from __future__ import annotations

import json

import pytest

from src.agent.scene import merge_clues, orchestrate_scene, quick_lookup
from src.core.exceptions import SceneError
from src.llm.fake import FakeLLM
from src.tools.scene import match_scene, normalize_scene_name

TIER = "smart"
SCENE_KEY = "scene_0001"
SKIPPED = "北极考察站"


def _note(
    scene_key: str = SCENE_KEY,
    scene_name: str = "玛丽家",
    *,
    clues=None,
    revealed=None,
    snapshot: str = "双层木构旧宅，窗帘紧闭",
    base_note: str = "# 场景手记：玛丽家\n### 1. 场景风貌与公开陈设\n- 环境基调：阴冷潮湿",
) -> dict:
    return {
        "scene_key": scene_key,
        "scene_name": scene_name,
        "base_note": base_note,
        "clues": clues or [],
        "revealed_clues": revealed or [],
        "arrival_snapshot": snapshot,
        "updated_at_turn": 1,
    }


def _build_payload(**overrides) -> str:
    payload = {
        "scene_name": "玛丽家",
        "arrival_snapshot": "建筑位于林缘尽头，外墙木板受潮发黑，窗帘紧闭",
        "base_note": "# 场景手记：玛丽家\n### 1. 场景风貌与公开陈设\n- 环境基调：阴冷潮湿",
        "clues": [
            {"id": "clue_closet_blood", "gate": "搜查衣柜内部 OR 侦查普通成功", "truth": "衣柜里藏着血衣"}
        ],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


def _precheck_payload(**overrides) -> str:
    payload = {
        "needs_update": True,
        "reason": "玛丽已死在卧室，屋内被翻动",
        "arrival_snapshot": "原本紧闭的大门竟虚掩着一条缝，屋内没有任何声响",
        "base_note": "# 场景手记：玛丽家\n### 1. 场景风貌与公开陈设\n- 玛丽倒在卧室血泊中，空气中有铁锈味",
        "clues": [
            {"id": "clue_closet_blood", "gate": "搜查衣柜内部", "truth": "衣柜里藏着血衣"},
            {"id": "clue_cigarette", "gate": "侦查卧室地板", "truth": "凶手遗留的烟头"},
        ],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


def _two_section_module(modules_dir) -> None:
    """把测试模组的划界缓存改成两节，让"结构化核验"路径可被单测覆盖。

    单节 = 全文兑底，会命中"无章节结构直接判现状维持"的短路分支，
    而二值判定与增量修订必须靠多节模组才能测到。
    """
    import json

    from src.retrieval import clear_cache

    cache = modules_dir / ".cache" / "test_module.docx.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["sections"] = [
        {"title": "测试模组", "start_anchor": "测试模组"},
        {"title": "正文", "start_anchor": "正文内容"},
    ]
    cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    clear_cache()


# ====================================================================
# 场景名匹配（纯逻辑）
# ====================================================================


def test_normalize_scene_name_strips_particles_and_space():
    assert normalize_scene_name(" 玛丽 的 家 ") == "玛丽家"
    assert normalize_scene_name("老宅 之 二楼书房") == "老宅二楼书房"
    assert normalize_scene_name("MARY House") == "maryhouse"


def test_match_scene_exact_then_normalized():
    existing = [_note(), _note(scene_key="scene_0002", scene_name="老宅二楼书房")]
    assert match_scene(existing, "玛丽家").scene_key == SCENE_KEY
    assert match_scene(existing, "玛丽 的 家").scene_key == SCENE_KEY
    assert match_scene(existing, "老宅二楼书房").scene_key == "scene_0002"


def test_match_scene_no_candidate_returns_empty():
    match = match_scene([_note()], SKIPPED)
    assert match.scene_key == ""
    assert match.ambiguous is False


def test_match_scene_ambiguous_returns_candidates():
    """宽松规则命中多个候选时返回歧义镜像，绝不静默选一个（设计稿第八节）。"""
    existing = [
        _note(scene_key="scene_0001", scene_name="玛丽家"),
        _note(scene_key="scene_0002", scene_name="玛丽小屋"),
    ]
    match = match_scene(existing, "玛丽")
    assert match.scene_key == ""
    assert match.ambiguous is True
    assert set(match.candidates) == {"玛丽家", "玛丽小屋"}


def test_match_scene_token_overlap_fallback():
    """子串不命中但词面重叠时由词重叠兜底（复用 retrieval.tokenizer，不新写检索）。"""
    existing = [_note(scene_key="scene_0007", scene_name="老宅二楼书房")]
    match = match_scene(existing, "老宅 书房")
    assert match.scene_key == "scene_0007"
    assert match.ambiguous is False


# ====================================================================
# clue_id 保留合并（设计稿第十节）
# ====================================================================


def test_merge_clues_keeps_existing_ids():
    old = [{"id": "clue_a", "gate": "门禁A", "truth": "真相A", "retired": False}]
    merged = merge_clues(old, [{"id": "clue_b", "gate": "门禁B", "truth": "真相B"}])
    assert [c["id"] for c in merged] == ["clue_a", "clue_b"]
    assert merged[0]["gate"] == "门禁A"
    assert merged[1]["retired"] is False  # 缺省补 retired


def test_merge_clues_updates_fields_and_retires_explicitly():
    old = [{"id": "clue_a", "gate": "旧门禁", "truth": "旧真相", "retired": False}]
    merged = merge_clues(
        old, [{"id": "clue_a", "gate": "新门禁", "truth": "", "retired": True}]
    )
    assert merged[0]["gate"] == "新门禁"
    assert merged[0]["truth"] == "旧真相"  # 空值不清空既有真相
    assert merged[0]["retired"] is True


def test_merge_clues_missing_ids_are_kept():
    old = [{"id": "clue_a"}, {"id": "clue_b"}]
    merged = merge_clues(old, [])
    assert [c["id"] for c in merged] == ["clue_a", "clue_b"]


# ====================================================================
# 首次建档
# ====================================================================


async def test_orchestrate_scene_creates_note_and_switches_pointer(storage, world_id):
    fake = FakeLLM(responses={TIER: _build_payload(scene_name="测试模组")})
    result = await orchestrate_scene(
        storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx", turn_num=7
    )
    assert result.created is True
    assert result.needs_update is False
    assert result.scene_key == "scene_0001"
    assert result.arrival_snapshot.startswith("建筑位于林缘尽头")
    assert storage.get_active_scene_key(world_id) == "scene_0001"

    note = storage.get_scene_note(world_id, "scene_0001")
    assert note["scene_name"] == "测试模组"
    assert note["base_note"].startswith("# 场景手记：玛丽家")
    assert note["clues"][0]["id"] == "clue_closet_blood"
    assert note["clues"][0]["retired"] is False
    assert note["revealed_clues"] == []
    assert note["updated_at_turn"] == 7
    assert len(fake.calls) == 1


async def test_orchestrate_scene_allocates_next_key(storage, world_id):
    """已有 scene_0001 时新建档取 scene_0002（key 由程序递增、与场景名无关）。"""
    storage.upsert_scene_note(world_id, "scene_0001", scene_name="玛丽家")
    fake = FakeLLM(responses={TIER: _build_payload(scene_name="测试模组")})
    result = await orchestrate_scene(
        storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx"
    )
    assert result.scene_key == "scene_0002"
    assert len(storage.list_scene_notes(world_id)) == 2


async def test_orchestrate_scene_empty_output_rejected(storage, world_id):
    fake = FakeLLM(responses={TIER: _build_payload(scene_name="测试模组", base_note="")})
    with pytest.raises(SceneError):
        await orchestrate_scene(
            storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx"
        )
    assert storage.list_scene_notes(world_id) == []  # 不落库
    assert storage.get_active_scene_key(world_id) == ""  # 不切指针


async def test_orchestrate_scene_invalid_json_rejected(storage, world_id):
    fake = FakeLLM(responses={TIER: "这不是 JSON，只是一段废话。"})
    with pytest.raises(SceneError):
        await orchestrate_scene(
            storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx"
        )
    assert storage.list_scene_notes(world_id) == []


async def test_orchestrate_scene_ambiguous_target_rejected(storage, world_id):
    storage.upsert_scene_note(world_id, "scene_0001", scene_name="玛丽家")
    storage.upsert_scene_note(world_id, "scene_0002", scene_name="玛丽小屋")
    fake = FakeLLM(responses={TIER: _build_payload(scene_name="测试模组")})
    with pytest.raises(SceneError) as err:
        await orchestrate_scene(
            storage, fake.call, TIER, world_id, "玛丽", module_name="test_module.docx"
        )
    assert "歧义" in str(err.value)
    assert len(storage.list_scene_notes(world_id)) == 2  # 不新增行
    assert storage.get_active_scene_key(world_id) == ""


async def test_orchestrate_scene_retrieval_empty_rejected(storage, world_id):
    """模组检索为空（模组无该场景的任何文字）时不建档，明确报空。"""
    fake = FakeLLM(responses={TIER: _build_payload()})
    with pytest.raises(SceneError):
        await orchestrate_scene(
            storage, fake.call, TIER, world_id, SKIPPED, module_name="test_module.docx"
        )
    assert storage.list_scene_notes(world_id) == []


async def test_retrieve_requires_scene_name_in_text(storage, world_id):
    """定向检索必须校验命中片段确实提到该场景——否则拿无关段落建手记等于让模型写脑补稿。"""
    from src.agent.scene import _retrieve

    hit = await _retrieve(world_id, "test_module.docx", "测试模组 场景 描写", top_k=3)
    assert hit  # 同一查询本身能命中测试模组
    filtered = await _retrieve(
        world_id, "test_module.docx", "测试模组 场景 描写", top_k=3, require_name="玛丽家"
    )
    assert filtered == ""  # 命中片段没提「玛丽家」→ 不算该场景的证据


async def test_build_rejects_name_absent_from_section(storage, world_id):
    """只有泛词重叠、场景名根本没出现在片段里时，建档必须拒绝。"""
    fake = FakeLLM(responses={TIER: _build_payload()})
    with pytest.raises(SceneError):
        await orchestrate_scene(
            storage, fake.call, TIER, world_id, "测试模组的书", module_name="test_module.docx"
        )
    assert storage.list_scene_notes(world_id) == []


# ====================================================================
# 重返核验
# ====================================================================


async def test_revisit_status_quo_is_zero_llm(storage, world_id):
    """模组里没有该场景的变故锚点（定向检索为空）→ 零 LLM 复用旧手记与旧快照。"""
    storage.upsert_scene_note(
        world_id, SCENE_KEY, scene_name="玛丽家", base_note="旧底稿",
        arrival_snapshot="双层木构旧宅，窗帘紧闭", clues=[],
    )
    fake = FakeLLM(responses={TIER: _build_payload()})
    result = await orchestrate_scene(
        storage, fake.call, TIER, world_id, "玛丽家", module_name="test_module.docx"
    )
    assert result.needs_update is False
    assert result.created is False
    assert result.scene_key == SCENE_KEY
    assert result.arrival_snapshot == "双层木构旧宅，窗帘紧闭"  # 逐字复用
    assert fake.calls == []  # 零 LLM 快路径
    assert storage.get_active_scene_key(world_id) == SCENE_KEY


async def test_revisit_unscoped_module_is_zero_llm_status_quo(storage, world_id):
    """模组无章节结构（划界 <=1 节＝全文兑底）时：锚点没有场景作用域，直接判现状维持。

    闸门实测根因——全文兑底模组上"变故锚点"退化为一整篇原文，
    模型被问到"该场景有无变故"时满篇都是变故，误报率高达 ~27%，
    故此处不做猜测（代价是把漏报风险转给"有章节结构才核验"）。
    """
    storage.upsert_scene_note(
        world_id, SCENE_KEY, scene_name="测试模组", base_note="旧底稿",
        arrival_snapshot="旧的入口快照", clues=[],
    )
    fake = FakeLLM(responses={TIER: _precheck_payload()})  # 若被调用则必判 true
    result = await orchestrate_scene(
        storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx"
    )
    assert result.needs_update is False
    assert result.arrival_snapshot == "旧的入口快照"
    assert fake.calls == []  # 零 LLM
    assert storage.get_active_scene_key(world_id) == SCENE_KEY


def test_precheck_prompt_is_strict_about_branches():
    """提示词必须明写"只有分支条款才算 true"——过宽的门槛是误报 2/10 的直接成因。"""
    from src.core.prompts import get_prompt

    text = get_prompt("scene.precheck")
    assert "分支" in text
    assert "needs_update 必须为 false" in text or "必须为 false" in text


async def test_revisit_mutation_revises_and_keeps_revealed(storage, world_id, _tmp_modules):
    """模组命中变故锚点 → 判定状态突变：增量修订底稿、追加线索，解锁记录严格保留。"""
    _two_section_module(_tmp_modules)
    storage.upsert_scene_note(
        world_id, SCENE_KEY, scene_name="测试模组", base_note="旧底稿",
        arrival_snapshot="旧的入口快照",
        clues=[{"id": "clue_closet_blood", "gate": "搜查衣柜内部", "truth": "血衣", "retired": False}],
        revealed_clues=["clue_closet_blood"],
    )
    fake = FakeLLM(responses={TIER: _precheck_payload()})
    result = await orchestrate_scene(
        storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx"
    )
    assert result.needs_update is True
    assert result.arrival_snapshot.startswith("原本紧闭的大门")
    assert len(fake.calls) == 1

    note = storage.get_scene_note(world_id, SCENE_KEY)
    assert note["base_note"].startswith("# 场景手记：玛丽家\n### 1. 场景风貌与公开陈设\n- 玛丽倒在")
    assert [c["id"] for c in note["clues"]] == ["clue_closet_blood", "clue_cigarette"]
    assert note["revealed_clues"] == ["clue_closet_blood"]  # 解锁记录零丢失
    assert storage.get_active_scene_key(world_id) == SCENE_KEY


async def test_revisit_mutation_without_revision_rejected(storage, world_id, _tmp_modules):
    """判定需更新但未产出修订底稿 → 拒绝落库（不留半截手记）。"""
    _two_section_module(_tmp_modules)
    storage.upsert_scene_note(
        world_id, SCENE_KEY, scene_name="测试模组", base_note="旧底稿",
        arrival_snapshot="旧的入口快照",
    )
    fake = FakeLLM(responses={TIER: _precheck_payload(base_note="", arrival_snapshot="")})
    with pytest.raises(SceneError):
        await orchestrate_scene(
            storage, fake.call, TIER, world_id, "测试模组", module_name="test_module.docx"
        )
    assert storage.get_scene_note(world_id, SCENE_KEY)["base_note"] == "旧底稿"


# ====================================================================
# 单步快查（无工具闭环）
# ====================================================================


async def test_quick_lookup_returns_fact(storage, world_id):
    fake = FakeLLM(responses={TIER: "署名是约翰·迪伊，1577 年发表于伦敦。"})
    fact = await quick_lookup(
        storage, fake.call, TIER, world_id, "测试模组 古籍署名", module_name="test_module.docx"
    )
    assert "约翰·迪伊" in fact
    assert len(fake.calls) == 1


async def test_quick_lookup_reports_empty(storage, world_id):
    fake = FakeLLM(responses={TIER: "不该被调用"})
    with pytest.raises(SceneError):
        await quick_lookup(
            storage, fake.call, TIER, world_id, "北极冰盖远古真菌孢子", module_name="test_module.docx"
        )
    assert fake.calls == []  # 检索与记忆皆空：明确报空，不白付一次调用
