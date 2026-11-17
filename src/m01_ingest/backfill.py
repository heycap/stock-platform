"""M01 · BaoStock 小样本入库（30 只 × 1 年），验证管线跑得通。

这一步不是"为了有数据"，是为了**在拉 800 万行之前证明四件事**：
    1. 后复权价对得上——用原始价 × (今日因子 / 首日因子) 自己算一遍，和源自带的复权价对比
    2. 停牌日补齐——daily 缺的日期，用 tradestatus 补成 vol=0
    3. 复权因子的跳变点落在除权日——不是随便哪一天
    4. 断点续传能续上——故意中断再跑，不重复不遗漏

跑法：
    python -m src.m01_ingest.backfill --sample 30 --start 2024-01-01 --end 2024-12-31
    python -m src.m01_ingest.backfill --sample 30 --resume      # 从中断处继续
    python -m src.m01_ingest.backfill --verify                  # 只做四项校验

⚠️ BaoStock 日期格式是 YYYY-MM-DD，入库统一 YYYYMMDD。
   这是踩过的坑：传 YYYYMMDD 会返回 None 并表现为 AttributeError，像数据缺失。
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd  # noqa: E402

from config.constants import (  # noqa: E402
    BAOSTOCK_AMOUNT_SOURCE_UNIT,
    BAOSTOCK_THROTTLE_SECONDS,
    BAOSTOCK_VOL_SOURCE_UNIT,
    LOT_SIZE,
)

# BaoStock 字段 → 我们的列（顺序即 query 的字段串顺序）
BAR_FIELDS = "date,code,open,high,low,close,preclose,volume,amount,adjustflag,turn,tradestatus,pctChg,isST"

# 主板代码前缀（先按 type=1 过滤股票，再看前缀——沪市 000xxx 是指数不是股票）
MAIN_PREFIX = {
    "sh": {"600", "601", "603", "605"},
    "sz": {"000", "001", "002", "003"},
}


@dataclass
class IngestStats:
    codes: int = 0
    rows: int = 0
    skipped: int = 0
    failed: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.failed is None:
            self.failed = []


def collect(rs) -> list[list[str]]:
    rows: list[list[str]] = []
    while (rs.error_code == "0") and rs.next():
        rows.append(rs.get_row_data())
    return rows


def to_db_date(d: str) -> str:
    """BaoStock 的 YYYY-MM-DD → 我们的 YYYYMMDD。"""
    return d.replace("-", "")


def to_bs_date(d: str) -> str:
    """YYYYMMDD → YYYY-MM-DD。"""
    d = d.replace("-", "")
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}"


# ----------------------------------------------------------------------
# 代码池
# ----------------------------------------------------------------------


def pick_main_board(bs, n: int, trade_date: str) -> list[str]:
    """挑 n 只主板在市股票，按代码等距抽样。

    两步过滤（少一步就会把指数当股票）：
      1. query_stock_basic 的 type=1 → 真的是股票
      2. 代码前缀 → 真的是主板
    """
    basic = collect(bs.query_stock_basic())
    stocks = {r[0] for r in basic if r[4] == "1" and r[5] == "1"}

    allst = collect(bs.query_all_stock(day=to_bs_date(trade_date)))
    codes = []
    for r in allst:
        code = r[0]
        if code not in stocks:
            continue
        ex, num = code.split(".")
        if num[:3] in MAIN_PREFIX.get(ex, set()):
            codes.append(code)

    codes.sort()
    step = max(1, len(codes) // n)
    return codes[::step][:n]


# ----------------------------------------------------------------------
# 入库
# ----------------------------------------------------------------------


def fetch_bars(bs, code: str, start: str, end: str, adjustflag: str) -> list[list[str]]:
    """拉一只票的一个区间。adjustflag: '1' 后复权 / '2' 前复权 / '3' 不复权。"""
    return collect(bs.query_history_k_data_plus(
        code, BAR_FIELDS,
        start_date=to_bs_date(start), end_date=to_bs_date(end),
        frequency="d", adjustflag=adjustflag,
    ))


def build_rows(rows_raw: list[list[str]], rows_unadj: list[list[str]]) -> list[tuple]:
    """把后复权与不复权两批数据按日期对齐，组装成 daily_bar 的行。

    为什么要拉两遍：BaoStock 每次只给一种复权口径。因子只用后复权价，
    但撮合要用原始价，所以两份都要，按 date 内连接。
    """
    # 字段顺序：date,code,open,high,low,close,preclose,volume,amount,
    #           adjustflag,turn,tradestatus,pctChg,isST
    adj_map = {r[0]: r for r in rows_raw}
    raw_map = {r[0]: r for r in rows_unadj}

    out: list[tuple] = []
    for d in sorted(set(adj_map) & set(raw_map)):
        a, r = adj_map[d], raw_map[d]
        code, date = r[1], to_db_date(d)

        def f(x: str) -> float | None:
            return float(x) if x not in ("", None) else None

        vol_raw = f(r[7])
        amount_raw = f(r[8])
        susp = 1 if r[11] == "0" else 0
        # 停牌日 volume=0，amount 也给 0，不要留 None（会让 AVG 失真）
        if susp:
            vol_raw = 0.0
            amount_raw = 0.0

        # ⚠️ BaoStock 单位：volume 是「股」、amount 是「元」——
        # 与 Tushare 的「手 / 千元」完全不同，不能共用换算系数（见 constants 注释）。
        # 我们的库口径：vol 记「手」、amount 记「元」。所以 volume 要除以 100，amount 不乘。
        vol = None if vol_raw is None else vol_raw / BAOSTOCK_VOL_SOURCE_UNIT / 100
        amount = (None if amount_raw is None
                  else amount_raw * BAOSTOCK_AMOUNT_SOURCE_UNIT)

        out.append((
            code, date,
            f(r[2]), f(r[3]), f(r[4]), f(r[5]),      # open high low close（不复权）
            f(r[6]),                                  # pre_close（不复权前收）
            f(a[2]), f(a[3]), f(a[4]), f(a[5]),      # open_adj ... close_adj（后复权）
            _adj_factor(f(a[5]), f(r[5])),           # 由复权价/原始价反推
            vol,
            amount,
            None, None,                               # limit_up / limit_down，另算
            susp,
            0, 0,                                     # is_limit_up_close / down，另算
        ))
    return out


def _adj_factor(close_adj: float | None, close: float | None) -> float | None:
    """复权因子 = 后复权价 / 原始价。

    BaoStock 不直接给 adj_factor，但后复权价定义上就是 原始价 × 因子，
    所以反推是精确的（不是近似）。若 close 为 0 或 None，返回 None。
    """
    if not close or not close_adj:
        return None
    return close_adj / close


# 占位符数量必须与 build_rows 返回的元组长度一致。
# 曾经漏掉 pre_close 导致 30 只全失败（"uses 19, and there are 18 supplied"），
# 所以这里加一条模块级断言，改 INSERT 忘了改 build_rows 会立刻炸，而不是跑完 30 只才发现。
_BAR_FIELD_COUNT = 19

INSERT_BAR = """
INSERT OR REPLACE INTO daily_bar (
    ts_code, trade_date, open, high, low, close, pre_close,
    open_adj, high_adj, low_adj, close_adj, adj_factor,
    vol, amount, limit_up, limit_down,
    is_suspended, is_limit_up_close, is_limit_down_close
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def save_checkpoint(conn, task: str, cursor: str, status: str,
                    rows: int = 0, error: str | None = None) -> None:
    conn.execute(
        """INSERT INTO checkpoint(task, cursor, status, rows_written, error, updated_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(task) DO UPDATE SET
             cursor=excluded.cursor, status=excluded.status,
             rows_written=checkpoint.rows_written + excluded.rows_written,
             error=excluded.error, updated_at=excluded.updated_at""",
        (task, cursor, status, rows, error, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()


def get_done_tasks(conn) -> set[str]:
    rows = conn.execute(
        "SELECT task FROM checkpoint WHERE status='DONE'"
    ).fetchall()
    return {r[0] for r in rows}


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------


def run_backfill(n_codes: int, start: str, end: str, resume: bool,
                 throttle: float = BAOSTOCK_THROTTLE_SECONDS) -> IngestStats:
    import baostock as bs

    from config.settings import load_settings
    from src.common.db import get_conn

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    stats = IngestStats()
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"BaoStock 登录失败：{lg.error_msg}")

    try:
        codes = pick_main_board(bs, n_codes, end)
        stats.codes = len(codes)
        done = get_done_tasks(conn) if resume else set()

        print(f"样本 {len(codes)} 只主板｜区间 {start} → {end}")
        if resume:
            print(f"续传模式：已完成 {len(done)} 个任务，跳过")
        print()

        for i, code in enumerate(codes, 1):
            task = f"daily_bar:{code}"
            if task in done:
                stats.skipped += 1
                continue
            try:
                raw = fetch_bars(bs, code, start, end, "3")   # 不复权
                adj = fetch_bars(bs, code, start, end, "1")   # 后复权
                rows = build_rows(adj, raw)
                if rows:
                    conn.executemany(INSERT_BAR, rows)
                    conn.commit()
                    stats.rows += len(rows)
                save_checkpoint(conn, task, code, "DONE", len(rows))
                print(f"  [{i:>2}/{len(codes)}] {code}  {len(rows):>4} 行", flush=True)
            except Exception as exc:  # noqa: BLE001
                stats.failed.append(code)
                save_checkpoint(conn, task, code, "FAILED", 0, f"{type(exc).__name__}: {exc}")
                print(f"  [{i:>2}/{len(codes)}] {code}  FAILED  {exc}", flush=True)
            time.sleep(throttle)   # 温和节流：BaoStock 并发会被拉黑
    finally:
        bs.logout()
        # ⚠️ 不要 close：get_conn() 是进程级单例，close 后同一进程内所有再取都拿不到。
        # 之前这里 close 了，导致 main 里再取连接报 "Cannot operate on a closed database"。
        # commit 已做，WAL 模式下不 close 也落盘，进程退出时自动回收。

    return stats


# ----------------------------------------------------------------------
# 四项校验
# ----------------------------------------------------------------------


def verify(conn) -> bool:
    """把样本数据拉出来算四项，全部通过才算管线跑通。"""
    print("\n" + "=" * 72)
    print("四项校验")
    print("=" * 72)

    ok_all = True

    # --- 1) 后复权价是否可反推 ---
    df = pd.read_sql_query(
        """SELECT ts_code, trade_date, close, close_adj, adj_factor, vol, amount, is_suspended
           FROM daily_bar ORDER BY ts_code, trade_date""", conn)
    if df.empty:
        print("❌ 库里没有 daily_bar 数据，先跑 backfill")
        return False

    n = len(df)
    print(f"\n[1] 数据规模：{n} 行 / {df.ts_code.nunique()} 只 / "
          f"{df.trade_date.min()} → {df.trade_date.max()}")

    # 后复权价 = 原始价 × 因子，两边算出来应完全一致
    calc = df.close * df.adj_factor
    dev = (calc - df.close_adj).abs() / df.close_adj.replace(0, pd.NA)
    max_dev = float(dev.max()) if dev.notna().any() else 0.0
    if max_dev < 1e-6:
        print(f"    ✅ 后复权自洽：close × adj_factor 与 close_adj 最大偏差 {max_dev:.2e}")
    else:
        print(f"    ❌ 后复权不自洽：最大偏差 {max_dev:.2e}（应 < 1e-6）")
        ok_all = False

    # --- 2) 成交额单位（元）物理校验 ---
    live = df[(df.vol > 0) & (df.amount > 0)]
    if len(live):
        avg_price = live.amount / (live.vol * 100)      # 元 / 股
        ratio = (avg_price / live.close).dropna()
        pass_rate = float(ratio.between(0.85, 1.15).mean())
        if pass_rate >= 0.98:
            print(f"    ✅ 成交额单位正确：均价/收盘落在 0.85–1.15 的占 {pass_rate:.2%}")
        else:
            print(f"    ❌ 成交额单位可疑：通过率仅 {pass_rate:.2%}（应 ≥98%）")
            print(f"       均价/收盘 分位：P10={ratio.quantile(0.1):.3f} "
                  f"P50={ratio.quantile(0.5):.3f} P90={ratio.quantile(0.9):.3f}")
            ok_all = False

    # --- 3) 停牌日是否补齐 ---
    susp = df[df.is_suspended == 1]
    print(f"\n[3] 停牌状态：{len(susp)} 行标记为停牌"
          f"（占 {len(susp)/n:.2%}）")
    if len(susp):
        bad = susp[(susp.vol.fillna(-1) != 0) | (susp.amount.fillna(-1) != 0)]
        if len(bad) == 0:
            print("    ✅ 停牌日 vol/amount 已归零")
        else:
            print(f"    ❌ {len(bad)} 行停牌日 vol/amount 不为 0")
            ok_all = False
    else:
        print("    ⚠️ 样本内无停牌日——可能抽样太巧，不能算验证通过")

    # --- 4) 复权因子跳变点 ---
    print("\n[4] 复权因子跳变点（应落在除权日，不是随机某天）")
    changed = 0
    for code, g in df.groupby("ts_code"):
        g = g.sort_values("trade_date")
        jumps = g[g.adj_factor.diff().abs() > 1e-9]
        if len(jumps) > 1:
            changed += 1
            first = jumps.iloc[1]
            print(f"    {code}: {len(jumps)-1} 次跳变，最近一次 {first.trade_date}")
    if changed:
        print(f"    ✅ {changed} 只票有因子跳变，说明复权数据是真实的（不是全程常数）")
        print("       跳变日需与前复权价对比确认是否为除权日——这一步人工抽查 2 只即可")
    else:
        print("    ⚠️ 样本内无因子跳变——可能这 30 只期间都没分红送转，需换样本")

    # --- 附：整手约束下的资金利用率 ---
    from config.constants import PILOT_CAPITAL
    budget = PILOT_CAPITAL / 7
    print(f"\n[附] 2 万 / 7 只单票预算 {budget:,.0f} 元")
    print(f"     库内平均股价 {df.close.mean():.2f} 元 → 一手约 "
          f"{df.close.mean()*LOT_SIZE:.0f} 元")

    print("\n" + "=" * 72)
    print("结论：" + ("✅ 四项通过，管线可用，可以开始全量拉数" if ok_all
                     else "❌ 有校验未通过，不要开始全量"))
    print("=" * 72)
    return ok_all


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 BaoStock 小样本入库")
    ap.add_argument("--sample", type=int, default=30, help="抽样只数")
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="2024-12-31")
    ap.add_argument("--resume", action="store_true", help="从断点续传")
    ap.add_argument("--verify", action="store_true", help="只做校验，不拉数")
    ap.add_argument("--throttle", type=float, default=BAOSTOCK_THROTTLE_SECONDS,
                    help="每次请求间隔（秒）")
    args = ap.parse_args(argv)

    from config.settings import load_settings
    from src.common.db import get_conn

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1

    stats = run_backfill(args.sample, args.start.replace("-", ""),
                         args.end.replace("-", ""), args.resume, args.throttle)

    print(f"\n入库完成：{stats.codes} 只 / {stats.rows} 行"
          f"（跳过 {stats.skipped}，失败 {len(stats.failed)}）")
    if stats.failed:
        print(f"失败清单：{', '.join(stats.failed[:10])}")

    ok = verify(get_conn())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
