"""M01 · ST 时点表（`st_period`）入库。

## 这张表解决什么问题

回测需要回答一个**时点问题**：

    某只股票，在 2024-01-02 那天，是不是 ST？

不是「今天是不是」。而 `stock_basic.is_st` 只有**今天的快照**。

用今天的状态去回测过去，会同时犯两个方向的错：

| 情形 | 2024 年初真实状态 | 用今天的名单会怎么判 | 后果 |
| --- | --- | --- | --- |
| 2024 年 ST、2025 年摘帽（约 60 只） | ST | 当成正常股 | **买进本该排除的高危股** |
| 2024 年后才戴帽（约 80 只） | 正常 | 被误排除 | 错过正常标的 |

这就是前视偏差。而且它**不报错**，只是让回测悄悄偏离现实。

## 为什么必须用 namechange

`daily` / `daily_basic` / `stk_limit` 都**没有** ST 标记，只有价格。
唯一带语义的是**股票名称变更史**：名称里出现 `ST` / `*ST` 的那段区间，就是风险警示期。

`namechange` 接口直接给区间：

    ts_code, name, start_date, end_date, ann_date, change_reason

`end_date` 已回填（只有当前名称那一行是 None），所以**不需要自己推区间**。

## 名称前缀的坑

历史上有「股改」和「未股改」前缀，会盖在 ST 前面：

    G*ST国农   （2006 股改期间）
    SST / S*ST （未股改）

所以判定不能只看 `name[:2] == 'ST'`，要先剥掉 `G` / `S` 前缀。

另外「退市整理期」的名称（如 `国华退`）不带 ST 字样，但同样是**绝对不能买**的状态，
用 `change_reason == '退市整理期'` 单独识别，记成 `st_type='退市整理'`。

## 双向校验（这是重点）

单靠自己跟自己对账（比如「表里有数据就算过」）没有意义。这里做**两个独立来源互证**：

1. **主源** `namechange` → 得到某日 ST 集合 A
2. **旁证** 用 `stk_limit` 反推 → 得到某日 ST 集合 B
   （主板 ST 涨跌幅 5%，`limit_up / pre_close ≈ 1.05`；正常股 ≈ 1.10）

A 与 B 的差异率必须很低，否则说明有一边错了。

**旁证只对主板可靠**：创业板/科创板 ST 是 ±20%、北交所 ±30%，
与正常股比值接近，反推没有区分力。所以校验只取主板代码。
且 2026-07-06 起主板 ST 改 10%，此后反推失效，校验只跑该日之前。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    NORMAL_LIMIT_RATIO_MAX,
    NORMAL_LIMIT_RATIO_MIN,
    LIMIT_PCT_ST_SWITCH_DATE,
    ST_LIMIT_RATIO_MAX,
    ST_LIMIT_RATIO_MIN,
    ST_SOURCE,
    TUSHARE_MAX_LIMIT,
)
from src.m01_ingest.pipeline import save_checkpoint  # noqa: E402

INSERT_ST = """
INSERT OR REPLACE INTO st_period
    (ts_code, start_date, end_date, st_type, reason, source)
