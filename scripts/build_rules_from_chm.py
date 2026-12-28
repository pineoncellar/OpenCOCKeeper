# -*- coding: utf-8 -*-
"""
@File     :   build_rules_from_chm.py
@Desc     :   CHM 离线预处理：读取 COC7th 守秘人规则书 htm/html 页面，清洗为干货 Markdown 存入 data/rules
@Note     :   依赖 beautifulsoup4 + html2text（纯离线脚本，不走 LLM/存储链路）；
             两种模式：keeper 聚合核心规则章为平铺大 .md（适配 rules.py 的 glob("*.md")），
             flat 按文件逐个转换（HTML 标题 h1-># / h2->##），图片与无用超链接一律剥离；
             源目录默认守秘人规则书，输出目录默认 data/rules，均可由命令行覆盖
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import List, Tuple

from bs4 import BeautifulSoup
import html2text

# 源目录与输出目录（可在命令行覆盖）  # 状态：路径缺省
DEFAULT_SRC = Path(r"E:\coc\ai\rule\COC7thChm\守秘人规则书")
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data" / "rules"

# 整块丢弃的标签：head 及其元信息、脚本、样式、表单等一律不进入正文  # 状态：清洗白名单
_DROP_TAGS = ("head", "script", "style", "noscript", "iframe", "form", "input")

# 归并连续空行（html2text 偶发多空行，压成单个空段）  # 状态：后处理
_BLANK_RE = re.compile(r"\n{3,}")


### 读取与清洗 ###


def read_text_auto(path: Path) -> str:
    """按编码自动探测读取：先 utf-8（含 BOM），失败再退 gb18030，兜底容错替换。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def clean_body(html: str) -> str:
    """剥掉无用的 head/脚本/样式/图片/装饰性 hr，并删除首个标题前的横幅内容，返回 <body> 内部 HTML。

    先整块丢 head/脚本/样式，再删图片与 hr；最后找到第一个 h1~h6，
    其之前的内容（居中横幅、导航条等页面装饰）一并剥离，正文从页面标题开始。
    """
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()
    for img in soup.find_all("img"):
        img.decompose()
    for hr in soup.find_all("hr"):
        hr.decompose()
    body = soup.body or soup
    first_heading = body.find(["h1", "h2", "h3", "h4", "h5", "h6"])
    if first_heading is not None:
        # 判祖先须用 id() 身份：bs4 Tag.__eq__ 按内容递归比较，删横幅会改内容导致 in 集合失效误删整树
        ancestor_ids = {id(anc) for anc in first_heading.parents}
        for prev in list(first_heading.find_all_previous()):
            if id(prev) not in ancestor_ids:
                prev.decompose()
    return str(body)


def build_converter() -> html2text.HTML2Text:
    """构造页面级转换器：图片/超链接剥离、中文不折行、列表用 '-' 表达。"""
    h = html2text.HTML2Text()
    h.ignore_images = True    # 图片一律剥离
    h.ignore_links = True     # 无用超链接剥成纯文本，仅保留锚文本
    h.body_width = 0          # 不按宽度折行，避免中文换行错乱
    h.unicode_snob = True
    h.ul_item_mark = "-"
    return h


def html_to_markdown(html: str) -> str:
    """html2text 转换 + 后处理：去行尾空白、归并空行、去首尾空行。"""
    md = build_converter().handle(html)
    lines = [ln.rstrip() for ln in md.splitlines()]
    text = _BLANK_RE.sub("\n\n", "\n".join(lines)).strip()
    return text + "\n"


def convert_file(src: Path, rel: Path, out_dir: Path) -> Path | None:
    """单个页面：读源 -> 清洗 -> 转 MD -> 按相对路径写入 out_dir，空结果返回 None。"""
    out = out_dir / rel.with_suffix(".md")
    raw = read_text_auto(src)
    md = html_to_markdown(clean_body(raw))
    if not md.strip():
        print(f"  [SKIP] {rel} 转换后为空，跳过")
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    return out


