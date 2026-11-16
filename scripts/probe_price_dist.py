"""探测：2 万 / 7 只 的单票预算（2857 元）能买得起多少只主板股票。

为什么需要这个脚本：
    C 方案定「7 只」时是按「单票 ≤15% 权重」算的，没有考虑整手约束。
    真实规则是买入必须 100 股整数倍，于是存在一个硬门槛：
        单票预算 2857 元 ÷ 100 股 = 28.57 元
    股价高于 28.57 元的股票，2 万本金连一手都买不起。
    这不是"仓位偏小"，是"根本进不去"，会让 PILOT_EXEC_RATE_MIN=0.70 失效。

跑法：
    python scripts/probe_price_dist.py                # 抽样 300 只
    python scripts/probe_price_dist.py --sample 800    # 加大样本
    python scripts/probe_price_dist.py --trade-date 2024-01-02

注意：抽样是按代码排序后等距抽取，不是按市值加权。
按市值加权会更悲观——高价股里大盘股居多，而大盘股正是策略偏好的（市值门槛 30 亿）。
所以本脚本给出的"买不起比例"是**下限**。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    LOT_SIZE,
    PILOT_CAPITAL,
    POSITION_COUNT_MAX,
    min_budget_for_one_lot,
    shares_from_budget as C_shares,
)


def collect(rs) -> list[list[str]]:
    rows: list[list[str]] = []
    while (rs.error_code == "0") and rs.next():
        rows.append(rs.get_row_data())
    return rows


def is_main_board(code: str, stock_set: set[str]) -> bool:
    """主板判定：先确认是股票（type=1），再看代码前缀。

    ⚠️ 为什么必须两步：
        沪市 000xxx 是**指数**（000001 上证指数），深市 000xxx 才是股票（000001 平安银行）。
        只按代码前缀判，会把上证指数当成股票——实测因此出现「股价 10526 元」的荒谬结果，
        而那是指数点位。
        BaoStock 的 query_all_stock 不带 type 字段，必须先用 query_stock_basic
        建一个「真的是股票」的集合来过滤。
    """
    if code not in stock_set:
        return False
    exchange, num = code.split(".")
    if exchange == "sh":
        return num[:3] in {"600", "601", "603", "605"}
    if exchange == "sz":
        return num[:3] in {"000", "001", "002", "003"}
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="主板股价分布探测")
    ap.add_argument("--trade-date", default="2024-01-02", help="YYYY-MM-DD")
    ap.add_argument("--sample", type=int, default=300, help="抽样只数")
    ap.add_argument("--positions", type=int, default=POSITION_COUNT_MAX,
                    help="持仓数（默认取上限，也可试 7）")
    args = ap.parse_args(argv)

    try:
        import baostock as bs
    except ImportError:
        print("未安装 baostock：python -m pip install baostock")
        return 2

    # 7 只是 C 方案的固定持仓数，不是 POSITION_COUNT_MAX(12)
    n_pos = 7
    budget = PILOT_CAPITAL / n_pos
    threshold = budget / LOT_SIZE
    print(f"本金 {PILOT_CAPITAL:,.0f} 元 / {n_pos} 只 → 单票 {budget:,.0f} 元")
    print(f"整手门槛：股价 > {threshold:.2f} 元即买不起一手\n")

    lg = bs.login()
    if lg.error_code != "0":
        print(f"登录失败：{lg.error_msg}")
        return 2

    try:
        allst = collect(bs.query_all_stock(day=args.trade_date))
        if not allst:
            print(f"{args.trade_date} 无数据（非交易日？）")
            return 2

        # 先用 query_stock_basic 建「真的是股票」的集合（type=1），
        # 再过滤主板——不看 type 会把上证指数当成股票（见 is_main_board 注释）
        basic = collect(bs.query_stock_basic())
        stock_set = {r[0] for r in basic if r[4] == "1" and r[5] == "1"}
        codes = [r[0] for r in allst if is_main_board(r[0], stock_set)]
        print(f"{args.trade_date} 在市股票 {len(stock_set)} 只，其中主板 {len(codes)} 只"
              f"（全市场记录 {len(allst)} 条，含指数/ETF/可转债）")

        step = max(1, len(codes) // args.sample)
        picked = codes[::step][:args.sample]
        print(f"等距抽样 {len(picked)} 只，开始拉收盘价…\n")

        prices: list[tuple[str, float]] = []
        for i, code in enumerate(picked, 1):
            rows = collect(bs.query_history_k_data_plus(
                code, "date,code,close", start_date=args.trade_date,
                end_date=args.trade_date, frequency="d", adjustflag="3"))
            if rows and rows[0][2]:
                try:
                    prices.append((code, float(rows[0][2])))
                except ValueError:
                    pass
            if i % 50 == 0:
                print(f"  …{i}/{len(picked)}", flush=True)
    finally:
        bs.logout()

    if not prices:
        print("没有取到任何收盘价，无法统计")
        return 1

    n = len(prices)
    affordable = [(c, p) for c, p in prices if p <= threshold]
    too_pricey = [(c, p) for c, p in prices if p > threshold]
    ratios = sorted(p / threshold for _, p in prices)

    print(f"\n{'=' * 70}")
    print(f"样本 {n} 只主板股票（{args.trade_date}）")
    print(f"{'=' * 70}")
    print(f"能买一手（股价 ≤ {threshold:.2f}）：{len(affordable):>4} 只  {len(affordable)/n:>6.1%}")
    print(f"买不起（股价 > {threshold:.2f}）：{len(too_pricey):>4} 只  {len(too_pricey)/n:>6.1%}")
    print(f"\n股价分位：P10={ratios[int(n*0.1)]*threshold:.2f}  "
          f"P50={ratios[int(n*0.5)]*threshold:.2f}  "
          f"P90={ratios[int(n*0.9)]*threshold:.2f}")
    if too_pricey:
        too_pricey.sort(key=lambda x: -x[1])
        print(f"\n买不起的最贵 5 只：" + "；".join(f"{c} {p:.2f}" for c, p in too_pricey[:5]))
    # ---- 资金利用率：整手取整吃掉多少预算 ----
    # 这是比"买不起"更隐蔽的损失：即使买得起，整手取整会让实际投入远低于预算。
    # 例：预算 2857、股价 10.33 → 只能买 200 股 = 2066 元，27.7% 的预算闲置。
    # 组合层面这直接压低 avg_cap，而 avg_cap 的硬门禁是 0.70（P2）。
    utils = []
    for c, pr in prices:
        sh = C_shares(budget, pr)
        if sh > 0:
            utils.append(sh * pr / budget)
    if utils:
        utils.sort()
        m = len(utils)
        avg_u = sum(utils) / m
        print(f"\n资金利用率（实际投入 ÷ 预算，仅统计买得起的 {m} 只）：")
        print(f"  平均 {avg_u:>6.1%}   P10 {utils[int(m*0.1)]:>6.1%}   "
              f"P50 {utils[int(m*0.5)]:>6.1%}   P90 {utils[int(m*0.9)]:>6.1%}")
        print(f"  → 组合层面 avg_cap 上限约 {avg_u:.2f}（门槛 0.70）")
        if avg_u < 0.80:
            print(f"  ⚠️ 整手取整把 avg_cap 压到 {avg_u:.2f}，距硬门禁 0.70 只剩 "
                  f"{(avg_u-0.70)*100:.0f} 个百分点")
        # 7 只全走一遍的等效仓位
        print(f"  → 7 只满仓时，等效仓位约 {avg_u:.2f}（假设每只都买得起）")

    print(f"\n{'=' * 70}")
    print("结论提示：")
    print(f"  · 若不剔除高价股，7 只里有约 {len(too_pricey)/n:.0%} 的候选实际买不进")
    print("  · 按市值加权会更悲观（高价股多是大盘股，而策略偏大盘）")
    print("  · 处置：M01 建池时按当日收盘价过滤「买不起一手」的票，或降持仓数")
    print(f"{'=' * 70}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