VALUES (?,?,?,?,?,?)
"""

# limit 上限 6000；namechange 全量约 1.4 万行，必须分页
PAGE_SIZE = TUSHARE_MAX_LIMIT

# 主板代码前缀（用于 limit_price 旁证；ST 涨跌幅 5% 只在这几个板块成立）
MAIN_BOARD_PREFIX = ("60", "000", "001", "002", "003")

# 剥掉股改/未股改前缀后再判 ST：G*ST / S*ST / SST / GST
_ST_PATTERN = re.compile(r"^(?:S|G)?(\*ST|ST)")

# 未股改 S 股：以 S 开头，但后面不是 T（ST）也不是 *（S*ST）
_S_UNREFORMED = re.compile(r"^S(?!T|\*)")


def classify_name(name: str) -> str | None:
    """按名称判断风险警示类型。返回 'ST' / '*ST' / None。

    ⛔ 不能直接 `name.startswith('ST')`：`G*ST国农` 会漏判成正常股。
    """
    if not name:
        return None
    m = _ST_PATTERN.match(name.strip().upper())
    if not m:
        return None
    return "*ST" if m.group(1) == "*ST" else "ST"


def fetch_all_namechange(client) -> list[dict]:
    """分页拉全量名称变更史。返回原始记录列表。"""
    out: list[dict] = []
    offset = 0
    while True:
        resp = client.call("namechange", {"limit": PAGE_SIZE, "offset": offset})
        rows = client.to_records(resp)
        if not rows:
            break
        out.extend(rows)
        print(f"    offset={offset:<6} 取到 {len(rows)} 行（累计 {len(out)}）", flush=True)
        if len(rows) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    return out


def build_rows(records: list[dict],
               delist_map: dict[str, str] | None = None) -> tuple[list[tuple], dict[str, int]]:
    """把名称变更记录转成 st_period 行。返回 (rows, 统计)。

    ⚠️ `end_date` 为 NULL 只表示「名称之后再没变过」，**不等于「至今仍是 ST」**。
    已退市股票的最后一行为 NULL（名称定在「XX退」不再改），若不封闭区间，
    这些票会永远被当成「当前仍 ST」。

    实测：470 条 NULL 区间里有 **272 条属于已退市股**（如 `002731.SZ` 萃华退）。
    不封闭的话，做「2024-01-02 的 ST 集合」会多出 155 只早已退市的票，
    把真漏报淹在假多报里。

    修法：用 `stock_basic.delist_date` 封口。
    """
    delist_map = delist_map or {}
    rows: list[tuple] = []
    stat = {"total": len(records), "ST": 0, "*ST": 0, "退市整理": 0,
            "skipped": 0, "capped": 0}

    for r in records:
        code = r.get("ts_code")
        name = (r.get("name") or "").strip()
        start = r.get("start_date")
        end = r.get("end_date") or None
        reason = r.get("change_reason") or ""

        if not code or not start:
            stat["skipped"] += 1
            continue

        st_type = classify_name(name)
        if st_type is None and reason == "退市整理期":
            # 名称不带 ST（如「国华退」），但退市整理期同样必须排除
            st_type = "退市整理"

        if st_type is None:
            stat["skipped"] += 1
            continue

        # 未封闭的区间：退市股按退市日封口
        if end is None:
            dl = delist_map.get(code)
            if dl and dl > str(start):
                end = dl
                stat["capped"] += 1

        rows.append((code, str(start), (str(end) if end else None),
                     st_type, reason or None, ST_SOURCE))
        stat[st_type] += 1

    return rows, stat


def run_st_period(client, conn) -> dict[str, int]:
    """拉全量名称变更史 → 抽取风险警示区间 → 入库。"""
    print("namechange: 拉全量名称变更史")
    records = fetch_all_namechange(client)
    if not records:
        print("  ⚠️ 返回 0 行")
        return {}

    delist_map = {code: dl for code, dl in conn.execute(
        "SELECT ts_code, delist_date FROM stock_basic "
        "WHERE delist_date IS NOT NULL AND delist_date <> '00000000'")}
    print(f"  退市股 {len(delist_map):,} 只，用于给未封闭区间封口")
    rows, stat = build_rows(records, delist_map)
    conn.executemany(INSERT_ST, rows)
    conn.commit()

    print(f"\n  名称变更记录 {stat['total']:,} 条")
    print(f"  抽到风险警示区间 {len(rows):,} 条：")
    print(f"    ST（其他风险警示）  {stat['ST']:,}")
    print(f"    *ST（退市风险警示） {stat['*ST']:,}")
    print(f"    退市整理             {stat['退市整理']:,}")
    print(f"    非 ST 名称（跳过）   {stat['skipped']:,}")
    print(f"    其中按退市日封口     {stat['capped']:,}")

    save_checkpoint(conn, "st:namechange", "all", "DONE", len(rows))
    return stat


# ----------------------------------------------------------------------
# 校验
# ----------------------------------------------------------------------


def st_set_from_table(conn, trade_date: str,
                      st_types: tuple[str, ...] | None = None) -> set[str]:
    """从 st_period 取某日的风险警示集合。

    `st_types` 可按类型过滤，两类调用方需求不同：
      · **池子排除**（默认 None）：ST / *ST / 退市整理 **都排除** —— 三种都不能买
      · **涨跌停计算**：只取 ('ST','*ST')。退市整理期涨跌幅是 **10%**（主板），
        与 ST 的 5% 不同，混进来会把涨停价算低 1 分钱
        （实测 002089.SZ 20240327：数据源按 10% 给，按 5% 算会低一分钱）
    """
    sql = ("SELECT ts_code FROM st_period WHERE start_date <= ? "
           "AND (end_date IS NULL OR end_date >= ?)")
    params: list = [trade_date, trade_date]
    if st_types:
        sql += f" AND st_type IN ({','.join('?' * len(st_types))})"
        params.extend(st_types)
    return {r[0] for r in conn.execute(sql, params)}


def st_set_from_limit_price(conn, trade_date: str) -> tuple[set[str], set[str]]:
    """用 `limit_up / pre_close` 反推某日的 ST 集合（旁证 B）。

    只取主板：创/科/北的 ST 与正常股涨跌幅比值接近，反推没有区分力。
    返回 (判为 ST 的集合, 判为正常的集合)；落在两者之间的一律丢弃。
    """
    rows = conn.execute(
        "SELECT d.ts_code, d.pre_close, d.limit_up, b.name FROM daily_bar d "
        "LEFT JOIN stock_basic b ON b.ts_code = d.ts_code "
        "WHERE d.trade_date=? AND d.pre_close > 0 AND d.limit_up > 0 "
        "AND d.is_suspended = 0", (trade_date,)).fetchall()

    st, normal = set(), set()
    for code, pre, up, name in rows:
        if not code.startswith(MAIN_BOARD_PREFIX):
            continue
        # 未股改的 S 股（如 S佳通）涨跌幅也是 5%，会被误判成 ST。
        # 注意不能简单排除 name.startswith('S')：ST / S*ST 也以 S 开头。
        if name and _S_UNREFORMED.match(name):
            continue
        ratio = float(up) / float(pre)
        if ST_LIMIT_RATIO_MIN <= ratio <= ST_LIMIT_RATIO_MAX:
            st.add(code)
        elif NORMAL_LIMIT_RATIO_MIN <= ratio <= NORMAL_LIMIT_RATIO_MAX:
            normal.add(code)
    return st, normal


def verify(conn, trade_dates: list[str] | None = None) -> bool:
    """双向校验：namechange 结果 vs limit_price 反推。"""
    print("\n" + "=" * 72)
    print("st_period 校验")
    print("=" * 72)

    total = conn.execute("SELECT COUNT(*) FROM st_period").fetchone()[0]
    if total == 0:
        print("\n❌ 表为空")
        return False

    lo, hi = conn.execute(
        "SELECT MIN(start_date), MAX(start_date) FROM st_period").fetchone()
    n_code = conn.execute("SELECT COUNT(DISTINCT ts_code) FROM st_period").fetchone()[0]
    print(f"\n  总计 {total:,} 个区间 / {n_code:,} 只票 / 起始日 {lo} ~ {hi}")

    print("\n  类型分布：")
    for t, n in conn.execute(
            "SELECT st_type, COUNT(*) FROM st_period GROUP BY st_type ORDER BY 2 DESC"):
        print(f"    {t or '(空)':<8} {n:,}")

    # ---- 与 daily_bar 的日期对齐：ST 区间应落在有行情的日期内 ----
    bad = conn.execute(
        """SELECT COUNT(*) FROM st_period s
           WHERE NOT EXISTS (SELECT 1 FROM daily_bar d WHERE d.ts_code = s.ts_code)"""
    ).fetchone()[0]
    print(f"\n  st_period 里 {bad} 只票在 daily_bar 中无任何行情"
          + ("（正常：退市股/未上市）" if bad else ""))

    if trade_dates is None:
        # 取 2024/2025 每月第一个交易日，共 24 个采样点；2026-07-06 之后旁证失效
        trade_dates = [r[0] for r in conn.execute(
            """SELECT MIN(d.trade_date) FROM daily_bar d
               WHERE d.trade_date < ?
               GROUP BY substr(d.trade_date,1,6) ORDER BY 1""",
            (LIMIT_PCT_ST_SWITCH_DATE,)).fetchall()]

    print(f"\n  旁证比对（主板 limit_up/pre_close≈1.05 判 ST），采样 {len(trade_dates)} 天：")
    print("  ⚠️ 两侧都只取主板：创/科/北的 ST 涨跌幅是 20%/30%，与正常股比值接近，")
    print("     混进来会变成一堆假「多报」，把真的漏报淹掉。")
    tot_b = tot_hit = tot_miss = tot_extra = 0
    worst: list[tuple[str, int, int, int]] = []
    missed_codes: list[str] = []
    for d in trade_dates:
        # 只看「当天有可比涨跌停价」的票：停牌日无 limit_up、新股前 5 日无限制，
        # 这些票旁证判不出来，算进分母只会制造假「多报」。
        comparable = {r[0] for r in conn.execute(
            "SELECT ts_code FROM daily_bar WHERE trade_date=? AND pre_close > 0 "
            "AND limit_up > 0 AND is_suspended = 0", (d,))}
        a = {c for c in st_set_from_table(conn, d)
             if c.startswith(MAIN_BOARD_PREFIX) and c in comparable}
        b, _normal = st_set_from_limit_price(conn, d)
        if not b:
            continue
        miss_set = b - a
        extra_set = a - b
        tot_b += len(b)
        tot_hit += len(a & b)
        tot_miss += len(miss_set)
        tot_extra += len(extra_set)
        if miss_set and len(missed_codes) < 8:
            missed_codes.extend(sorted(miss_set)[:2])
        worst.append((d, len(b), len(miss_set), len(extra_set)))

    if tot_b == 0:
        print("    ⚠️ 旁证集合为空，无法比对")
        ok_ratio = False
        miss_rate = 1.0
    else:
        miss_rate = tot_miss / tot_b
        ok_ratio = miss_rate <= 0.05
        for d, nb, miss, extra in worst[:6]:
            print(f"    {d}: 旁证判 ST {nb:>3} 只｜表里漏 {miss:>2}｜表里多 {extra:>2}")
        print(f"    ... 共 {len(worst)} 天，累计旁证 {tot_b:,} 只次，"
              f"表内命中 {tot_hit:,}")
        print(f"    漏报 {tot_miss} 只次（{miss_rate:.1%}）｜多报 {tot_extra} 只次")
        if missed_codes:
            print(f"    漏报样例：{missed_codes[:6]}")
        print("    " + ("✅ 漏报率 ≤5%" if ok_ratio
                        else "❌ 漏报率 >5%，两源不一致，需人工核"))

    print("\n" + "=" * 72)
    ok = ok_ratio
    print("结论：" + ("✅ 通过" if ok else "❌ 未通过"))
    print("=" * 72)
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 ST 时点表入库")
    ap.add_argument("--verify", action="store_true", help="只校验不入库")
    ap.add_argument("--throttle", type=float, default=1.0)
    args = ap.parse_args(argv)

    from config.settings import get_env, load_settings, require_tushare_token
    from src.common.db import get_conn

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1

    token = require_tushare_token()
    from src.common.tushare_client import TushareClient
    client = TushareClient(token, url=get_env("TUSHARE_API_URL") or
                           "http://tus.sxdata.top/tu_share/")
    client.throttle = args.throttle

    run_st_period(client, conn)
    print(f"\n本次请求 {client.calls} 次，撞限流 {client.rate_limits} 次")
    return 0 if verify(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
