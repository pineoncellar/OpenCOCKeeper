# -*- coding: utf-8 -*-
"""
@File     :   scene.py
@Desc     :   场景名规范化与已建档场景的分级匹配纯逻辑（零 LLM 零 IO）
@Note     :   契约见 docs/Archivist设计.md 第八节——scene_key 由程序生成且永久稳定，
             改名只改 scene_name；复用判定顺序：精确 → 规范化相等 → 双向包含 → 词重叠兜底；
             歧义不静默合并：同层多候选一律返回 ambiguous + candidates，交由主 Agent 重新指定
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from ..retrieval.bm25 import BM25
from ..retrieval.tokenizer import norm, tokenize

# 词重叠兜底时，次名分值达到首名的该比例即视为"分值接近"→ 判歧义
_AMBIGUOUS_RATIO = 0.8


@dataclass(frozen=True)
class SceneMatch:
    """场景匹配结果：命中给 scene_key，歧义给 candidates（两者互斥）。"""

    scene_key: str = ""
    scene_name: str = ""
    ambiguous: bool = False
    candidates: List[str] = field(default_factory=list)


def normalize_scene_name(name: str) -> str:
    """场景名规范化：去全部空白、统一小写、剔除「的 / 之」等虚词。"""
    text = norm(name or "")
    for ch in ("的", "之"):
        text = text.replace(ch, "")
    return text


def _as_match(note: dict) -> SceneMatch:
    return SceneMatch(
        scene_key=str(note.get("scene_key") or ""),
        scene_name=str(note.get("scene_name") or ""),
    )


def _as_ambiguous(notes: List[dict]) -> SceneMatch:
    return SceneMatch(
        ambiguous=True,
        candidates=[str(n.get("scene_name") or n.get("scene_key") or "") for n in notes],
    )


def _named(existing: List[dict]) -> List[tuple]:
    """预计算 (note, 规范化名)，避免每级判定重复规范化。"""
    return [(n, normalize_scene_name(str(n.get("scene_name") or ""))) for n in existing]


def match_scene(existing: List[dict], target: str) -> SceneMatch:
    """在已建档场景里定位 target：未命中返回空 SceneMatch，歧义返回 ambiguous + candidates。"""
    target_raw = (target or "").strip()
    if not target_raw or not existing:
        return SceneMatch()
    named = _named(existing)

    # 第一级：精确 scene_name
    exact = [n for n, _ in named if str(n.get("scene_name") or "") == target_raw]
    if len(exact) == 1:
        return _as_match(exact[0])
    if len(exact) > 1:
        return _as_ambiguous(exact)

    # 第二级：规范化相等
    key = normalize_scene_name(target_raw)
    if not key:
        return SceneMatch()
    normalized = [n for n, name in named if name == key]
    if len(normalized) == 1:
        return _as_match(normalized[0])
    if len(normalized) > 1:
        return _as_ambiguous(normalized)

    # 第三级：双向包含（宽松匹配；命中多个候选即歧义，绝不静默选一个）
    contains = [n for n, name in named if name and (key in name or name in key)]
    if len(contains) == 1:
        return _as_match(contains[0])
    if len(contains) > 1:
        return _as_ambiguous(contains)

    # 第四级：词重叠兜底（复用 retrieval.tokenizer + BM25，不新写检索）
    scorer = BM25()
    scorer.build([tokenize(str(n.get("scene_name") or "")) for n in existing])
    q_tokens = tokenize(target_raw)
    scored = [
        (scorer.score(q_tokens, i), n) for i, n in enumerate(existing)
    ]
    scored = [(s, n) for s, n in scored if s > 0]
    if not scored:
        return SceneMatch()
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) > 1 and scored[1][0] >= scored[0][0] * _AMBIGUOUS_RATIO:
        # 状态：首两名分值接近（如「约翰家」与「约翰家宅」）→ 交回主 Agent 重新指定
        return _as_ambiguous([n for _, n in scored])
    return _as_match(scored[0][1])