### 守秘人规则书：核心章节聚合 ###

# 匹配 Markdown 标题行（1~6 级 #），聚合时统一下移一级  # 状态：标题层级
_MD_HEADING_RE = re.compile(r"^(#{1,6})(\s+)(.*)$", re.MULTILINE)

# 聚合后必须存在的 ## 级标题探针（缺失则整页无节可切）  # 状态：切片锚点
_H2_PROBE_RE = re.compile(r"^##\s+\S", re.MULTILINE)

# 单页正文最短有效长度，低于此值视为纯图页/空页  # 状态：阈值
_MIN_PAGE_CHARS = 20

# 守秘人规则书核心规则章 -> 输出文件：只取核心机制章，排除怪物图鉴/法术百科/装备物价表
# kind=dir 递归取目录下 .htm/.html（忽略 *.files 目录）；kind=files 精确取文件  # 状态：章节映射
# exclude 为相对 src_dir 的 posix 路径，用于剔除纯示例/大表与已并入他章的页面
KEEPER_CHAPTERS: dict[str, dict] = {
    "创建一位调查员.md": {
        "kind": "dir",
        "path": "创建调查员",
        "exclude": {
            "创建调查员/哈维_沃尔斯特简介.htm",
            "创建调查员/半值和五分之一值速查表.htm",
        },
    },
    "游戏系统.md": {"kind": "dir", "path": "游戏系统"},
    "技能.md": {"kind": "dir", "path": "技能"},
    "理智（SAN）.md": {"kind": "dir", "path": "理智"},
    "耐久、受伤与治疗.md": {
        "kind": "files",
        "paths": (
            "战斗/伤害和治疗.htm",
            "战斗/护甲.htm",
            "战斗/可选规则/毒剂.htm",
        ),
    },
    # 战斗章跳过已并入 耐久、受伤与治疗.md 的 3 个页面，避免同文重复入库
    "战斗.md": {
        "kind": "dir",
        "path": "战斗",
        "exclude": {
            "战斗/伤害和治疗.htm",
            "战斗/护甲.htm",
            "战斗/可选规则/毒剂.htm",
        },
    },
}


def _shift_headings(md: str, *, fallback_title: str) -> str:
    """把单页 Markdown 的标题层级整体下移一级（最高 6 级），缺 ## 时补一行 fallback 标题。

    聚合同一章多页时，页面原有 # 标题若不下移会与章标题 # 平级，
    split_markdown_sections 只会切出章标题一块；下移后每页标题成为 ##、页内小节成为 ###，
    切片仍按节精准切分。整页无任何 ## 时补一行 fallback_title 作为兜底锚点。
    """

    def _demote(m: re.Match) -> str:
        level = min(len(m.group(1)) + 1, 6)
        return f"{'#' * level}{m.group(2)}{m.group(3)}"

    shifted = _MD_HEADING_RE.sub(_demote, md)
    if not _H2_PROBE_RE.search(shifted):
        shifted = f"## {fallback_title}\n\n{shifted.lstrip()}"
    return shifted


def _collect_chapter_files(src_dir: Path, spec: dict) -> List[Path]:
    """按章节映射取出该章的源页面（按相对路径排序），忽略 *.files 附属目录。"""
    if spec["kind"] == "files":
        return [src_dir / rel for rel in spec["paths"] if (src_dir / rel).is_file()]
    base = src_dir / spec["path"]
    if not base.is_dir():
        return []
    exclude = set(spec.get("exclude", ()))
    pages = [
        p
        for p in base.rglob("*")
        if p.is_file()
        and p.suffix.lower() in (".htm", ".html")
        and not any(part.endswith(".files") for part in p.relative_to(src_dir).parts)
        and p.relative_to(src_dir).as_posix() not in exclude
    ]
    return sorted(pages, key=lambda p: p.relative_to(src_dir).as_posix())


