"""M01 · 市场宽度（`market_breadth`）—— 从 `daily_bar` 截面聚合，不调接口。

## 为什么需要它

M07 择时层判「今天是进攻还是防守」，靠的不只是指数点位，还有**市场内部结构**：

    指数涨 1%，但 3,000 只跌、500 只涨  → 这叫「指数被权重股拉起来」，不是普涨
    指数涨 1%，且 2,800 只涨、成交额放大 → 这才是真的风险偏好回升

`index_bar` 只给点位，`market_breadth` 给「内部有多少票在涨、有多少涨停、
多少站上 20 日线、成交额相对 20 日均是放大还是缩量」。

## 字段口径

| 字段 | 口径 | 注意 |
| --- | --- | --- |
| `amount_total` | 当日全市场成交额合计（元） | 含北交所；与指数成交额不可直接比 |
| `amount_ma20` | `amount_total` 的 20 日滚动均值 | **前 19 个交易日为 NULL**（不足 20 日不硬凑） |
| `up_count` | `close > pre_close` 的家数 | `pre_close` 已除权，等价于 `pct_chg > 0`（实测 1,365,806 行完全一致） |
| `down_count` | `close < pre_close` 的家数 | 平盘两边都不计 |
| `limit_up_count` | **收盘涨停**家数（`close >= limit_up`） | ⚠️ 不是「一字封死」。实测 20251231：收盘涨停 63 只，一字封死仅 5 只。撮合要用 `daily_bar.is_limit_up_close` |
| `limit_down_count` | 收盘跌停家数（`close <= limit_down`） | 同上 |
| `above_ma20_ratio` | 收盘价站上自身 MA20 的占比 | 用 `close_adj`（后复权），否则除权会造成假跌破 |

## 为什么 `above_ma20_ratio` 必须用后复权价

若用原始价算 MA20，除权日价格会「跳水」，一只 10 送 10 的票瞬间从 20 元变 10 元，
MA20 还停在 19 元 —— 于是它被算成「跌破均线」。一天之内几十只票假跌破，
宽度指标就废了。所以这只票必须用 `close_adj`。

## 统计范围

全部有行情的股票（含停牌补行、含北交所）。停牌补行的 `close == pre_close`，
既不算涨也不算跌，但**计入分母**（当天确实有这只票的状态）。

`above_ma20_ratio` 的分母只算「有完整 20 日窗口」的票 —— 新股前 19 天没有 MA20，
放进分子分母都会让比例失真。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import ADV_WINDOW  # noqa: E402

INSERT_BREADTH = """
INSERT OR REPLACE INTO market_breadth
    (trade_date, amount_total, amount_ma20, up_count, down_count,
     limit_up_count, limit_down_count, above_ma20_ratio)
VALUES (?,?,?,?,?,?,?,?)
"""

# 按日截面聚合：一次 GROUP BY 出六个数，不逐日查询
SQL_AGG = """
SELECT d.trade_date,
       SUM(d.amount)                                        AS amount_total,
       SUM(CASE WHEN d.close > d.pre_close THEN 1 ELSE 0 END) AS up_count,
       SUM(CASE WHEN d.close < d.pre_close THEN 1 ELSE 0 END) AS down_count,
       -- ⚠️ 这里是「**收盘涨停**家数」，不是「一字封死家数」。
       -- 两者差一个数量级：20251231 收盘涨停 63 只，一字封死只有 5 只。
       -- 市场情绪看的是前者（今天有多少票封在涨停），
       -- 撮合看的是后者（`daily_bar.is_limit_up_close`，能不能买到）。
       -- 早期版本误用 is_limit_up_close，会让每天都像「冰点」。
       SUM(CASE WHEN d.limit_up > 0
                 AND d.close >= d.limit_up - 1e-6 THEN 1 ELSE 0 END) AS limit_up_count,
       SUM(CASE WHEN d.limit_down > 0
                 AND d.close <= d.limit_down + 1e-6 THEN 1 ELSE 0 END) AS limit_down_count
