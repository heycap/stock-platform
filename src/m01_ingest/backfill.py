"""M01 · 拉数编排（主源 Tushare，2026-11-17 切换；BaoStock 降为校验）。

流程从"按股票拉一年"改成**两阶段**：

    阶段一（耗网络）：按 trade_date 逐日拉全市场
        daily / stk_limit / suspend_d
        → 原始价、量、额、涨跌停、停牌标记、pct_chg 入库；*_adj 与因子留空。

    阶段二（纯本地）：按 ts_code 分组读完整序列，**自算复权因子**并回填。
        为什么不边拉边算：因子是沿时间递推的，按日拉时只有当天一行，
        没有前一日 close 就算不出当日因子。必须等整段历史齐了再统一算。

这样拆的好处：
    · 断点续传只按日期记账，逻辑简单
    · 算因子不耗接口 —— 改公式后 `--recompute-adj` 重算，不必重拉
    · 网络错误与计算错误分开暴露，不互相掩盖

跑法：
    python -m src.m01_ingest.backfill --start 20180101 --end 20241231
    python -m src.m01_ingest.backfill --resume            # 续传
    python -m src.m01_ingest.backfill --recompute-adj      # 只重算因子
    python -m src.m01_ingest.backfill --verify             # 只校验
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd  # noqa: E402

from config.constants import (  # noqa: E402
    ADJ_SOURCE_DERIVED,
    TUSHARE_DEFAULT_THROTTLE,
    AMOUNT_DB_UNIT,
    AMOUNT_SOURCE_UNIT,
    LOT_SIZE,
    MIN_FULL_MARKET_ROWS,
    TUSHARE_MAX_LIMIT,
    UNIT_CHECK_PASS_RATE,
    UNIT_CHECK_PRICE_RATIO_MAX,
    UNIT_CHECK_PRICE_RATIO_MIN,
    VOL_DB_UNIT,
    VOL_SOURCE_UNIT,
)
from src.m01_ingest.adjust import derive_adj_factor, validate_adjust  # noqa: E402

# 列顺序必须与 _BAR_FIELD_COUNT 一致。
# 曾经漏过一列导致 30 只票全失败（"uses 19, and there are 18 supplied"），
# 所以加断言，改 INSERT 忘改 build 会立刻炸。
INSERT_BAR = """
INSERT OR REPLACE INTO daily_bar (
    ts_code, trade_date, open, high, low, close, pre_close, pct_chg,
    open_adj, high_adj, low_adj, close_adj, adj_factor, adj_source,
    vol, amount, limit_up, limit_down,
    is_suspended, is_limit_up_close, is_limit_down_close
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""
_BAR_FIELD_COUNT = 21


@dataclass
class StageStats:
    dates_done: int = 0
    dates_skipped: int = 0
    rows: int = 0
    failed_dates: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    adj_failures: list[str] = field(default_factory=list)
    bj_skipped: int = 0        # 跳过的北交所停牌股数（EXCLUDE_BSE=True，不补不告警）


def _f(v) -> float | None:
    """Tushare 空值可能是 None 或 ''，统一转 None。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------
# 阶段一：按日拉全市场
# ----------------------------------------------------------------------


def fetch_day(client, trade_date: str) -> tuple[list[tuple], set[str]]:
    """拉一天全市场，返回 (daily_bar 行, 当日停牌集合)。

    *_adj 与因子留空，交给阶段二。停牌集合返回给调用方，用于补 daily 缺失的停牌股
    （实测每天有 15–16 只停牌股在 daily 里完全没有）。
    """
    daily = client.call("daily", {"trade_date": trade_date})
    warn = client.truncation_warning(daily)
    if warn:
        raise RuntimeError(f"daily {warn}")

    bars = {r["ts_code"]: r for r in client.to_records(daily)}
    if not bars:
        raise RuntimeError("daily 返回 0 行")

    # 涨跌停价：直供（见 03 §daily_bar 口径要点）
    limit_map: dict[str, tuple[float | None, float | None]] = {}
    try:
        for r in client.to_records(client.call("stk_limit", {"trade_date": trade_date})):
            limit_map[r["ts_code"]] = (_f(r.get("up_limit")), _f(r.get("down_limit")))
    except Exception:  # noqa: BLE001
        # 涨跌停缺失不阻断入库（T6 前允许为空），但该日为 0 覆盖会在校验里显形
        pass

    # 停牌清单 —— **只取 suspend_type == 'S'**
    #
    # ⚠️ 坑：suspend_d 同时返回 'S'（停牌）和 'R'（复牌）。
    # 第一版没看 type，把 R 也当停牌，导致 300096.SZ 在 20240102 被标成停牌，
    # 而它当天其实是**复牌补跌 −19.94%**（close 5.46 vs pre_close 6.82，vol 27999 手）。
    # 实测规律：S 类在 daily 里 100% 缺失，R 类 100% 有数据。
    # 所以判断"是否停牌"宁可看 daily 有没有，而不是 suspend_d 列没列。
    suspended: set[str] = set()
    try:
        for r in client.to_records(client.call("suspend_d", {"trade_date": trade_date})):
            if str(r.get("suspend_type", "")).upper() == "S":
                suspended.add(r["ts_code"])
    except Exception:  # noqa: BLE001
        pass

    out: list[tuple] = []
    for code, r in bars.items():
        close = _f(r.get("close"))
        high = _f(r.get("high"))
        low = _f(r.get("low"))
        pre = _f(r.get("pre_close"))
        pct = _f(r.get("pct_chg"))
        vol_raw = _f(r.get("vol"))          # 手
        amt_raw = _f(r.get("amount"))       # 千元

        lu, ld = limit_map.get(code, (None, None))
        susp = 1 if code in suspended else 0
        # 库内 vol=手、amount=元
        vol = None if vol_raw is None else vol_raw * VOL_SOURCE_UNIT / VOL_DB_UNIT
        amount = None if amt_raw is None else amt_raw * AMOUNT_SOURCE_UNIT / AMOUNT_DB_UNIT
        if susp:
            vol, amount = 0.0, 0.0

        # 封板：收盘等于涨跌停价且全天未打开
        up_close = int(lu is not None and close == lu and low == lu) if close else 0
        dn_close = int(ld is not None and close == ld and high == ld) if close else 0

        row = (
            code, trade_date,
            _f(r.get("open")), high, low, close, pre, pct,
            None, None, None, None, None, ADJ_SOURCE_DERIVED,   # *_adj/因子 留空
            vol, amount, lu, ld,
            susp, up_close, dn_close,
        )
        assert len(row) == _BAR_FIELD_COUNT, (
            f"daily_bar 行应为 {_BAR_FIELD_COUNT} 列，实际 {len(row)}")
        out.append(row)
    return out, suspended


INSERT_SUSPENDED = """
INSERT OR REPLACE INTO daily_bar (
    ts_code, trade_date, open, high, low, close, pre_close, pct_chg,
    open_adj, high_adj, low_adj, close_adj, adj_factor, adj_source,
    vol, amount, limit_up, limit_down,
    is_suspended, is_limit_up_close, is_limit_down_close
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def build_suspended_rows(conn, trade_date: str,
                        suspended: set[str]) -> tuple[list[tuple], list[str], int]:
    """为「停牌但 daily 里没有」的股票补行。

    返回 (rows, 无历史无法补的代码, 跳过的北交所数量)。

    ⚠️ 这是 03 铁律 3「停牌日必须存在，且标记」的落实，不是可选项。
    实测：2024-01-02 的 suspend_d 列了 17 只，其中 **16 只在 daily 里完全没有**。
    只按 daily 返回的股票入库，这 16 只就凭空消失 —— 时间序列错位，
    「连跌 N 日」「停牌前一日收盘」这类计算全偏，且不报错。

    ## 为什么跳过北交所（.BJ）

    `EXCLUDE_BSE=True`（02 §13.1）——北交所本来就在负面清单，不选不买。
    而 `daily` 对北交所覆盖**残缺**：只返回 920 开头的 239 只，
    43x/83x/87x 开头的老代码（如 831396.BJ）单只拉也返回 0 行 —— 拿不到。
    这些股票永远补不上行，会把 `no_hist` 告警灌满噪音，
    掩盖真正的问题（比如某只主板票补不上）。

    **噪音告警比没有告警更危险**：真出问题时会被当成"又是那批北交所的"。

    ## 前收的取法

    取库内该股**最近**一条 `close`（不是最早）。当天没有任何行情可用。
    库内也无历史时（新股首日即停牌、或长期停牌超过种子期）返回该代码让调用方告警，
    不静默跳过。

    复权价与因子留空：阶段二看到 pre_close == 前收，自然算出因子不变。
    """
    have = {r[0] for r in conn.execute(
        "SELECT ts_code FROM daily_bar WHERE trade_date=?", (trade_date,))}
    need = suspended - have
    if not need:
        return [], [], 0

    # 北交所不补也不告警（理由见上）
    bj_skipped = sum(1 for c in need if c.endswith(".BJ"))
    need = {c for c in need if not c.endswith(".BJ")}

    rows: list[tuple] = []
    no_hist: list[str] = []
    for code in sorted(need):
        prev = conn.execute(
            "SELECT close FROM daily_bar WHERE ts_code=? AND close IS NOT NULL "
            "ORDER BY trade_date DESC LIMIT 1", (code,)).fetchone()
        if prev is None:
            no_hist.append(code)
            continue
        pre = float(prev[0])
        row = (
            code, trade_date,
            pre, pre, pre, pre, pre, 0.0,        # OHLC 全等于前收，涨跌幅 0
            None, None, None, None, None, ADJ_SOURCE_DERIVED,
            0.0, 0.0, None, None,
            1, 0, 0,
        )
        assert len(row) == _BAR_FIELD_COUNT
        rows.append(row)
    return rows, no_hist, bj_skipped


def _save_checkpoint(conn, task: str, cursor: str, status: str,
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


def _done_tasks(conn, prefix: str) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT task FROM checkpoint WHERE status='DONE' AND task LIKE ?", (f"{prefix}%",))}


def trading_dates(client, start: str, end: str) -> list[str]:
    resp = client.call("trade_cal", {
        "exchange": "SSE", "start_date": start, "end_date": end,
        "limit": TUSHARE_MAX_LIMIT})
    days = [r["cal_date"] for r in client.to_records(resp) if str(r["is_open"]) == "1"]
    return sorted(days)


SEED_LOOKBACK_DAYS = 40


def run_seed(client, conn, start: str, lookback: int = SEED_LOOKBACK_DAYS) -> int:
    """正式区间之前先拉一段"种子期"，只拉 daily、不补行、不算因子。

    为什么必须有：
        停牌股的补行需要"停牌前最后一个交易日的 close"。而停牌股是**连续停牌**的
        —— 若从 T 日开始拉，T 日就在停牌的那批股票，库内一条历史都没有，
        前收无从取得，补行全部失败。
        实测：从 20240102 起拉，当天 16 只停牌股全部补不上（no_hist=16）。

    做法：取 start 之前的 lookback 个交易日，只拉 daily 落库做价格基线。
    这些日子的数据本身也是有效行情，后续阶段二会一起参与因子递推，不浪费。

    返回种子期写入的行数。
    """
    resp = client.call("trade_cal", {
        "exchange": "SSE", "start_date": "20100101", "end_date": start,
        "limit": TUSHARE_MAX_LIMIT})
    cal = sorted(r["cal_date"] for r in client.to_records(resp)
                 if str(r["is_open"]) == "1" and r["cal_date"] < start)
    if not cal:
        return 0
    seed_days = cal[-lookback:]

    have = {r[0] for r in conn.execute(
        "SELECT DISTINCT trade_date FROM daily_bar WHERE trade_date < ?", (start,))}
    todo = [d for d in seed_days if d not in have]
    if not todo:
        return 0

    print(f"种子期：{len(todo)} 个交易日（{todo[0]} ~ {todo[-1]}），只拉 daily 建价格基线")
    rows_total = 0
    failed: list[str] = []
    for i, d in enumerate(todo, 1):
        try:
            daily = client.call("daily", {"trade_date": d})
            bars = client.to_records(daily)
            if not bars:
                continue
            rows = []
            for r in bars:
                close = _f(r.get("close"))
                row = (
                    r["ts_code"], d,
                    _f(r.get("open")), _f(r.get("high")), _f(r.get("low")), close,
                    _f(r.get("pre_close")), _f(r.get("pct_chg")),
                    None, None, None, None, None, ADJ_SOURCE_DERIVED,
                    _f(r.get("vol")), 
                    None if _f(r.get("amount")) is None
                    else _f(r.get("amount")) * AMOUNT_SOURCE_UNIT / AMOUNT_DB_UNIT,
                    None, None, 0, 0, 0,
                )
                assert len(row) == _BAR_FIELD_COUNT
                rows.append(row)
            conn.executemany(INSERT_BAR, rows)
            conn.commit()
            rows_total += len(rows)
            if i % 10 == 0 or i == len(todo):
                print(f"  [{i:>2}/{len(todo)}] {d} 累计 {rows_total:>7} 行", flush=True)
        except Exception as exc:  # noqa: BLE001
            failed.append(d)
            print(f"  [{i:>2}/{len(todo)}] {d} FAILED {exc}", flush=True)
    if failed:
        print(f"  ⚠️ 种子期 {len(failed)}/{len(todo)} 天失败：{failed[:5]}")
        print(f"     → 这些日期的价格基线缺失，期间停牌的股票可能补不了行")
        print(f"     → 用 --resume 重跑可补（已成功的日期会跳过）")
    return rows_total


def run_stage_one(client, conn, start: str, end: str, resume: bool) -> StageStats:
    """逐日拉数入库。断点续传按 `day:<date>` 记账。"""
    st = StageStats()
    days = trading_dates(client, start, end)
    if not days:
        print(f"区间 {start}~{end} 无交易日")
        return st
    print(f"阶段一：{len(days)} 个交易日（{days[0]} ~ {days[-1]}）")

    done = _done_tasks(conn, "day:") if resume else set()
    if resume and done:
        print(f"  续传：已完成 {len(done)} 天，跳过")

    consec_fail = 0
    for i, d in enumerate(days, 1):
        task = f"day:{d}"
        if task in done:
            st.dates_skipped += 1
            continue
        try:
            rows, suspended = fetch_day(client, d)
            conn.executemany(INSERT_BAR, rows)

            # 补 daily 缺失的停牌股（03 铁律 3）。必须在本日数据入库之后做，
            # 因为要查"当日已有股票"来求差集。
            srows, no_hist, bj = build_suspended_rows(conn, d, suspended)
            if srows:
                conn.executemany(INSERT_SUSPENDED, srows)
                rows = rows + srows
            if bj:
                st.bj_skipped += bj
            if no_hist:
                # 这里是**主板/深市**补不上的，必须显形（北交所已在上面剔掉，不算噪音）
                st.warnings.append(
                    f"{d}: {len(no_hist)} 只停牌股库内无历史，无法补行：{no_hist[:3]}")

            conn.commit()
            st.rows += len(rows)
            st.dates_done += 1
            consec_fail = 0
            _save_checkpoint(conn, task, d, "DONE", len(rows))
            if i % 20 == 0 or i == len(days):
                print(f"  [{i:>4}/{len(days)}] {d} 累计 {st.rows:>7} 行", flush=True)
        except Exception as exc:  # noqa: BLE001
            st.failed_dates.append(d)
            consec_fail += 1
            _save_checkpoint(conn, task, d, "FAILED", 0, f"{type(exc).__name__}: {exc}")
            print(f"  [{i:>4}/{len(days)}] {d}  FAILED  {exc}", flush=True)
            if consec_fail >= 3 and st.dates_done == 0:
                print("  ⚠️ 连续 3 天失败且零成功，中止（疑似服务或权限问题，别空转）")
                break
    return st


# ----------------------------------------------------------------------
# 阶段二：自算复权因子并回填
# ----------------------------------------------------------------------


def run_stage_two(conn, verbose: bool = True) -> StageStats:
    """按股票读完整序列 → 自算因子 → 回填 *_adj / adj_factor，并做三条校验。

    纯本地计算，不耗接口。改公式后可 `--recompute-adj` 重跑。
    """
    st = StageStats()
    codes = [r[0] for r in conn.execute(
        "SELECT DISTINCT ts_code FROM daily_bar ORDER BY ts_code")]
    print(f"阶段二：{len(codes)} 只票自算复权因子")

    UPDATE = """UPDATE daily_bar SET
                  open_adj=?, high_adj=?, low_adj=?, close_adj=?,
                  adj_factor=?, adj_source=?
                WHERE ts_code=? AND trade_date=?"""

    for i, code in enumerate(codes, 1):
        df = pd.read_sql_query(
            "SELECT trade_date, open, high, low, close, pre_close, pct_chg "
            "FROM daily_bar WHERE ts_code=? ORDER BY trade_date",
            conn, params=(code,))
        if df.empty:
            continue

        close = df.close.tolist()
        pre = df.pre_close.tolist()
        pct = df.pct_chg.tolist()
        res = derive_adj_factor(close, pre)

        # 三条校验：自洽 / 与 pct_chg 对账 / 单调性
        rep = validate_adjust(close, pre, res.factors, pct)
        if not rep.ok:
            st.adj_failures.append(f"{code}: {'; '.join(rep.messages)}")
            if verbose:
                print(f"  ❌ {code} 复权校验未过：{rep.messages}")

        updates = []
        for j, row in df.iterrows():
            f = res.factors[j]
            updates.append((
                None if row["open"] is None else row["open"] * f,
                None if row["high"] is None else row["high"] * f,
                None if row["low"] is None else row["low"] * f,
                None if row["close"] is None else row["close"] * f,
                f, ADJ_SOURCE_DERIVED, code, row["trade_date"],
            ))
        conn.executemany(UPDATE, updates)
        st.rows += len(updates)

        if res.missing_pre_close:
            st.warnings.append(f"{code} 缺 pre_close {res.missing_pre_close} 期，因子沿用前值")
        if res.drop_days:
            st.warnings.append(f"{code} 因子下降 {len(res.drop_days)} 次（配股？需人工核）")

        if i % 300 == 0 or i == len(codes):
            conn.commit()
            print(f"  [{i:>5}/{len(codes)}] 已回填 {st.rows:>8} 行", flush=True)

    conn.commit()
    st.dates_done = len(codes)
    return st


# ----------------------------------------------------------------------
# 校验
# ----------------------------------------------------------------------


def verify(conn) -> bool:
    """入库后校验：五条，前三条不过即失败。"""
    print("\n" + "=" * 74)
    print("入库校验")
    print("=" * 74)

    df = pd.read_sql_query(
        """SELECT ts_code, trade_date, open, high, low, close, pre_close, pct_chg,
                  close_adj, adj_factor, adj_source, vol, amount,
                  limit_up, limit_down, is_suspended
           FROM daily_bar ORDER BY ts_code, trade_date""", conn)
    if df.empty:
        print("❌ 库里没有 daily_bar 数据")
        return False

    ok_all = True
    n = len(df)
    print(f"\n[0] 规模：{n} 行 / {df.ts_code.nunique()} 只 / "
          f"{df.trade_date.min()} → {df.trade_date.max()}")

    # --- 1. 复权自洽 ---
    has = df.dropna(subset=["close", "adj_factor", "close_adj"])
    if has.empty:
        print("\n[1] ❌ 无已回填复权的数据（阶段二未跑？）")
        ok_all = False
    else:
        dev = ((has.close * has.adj_factor - has.close_adj).abs()
               / has.close_adj.replace(0, pd.NA))
        mx = float(dev.max())
        if mx < 1e-6:
            print(f"\n[1] ✅ 复权自洽：最大偏差 {mx:.2e}")
        else:
            print(f"\n[1] ❌ 复权不自洽：{mx:.2e}")
            ok_all = False

    # --- 2. 复权涨跌幅 vs pct_chg（防递推写反）---
    chk = df.dropna(subset=["close_adj", "pct_chg"])
    worst, bad_code = 0.0, None
    for code, g in chk.groupby("ts_code"):
        g = g[g.close_adj > 0]
        if len(g) < 2:
            continue
        ret = g.close_adj.pct_change()
        exp = g.pct_chg / 100.0
        d = (ret - exp).abs().max()
        if d == d and d > worst:      # 排除 NaN
            worst, bad_code = float(d), code
    if worst <= 1e-4:
        print(f"\n[2] ✅ 复权涨跌幅与 pct_chg 一致：最大偏差 {worst:.2e}")
    else:
        print(f"\n[2] ❌ 对账失败：{bad_code} 偏差 {worst:.2e}（递推方向可能写反）")
        ok_all = False

    # --- 3. 单位物理校验 ---
    live = df[(df.vol > 0) & (df.amount > 0) & df.close.notna()]
    if len(live):
        ratio = (live.amount / (live.vol * LOT_SIZE)) / live.close
        rate = float(ratio.dropna().between(
            UNIT_CHECK_PRICE_RATIO_MIN, UNIT_CHECK_PRICE_RATIO_MAX).mean())
        if rate >= UNIT_CHECK_PASS_RATE:
            print(f"\n[3] ✅ 单位正确：通过率 {rate:.2%}")
        else:
            print(f"\n[3] ❌ 单位可疑：通过率 {rate:.2%}")
            ok_all = False

    # --- 4. 因子来源与单调性 ---
    src = df.adj_source.value_counts().to_dict()
    print(f"\n[4] 因子来源：{src}")
    if src.get(ADJ_SOURCE_DERIVED, 0) < n * 0.99:
        print("    ⚠️ derived 占比不足 99%，检查阶段二是否漏跑")
        ok_all = False
    drops = [c for c, g in df.dropna(subset=["adj_factor"]).groupby("ts_code")
             if len(g) > 1 and (g.adj_factor.diff() < -1e-9).any()]
    if drops:
        print(f"    ⚠️ {len(drops)} 只票因子下降（配股？需人工核）：{drops[:5]}")
    else:
        print("    ✅ 因子单调不减")

    # --- 5. 涨跌停覆盖 ---
    print(f"\n[5] 涨跌停覆盖率：{df.limit_up.notna().mean():.2%}"
          f"；停牌行 {int(df.is_suspended.sum())} 行")

    print("\n" + "=" * 74)
    print("结论：" + ("✅ 通过" if ok_all else "❌ 有校验未通过"))
    print("=" * 74)
    return ok_all


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 拉数（Tushare 主源）")
    ap.add_argument("--start", default="20180101")
    ap.add_argument("--end", default=None, help="默认今天")
    ap.add_argument("--resume", action="store_true", help="断点续传")
    ap.add_argument("--recompute-adj", action="store_true", help="只重算复权因子")
    ap.add_argument("--verify", action="store_true", help="只校验")
    ap.add_argument("--skip-stage2", action="store_true", help="只拉数不算因子")
    ap.add_argument("--no-seed", action="store_true",
                    help="跳过种子期（仅在库内已有更早数据时可用）")
    ap.add_argument("--throttle", type=float, default=TUSHARE_DEFAULT_THROTTLE,
                    help=f"每次请求后等待秒数（默认 {TUSHARE_DEFAULT_THROTTLE}，约 30 次/分上限）")
    args = ap.parse_args(argv)

    from config.settings import get_env, load_settings, require_tushare_token
    from src.common.db import get_conn
    from src.common.tushare_client import TushareClient

    settings = load_settings()
    settings.ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1

    if args.recompute_adj:
        st = run_stage_two(conn)
        print(f"\n重算完成：{st.rows} 行")
        return 0 if verify(conn) else 1

    token = require_tushare_token()
    client = TushareClient(token, url=get_env("TUSHARE_API_URL") or
                           "http://tus.sxdata.top/tu_share/")
    client.throttle = args.throttle

    end = args.end or datetime.now().strftime("%Y%m%d")

    # 先建种子期价格基线，否则区间首日的停牌股无法补行（见 run_seed 注释）
    if not args.no_seed:
        run_seed(client, conn, args.start)

    st1 = run_stage_one(client, conn, args.start, end, args.resume)
    print(f"\n阶段一：{st1.dates_done} 天 / {st1.rows} 行"
          f"（跳过 {st1.dates_skipped}，失败 {len(st1.failed_dates)}）")
    if st1.bj_skipped:
        print(f"  北交所停牌股跳过补行 {st1.bj_skipped} 条（EXCLUDE_BSE=True，不在池内）")
    if st1.failed_dates:
        print(f"  失败日期：{', '.join(st1.failed_dates[:10])}")

    if not args.skip_stage2:
        st2 = run_stage_two(conn)
        print(f"\n阶段二：{st2.rows} 行已回填复权"
              f"（告警 {len(st2.warnings)}，校验未过 {len(st2.adj_failures)}）")
        for w in st2.warnings[:5]:
            print(f"  ⚠️ {w}")
        for f in st2.adj_failures[:3]:
            print(f"  ❌ {f}")

    print(f"\n本次请求 {client.calls} 次，其中 {client.retries} 次靠重试成功")
    return 0 if verify(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
