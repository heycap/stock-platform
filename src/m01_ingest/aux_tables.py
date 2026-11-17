"""M01 · 辅助表入库：moneyflow / daily_basic / index_bar。

这三张表补的是 `daily_bar` 之外的三个维度：

    moneyflow   资金流（六维里「资金面」维度 `W_FLOW` 的唯一输入）
    daily_basic 每日指标（估值面 + 池子的市值门槛 + 换手率）
    index_bar   指数日线（M07 择时「大盘 2 日破 MA20 逃顶」的输入）

## 为什么单独一个模块，不塞进 backfill

`daily_bar` 有「种子期 → 阶段一 → 阶段二（自算复权）」三段，
这三张表都是**纯按日拉、直接入库**，没有递推计算。
混在一个文件里，读代码的人要先排除掉不相干的三段逻辑。

## 单位（与 daily_bar 统一为「元」）

| 字段 | 源头 | 入库 |
| --- | --- | --- |
| `moneyflow.*_amount` | 万元 | **元**（×10000） |
| `daily_basic.total_mv` / `circ_mv` | 万元 | **元**（×10000） |
| `index_bar.amount` | 千元 | **元**（×1000） |
| `moneyflow.*_vol` | 手 | 不存（表里没这列，只留金额） |

## 两个已知坑

1. **`moneyflow` 的字段顺序是 `trade_date` 在前、`ts_code` 在后**
   （`daily_basic` 反过来）。靠位置取值必错，一律用 `to_records()` 按名取。

2. **`daily_basic` 会返回 `code=0` 但 0 行**（限流假象）。
   只判 `code` 会把整天数据当成"当天无数据"静默跳过。用 `has_rows()` 判。

跑法：
    python -m src.m01_ingest.aux_tables --start 20240101 --end 20251231
    python -m src.m01_ingest.aux_tables --only moneyflow --resume
    python -m src.m01_ingest.aux_tables --verify
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    AMOUNT_DB_UNIT,
    AMOUNT_SOURCE_UNIT,
    MONEYFLOW_SOURCE_UNIT,
    MV_DB_UNIT,
    MV_SOURCE_UNIT,
    TUSHARE_DEFAULT_THROTTLE,
    TUSHARE_MAX_LIMIT,
)
from src.m01_ingest.pipeline import (  # noqa: E402
    done_cursors,
    fnum,
    has_rows,
    save_checkpoint,
    trading_dates,
)

# 指数清单：M07 择时用。顺序即优先级，不参与打分。
INDEX_CODES = [
    ("000300.SH", "沪深300"),      # 基准，P2 验收要跑赢它
    ("000905.SH", "中证500"),      # 中盘，风格参照
    ("000852.SH", "中证1000"),     # 小盘
    ("399303.SZ", "国证2000"),     # 微盘，2024 崩盘在这
]

# ---------------------------------------------------------------- moneyflow

INSERT_MF = """
INSERT OR REPLACE INTO moneyflow (
    ts_code, trade_date,
    buy_sm_amount, sell_sm_amount,
    buy_md_amount, sell_md_amount,
    buy_lg_amount, sell_lg_amount,
    buy_elg_amount, sell_elg_amount,
    net_lg_amount, net_mf_amount, source
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
"""

MF_FIELDS = ("buy_sm_amount,sell_sm_amount,buy_md_amount,sell_md_amount,"
             "buy_lg_amount,sell_lg_amount,buy_elg_amount,sell_elg_amount,"
             "net_mf_amount")


def fetch_moneyflow(client, trade_date: str) -> list[tuple]:
    """拉一天资金流。金额万元 → 元。"""
    resp = client.call("moneyflow", {"trade_date": trade_date},
                       fields=f"ts_code,trade_date,{MF_FIELDS}")
    if not has_rows(resp):
        return []

    out: list[tuple] = []
    for r in client.to_records(resp):
        def amt(key: str) -> float | None:
            v = fnum(r.get(key))
            return None if v is None else v * MONEYFLOW_SOURCE_UNIT / AMOUNT_DB_UNIT

        bl, sl = amt("buy_lg_amount"), amt("sell_lg_amount")
        net_lg = None if (bl is None or sl is None) else bl - sl
        out.append((
            r["ts_code"], trade_date,
            amt("buy_sm_amount"), amt("sell_sm_amount"),
            amt("buy_md_amount"), amt("sell_md_amount"),
            bl, sl,
            amt("buy_elg_amount"), amt("sell_elg_amount"),
            net_lg, amt("net_mf_amount"),
            "tushare_moneyflow",
        ))
    return out


# ------------------------------------------------------------- daily_basic

INSERT_DB = """
INSERT OR REPLACE INTO daily_basic (
    ts_code, trade_date,
    turnover_rate, turnover_rate_f, volume_ratio,
    pe_ttm, pb, ps_ttm, dv_ttm,
    total_mv, circ_mv
) VALUES (?,?,?,?,?,?,?,?,?,?,?)
"""

DB_FIELDS = ("ts_code,trade_date,turnover_rate,turnover_rate_f,volume_ratio,"
             "pe_ttm,pb,ps_ttm,dv_ttm,total_mv,circ_mv")


def fetch_daily_basic(client, trade_date: str) -> list[tuple]:
    """拉一天每日指标。市值万元 → 元。"""
    resp = client.call("daily_basic", {"trade_date": trade_date},
                       fields=DB_FIELDS)
    if not has_rows(resp):
        return []

    out: list[tuple] = []
    for r in client.to_records(resp):
        def mv(key: str) -> float | None:
            v = fnum(r.get(key))
            return None if v is None else v * MV_SOURCE_UNIT / MV_DB_UNIT

        out.append((
            r["ts_code"], trade_date,
            fnum(r.get("turnover_rate")), fnum(r.get("turnover_rate_f")),
            fnum(r.get("volume_ratio")),
            # ⚠️ pe_ttm/pb 是「当前财报」算的，历史回测不可直接当年化指标用，
            #    见 03 §daily_basic 注释与 M02 §2.1。存下来是为了将来做 PIT 修正。
            fnum(r.get("pe_ttm")), fnum(r.get("pb")),
            fnum(r.get("ps_ttm")), fnum(r.get("dv_ttm")),
            mv("total_mv"), mv("circ_mv"),
        ))
    return out


# --------------------------------------------------------------- index_bar

INSERT_IDX = """
INSERT OR REPLACE INTO index_bar (
    index_code, trade_date, open, high, low, close, vol, amount
) VALUES (?,?,?,?,?,?,?,?)
"""


def fetch_index(client, index_code: str, start: str, end: str) -> list[tuple]:
    """拉一个指数的区间日线。一次返回整段，不需要按日循环。"""
    resp = client.call("index_daily", {
        "ts_code": index_code, "start_date": start, "end_date": end,
        "limit": TUSHARE_MAX_LIMIT})
    if not has_rows(resp):
        return []

    out: list[tuple] = []
    for r in client.to_records(resp):
        amt = fnum(r.get("amount"))
        out.append((
            index_code, r["trade_date"],
            fnum(r.get("open")), fnum(r.get("high")),
            fnum(r.get("low")), fnum(r.get("close")),
            fnum(r.get("vol")),
            None if amt is None else amt * AMOUNT_SOURCE_UNIT / AMOUNT_DB_UNIT,
        ))
    return out


# ------------------------------------------------------------------ 编排


@dataclass
class AuxStats:
    dates_done: int = 0
    dates_skipped: int = 0
    rows: int = 0
    empty_days: list[str] = field(default_factory=list)
    failed_dates: list[str] = field(default_factory=list)


def run_by_date(client, conn, table: str, prefix: str, fetcher,
                start: str, end: str, resume: bool,
                insert_sql: str) -> AuxStats:
    """按日循环拉一张表。fetcher 返回 list[tuple]。"""
    st = AuxStats()
    days = trading_dates(client, start, end)
    if not days:
        print(f"  区间 {start}~{end} 无交易日")
        return st

    done = done_cursors(conn, prefix) if resume else set()
    print(f"  {table}: {len(days)} 个交易日（{days[0]} ~ {days[-1]}）"
          + (f"，续传跳过 {len(done)} 天" if done else ""))

    consec_fail = 0
    for i, d in enumerate(days, 1):
        if d in done:
            st.dates_skipped += 1
            continue
        try:
            rows = fetcher(client, d)
            if not rows:
                # code=0 但 0 行：可能是限流假象，也可能是当日真无数据。
                # 不标 DONE —— 让下次 --resume 重试，避免静默缺一天。
                st.empty_days.append(d)
                print(f"    [{i:>4}/{len(days)}] {d} 返回 0 行，未标完成（可 --resume 重试）",
                      flush=True)
                consec_fail += 1
                if consec_fail >= 3 and st.dates_done == 0:
                    print("    ⚠️ 连续 3 天 0 行，中止（疑似限流或权限）")
                    break
                continue

            conn.executemany(insert_sql, rows)
            conn.commit()
            st.rows += len(rows)
            st.dates_done += 1
            consec_fail = 0
            save_checkpoint(conn, f"{prefix}{d}", d, "DONE", len(rows))
            if i % 20 == 0 or i == len(days):
                print(f"    [{i:>4}/{len(days)}] {d} 累计 {st.rows:>7} 行", flush=True)
        except Exception as exc:  # noqa: BLE001
            st.failed_dates.append(d)
            consec_fail += 1
            save_checkpoint(conn, f"{prefix}{d}", d, "FAILED", 0,
                            f"{type(exc).__name__}: {exc}")
            print(f"    [{i:>4}/{len(days)}] {d} FAILED {exc}", flush=True)
            if consec_fail >= 3 and st.dates_done == 0:
                print("    ⚠️ 连续 3 天失败且零成功，中止")
                break
    return st


def run_index(client, conn, start: str, end: str) -> AuxStats:
    """指数按代码拉整段，不按日循环。

    ## checkpoint 的 cursor 必须带区间（不是只记代码）

    2026-11-17 踩坑：第一版 cursor 只写 `index_code`，于是
        `python -m ... --only index --start 20240101 --end 20240131`   # 只拉 1 个月验证
    之后再拉 `--start 20240101 --end 20251231` 时，`idx:000300.SH` 已标 DONE，
    **整个 2 年区间被直接跳过**，库里只有 22 天数据，而且不报错。

    现在 cursor 记为 `code:start:end`，区间变了就会重拉。
    代价是重叠区间会重复拉（多几次请求），但**代价远小于静默缺数据**。
    """
    st = AuxStats()
    done = done_cursors(conn, "idx:")
    print(f"  index_bar: {len(INDEX_CODES)} 个指数，区间 {start}~{end}")
    for code, name in INDEX_CODES:
        cursor = f"{code}:{start}:{end}"
        if cursor in done:
            st.dates_skipped += 1
            print(f"    {code} {name} 该区间已完成，跳过")
            continue
        try:
            rows = fetch_index(client, code, start, end)
            if not rows:
                st.empty_days.append(code)
                print(f"    {code} {name} 返回 0 行")
                continue
            conn.executemany(INSERT_IDX, rows)
            conn.commit()
            st.rows += len(rows)
            st.dates_done += 1
            save_checkpoint(conn, f"idx:{code}", cursor, "DONE", len(rows))
            print(f"    {code} {name} {len(rows)} 行 / {rows[0][1]} ~ {rows[-1][1]}")
        except Exception as exc:  # noqa: BLE001
            st.failed_dates.append(code)
            print(f"    {code} {name} FAILED {exc}")
    return st


# ------------------------------------------------------------------ 校验


# 区间边界的容差（自然日）。
#
# 为什么需要：命令行传的是**自然日**（`--start 20240101`），
# 但数据只可能从第一个**交易日**开始。20240101 是元旦，首个交易日是 20240102。
# 若严格比较 `lo <= 20240101`，所有正确的数据都会被判失败 —— 那是假失败，
# 而假失败会让人开始不信任校验，比没有校验更糟。
#
# 10 天足以覆盖元旦/春节/国庆的最长连续休市（春节最多 9 天）。
# 真缺口是月级别的，不会被 10 天容差掩盖。
BOUNDARY_TOLERANCE_DAYS = 10


def _shift_date(d: str, days: int) -> str:
    """YYYYMMDD 加减自然日。用来构造容差边界。"""
    from datetime import datetime, timedelta
    dt = datetime.strptime(d, "%Y%m%d") + timedelta(days=days)
    return dt.strftime("%Y%m%d")


def _coverage_ok(conn, table: str, lo: str | None, hi: str | None,
                 expect: tuple[str, str] | None) -> tuple[bool, str]:
    """判断一张表的区间是否覆盖期望区间（带节假日容差）。

    ⚠️ 这个函数是 2026-11-17 一次真实事故的产物：

        我拉 `index_bar --start 20240101 --end 20240131` 做"验证"，
        拿到 22 行 × 4 指数，就在报告里写了「✅ 已真实入库」。
        而老板要的是完整 2 年。22/485 = 4.5%，却拿了 ✅。

    根因：原来的校验只判 `COUNT(*) > 0` —— **问的是"表里有数据吗"，
    而不是"区间对上了吗"**。这跟复权因子那个坑是同一个错误类型：
    自洽型校验（自己跟自己对）永远通过，必须拿**外部基准**对账。
    """
    if expect is None:
        return True, "未指定期望区间，跳过覆盖检查"
    if lo is None:
        return False, "无数据"

    e_lo, e_hi = expect
    ok_lo = _shift_date(e_lo, BOUNDARY_TOLERANCE_DAYS)
    ok_hi = _shift_date(e_hi, -BOUNDARY_TOLERANCE_DAYS)

    problems = []
    if lo > ok_lo:
        problems.append(f"起点 {lo} 晚于期望 {e_lo}（容差 {BOUNDARY_TOLERANCE_DAYS} 天）")
    if hi < ok_hi:
        problems.append(f"终点 {hi} 早于期望 {e_hi}（容差 {BOUNDARY_TOLERANCE_DAYS} 天）")
    if problems:
        return False, "；".join(problems)
    return True, f"覆盖 {lo} ~ {hi}"


def verify(conn, expect: tuple[str, str] | None = None) -> bool:
    """三张表的存在性 + 单位 + **区间覆盖对账**。

    expect: 期望的业务区间 (start, end)。不给则只做存在性检查（会宽松通过，
    所以命令行一定要传，否则又退化成"有数据就算过"）。
    """
    print("\n" + "=" * 72)
    print("辅助表校验")
    print("=" * 72)
    ok_all = True

    # 基准：daily_bar 的交易日范围
    bar = conn.execute(
        "SELECT COUNT(DISTINCT trade_date), MIN(trade_date), MAX(trade_date) "
        "FROM daily_bar").fetchone()
    n_days, d_min, d_max = bar[0], bar[1], bar[2]
    print(f"\n[daily_bar 基准] {n_days} 天 / {d_min} ~ {d_max}")
    if expect:
        print(f"[期望区间] {expect[0]} ~ {expect[1]}")

    for table, col in (("moneyflow", "trade_date"), ("daily_basic", "trade_date")):
        row = conn.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT {col}), MIN({col}), MAX({col}) "
            f"FROM {table}").fetchone()
        n, days, lo, hi = row[0], row[1], row[2], row[3]
        print(f"\n[{table}] {n:,} 行 / {days} 天 / {lo} ~ {hi}")
        if n == 0:
            print("  ❌ 空表")
            ok_all = False
            continue
        good, note = _coverage_ok(conn, table, lo, hi, expect)
        if good:
            print(f"  ✅ {note}；比 daily_bar 少 {n_days - days} 天")
        else:
            print(f"  ❌ {note}")
            ok_all = False

    # 资金流单位：四级买入合计应约等于当日成交额
    print("\n[moneyflow 单位核验] 四级买入合计 vs daily_bar.amount")
    q = """
    SELECT m.trade_date,
           SUM(m.buy_sm_amount + m.buy_md_amount + m.buy_lg_amount + m.buy_elg_amount) mf,
           (SELECT SUM(b.amount) FROM daily_bar b WHERE b.trade_date = m.trade_date) amt
    FROM moneyflow m GROUP BY m.trade_date ORDER BY m.trade_date LIMIT 5
    """
    rows = conn.execute(q).fetchall()
    if not rows:
        print("  （无数据，跳过）")
    else:
        for d, mf, amt in rows:
            if mf and amt:
                ratio = mf / amt
                mark = "✅" if 0.9 <= ratio <= 1.1 else "⚠️"
                print(f"  {mark} {d}: 资金流 {mf/1e8:.1f} 亿 / 成交额 {amt/1e8:.1f} 亿 "
                      f"= {ratio:.3f}")

    # 指数
    print("\n[index_bar]")
    for code, name in INDEX_CODES:
        row = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM index_bar "
            "WHERE index_code=?", (code,)).fetchone()
        n, lo, hi = row[0], row[1], row[2]
        if not n:
            print(f"  ❌ {code} {name}: 无数据")
            ok_all = False
            continue
        good, note = _coverage_ok(conn, "index_bar", lo, hi, expect)
        mark = "✅" if good else "❌"
        print(f"  {mark} {code} {name}: {n} 行 / {lo} ~ {hi} —— {note}")
        if not good:
            ok_all = False

    print("\n" + "=" * 72)
    print("结论：" + ("✅ 通过" if ok_all else "⚠️ 有问题项"))
    print("=" * 72)
    return ok_all


# ------------------------------------------------------------------ main

ONLY_MAP = {
    "moneyflow": ("moneyflow", "mf:", INSERT_MF, fetch_moneyflow),
    "daily_basic": ("daily_basic", "db:", INSERT_DB, fetch_daily_basic),
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 辅助表入库")
    ap.add_argument("--start", default="20240101")
    ap.add_argument("--end", default="20251231")
    ap.add_argument("--only", choices=["moneyflow", "daily_basic", "index"],
                    action="append", help="只拉指定表，可重复")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--throttle", type=float, default=TUSHARE_DEFAULT_THROTTLE)
    args = ap.parse_args(argv)

    from config.settings import get_env, load_settings, require_tushare_token
    from src.common.db import get_conn
    from src.common.tushare_client import TushareClient

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    if args.verify:
        # ⚠️ 校验必须带期望区间。不带的话 verify 只判「表里有数据吗」，
        # 2026-11-17 就是这样让 22 行数据拿了 ✅（实际要 485 行）。
        return 0 if verify(conn, (args.start, args.end)) else 1

    token = require_tushare_token()
    client = TushareClient(token, url=get_env("TUSHARE_API_URL") or
                           "http://tus.sxdata.top/tu_share/")
    client.throttle = args.throttle

    targets = args.only or ["moneyflow", "daily_basic", "index"]
    print(f"辅助表入库：{args.start} ~ {args.end}，目标 {targets}\n")

    for name in targets:
        if name == "index":
            run_index(client, conn, args.start, args.end)
        else:
            table, prefix, sql, fetcher = ONLY_MAP[name]
            run_by_date(client, conn, table, prefix, fetcher,
                        args.start, args.end, args.resume, sql)
        print()

    print(f"本次请求 {client.calls} 次，撞限流 {client.rate_limits} 次，"
          f"重试成功 {client.retries} 次")
    return 0 if verify(conn, (args.start, args.end)) else 1


if __name__ == "__main__":
    sys.exit(main())
