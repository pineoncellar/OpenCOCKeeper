# -*- coding: utf-8 -*-
"""
@File     :   eval_harness.py
@Desc     :   离线可回放评测命令行入口：支持 --fake 内置基准自检、真实 LLM 自检与 --save 存档断点回放
@Note     :   顶层主动把项目根目录加入 sys.path，直接运行 scripts/eval_harness.py 也能导入 src；
             --fake 全程在 TemporaryDirectory 内隔离 SQLite、MODULES_DIR、TRACE_DIR 与存档备份目录，
             并重置 _trace_store 与 TraceBus 单例，绝不污染真实 data 与 logs/traces；
             任一硬不变量失败退出码为 1，全部通过退出码为 0
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List, Optional, Tuple

# 项目根 = scripts/ 的上一级；主动插入 sys.path 保证直接运行脚本不报 src 导入失败
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.db import Database  # noqa: E402
from src.eval.harness import (  # noqa: E402
    GoldenScenario,
    ScenarioEvalResult,
    build_builtin_golden_scenarios,
    build_golden_fake_llm,
    format_eval_report,
    run_scenario,
)
from src.memory.fake import FakeMemory  # noqa: E402
from src.module import loader as module_loader  # noqa: E402
from src.retrieval import index as retrieval_index_module  # noqa: E402
from src.storage.storage import Storage  # noqa: E402
from src.tools import world_save as world_save_module  # noqa: E402
from src.webui import trace_engine as trace_engine_module  # noqa: E402
from src.webui import trace_store as trace_store_module  # noqa: E402

# 脚本临时隔离模组名与名称锚点
_EVAL_MODULE_NAME = "eval_golden.docx"
_EVAL_MODULE_CACHE = {
    "sections": [{"title": "评测模组", "start_anchor": "评测模组"}],
}


# ============================================
# 临时隔离工作区
# ============================================


def _write_eval_module(modules_dir: Path) -> None:
    """在临时模组目录生成带划界缓存的确定性 docx 模组，供场景工具零联网读取。"""
    from docx import Document

    path = modules_dir / _EVAL_MODULE_NAME
    doc = Document()
    doc.add_heading("评测模组", level=1)
    doc.add_paragraph(
        "雾都茶室、旅馆走廊、鲍勃的卧室、反锁的档案室、钟楼二层与黑水街杂货铺"
        "都在这座雾中的城市里，等待调查员逐一探访。"
    )
    doc.save(path)
    cache_dir = modules_dir / ".cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = dict(_EVAL_MODULE_CACHE)
    cache["source_mtime"] = path.stat().st_mtime
    (cache_dir / f"{_EVAL_MODULE_NAME}.json").write_text(
        json.dumps(cache, ensure_ascii=False), encoding="utf-8"
    )


def _copy_save_module(save_name: str, dest_modules: Path) -> None:
    """真实存档回放时，把存档绑定模组及其缓存只读复制到临时模组目录。"""
    try:
        saves = world_save_module.list_saves()
        meta = next((item for item in saves if item.get("save_name") == save_name), None)
        if not meta:
            return
        module_name = str(meta.get("module_name") or "")
        if not module_name:
            return
        source_dir = Path(module_loader.MODULES_DIR)
        source = source_dir / module_name
        if source.is_file():
            shutil.copy2(source, dest_modules / module_name)
        cache_source = source_dir / ".cache" / f"{module_name}.json"
        if cache_source.is_file():
            cache_dir = dest_modules / ".cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cache_source, cache_dir / f"{module_name}.json")
        blueprint_source = source_dir / ".blueprints" / f"{module_name}.json"
        if blueprint_source.is_file():
            blueprint_dir = dest_modules / ".blueprints"
            blueprint_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(blueprint_source, blueprint_dir / f"{module_name}.json")
    except Exception:  # noqa: BLE001  模组复制失败不阻断存档恢复，后续按缺失占位处理
        return


# [隔离上下文职责映射]
#  临时根目录承载 app.db / modules / traces / backups 四类可写路径
#  退出时恢复全局模块变量，避免同进程重复调用脚本时残留临时路径
@contextmanager
def _isolated_workspace(
    *, fake_mode: bool, save_name: Optional[str]
) -> Iterator[Tuple[Storage, FakeMemory]]:
    """在 TemporaryDirectory 内隔离全部可写路径并重置全局单例。"""
    with tempfile.TemporaryDirectory(prefix="open_cockeeper_eval_") as tmp:
        root = Path(tmp)
        modules_dir = root / "modules"
        traces_dir = root / "traces"
        backups_dir = root / "backups"
        modules_dir.mkdir(parents=True, exist_ok=True)
        traces_dir.mkdir(parents=True, exist_ok=True)
        backups_dir.mkdir(parents=True, exist_ok=True)
        _write_eval_module(modules_dir)
        if save_name:
            _copy_save_module(save_name, modules_dir)
        database = Database(root / "eval_app.db")
        storage = Storage(db=database)
        memory = FakeMemory(storage=storage)

        old_modules = module_loader.MODULES_DIR
        old_trace_dir = trace_store_module.TRACE_DIR
        old_trace_store = trace_store_module._trace_store
        old_trace_bus = trace_engine_module._TRACE_BUS
        old_backup_root = world_save_module._backup_root
        old_index_cache = dict(retrieval_index_module._CACHE)
        # 状态：先落临时目录再重置单例，确保后续 TraceBus 写入全部落在临时 trace 目录
        module_loader.MODULES_DIR = modules_dir
        trace_store_module.TRACE_DIR = traces_dir
        trace_store_module._trace_store = None
        trace_engine_module._TRACE_BUS = None
        retrieval_index_module._CACHE.clear()
        if not save_name:
            world_save_module._backup_root = lambda: backups_dir
        try:
            yield storage, memory
        finally:
            # 状态：恢复全局变量，供同进程后续调用还原真实配置
            module_loader.MODULES_DIR = old_modules
            trace_store_module.TRACE_DIR = old_trace_dir
            trace_store_module._trace_store = old_trace_store
            trace_engine_module._TRACE_BUS = old_trace_bus
            world_save_module._backup_root = old_backup_root
            retrieval_index_module._CACHE.clear()
            retrieval_index_module._CACHE.update(old_index_cache)


# ============================================
# 回放调度
# ============================================


async def _run_builtin(
    storage: Storage, memory: FakeMemory, *, fake: bool
) -> List[ScenarioEvalResult]:
    """跑完五个内置基准情境；fake 模式使用确定性脚本，真实模式走真实 LLM。"""
    llm = build_golden_fake_llm() if fake else None
    results: List[ScenarioEvalResult] = []
    for index, scenario in enumerate(build_builtin_golden_scenarios(), start=1):
        world_id = f"eval_golden_{index}_{scenario.name}"
        result = await run_scenario(
            scenario,
            storage=storage,
            memory=memory,
            llm=llm,
            world_id=world_id,
        )
        results.append(result)
    return results


async def _run_save_replay(
    storage: Storage,
    memory: FakeMemory,
    *,
    save_name: str,
    action: str,
    fake: bool,
) -> List[ScenarioEvalResult]:
    """按用户指定的存档断点与行动执行单次回放。"""
    llm = build_golden_fake_llm() if fake else None
    scenario = GoldenScenario(
        name=f"save_{save_name}",
        description="用户存档断点自定义回放",
        action=action,
        save_name=save_name,
        forbidden_leaks=[],
        expect_rollback_clean=True,
        max_total_tokens=12000,
    )
    result = await run_scenario(
        scenario, storage=storage, memory=memory, llm=llm
    )
    return [result]


def _build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="OpenCOCKeeper 离线可回放评测基座（Eval Harness）"
    )
    parser.add_argument(
        "--fake",
        action="store_true",
        help="使用内置确定性 FakeLLM 运行五个基准情境并输出报告",
    )
    parser.add_argument(
        "--save",
        default=None,
        help="自定义回放使用的存档名（经 world_save.restore_world 恢复断点）",
    )
    parser.add_argument(
        "--action",
        default=None,
        help="自定义存档回放时输入的玩家行动文本（与 --save 配合）",
    )
    return parser


# [main 退出码映射]
#  0  全部场景四项硬不变量通过
#  1  任一场景硬不变量失败或执行异常
#  2  命令行参数使用错误
def main(argv: Optional[List[str]] = None) -> int:
    """命令行主入口：运行评测、打印 Markdown 报告并返回退出码。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.action is not None and not args.save:
        parser.error("--action 必须与 --save 配合使用")
    if args.save and not (args.action or "").strip():
        parser.error("--save 必须同时提供 --action \"<行动>\"")
    fake_mode = bool(args.fake)
    save_name = args.save
    try:
        with _isolated_workspace(
            fake_mode=fake_mode,
            save_name=save_name,
        ) as (storage, memory):
            if save_name:
                results = asyncio.run(
                    _run_save_replay(
                        storage,
                        memory,
                        save_name=save_name,
                        action=str(args.action or ""),
                        fake=fake_mode,
                    )
                )
            else:
                results = asyncio.run(
                    _run_builtin(storage, memory, fake=fake_mode)
                )
    except Exception as e:  # noqa: BLE001  命令行统一收敛为退出码 1
        print(f"[FAIL] Eval Harness 执行异常: {type(e).__name__}: {e}")
        return 1
    report = format_eval_report(results)
    print(report)
    return 0 if all(item.invariants.passed for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
