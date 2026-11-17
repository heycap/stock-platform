"""M01 · 交易日历入库（Step 1）。

## 为什么必须落库，不能每次实时查

M01 之前的做法是「需要交易日就调一次 `trade_cal` 接口」。三个问题：

1. **中转服务挂了就算不出哪天是交易日** —— 连"复盘历史"都做不到，
   因为日期序列依赖外部服务。
2. **历史无法复现** —— 交易所偶尔会调整交易日（如临时休市），
   若每次都查最新日历，同一段代码今天跑和明年跑可能得到不同日期集合。
3. **接口调用被白白浪费** —— 每个任务开头都要查一次，还占限流配额。

所以日历必须落库，且是一次拉宽、长期复用。

## 为什么只存 SSE 一份

`trade_cal` 表的主键是 `cal_date`，只能存一份日历。
上交所（SSE）、深交所（SZSE）、北交所（BSE）在 A 股实务中**交易日历一致**
（同一天开市/休市），所以存 SSE 一份即可。

若将来出现交易所休市不一致（历史上极少，如个别台风日深市休、沪市开），
那时才需要把主键改成 `(exchange, cal_date)` —— 属于破坏性变更，
要写迁移脚本。现在不做，但在坑表里留了记录。

## 分年拉，避免 `limit` 截断

`trade_cal` 返回的是**全部自然日**（含休市），一年 365 行。
若一次拉 2010–2026（约 6,200 行），会**超过 `limit` 上限 6000 被截断**，
且不报错 —— 与 `daily_bar` 那个坑同源。

所以按年分批拉，每年一次请求，每批 365 行左右，远离上限。

## 校验：靠年交易日数，不靠自己跟自己比

每年的 A 股交易日约 240–250 天（春节/国庆长假少的年份约 243，多的年份约 250）。
这个区间是**外部常识基准**，可以用来发现"某年数据缺失"。

反例（不能用的校验）：只检查 `MAX(cal_date) >= 某日` ——
那样即使中间缺了半年也照样通过。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import TUSHARE_MAX_LIMIT  # noqa: E402
from src.m01_ingest.pipeline import fnum, save_checkpoint  # noqa: E402

INSERT_CAL = """
INSERT OR REPLACE INTO trade_cal (cal_date, is_open, pretrade_date)
VALUES (?,?,?)
"""

# 拉取范围：比回测区间宽，留出补年份的余量。
# 上限 2026 是因为当前是 2026 年，往后没数据。
DEFAULT_START_YEAR = 2010
DEFAULT_END_YEAR = 2026

# A 股年交易日数的合理区间（外部常识基准，非自洽校验）
MIN_OPEN_DAYS_PER_YEAR = 235
MAX_OPEN_DAYS_PER_YEAR = 255


def fetch_year(client, year: int) -> list[tuple]:
    """拉某一年的日历。返回 (cal_date, is_open, pretrade_date)。"""
    resp = client.call("trade_cal", {
        "exchange": "SSE",
        "start_date": f"{year}0101",
        "end_date": f"{year}1231",
        "limit": TUSHARE_MAX_LIMIT,
    })
    rows = client.to_records(resp)
    out: list[tuple] = []
    for r in rows:
        cal = r.get("cal_date")
        if not cal:
            continue
        pre = r.get("pretrade_date")
        out.append((
            str(cal),
            1 if str(r.get("is_open")) == "1" else 0,
            (str(pre) if pre else None),
        ))
    return out


def run_calendar(client, conn, start_year: int, end_year: int) -> dict:
    """按年拉日历入库。返回 {year: 行数}。"""
    print(f"trade_cal: {start_year} ~ {end_year}，按年拉")
    stats: dict[int, int] = {}
    for year in range(start_year, end_year + 1):
        task = f"cal:{year}"
        try:
            rows = fetch_year(client, year)
            if not rows:
                print(f"  {year} 返回 0 行")
                continue
            conn.executemany(INSERT_CAL, rows)
            conn.commit()
            n_open = sum(1 for r in rows if r[1] == 1)
            stats[year] = len(rows)
            save_checkpoint(conn, task, str(year), "DONE", len(rows))
            print(f"  {year}: {len(rows)} 天（其中交易日 {n_open}）", flush=True)
        except Exception as exc:  # noqa: BLE001
            save_checkpoint(conn, task, str(year), "FAILED", 0,
                            f"{type(exc).__name__}: {exc}")
            print(f"  {year} FAILED {exc}", flush=True)
    return stats


def verify(conn, expect: tuple[str, str] | None = None) -> bool:
    """校验：每年交易日数在合理区间 + 与 daily_bar 的日期互相对齐。

    两条都用**外部基准**：
        1. 年交易日数 235–255（A 股常识）
        2. `daily_bar` 里出现的每个日期，在 `trade_cal` 里必须是交易日
           —— 这是"两个独立来源互证"，不是自己跟自己比
    """
    print("\n" + "=" * 72)
    print("trade_cal 校验")
    print("=" * 72)

    total = conn.execute("SELECT COUNT(*) FROM trade_cal").fetchone()[0]
    if total == 0:
        print("\n❌ 表为空")
        return False

    lo, hi = conn.execute(
        "SELECT MIN(cal_date), MAX(cal_date) FROM trade_cal").fetchone()
    print(f"\n  总计 {total:,} 天 / {lo} ~ {hi}")

    ok_all = True

    # --- 1. 每年交易日数 ---
    print("\n  各年交易日数（合理区间 235–255）：")
    rows = conn.execute(
        "SELECT substr(cal_date,1,4) y, SUM(is_open) n FROM trade_cal "
        "GROUP BY y ORDER BY y").fetchall()
    for y, n in rows:
        if n == 0:
            continue
        if n < MIN_OPEN_DAYS_PER_YEAR or n > MAX_OPEN_DAYS_PER_YEAR:
            print(f"    ❌ {y}: {n} 天 —— 超出合理区间，可能缺数据")
            ok_all = False
        else:
            print(f"    ✅ {y}: {n} 天")

    # --- 2. daily_bar 的日期必须是交易日（双源互证）---
    print("\n  与 daily_bar 对齐（daily_bar 出现过的日期必须是交易日）：")
    bad = conn.execute(
        """SELECT DISTINCT d.trade_date FROM daily_bar d
           LEFT JOIN trade_cal c ON c.cal_date = d.trade_date
           WHERE c.cal_date IS NULL OR c.is_open = 0
           ORDER BY d.trade_date LIMIT 10""").fetchall()
    n_bad = conn.execute(
        """SELECT COUNT(DISTINCT d.trade_date) FROM daily_bar d
           LEFT JOIN trade_cal c ON c.cal_date = d.trade_date
           WHERE c.cal_date IS NULL OR c.is_open = 0""").fetchone()[0]
    if n_bad:
        print(f"    ❌ {n_bad} 个交易日不在日历中（或标为休市）：{[r[0] for r in bad]}")
        ok_all = False
    else:
        n_days = conn.execute(
            "SELECT COUNT(DISTINCT trade_date) FROM daily_bar").fetchone()[0]
        print(f"    ✅ daily_bar 的 {n_days} 个交易日全部在日历内且标为开市")

    # --- 3. pretrade_date 链连续（辅助检查，只提示）---
    print("\n  pretrade_date 链：", end="")
    gaps = conn.execute(
        """SELECT a.cal_date FROM trade_cal a
           JOIN trade_cal b ON b.cal_date = a.pretrade_date
           WHERE a.is_open = 1 AND a.cal_date > (SELECT MIN(cal_date) FROM trade_cal)
             AND b.is_open = 0 LIMIT 5""").fetchall()
    if gaps:
        print(f"⚠️ {len(gaps)} 处 pretrade_date 指向休市日：{[r[0] for r in gaps]}")
    else:
        print("✅ 开市日的前一交易日均指向开市日")

    # --- 4. 覆盖 daily_bar 区间 ---
    if expect:
        bar = conn.execute(
            "SELECT MIN(trade_date), MAX(trade_date) FROM daily_bar").fetchone()
        if bar[0]:
            print(f"\n  daily_bar 区间 {bar[0]} ~ {bar[1]}，"
                  f"日历覆盖 {lo} ~ {hi}")
            if lo <= bar[0] and hi >= bar[1]:
                print("    ✅ 日历完整覆盖 daily_bar 区间")
            else:
                print("    ❌ 日历未覆盖 daily_bar 区间")
                ok_all = False

    print("\n" + "=" * 72)
    print("结论：" + ("✅ 通过" if ok_all else "❌ 未通过"))
    print("=" * 72)
    return ok_all


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 交易日历入库")
    ap.add_argument("--start-year", type=int, default=DEFAULT_START_YEAR)
    ap.add_argument("--end-year", type=int, default=DEFAULT_END_YEAR)
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--throttle", type=float, default=1.0)
    args = ap.parse_args(argv)

    from config.settings import get_env, load_settings, require_tushare_token
    from src.common.db import get_conn
    from src.common.tushare_client import TushareClient

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1

    token = require_tushare_token()
    client = TushareClient(token, url=get_env("TUSHARE_API_URL") or
                           "http://tus.sxdata.top/tu_share/")
    client.throttle = args.throttle

    run_calendar(client, conn, args.start_year, args.end_year)
    print(f"\n本次请求 {client.calls} 次，撞限流 {client.rate_limits} 次")
    return 0 if verify(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
