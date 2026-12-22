# -*- coding: utf-8 -*-
"""
@File     :   __init__.py
@Desc     :   离线可回放评测基座包入口：导出 Golden Scenarios、回放引擎与报告渲染接口
@Note     :   本包只做确定性离线回放与硬不变量核验，不发起任何联网调用；
             对外核心入口为 build_builtin_golden_scenarios / build_golden_fake_llm /
             run_scenario / format_eval_report
"""

from .harness import (
    GoldenScenario,
    HardInvariantReport,
    ScenarioEvalResult,
    build_builtin_golden_scenarios,
    build_golden_fake_llm,
    format_eval_report,
    run_scenario,
)

__all__ = [
    "GoldenScenario",
    "HardInvariantReport",
    "ScenarioEvalResult",
    "build_builtin_golden_scenarios",
    "build_golden_fake_llm",
    "format_eval_report",
    "run_scenario",
]