def build_keeper_rules(
    src_dir: Path, out_dir: Path, *, clean: bool = False
) -> Tuple[int, List[Path]]:
    """聚合核心规则章：每章清洗所有源页并下移标题层级后写入 out_dir/<章名>.md。

    clean=True 时先删掉 out_dir 下既有的 .md（保留隐藏文件）；
    白页/纯图页（正文 < 20 字符）跳过；返回（成功写出的章文件数, 写出路径列表）。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    if clean:
        for old in sorted(out_dir.glob("*.md")):
            if old.is_file() and not old.name.startswith("."):
                old.unlink()
                print(f"  [DEL ] 清理旧规则文件 {old.name}")

    written: List[Path] = []
    for filename, spec in KEEPER_CHAPTERS.items():
        blocks: List[str] = []
        pages = _collect_chapter_files(src_dir, spec)
        for page in pages:
            rel = page.relative_to(src_dir).as_posix()
            try:
                md = html_to_markdown(clean_body(read_text_auto(page)))
            except Exception as e:  # noqa: BLE001
                print(f"  [FAIL] {rel}: {type(e).__name__}: {e}")
                continue
            if len(md.strip()) < _MIN_PAGE_CHARS:
                print(f"  [SKIP] {rel} 正文过短（疑似纯图页），跳过")
                continue
            blocks.append(_shift_headings(md, fallback_title=page.stem))
        title = Path(filename).stem
        body = "\n\n".join(blocks)
        text = (f"# {title}\n\n{body}" if body else f"# {title}\n").rstrip() + "\n"
        out = out_dir / filename
        out.write_text(text, encoding="utf-8")
        written.append(out)
        print(f"  [OK ] {filename} <- {len(blocks)} 页")
    return len(written), written


### 入口 ###


def main() -> int:
    parser = argparse.ArgumentParser(description="COC7th 守秘人规则书 / 七版基础规则 CHM 离线预处理")
    parser.add_argument(
        "--src", type=Path, default=DEFAULT_SRC, help="源 htm/html 目录（默认守秘人规则书）"
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help="输出 Markdown 目录（默认 data/rules）"
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "keeper", "flat"),
        default="auto",
        help="auto 自动判定：含 游戏系统/理智 目录走 keeper 聚合，否则 flat 逐文件",
    )
    parser.add_argument(
        "--clean", action="store_true", help="聚合模式下先清理输出目录既有 .md（不删隐藏文件）"
    )
    args = parser.parse_args()

    src_dir = args.src
    out_dir = args.out
    if not src_dir.is_dir():
        print(f"[FAIL] 源目录不存在: {src_dir}")
        return 1

    mode = args.mode
    if mode == "auto":
        is_keeper = (src_dir / "游戏系统").is_dir() and (src_dir / "理智").is_dir()
        mode = "keeper" if is_keeper else "flat"
    if mode == "keeper":
        print(f"守秘人规则书聚合模式：{src_dir}")
        count, written = build_keeper_rules(src_dir, out_dir, clean=args.clean)
        print(f"\n完成：输出 {count} 个聚合章文件，目录 {out_dir}")
        for p in written:
            print(f"  - {p.name}")
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)

    files = sorted(
        p
        for p in src_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in (".htm", ".html")
    )
    if not files:
        print(f"[WARN] {src_dir} 下没有 .htm/.html 文件")
        return 0

    print(f"共发现 {len(files)} 个页面，开始转换 ...")
    ok_count = 0
    fail_list = []
    for f in files:
        rel = f.relative_to(src_dir)
        try:
            if convert_file(f, rel, out_dir):
                ok_count += 1
                print(f"  [OK ] {rel} -> data/rules/{rel.with_suffix('.md')}")
        except Exception as e:  # noqa: BLE001
            fail_list.append(rel)
            print(f"  [FAIL] {rel}: {type(e).__name__}: {e}")

    print(f"\n完成：成功 {ok_count}，失败 {len(fail_list)}，输出目录 {out_dir}")
    if fail_list:
        for rel in fail_list:
            print(f"  - {rel}")
    return 0 if not fail_list else 2


if __name__ == "__main__":
    sys.exit(main())