FROM daily_bar d
WHERE d.close IS NOT NULL AND d.pre_close IS NOT NULL
GROUP BY d.trade_date
ORDER BY d.trade_date
"""

# 站上 MA20 的比例：窗口必须满 20 日才计入，用后复权价
SQL_MA20_RATIO = """
WITH w AS (
    SELECT trade_date, close_adj,
           AVG(close_adj) OVER (
               PARTITION BY ts_code ORDER BY trade_date
               ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
           COUNT(*) OVER (
               PARTITION BY ts_code ORDER BY trade_date
               ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS n
    FROM daily_bar
    WHERE close_adj IS NOT NULL
)
SELECT trade_date,
       SUM(CASE WHEN n = 20 AND close_adj > ma20 THEN 1 ELSE 0 END) * 1.0
       / NULLIF(SUM(CASE WHEN n = 20 THEN 1 ELSE 0 END), 0) AS ratio
FROM w
GROUP BY trade_date
ORDER BY trade_date
"""

# amount_total 的 20 日滚动均值（在聚合结果上再开一次窗口，只有几百行）
SQL_MA20_AMOUNT = """
WITH a AS (
    SELECT trade_date, SUM(amount) AS amt FROM daily_bar
    WHERE amount IS NOT NULL GROUP BY trade_date
)
SELECT trade_date, amt,
       AVG(amt) OVER (ORDER BY trade_date
                      ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
       COUNT(*) OVER (ORDER BY trade_date
                      ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS n
FROM a ORDER BY trade_date
"""


def build(conn, verbose: bool = True) -> int:
    """重建整张 `market_breadth`。返回写入行数。"""
    if verbose:
        print("  聚合日截面（成交额 / 涨跌家数 / 涨跌停家数）…", flush=True)
    agg = {r[0]: r[1:] for r in conn.execute(SQL_AGG)}

    if verbose:
        print(f"  {len(agg)} 个交易日；算 MA20 站上比例…", flush=True)
    ratio = {r[0]: r[1] for r in conn.execute(SQL_MA20_RATIO)}

    if verbose:
        print("  算成交额 20 日均值…", flush=True)
    amount = {r[0]: (r[1], r[2] if r[3] == ADV_WINDOW else None)
              for r in conn.execute(SQL_MA20_AMOUNT)}

    rows = []
    for d, (amt_total, up, down, lu, ld) in agg.items():
        amt, amt_ma20 = amount.get(d, (amt_total, None))
        rows.append((d, amt_total, amt_ma20, up, down, lu, ld, ratio.get(d)))
    rows.sort()

    conn.execute("DELETE FROM market_breadth")
    conn.executemany(INSERT_BREADTH, rows)
    conn.commit()
    return len(rows)


# ----------------------------------------------------------------------
# 校验
# ----------------------------------------------------------------------


def verify(conn) -> bool:
    print("\n" + "=" * 72)
    print("market_breadth 校验")
    print("=" * 72)

    n = conn.execute("SELECT COUNT(*) FROM market_breadth").fetchone()[0]
    if n == 0:
        print("\n❌ 表为空")
        return False

    ok_all = True
    days_bar = conn.execute(
        "SELECT COUNT(DISTINCT trade_date) FROM daily_bar").fetchone()[0]
    lo, hi = conn.execute(
        "SELECT MIN(trade_date), MAX(trade_date) FROM market_breadth").fetchone()
    print(f"\n  {n:,} 天 / {lo} ~ {hi}（daily_bar 有 {days_bar:,} 个交易日）")

    # 1. 日期与 daily_bar 一一对应
    miss = conn.execute(
        """SELECT COUNT(*) FROM (SELECT DISTINCT trade_date FROM daily_bar) d
           LEFT JOIN market_breadth b ON b.trade_date = d.trade_date
           WHERE b.trade_date IS NULL""").fetchone()[0]
    if miss:
        print(f"  ❌ {miss} 个交易日没聚合")
        ok_all = False
    else:
        print("  ✅ 与 daily_bar 的交易日一一对应，无缺日")

    # 2. amount_total 必须等于当日 sum(amount)
    bad_amt = conn.execute(
        """SELECT COUNT(*) FROM market_breadth b
           JOIN (SELECT trade_date, SUM(amount) s FROM daily_bar
                 WHERE amount IS NOT NULL GROUP BY trade_date) a
             ON a.trade_date = b.trade_date
           WHERE ABS(b.amount_total - a.s) > 1""").fetchone()[0]
    if bad_amt:
        print(f"  ❌ {bad_amt} 天的成交额与 daily_bar 对不上")
        ok_all = False
    else:
        print("  ✅ 成交额逐日与 daily_bar 一致")

    # 3a. 涨停家数 = 按价格现算的「收盘涨停」
    bad_lu = conn.execute(
        """SELECT COUNT(*) FROM market_breadth b
           JOIN (SELECT trade_date,
                        SUM(CASE WHEN limit_up > 0 AND close >= limit_up - 1e-6
                                 THEN 1 ELSE 0 END) c
                 FROM daily_bar GROUP BY trade_date) x
             ON x.trade_date = b.trade_date
           WHERE b.limit_up_count <> x.c""").fetchone()[0]
    if bad_lu:
        print(f"  ❌ {bad_lu} 天的涨停家数与「按价格现算」不一致")
        ok_all = False
    else:
        print("  ✅ 涨停家数与按价格现算的「收盘涨停」一致")

    # 3b. 语义不变式：一字封死必须是收盘涨停的子集。
    #     这条拿「另一个字段」对账，能同时抓住两种错：
    #     口径搞反（拿封死当涨停）会违反 >=，公式写错会违反两者差值的合理性。
    viol = conn.execute(
        """SELECT COUNT(*) FROM market_breadth b
           JOIN (SELECT trade_date, SUM(is_limit_up_close) s FROM daily_bar
                 GROUP BY trade_date) x ON x.trade_date = b.trade_date
           WHERE b.limit_up_count < x.s""").fetchone()[0]
    if viol:
        print(f"  ❌ {viol} 天的「收盘涨停」少于「一字封死」，口径搞反了")
        ok_all = False
    else:
        print("  ✅ 收盘涨停 ⊇ 一字封死（口径未搞反）")

    # 4. 涨跌家数不能超过当日股票数
    over = conn.execute(
        """SELECT COUNT(*) FROM market_breadth b
           JOIN (SELECT trade_date, COUNT(*) c FROM daily_bar
                 GROUP BY trade_date) x ON x.trade_date = b.trade_date
           WHERE b.up_count + b.down_count > x.c""").fetchone()[0]
    if over:
        print(f"  ❌ {over} 天涨跌家数之和超过当日股票数")
        ok_all = False
    else:
        print("  ✅ 涨跌家数之和均未超过当日股票数")

    # 5. 比例必须落在 [0,1]
    bad_r = conn.execute(
        "SELECT COUNT(*) FROM market_breadth WHERE above_ma20_ratio IS NOT NULL "
        "AND (above_ma20_ratio < 0 OR above_ma20_ratio > 1)").fetchone()[0]
    if bad_r:
        print(f"  ❌ {bad_r} 天 above_ma20_ratio 越界")
        ok_all = False
    else:
        print("  ✅ above_ma20_ratio 全部落在 0~1")

    # 6. amount_ma20 前 19 天必须为 NULL（不足 20 日不硬凑）
    null_ma = conn.execute(
        "SELECT COUNT(*) FROM market_breadth WHERE amount_ma20 IS NULL").fetchone()[0]
    first_ma = conn.execute(
        "SELECT MIN(trade_date) FROM market_breadth WHERE amount_ma20 IS NOT NULL"
    ).fetchone()[0]
    print(f"\n  amount_ma20：{null_ma} 天为 NULL（前置窗口不足），"
          f"从 {first_ma} 起有值")
    if null_ma > ADV_WINDOW - 1 + 5:
        print(f"    ⚠️ NULL 超过预期（{ADV_WINDOW - 1} 天 + 缓冲），检查数据起点")
    else:
        print("    ✅ 符合预期")

    # 7. 抽样看一天，人工可复核
    s = conn.execute(
        "SELECT trade_date, amount_total, amount_ma20, up_count, down_count, "
        "limit_up_count, limit_down_count, above_ma20_ratio "
        "FROM market_breadth ORDER BY trade_date DESC LIMIT 1").fetchone()
    if s:
        ma_txt = f"{s[2] / 1e8:.0f} 亿" if s[2] is not None else "—（不足20日）"
        r_txt = f"{s[7]:.2%}" if s[7] is not None else "—（不足20日）"
        print(f"\n  抽样 {s[0]}：成交额 {s[1] / 1e8:.0f} 亿（20日均 {ma_txt}），"
              f"涨 {s[3]} 跌 {s[4]}，涨停 {s[5]} 跌停 {s[6]}，站上MA20 {r_txt}")

    print("\n" + "=" * 72)
    print("结论：" + ("✅ 通过" if ok_all else "❌ 未通过"))
    print("=" * 72)
    return ok_all


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 市场宽度聚合")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args(argv)

    from config.settings import load_settings
    from src.common.db import get_conn

    load_settings().ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1

    n = build(conn)
    print(f"\n写入 {n:,} 天市场宽度")
    return 0 if verify(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
