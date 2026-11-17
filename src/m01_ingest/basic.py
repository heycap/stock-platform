"""M01 · 证券主数据入库（T4）。

## 退市股为什么必须拉

回测的收益是"选中过的股票"的收益。如果库里只有今天还在市的股票，
那些后来退市的（往往跌到退市）就被系统性排除 —— **收益被高估，且不报错**。
所以 `stock_basic` 必须拉 `list_status='L'`（在市）和 `'D'`（退市）两份。

## 退市股取「两源交集」（2026-11-17 老板拍板）

Tushare 给 344 只、BaoStock 给 342 只，**不一致**。
老板决定：**取交集，不查差异**。

理由与代价（如实记录，不是合理化）：
    · 取交集 = 只用"两个源都承认退市"的股票，避免单源错误把在市股票误标为退市
    · 代价：最多丢 2 只。342/344 的差异相对总数 0.6%，
      对幸存者偏差的影响远小于"完全不拉退市股"（那会丢 100% 退市样本）
    · **不查差异**是有意识的取舍：查清要逐只比对上市/退市公告，收益远小于成本

**这条决策的前提是"两源差异足够小"。若将来差异放大到 5% 以上，这个前提失效，
必须回头查。代码里加了 `DELIST_DIVERGENCE_WARN` 告警阈值来兜这件事。**

## 交集只在退市股上做

在市股票（L）直接信 Tushare —— 在市与否是可观测的当下事实，
两源不一致的概率极低，且漏掉在市股会让池子变小、策略被无谓限制。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    BOARD_BSE,
    BOARD_GEM,
    BOARD_MAIN,
    BOARD_STAR,
    TUSHARE_MAX_LIMIT,
)

# Tushare stock_basic 的 market 值 → 我们的 board 常量
MARKET_TO_BOARD = {
    "主板": BOARD_MAIN,
    "创业板": BOARD_GEM,
    "科创板": BOARD_STAR,
    "北交所": BOARD_BSE,
}

# 两源退市股数量差异超过此比例就告警（说明"差异足够小"的前提可能失效）
DELIST_DIVERGENCE_WARN = 0.05

INSERT_BASIC = """
INSERT OR REPLACE INTO stock_basic (
    ts_code, name, industry, market, board,
    list_date, delist_date, is_st, st_update_date, updated_at
) VALUES (?,?,?,?,?,?,?,?,?,?)
"""


@dataclass
class BasicStats:
    listed: int = 0
    delisted_tushare: int = 0
    delisted_baostock: int = 0
    delisted_kept: int = 0        # 交集大小
    written: int = 0
    warnings: list[str] = field(default_factory=list)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fetch_tushare_basic(client, list_status: str) -> list[dict]:
    """拉 Tushare stock_basic。list_status: 'L' 在市 / 'D' 退市 / 'P' 暂停上市。

    ⚠️ **必须显式指定 fields**（2026-11-17 踩坑）：
        不传 `fields` 时，中转返回的默认字段里**没有 `delist_date`**
        （只有 ts_code/symbol/name/area/industry/cnspell/market/list_date/act_name/act_ent_type）。
        结果退市股全部写进去但 `delist_date` 为空，
        校验时被当成"在市"——总数 5918 只、退市 0 只，**看起来像数据拉全了**。

        这不是权限问题也不是限流，是字段白名单。显式传 fields 后
        `delist_date` 正常返回（000004.SZ → 20260714）。

        教训：**接口返回行的字段数变了，先怀疑字段白名单，不要先怀疑数据缺失。**
    """
    resp = client.call(
        "stock_basic",
        {"list_status": list_status, "limit": TUSHARE_MAX_LIMIT},
        fields="ts_code,name,industry,market,list_date,delist_date",
    )
    return client.to_records(resp)


def fetch_baostock_basic() -> list[dict]:
    """拉 BaoStock 全量证券列表。

    BaoStock 的 `query_stock_basic()` 返回所有股票（含已退市），字段：
        code, code_name, ipoDate, outDate, type, status
    status: '1' 上市 / '0' 退市。

    返回统一成 Tushare 的代码格式（600000.SH 而非 sh.600000），便于做交集。
    """
    import baostock as bs

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"BaoStock 登录失败：{lg.error_msg}")
    try:
        rs = bs.query_stock_basic()
        rows: list[list[str]] = []
        while (rs.error_code == "0") and rs.next():
            rows.append(rs.get_row_data())
    finally:
        bs.logout()

    out: list[dict] = []
    for r in rows:
        # code, code_name, ipoDate, outDate, type, status
        raw_code = r[0]
        if raw_code.startswith(("sh.", "sz.", "bj.")):
            ex, num = raw_code.split(".")
            ts_code = f"{num}.{ex.upper()}"
        else:
            continue
        out.append({
            "ts_code": ts_code,
            "code_name": r[1],
            "ipoDate": r[2],
            "outDate": r[3],
            "type": r[4],          # 1=股票 2=指数 3=其它
            "status": r[5],        # 1=上市 0=退市
        })
    return out


def build_rows(ts_listed: list[dict], ts_delisted: list[dict],
               bs_all: list[dict]) -> tuple[list[tuple], BasicStats]:
    """组装 stock_basic 行。退市股取两源交集。"""
    st = BasicStats()
    now = _now()

    # 在市：直接信 Tushare
    rows: list[tuple] = []
    listed_codes: set[str] = set()
    for r in ts_listed:
        code = r.get("ts_code")
        if not code:
            continue
        listed_codes.add(code)
        rows.append(_to_row(r, now, delisted=False))
    st.listed = len(rows)

    # 两源退市集合
    ts_d = {r["ts_code"]: r for r in ts_delisted if r.get("ts_code")}
    bs_d = {r["ts_code"]: r for r in bs_all
            if r.get("status") == "0" and r.get("type") == "1"}
    st.delisted_tushare = len(ts_d)
    st.delisted_baostock = len(bs_d)

    # 只在 BaoStock 里出现的退市股 —— 不采用（交集原则），但计数出来
    only_bs = set(bs_d) - set(ts_d)
    if only_bs:
        st.warnings.append(
            f"{len(only_bs)} 只退市股仅 BaoStock 有（Tushare 无），按交集原则不采用："
            f"{sorted(only_bs)[:5]}")

    # 交集：两源都认的退市股
    common = set(ts_d) & set(bs_d)
    # 已经在市列表里的，不重复写（上市状态以 Tushare 为准）
    common -= listed_codes
    st.delisted_kept = len(common)

    for code in sorted(common):
        rows.append(_to_row(ts_d[code], now, delisted=True,
                            bs_out_date=bs_d[code].get("outDate")))

    # 差异告警：前提失效的信号
    base = max(st.delisted_tushare, st.delisted_baostock) or 1
    diverge = abs(st.delisted_tushare - st.delisted_baostock) / base
    if diverge > DELIST_DIVERGENCE_WARN:
        st.warnings.append(
            f"⚠️ 两源退市股数量差异 {diverge:.1%} 超过 {DELIST_DIVERGENCE_WARN:.0%} 阈值 —— "
            f"「差异足够小、直接取交集」的前提可能失效，需要回头查差异原因")

    st.written = len(rows)
    return rows, st


def _to_row(r: dict, now: str, delisted: bool,
            bs_out_date: str | None = None) -> tuple:
    """Tushare 记录 → stock_basic 行。

    退市日期的三级兜底：
        1. Tushare `delist_date`（显式 fields 后才有值）
        2. BaoStock 的 `outDate`（格式 YYYY-MM-DD，转成 YYYYMMDD）
        3. 都拿不到 → 用 `'00000000'` 哨兵值，**不用 NULL**

    第 3 条为什么不用 NULL：`stock_basic.delist_date IS NULL` 是"在市"的判据，
    退市股若写 NULL 就会被当成在市股票选进池子 —— 方向和幸存者偏差正好相反，
    等于把已退市的票当成可买的，回测会选出根本买不到的股票。
    **宁可留一个明显异常的哨兵值，也不留一个语义正确但危险的空值。**
    """
    market_raw = (r.get("market") or "").strip()
    board = MARKET_TO_BOARD.get(market_raw, BOARD_MAIN)

    delist = None
    if delisted:
        ts_d = str(r.get("delist_date") or "").strip()
        if ts_d:
            delist = ts_d
        elif bs_out_date:
            delist = bs_out_date.replace("-", "")
        else:
            delist = "00000000"      # 哨兵：明确表示"已退市但日期未知"

    return (
        r["ts_code"],
        r.get("name") or "",
        r.get("industry") or None,
        market_raw or None,
        board,
        str(r.get("list_date") or ""),
        delist,
        0,          # is_st 由 ST 时点表决定，这里只是快照占位
        None,
        now,
    )


def run_basic(conn, client) -> BasicStats:
    """拉两市状态并入库。返回统计。"""
    print("T4：拉证券主数据（含退市股）")

    ts_listed = fetch_tushare_basic(client, "L")
    print(f"  Tushare 在市 {len(ts_listed)} 只")
    ts_delisted = fetch_tushare_basic(client, "D")
    print(f"  Tushare 退市 {len(ts_delisted)} 只")

    bs_all = fetch_baostock_basic()
    bs_d = [r for r in bs_all if r.get("status") == "0" and r.get("type") == "1"]
    print(f"  BaoStock 退市 {len(bs_d)} 只（总记录 {len(bs_all)}）")

    rows, st = build_rows(ts_listed, ts_delisted, bs_all)

    conn.executemany(INSERT_BASIC, rows)
    conn.commit()

    print(f"\n  写入 {st.written} 行（在市 {st.listed} + 退市 {st.delisted_kept}）")
    print(f"  两源退市股：Tushare {st.delisted_tushare} / BaoStock {st.delisted_baostock} "
          f"→ 交集 {st.delisted_kept}")
    for w in st.warnings:
        print(f"  ⚠️ {w}")
    return st


def verify_basic(conn) -> bool:
    """校验 stock_basic：退市股必须存在，且板块映射不能全落主板。"""
    print("\n" + "=" * 70)
    print("stock_basic 校验")
    print("=" * 70)

    total = conn.execute("SELECT COUNT(*) FROM stock_basic").fetchone()[0]
    if total == 0:
        print("❌ 表为空")
        return False

    n_listed = conn.execute(
        "SELECT COUNT(*) FROM stock_basic WHERE delist_date IS NULL").fetchone()[0]
    n_delisted = conn.execute(
        "SELECT COUNT(*) FROM stock_basic WHERE delist_date IS NOT NULL").fetchone()[0]
    n_sentinel = conn.execute(
        "SELECT COUNT(*) FROM stock_basic WHERE delist_date='00000000'").fetchone()[0]

    print(f"\n  总计 {total} 只｜在市 {n_listed}｜退市 {n_delisted}"
          + (f"（其中 {n_sentinel} 只退市日期未知）" if n_sentinel else ""))

    ok = True
    if n_delisted == 0:
        print("  ❌ 退市股为 0 —— 幸存者偏差无法消除，回测作废")
        ok = False
    elif n_delisted < 100:
        print(f"  ⚠️ 退市股仅 {n_delisted} 只，明显偏少")
    else:
        print(f"  ✅ 退市股 {n_delisted} 只")

    # 板块分布（全落主板说明 market 字段没对上）
    print("\n  板块分布：")
    for board, n in conn.execute(
            "SELECT board, COUNT(*) FROM stock_basic GROUP BY board ORDER BY 2 DESC"):
        print(f"    {board:<6} {n}")

    uniq = conn.execute("SELECT COUNT(DISTINCT board) FROM stock_basic").fetchone()[0]
    if uniq <= 1:
        print("  ⚠️ 只有一种板块 —— market→board 映射可能失效，检查 Tushare 的 market 字段值")
        ok = False

    # 抽查几只知名退市股
    print("\n  抽查退市股：")
    for code in ("600001.SH", "600002.SH", "600087.SH"):
        r = conn.execute(
            "SELECT name, delist_date FROM stock_basic WHERE ts_code=?", (code,)).fetchone()
        if r:
            print(f"    ✅ {code} {r[0]} 退市 {r[1]}")
        else:
            print(f"    ⚠️ {code} 不在库内（可能两源交集未含，或该代码本身有误）")

    print("\n" + "=" * 70)
    print("结论：" + ("✅ 通过" if ok else "❌ 未通过"))
    print("=" * 70)
    return ok


def main(argv: list[str] | None = None) -> int:
    import argparse

    from config.settings import get_env, load_settings, require_tushare_token
    from src.common.db import get_conn
    from src.common.tushare_client import TushareClient

    ap = argparse.ArgumentParser(description="M01 证券主数据入库（T4）")
    ap.add_argument("--verify", action="store_true", help="只校验")
    args = ap.parse_args(argv)

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify_basic(conn) else 1

    token = require_tushare_token()
    client = TushareClient(token, url=get_env("TUSHARE_API_URL") or
                           "http://tus.sxdata.top/tu_share/")
    client.throttle = 2.0

    run_basic(conn, client)
    return 0 if verify_basic(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
