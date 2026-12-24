# -*- coding: utf-8 -*-
"""
@File     :   skill_loader.py
@Desc     :   本地 CoC 7th 规则技能包加载器：自动扫描 skills 目录读取顶部元数据并只读缓存
@Note     :   纯本地零网络；不硬编码任何规则卡文件名，新增或替换卡片只需放入目录；
             所有读取走白名单校验（仅允许目录扫描登记过的 id 且校验解析路径仍在目录内），
             拦截 ../ 等路径穿越；list_rule_skills 返回有序元数据，read_rule_skill 读全文
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 规则卡目录：与规则内核同包，随版本受控
SKILLS_DIR: Path = Path(__file__).resolve().parent / "skills"

# 合法 id 形态（防路径穿越的第一道闸）
_ID_PATTERN = re.compile(r"^[a-z0-9_]+$")

# 只读缓存：(目录签名, 已解析技能列表)
_CACHE: Optional[Tuple[tuple, List[Dict[str, Any]]]] = None


# ====================================================================
# 目录扫描与元数据解析
# ====================================================================


def _dir_signature() -> tuple:
    """目录签名：路径 + 各 Markdown 文件名/修改时间/大小，变化即失效重扫。"""
    base = SKILLS_DIR
    try:
        resolved = str(base.resolve())
    except OSError:
        resolved = str(base)
    entries: List[tuple] = []
    if base.is_dir():
        for path in sorted(base.glob("*.md")):
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((path.name, stat.st_mtime_ns, stat.st_size))
    return (resolved, tuple(entries))


def _parse_front_matter(text: str) -> Tuple[Dict[str, str], str]:
    """解析顶部 --- 包围的 key: value 元数据，返回 (元数据, 正文)。

    缺少围栏、首行非 --- 或围栏未闭合一律返回空元数据与原文（扫描侧按非法跳过）。
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = -1
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end < 0:
        return {}, text
    meta: Dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            meta[key] = value.strip().strip('"').strip("'")
    body = "\n".join(lines[end + 1 :]).strip()
    return meta, body


def _scan_skills() -> List[Dict[str, Any]]:
    """扫描技能目录，解析并校验全部合法规则卡，按 order 与文件名稳定排序。"""
    if not SKILLS_DIR.is_dir():
        return []
    scanned: List[Dict[str, Any]] = []
    seen: set = set()
    for path in sorted(SKILLS_DIR.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = _parse_front_matter(text)
        skill_id = str(meta.get("id") or "").strip()
        title = str(meta.get("title") or "").strip()
        when = str(meta.get("when") or "").strip()
        if not skill_id or not title or not when or not body:
            continue
        if not _ID_PATTERN.match(skill_id) or skill_id in seen:
            continue
        try:
            order = int(str(meta.get("order") or "9999"))
        except ValueError:
            order = 9999
        seen.add(skill_id)
        scanned.append(
            {
                "id": skill_id,
                "title": title,
                "when": when,
                "content": body,
                "order": order,
                "_filename": path.name,
            }
        )
    scanned.sort(key=lambda item: (item["order"], item["_filename"]))
    return scanned


def _load_skills() -> List[Dict[str, Any]]:
    """读取已扫描技能列表；目录签名未变时直接返回只读缓存。"""
    global _CACHE
    signature = _dir_signature()
    if _CACHE is not None and _CACHE[0] == signature:
        return _CACHE[1]
    skills = _scan_skills()
    _CACHE = (signature, skills)
    return skills


# ====================================================================
# 公共 API
# ====================================================================


def list_rule_skills() -> List[Dict[str, str]]:
    """返回有序规则技能元数据列表：[{"id", "title", "when"}]（不含正文）。"""
    return [
        {"id": skill["id"], "title": skill["title"], "when": skill["when"]}
        for skill in _load_skills()
    ]


def render_rule_skills_catalog() -> str:
    """渲染极简规则目录（每张卡一行），用于注入 L1 系统提示词。"""
    lines = [
        f"- [{skill['id']}] {skill['title']}｜{skill['when']}"
        for skill in list_rule_skills()
    ]
    return "\n".join(lines)


def read_rule_skill(skill_id: str) -> Optional[Dict[str, str]]:
    """按白名单 ID 读取规则卡全文；非法、越界或不存在一律返回 None。"""
    key = str(skill_id or "").strip()
    if not key or not _ID_PATTERN.match(key):
        return None
    base = SKILLS_DIR.resolve()
    for skill in _load_skills():
        if skill["id"] != key:
            continue
        # 状态：白名单命中后再核验文件路径，双保险拦截穿越与符号链接越界
        try:
            target = (SKILLS_DIR / str(skill["_filename"])).resolve()
        except OSError:
            return None
        if target.parent != base or not target.is_file():
            return None
        return {
            "id": skill["id"],
            "title": skill["title"],
            "when": skill["when"],
            "content": skill["content"],
        }
    return None
