"""M01 · 股票池月末快照（Step 7）。

## 为什么是「快照」而不是「每天实时算」

如果每天按当日成交额重算池子，会出现这种情形：

    某票今天成交额破 5000 万 → 今天在池子里
    昨天成交额 4800 万      → 昨天不在池子里

回测在**昨天**是买不到它的，但系统只看到「今天它在池里」，
于是允许自己昨天买入 —— 这是**隐性前视偏差**，且不会报错。

月末快照 + 期内固定，等于模拟真实约束：**月初就定好这个月能碰哪些票**，
当月不再变。策略只能在月初名单里选，跳不出去。

## 过滤顺序（先便宜后贵）

    1. 板块 = 主板          （EXCLUDE_GEM / EXCLUDE_BSE）
    2. 当日非停牌           （EXCLUDE_SUSPENDED）
    3. 当日非 ST/*ST/退市整理（EXCLUDE_ST，**按时点**查 st_period）
    4. 上市 ≥ MIN_LIST_DAYS 天
    5. 20 日均成交额 ≥ MIN_AVG_AMOUNT_20D
    6. 总市值 ≥ POOL_MIN_TOTAL_MV

第 3 条是这里最容易被做错的一条：`stock_basic.is_st` 只有今天的值，
用它回测 2024 年会把「2025 年才戴帽」的票提前排除、
把「2025 年已摘帽」的票错误放进来。必须查 `st_period`。

## 快照缺失时抛异常，不回退实时算

`load_pool_snapshot` 找不到快照就抛 `LookupError`。
**不许回退到「按当日数据现算」** —— 那正好把上面说的前视偏差又装回来了，
而且回退是静默的，回测照跑，结果悄悄失真。

宁可让回测在第一天就崩，也不要它跑出一份看起来正常的错结果。

## 第一个快照要提前准备

回测起始日所在月份**上一个月的月末**就必须有快照。

    回测 20240102 起 → 需要 20231229（12 月最后一个交易日）的快照
    → 该快照要 20 个交易日的成交额 → 数据起点必须早于 2024 年

所以拉数起始日要早于回测起始日（`POOL_SNAPSHOT_LEAD_DAYS = 60`）。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    ADV_WINDOW,
    BOARD_MAIN,
    MIN_AVG_AMOUNT_20D,
    MIN_LIST_DAYS,
    POOL_MIN_TOTAL_MV,
)
from src.m01_ingest.st_period import st_set_from_table  # noqa: E402

INSERT_SNAPSHOT = """
INSERT OR REPLACE INTO pool_snapshot (snapshot_date, ts_code, reason)
VALUES (?,?,?)
"""

# 池子规模的合理区间（外部常识基准，用来发现「过滤条件写错」）
# 2024 年 A 股主板约 3,400 只；六条过滤后通常在 800–2,200 之间。
# 若结果是个位数或接近主板总数，说明某条过滤没生效。
MIN_REASONABLE_POOL = 100
MAX_REASONABLE_POOL = 3200


def trading_days(conn, start: str, end: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT cal_date FROM trade_cal WHERE is_open=1 AND cal_date BETWEEN ? AND ? "
        "ORDER BY cal_date", (start, end))]


def month_end_days(conn, start: str, end: str) -> list[str]:
    """区间内每个月的最后一个交易日。"""
    return [r[0] for r in conn.execute(
        "SELECT MAX(cal_date) FROM trade_cal WHERE is_open=1 AND cal_date BETWEEN ? AND ? "
        "GROUP BY substr(cal_date,1,6) ORDER BY 1", (start, end))]


def _shift_days(date: str, days: int) -> str:
    d = datetime.strptime(date, "%Y%m%d")
    return (d + timedelta(days=days)).strftime("%Y%m%d")


def prev_month(date: str) -> str:
    """上一个月的 YYYYMM（用于校验快照月份）。"""
    d = datetime.strptime(date, "%Y%m%d")
    first = d.replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y%m")


def adv_map(conn, snapshot_date: str, window: int = ADV_WINDOW) -> dict[str, float]:
    """截至快照日（含）最近 `window` 个交易日的日均成交额。"""
    days = trading_days(conn, "19900101", snapshot_date)[-window:]
    if len(days) < window:
        raise ValueError(
            f"{snapshot_date} 往前只有 {len(days)} 个交易日，不足 {window} 日 —— "
            f"拉数起点太晚，算不出 20 日均成交额")
    marks = ",".join("?" * len(days))
    return {code: amt for code, amt in conn.execute(
        f"SELECT ts_code, AVG(amount) FROM daily_bar "
        f"WHERE trade_date IN ({marks}) AND amount > 0 GROUP BY ts_code", days)}


def candidates(conn, snapshot_date: str) -> tuple[list[tuple], dict]:
    """算出某月末的池子。返回 ([(ts_code, reason)], 剔除统计)。"""
    list_cutoff = _shift_days(snapshot_date, -MIN_LIST_DAYS)
    adv = adv_map(conn, snapshot_date)
    st_today = st_set_from_table(conn, snapshot_date)

    rows = conn.execute(
        """SELECT d.ts_code, d.amount, b.board, b.list_date, b.name,
                  (SELECT total_mv FROM daily_basic v
                    WHERE v.ts_code = d.ts_code AND v.trade_date = d.trade_date) AS mv
           FROM daily_bar d
           JOIN stock_basic b ON b.ts_code = d.ts_code
           WHERE d.trade_date = ? AND d.is_suspended = 0""",
        (snapshot_date,)).fetchall()

    out: list[tuple] = []
    cut = {"非主板": 0, "ST/退市整理": 0, "上市不足": 0, "成交额不足": 0,
           "市值不足": 0, "无市值数据": 0, "无ADV": 0}

    for code, _amt, board, list_date, name, mv in rows:
        if board != BOARD_MAIN:
            cut["非主板"] += 1
            continue
        if code in st_today:
            cut["ST/退市整理"] += 1
            continue
        if not list_date or list_date > list_cutoff:
            cut["上市不足"] += 1
            continue
        a = adv.get(code)
        if a is None:
            cut["无ADV"] += 1
            continue
        if a < MIN_AVG_AMOUNT_20D:
            cut["成交额不足"] += 1
            continue
        if mv is None:
            cut["无市值数据"] += 1
            continue
        if mv < POOL_MIN_TOTAL_MV:
            cut["市值不足"] += 1
            continue
        out.append((code, f"adv={a / 1e8:.2f}亿 mv={mv / 1e8:.0f}亿"))

    out.sort()
    stats = {"universe": len(rows), "kept": len(out), **cut}
    return out, stats


def build_pool_snapshot(conn, snapshot_date: str, verbose: bool = True) -> int:
    """生成并写入某月末的池子快照。返回入池数量。"""
    rows, stats = candidates(conn, snapshot_date)
    conn.executemany(INSERT_SNAPSHOT,
                     [(snapshot_date, code, reason) for code, reason in rows])
    conn.commit()
    if verbose:
        print(f"  {snapshot_date}: 主板可交易 {stats['universe']:,} → 入池 "
              f"{stats['kept']:,}｜剔除 非主板 {stats['非主板']:,} "
              f"ST {stats['ST/退市整理']:,} 上市不足 {stats['上市不足']:,} "
              f"成交额 {stats['成交额不足']:,} 市值 {stats['市值不足']:,} "
              f"无MV {stats['无市值数据']:,}", flush=True)
    return len(rows)


def backfill(conn, start: str, end: str) -> list[str]:
    """批量生成区间内所有月末快照，返回快照日期列表。"""
    days = month_end_days(conn, start, end)
    print(f"pool_snapshot: {len(days)} 个月末快照（{start} ~ {end}）")
    for d in days:
        try:
            build_pool_snapshot(conn, d)
        except Exception as exc:  # noqa: BLE001
            print(f"  {d} FAILED {exc}")
    return days


def load_pool_snapshot(conn, trade_date: str) -> list[str]:
    """取该交易日所属月份的池子快照。

    ⛔ 找不到就抛 LookupError，**不回退到实时计算**。
    回退会把前视偏差装回来，而且是静默的 —— 回测照跑，结果悄悄失真。
    """
    # 语义：**上一个月末**的快照，供本月使用（M01 §7.3.1）。
    #
    # ⛔ 不能写成「snapshot_date <= 当日 里最新的那个」：
    # 当 trade_date 本身就是月末（如 20251231）时，那样会取到**当月自己的**快照，
    # 而这份快照是用 20251231 收盘后的数据算的 —— 用它决定 20251231 买什么，
    # 等于当天收盘后拿到明天才知道的名单再回头买当天，是同日内的前视。
    want = prev_month(trade_date)
    row = conn.execute(
        "SELECT MAX(snapshot_date) FROM pool_snapshot WHERE substr(snapshot_date,1,6)=?",
        (want,)).fetchone()
    if not row or not row[0]:
        latest = conn.execute("SELECT MAX(snapshot_date) FROM pool_snapshot").fetchone()
        if not latest or not latest[0]:
            raise LookupError(
                f"{trade_date} 之前没有任何池子快照。先在回测起始月的上一月末生成"
                f"（见 M01 §7.3.1）；不要回退到实时计算。")
        raise LookupError(
            f"{trade_date} 需要 {want} 的月末快照，但库里没有这个月，"
            f"最近的是 {latest[0]}。缺快照不能拿更早的顶替 —— "
            f"那份名单是按更早的成交额算的，在当月继续生效等于允许买入"
            f"已不达标的票，一样是前视。")
    snap = row[0]
    return [r[0] for r in conn.execute(
        "SELECT ts_code FROM pool_snapshot WHERE snapshot_date=? ORDER BY ts_code",
        (snap,))]


# ----------------------------------------------------------------------
# 校验
# ----------------------------------------------------------------------


def verify(conn) -> bool:
    """校验快照：规模合理 + 无 ST + 无停牌 + 无缺月。"""
    print("\n" + "=" * 72)
    print("pool_snapshot 校验")
    print("=" * 72)

    n = conn.execute("SELECT COUNT(*) FROM pool_snapshot").fetchone()[0]
    if n == 0:
        print("\n❌ 表为空")
        return False
    snaps = [r[0] for r in conn.execute(
        "SELECT DISTINCT snapshot_date FROM pool_snapshot ORDER BY 1")]
    print(f"\n  {len(snaps)} 个快照 / {n:,} 条入池记录 / {snaps[0]} ~ {snaps[-1]}")

    ok_all = True

    # 1. 规模合理
    print("\n  各快照规模（合理区间 100–3200）：")
    sizes = conn.execute(
        "SELECT snapshot_date, COUNT(*) FROM pool_snapshot GROUP BY 1 ORDER BY 1"
    ).fetchall()
    bad_size = [(d, c) for d, c in sizes if not (MIN_REASONABLE_POOL <= c <= MAX_REASONABLE_POOL)]
    for d, c in sizes[:3]:
        print(f"    {d}: {c:,} 只")
    print(f"    ... 共 {len(sizes)} 个，最小 {min(c for _, c in sizes):,} / "
          f"最大 {max(c for _, c in sizes):,}")
    if bad_size:
        print(f"    ❌ {len(bad_size)} 个快照规模异常（过滤条件可能没生效）：{bad_size[:5]}")
        ok_all = False
    else:
        print("    ✅ 全部在合理区间")

    # 2. 池内不能有 ST（另用「涨跌停价反推」这个独立口径复核，不用 st_period 自证）
    print("\n  池内 ST 复核（独立口径：limit_up/pre_close≈5%）：")
    from src.m01_ingest.limits import resolve_board  # 局部导入避免循环
    from src.m01_ingest.st_period import st_set_from_limit_price

    leaks = 0
    checked = 0
    for d in snaps:
        st_by_price, _ = st_set_from_limit_price(conn, d)
        if not st_by_price:
            continue
        members = {r[0] for r in conn.execute(
            "SELECT ts_code FROM pool_snapshot WHERE snapshot_date=?", (d,))}
        checked += 1
        overlap = members & st_by_price
        if overlap:
            leaks += len(overlap)
            print(f"    ❌ {d}: 池内有 {len(overlap)} 只被旁证判为 ST：{sorted(overlap)[:3]}")
    if checked == 0:
        print("    ⚠️ 没有可用的旁证日期，跳过")
    elif leaks == 0:
        print(f"    ✅ {checked} 个快照全部无 ST 漏入")
    else:
        ok_all = False

    # 3. 池内不能有停牌
    susp = conn.execute(
        """SELECT COUNT(*) FROM pool_snapshot p
           JOIN daily_bar d ON d.ts_code = p.ts_code AND d.trade_date = p.snapshot_date
           WHERE d.is_suspended = 1""").fetchone()[0]
    print(f"\n  池内停牌：{susp} 条"
          + ("  ✅" if susp == 0 else "  ❌ 停牌股不该入池"))
    ok_all = ok_all and susp == 0

    # 4. 无缺月
    expect = month_end_days(conn, snaps[0], snaps[-1])
    missing = [d for d in expect if d not in set(snaps)]
    print(f"\n  月份连续性：应有 {len(expect)} 个，实际 {len(snaps)} 个")
    if missing:
        print(f"    ❌ 缺 {len(missing)} 个月末：{missing[:6]}")
        ok_all = False
    else:
        print("    ✅ 无缺月")

    print("\n" + "=" * 72)
    print("结论：" + ("✅ 通过" if ok_all else "❌ 未通过"))
    print("=" * 72)
    return ok_all


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 股票池月末快照")
    ap.add_argument("--start", default="20240101")
    ap.add_argument("--end", default="20251231")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--show", metavar="YYYYMMDD",
                    help="打印某个交易日的可用池子（验证 load_pool_snapshot）")
    args = ap.parse_args(argv)

    from config.settings import load_settings
    from src.common.db import get_conn

    load_settings().ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1
    if args.show:
        codes = load_pool_snapshot(conn, args.show)
        print(f"{args.show}: {len(codes)} 只")
        print("  " + " ".join(codes[:20]) + (" ..." if len(codes) > 20 else ""))
        return 0

    backfill(conn, args.start, args.end)
    return 0 if verify(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
