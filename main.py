#!/usr/bin/env python
"""A股选股交易平台 · 命令行入口。

三个子命令（M00 阶段只有骨架，业务逻辑在对应模块实现）：
    daily      收盘后跑全流程，出"明日操作清单"
    backtest   历史区间回测
    report     单独重出某日报告

SOP 约定：日常只需 `daily` 一条；`report` 只用于数据没变、想改版式时。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许直接 `python main.py` 运行（未 pip install -e . 时）
_PROJECT_ROOT = Path(__file__).resolve().parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from config.constants import BACKTEST_CAPITAL, CONSTANTS_VERSION  # noqa: E402
from config.settings import load_settings  # noqa: E402
from src.common.logging import get_logger  # noqa: E402
from src.common.validate import ConstantError, validate_all  # noqa: E402

log = get_logger("main")


def _preflight() -> None:
    """启动自检：常量一致性 + 目录就绪。任何一条不过直接退出。"""
    try:
        validate_all()
    except ConstantError as exc:
        log.error("常量自检失败，进程终止：%s", exc)
        raise SystemExit(2) from exc
    settings = load_settings()
    settings.ensure_dirs()
    log.info("自检通过 · 常量版本 %s", CONSTANTS_VERSION)


def cmd_daily(args: argparse.Namespace) -> int:
    """收盘后跑全流程，产出明日操作清单与 HTML 报告。"""
    _preflight()
    raise NotImplementedError("daily 由 M10 实现（依赖 M01–M08 已就绪）")


def cmd_backtest(args: argparse.Namespace) -> int:
    """历史区间回测，输出绩效指标与逐笔台账。"""
    _preflight()
    raise NotImplementedError("backtest 由 M08 实现（复用 M03 撮合引擎）")


def cmd_report(args: argparse.Namespace) -> int:
    """单独重出某日报告（数据不变，仅改版式）。"""
    _preflight()
    raise NotImplementedError("report 由 M10 实现")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="A股选股交易平台 · 命令行入口",
        epilog="日常只需 `python main.py daily`。详见 stock-platform/SOP.md。",
    )
    parser.add_argument(
        "--version", action="version", version=f"constants {CONSTANTS_VERSION}"
    )
    sub = parser.add_subparsers(dest="command", metavar="{daily,backtest,report}")

    p_daily = sub.add_parser("daily", help="收盘后跑全流程，出明日操作清单")
    p_daily.add_argument(
        "--date", default=None, metavar="YYYYMMDD", help="指定交易日（默认最近交易日）"
    )
    p_daily.add_argument(
        "--force", action="store_true", help="同日重跑（默认幂等，已有结果直接返回）"
    )
    p_daily.add_argument(
        "--dry-run", action="store_true", help="只算不写库，输出中间结果便于排查"
    )
    p_daily.set_defaults(func=cmd_daily)

    p_bt = sub.add_parser("backtest", help="历史区间回测")
    p_bt.add_argument("--start", required=True, metavar="YYYYMMDD", help="开始日期")
    p_bt.add_argument("--end", required=True, metavar="YYYYMMDD", help="结束日期")
    # ⚠️ 默认值必须取自常量，不能硬编码。
    # 原先写死 1_000_000，而 constants.BACKTEST_CAPITAL 也是 1_000_000 ——
    # 两份独立来源，改一处忘另一处会让回测资金假设与实际不符，且不报错。
    # 见 02 §2.3 可迁移性矩阵：回测用 100 万是为了得出「缩小到 2 万时哪些结论仍成立」。
    p_bt.add_argument("--capital", type=float, default=BACKTEST_CAPITAL,
                      help=f"初始资金（元），默认 {BACKTEST_CAPITAL:,}（= BACKTEST_CAPITAL）")
    p_bt.add_argument(
        "--universe", default="all", choices=["all", "csi300", "csi500"], help="标的池"
    )
    p_bt.set_defaults(func=cmd_backtest)

    p_rep = sub.add_parser("report", help="单独重出某日报告")
    p_rep.add_argument("--date", required=True, metavar="YYYYMMDD", help="报告日期")
    p_rep.set_defaults(func=cmd_report)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
