"""M01 · 涨跌停价自算 + 与数据源对账。

## 为什么要自己算（数据源 `stk_limit` 不是已经有了吗）

三个原因，按重要性排：

1. **种子期没有 `stk_limit`**。`daily_bar` 有 212,557 行（39 个交易日）的
   `limit_up` 是 NULL —— 那段时间只拉了 `daily`，没拉 `stk_limit`。
   这些天无法判断「一字板不可成交」，回测第一个月等于瞎跑。
2. **补更早年份时同样缺**。将来补 2016–2023，`stk_limit` 要重拉 8 年，
   而自算不需要任何额外请求。
3. **能对账**。两套独立算法结果比对，才能发现数据源给的涨跌停价有没有错。
   只有一套值时，错了也不知道。

`03-数据契约` 铁律 4 要求「涨跌停价必须落库，不许撮合时现算」——
本模块是**入库时**算，算完写进 `daily_bar`，不是撮合时算，不冲突。

## ST 必须按时点判定

主板 ST 涨跌幅在 2026-07-06 前是 ±5%，之后 ±10%。判错会直接算错涨跌停价。

所以 `board` 不能只看 `stock_basic.board`，要叠加**当日**的 ST 状态：

    当日是 ST 且是主板 → board = BOARD_ST（走 5%/10% 的日期分档）
    当日是 ST 但属创/科/北 → 仍是 20%/30%，板块不变

这就是 T6 必须排在 `st_period` 之后的原因。

## 取整规则

    沪深（含 ST）：四舍五入到 0.01 元
    北交所：向下取整

Python 内置 `round()` 是**银行家舍入**（0.5 舍到偶数），
用它算涨停价会在 `x.xx5` 这类价位上和交易所差 1 分钱。所以用 `Decimal` 的
`ROUND_HALF_UP` / `ROUND_FLOOR`。

## 已知不覆盖的情形（留 NULL，不硬算）

- **停牌日**：无成交，交易所不发布涨跌停价，保持 NULL
- **新股上市初期无涨跌幅限制**（2023-04-10 起主板前 5 日、双创前 5 日、北交所首日）：
  这些日子没有涨跌停价，硬算会得出「可以涨 10%」的假约束。
  处理方式是**不填**，下游按 NULL 视为「无限制」，不要当 0。
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    BOARD_BSE,
    BOARD_MAIN,
    BOARD_ST,
    LIMIT_PRICE_ROUNDING,
    LIMIT_PRICE_ROUNDING_DOWN,
    PRICE_TICK_MAIN,
    get_limit_pct,
)
from src.m01_ingest.st_period import st_set_from_table  # noqa: E402

# 对账通过线：与数据源一致率低于此值说明自算公式有问题
RECONCILE_PASS_RATE = 0.99

# 算涨跌停时只有这两类走「ST 涨跌幅」；退市整理期是 10%，不能混进来
ST_TYPES_FOR_LIMIT = ("ST", "*ST")


def resolve_board(base_board: str, is_st: bool) -> str:
    """叠加当日 ST 状态得到实际适用的涨跌幅板块。

    ⚠️ ST 只影响**主板**：创业板/科创板 ST 全程 20%，与正常股一致；
    北交所 ST 30%，也一致。所以只有 MAIN + ST 才切到 BOARD_ST。
    """
    if is_st and base_board == BOARD_MAIN:
        return BOARD_ST
    return base_board


_ROUNDING_MAP = {
    "round_half_up": ROUND_HALF_UP,
    "floor": ROUND_FLOOR,
    "ceiling": ROUND_CEILING,
}


def _to_rounding(name: str):
    """规则名 → Decimal 舍入模式。名字写错时立刻炸，不要静默用默认值。"""
    if name not in _ROUNDING_MAP:
        raise NotImplementedError(f"未知取整规则 {name!r}，可选 {list(_ROUNDING_MAP)}")
    return _ROUNDING_MAP[name]


def calc_limit(pre_close: float, board: str, trade_date: str
               ) -> tuple[float | None, float | None]:
    """按板块与日期算 (limit_up, limit_down)，取整规则随板块走。"""
    if pre_close is None or pre_close <= 0:
        return None, None

    pct = get_limit_pct(board, trade_date)
    tick = Decimal(str(PRICE_TICK_MAIN))
    base = Decimal(str(pre_close))

    # 涨停与跌停的取整方向**可能不同**（北交所：涨停向下、跌停向上），
    # 所以两张表分开查，不能共用一个 rounding。
    up_round = _to_rounding(LIMIT_PRICE_ROUNDING.get(board, "round_half_up"))
    down_round = _to_rounding(LIMIT_PRICE_ROUNDING_DOWN.get(board, "round_half_up"))

    up = (base * (Decimal("1") + Decimal(str(pct)))).quantize(tick, rounding=up_round)
    down = (base * (Decimal("1") - Decimal(str(pct)))).quantize(tick, rounding=down_round)
    # 跌停价不能为负（极低价股 × 低涨跌幅时可能算出 0 或负）
    if down < 0:
        down = Decimal("0.00")
    return float(up), float(down)


def build_board_map(conn) -> dict[str, str]:
    return {code: board for code, board in conn.execute(
        "SELECT ts_code, board FROM stock_basic")}


def compute_rows(conn, only_missing: bool = True) -> list[tuple]:
    """算出应填的涨跌停价。返回 [(limit_up, limit_down, ts_code, trade_date)]。"""
    board_map = build_board_map(conn)
    # 只补/只刷「不是数据源直供」的行：
    #   NULL      → 从未有过值（种子期）
    #   derived   → 我们自己算过，公式改了就重算
    # 绝不能动 limit_source='stk_limit' 的行，那是外部真值，动了就没法对账了。
    where = ("AND (limit_up IS NULL OR limit_source = 'derived')"
             if only_missing else "")
    rows = conn.execute(
        f"SELECT ts_code, trade_date, pre_close, is_suspended FROM daily_bar "
        f"WHERE pre_close > 0 AND is_suspended = 0 {where}").fetchall()

    # 按日期分组取 ST 集合，避免每行查一次库
    st_cache: dict[str, set[str]] = {}
    out: list[tuple] = []
    for code, d, pre, _susp in rows:
        base = board_map.get(code)
        if base is None:
            continue
        if d not in st_cache:
            st_cache[d] = st_set_from_table(conn, d, st_types=ST_TYPES_FOR_LIMIT)
        board = resolve_board(base, code in st_cache[d])
        up, down = calc_limit(float(pre), board, d)
        if up is None:
            continue
        out.append((up, down, code, d))
    return out


def run_compute(conn, only_missing: bool = True) -> int:
    """把算出的涨跌停价写回 `daily_bar`。返回写入行数。"""
    rows = compute_rows(conn, only_missing=only_missing)
    if not rows:
        print("  无需补算（没有缺失涨跌停价的行）")
        return 0
    conn.executemany(
        "UPDATE daily_bar SET limit_up=?, limit_down=?, limit_source='derived' "
        "WHERE ts_code=? AND trade_date=?",
        rows)
    conn.commit()
    # 价格变了，派生标记必须跟着重算 —— 不重算就会留下「有价但没封板标记」的静默错误
    n_flags = recompute_flags(conn)
    print(f"  同步重算封板标记 {n_flags:,} 行")
    return len(rows)


# ----------------------------------------------------------------------
# 封板标记（依赖涨跌停价，必须在价格补齐之后重算）
# ----------------------------------------------------------------------

# 价格比较容差：价格都是 2 位小数，1e-6 足以吸收浮点误差
PRICE_EPS = 1e-6

UPDATE_FLAGS = f"""
UPDATE daily_bar SET
  is_limit_up_close = CASE
    WHEN limit_up > 0 AND close >= limit_up - {PRICE_EPS}
     AND low >= limit_up - {PRICE_EPS} THEN 1 ELSE 0 END,
  is_limit_down_close = CASE
    WHEN limit_down > 0 AND close <= limit_down + {PRICE_EPS}
     AND high <= limit_down + {PRICE_EPS} THEN 1 ELSE 0 END
WHERE {{scope}}
"""


def recompute_flags(conn, only_derived: bool = False) -> int:
    """重算「一字板封死」标记。

    ⛔ 必须在涨跌停价**补算之后**执行，否则漏算。

    2026-11-18 实测踩过：种子期只拉了 `daily`、没拉 `stk_limit`，
    入库时 `limit_up` 是 NULL，封板标记只能写 0。后来补算了涨跌停价，
    **但没有回头改标记**，于是种子期 212,437 行里 241 个真涨停、
    130 个真跌停全被标成「没封板」。这类「派生字段不同步」的错不报错，
    只会在 M03 撮合时悄悄允许买进一字板。

    判定口径（`03` §六）：
        涨停封死 = close == limit_up 且 **low == limit_up**（全天没打开过）
        跌停封死 = close == limit_down 且 high == limit_down
    盘中打开过的（low < limit_up / high > limit_down）算「可成交」，不标记。
    """
    scope = "limit_source = 'derived'" if only_derived else "1=1"
    cur = conn.execute(UPDATE_FLAGS.format(scope=scope))
    conn.commit()
    return cur.rowcount


# ----------------------------------------------------------------------
# 对账：自算 vs 数据源
# ----------------------------------------------------------------------


def reconcile(conn, limit: int | None = None) -> dict:
    """拿数据源已给的 `limit_up` 当基准，检验自算公式。

    只比「两边都有值」的行：数据源为 NULL 的地方无从对账。
    """
    board_map = build_board_map(conn)
    # ⛔ 只比 `limit_source='stk_limit'` 的行。
    # 自算填补的行拿去当基准 = 自己跟自己对，永远 100% —— 这是本项目反复踩过的坑。
    sql = ("SELECT ts_code, trade_date, pre_close, limit_up, limit_down "
           "FROM daily_bar WHERE limit_up > 0 AND pre_close > 0 AND is_suspended = 0 "
           "AND limit_source = 'stk_limit'")
    if limit:
        sql += f" ORDER BY trade_date DESC LIMIT {int(limit)}"
    rows = conn.execute(sql).fetchall()

    st_cache: dict[str, set[str]] = {}
    total = match = 0
    samples: list[tuple] = []
    by_board: dict[str, list[int]] = {}

    for code, d, pre, src_up, src_down in rows:
        base = board_map.get(code)
        if base is None:
            continue
        if d not in st_cache:
            st_cache[d] = st_set_from_table(conn, d, st_types=ST_TYPES_FOR_LIMIT)
        board = resolve_board(base, code in st_cache[d])
        up, down = calc_limit(float(pre), board, d)
        if up is None:
            continue
        total += 1
        ok = abs(up - float(src_up)) < 1e-9 and abs(down - float(src_down)) < 1e-9
        match += 1 if ok else 0
        b = by_board.setdefault(board, [0, 0])
        b[0] += 1
        b[1] += 1 if ok else 0
        if not ok and len(samples) < 10:
            samples.append((code, d, board, float(pre), float(src_up), up,
                            float(src_down), down))

    return {"total": total, "match": match,
            "rate": (match / total) if total else 0.0,
            "by_board": by_board, "samples": samples}


def verify(conn) -> bool:
    print("\n" + "=" * 72)
    print("涨跌停价对账（自算 vs 数据源 stk_limit）")
    print("=" * 72)

    r = reconcile(conn)
    if r["total"] == 0:
        print("\n❌ 没有可比对的行")
        return False

    print(f"\n  可比对 {r['total']:,} 行，一致 {r['match']:,}，"
          f"一致率 {r['rate']:.4%}")
    print("\n  分板块：")
    for board, (n, m) in sorted(r["by_board"].items()):
        rate = m / n if n else 0
        mark = "✅" if rate >= RECONCILE_PASS_RATE else "⚠️"
        print(f"    {mark} {board:<5} {n:>9,} 行，一致率 {rate:.4%}")

    if r["samples"]:
        print("\n  不一致样例（代码 / 日期 / 板块 / 前收 / 源涨停 / 自算涨停）：")
        for s in r["samples"]:
            print(f"    {s[0]} {s[1]} {s[2]:<5} pre={s[3]:>8.2f} "
                  f"源={s[4]:>8.2f} 自算={s[5]:>8.2f}")

    # 覆盖率与来源分布
    print("\n  覆盖率与来源：")
    for src, n, have in conn.execute(
            "SELECT limit_source, COUNT(*), SUM(limit_up IS NOT NULL) "
            "FROM daily_bar GROUP BY limit_source ORDER BY 1"):
        print(f"    {src:<10} {have:,}/{n:,} = {(have or 0)/n:.2%}")
    for label, cond in (("种子期", "trade_date < '20240102'"),
                        ("正式期", "trade_date >= '20240102'")):
        n, have = conn.execute(
            f"SELECT COUNT(*), SUM(limit_up IS NOT NULL) FROM daily_bar WHERE {cond}"
        ).fetchone()
        print(f"    {label}：{have:,}/{n:,} = {have/n:.2%}")
    print("    ⚠️ 对账只用 stk_limit 直供的行；自算填补的行无法自证，不参与分母")

    ok = r["rate"] >= RECONCILE_PASS_RATE
    print("\n" + "=" * 72)
    print("结论：" + ("✅ 通过" if ok else "❌ 未通过，自算公式需复核"))
    print("=" * 72)
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 涨跌停价自算与对账")
    ap.add_argument("--verify", action="store_true", help="只对账不入库")
    ap.add_argument("--all", action="store_true",
                    help="连已有值一起重算（默认只补 NULL）")
    args = ap.parse_args(argv)

    from config.settings import load_settings
    from src.common.db import get_conn

    load_settings().ensure_dirs()
    conn = get_conn()

    if args.verify:
        return 0 if verify(conn) else 1

    n = run_compute(conn, only_missing=not args.all)
    print(f"  写入 {n:,} 行涨跌停价（{'全量重算' if args.all else '仅补缺失'}）")
    return 0 if verify(conn) else 1


if __name__ == "__main__":
    sys.exit(main())
