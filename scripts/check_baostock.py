"""T11 · BaoStock 数据源能力验证（Tushare 的零成本替代路径）。

跑法：
    python scripts/check_baostock.py --write

为什么写这个脚本：
    Tushare 当前 token 在最低档（接口 1 次/小时），M01 全量拉取要 102–133 天，
    不可行。但"额度不足"和"数据源不可用"是两件事——BaoStock 免注册、免 token、
    免积分，如果它能把退市股和复权因子拿全，M01 就不必等充值。

四项验证（与 check_tushare.py 对齐，便于横向比较）：
    1. 退市股可得性   query_stock_basic 里 status=0 的数量  —— 拿不到则回测作废
    2. 后复权可得性   adjustflag='1' 返回的 close 与不复权是否不同
    3. 停复牌/停牌日  query_history_k_data_plus 的 tradestatus 字段
    4. 涨跌停价       isST / 涨跌停价格能否直接取，还是需要自己算

⚠️ 日期格式：BaoStock 只认 **YYYY-MM-DD**，传 YYYYMMDD 会返回
   「日期格式不正确」且 rs 为 None——表现为 AttributeError，不是数据缺失。
   （Tushare 用的是 YYYYMMDD，两个源格式不同，切换时最容易踩这个。）

退出码：0 = 全部通过；1 = 有真实 FAIL；2 = 前置不满足（无 baostock）；
       3 = 验证未完成（被限流或网络挡住，结论未知）
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

PASS, WARN, FAIL, SKIP, BLOCK = "PASS", "WARN", "FAIL", "SKIP", "BLOCK"

# A 股 2016 年至今退市约 200+ 家；低于这个数说明历史回溯不足
MIN_PLAUSIBLE_DELISTED = 50
# BaoStock 全市场应在 5000+ 只（含退市）
MIN_PLAUSIBLE_TOTAL = 4000


@dataclass
class Item:
    key: str
    title: str
    status: str = SKIP
    detail: str = ""
    numbers: dict = field(default_factory=dict)


def _collect(rs) -> list[list[str]]:
    """把 BaoStock 的 ResultData 摊平成列表。"""
    rows: list[list[str]] = []
    while (rs.error_code == "0") and rs.next():
        rows.append(rs.get_row_data())
    return rows


# ----------------------------------------------------------------------
# 各项验证
# ----------------------------------------------------------------------


def check_delisted(bs) -> Item:
    """退市股可得性。这是四项里唯一会让整个回测作废的一条。"""
    item = Item("delisted", "退市股可得性 (query_stock_basic status=0)")
    try:
        rows = _collect(bs.query_stock_basic())
        total = len(rows)
        # fields: code, code_name, ipoDate, outDate, type, status
        stocks = [r for r in rows if r[4] == "1"]          # type=1 是股票
        delisted = [r for r in stocks if r[5] == "0"]      # status=0 已退市
        listed = [r for r in stocks if r[5] == "1"]
        has_out = [r for r in stocks if r[3]]              # 有 outDate

        item.numbers = {
            "total": total, "stocks": len(stocks),
            "delisted": len(delisted), "listed": len(listed),
            "has_out_date": len(has_out),
        }

        if total < MIN_PLAUSIBLE_TOTAL:
            item.status = WARN
            item.detail = f"总记录仅 {total} 条，明显偏少，可能未返回全量"
            return item

        n = len(delisted)
        if n == 0:
            item.status = FAIL
            item.detail = "退市股数为 0 → 幸存者偏差无法消除，回测结论不可信"
            return item

        ratio = n / len(stocks) if stocks else 0
        sample = "；".join(
            f"{r[0]} {r[1]} 退市 {r[3]}" for r in delisted[:3]
        )
        if n <= MIN_PLAUSIBLE_DELISTED:
            item.status = WARN
            item.detail = (
                f"退市股仅 {n} 只（占 {ratio:.2%}），明显偏少——"
                f"A 股 2016 年至今退市约 200+ 家，低于 {MIN_PLAUSIBLE_DELISTED} 只说明回溯不足"
            )
        else:
            item.status = PASS
            item.detail = f"退市股 {n} 只（占全部股票 {ratio:.1%}），数量合理"
        item.detail += f"。样例：{sample}"
    except Exception as exc:  # noqa: BLE001
        item.status = FAIL
        item.detail = f"{type(exc).__name__}: {exc}"
    return item


def check_adjust_factor(bs, probe_code: str = "sh.600519",
                        trade_date: str = "2024-01-02") -> Item:
    """后复权可得性。

    判据不是"能取到数"，而是"后复权价与不复权价确实不同"——
    如果两者相等，说明复权参数没生效，或者该股期间无分红送转（要换票再测）。
    """
    item = Item("adjust", f"后复权 (adjustflag=1 vs 3, {probe_code})")
    try:
        fields = "date,code,open,high,low,close,volume,amount,adjustflag"
        df1 = _collect(bs.query_history_k_data_plus(
            probe_code, fields, start_date=trade_date, end_date=trade_date,
            frequency="d", adjustflag="1"))
        df3 = _collect(bs.query_history_k_data_plus(
            probe_code, fields, start_date=trade_date, end_date=trade_date,
            frequency="d", adjustflag="3"))
        if not df1 or not df3:
            item.status = WARN
            item.detail = f"{trade_date} 无数据，用 --probe-date 换一个交易日"
            return item
        c_hfq, c_raw = float(df1[0][5]), float(df3[0][5])
        item.numbers = {"close_hfq": c_hfq, "close_raw": c_raw}
        if c_hfq == c_raw:
            item.status = WARN
            item.detail = (
                f"后复权与不复权收盘价相同（{c_raw}）——"
                "该股当日可能无累计除权，或复权参数未生效，需换票复核"
            )
        else:
            ratio = c_hfq / c_raw
            item.status = PASS
            item.detail = (
                f"后复权 {c_hfq:.2f} vs 不复权 {c_raw:.2f}，比值 {ratio:.4f}"
            )
    except Exception as exc:  # noqa: BLE001
        item.status = FAIL
        item.detail = f"{type(exc).__name__}: {exc}"
    return item


def check_suspend(bs, probe_code: str = "sh.600519",
                  start: str = "2024-01-01", end: str = "2024-01-31") -> Item:
    """停牌状态可得性。BaoStock 用 tradestatus 字段（1正常 0停牌）。"""
    item = Item("suspend", f"停牌状态 (tradestatus, {probe_code} 2024-01)")
    try:
        fields = "date,code,close,tradestatus,isST"
        rows = _collect(bs.query_history_k_data_plus(
            probe_code, fields, start_date=start, end_date=end,
            frequency="d", adjustflag="3"))
        if not rows:
            item.status = WARN
            item.detail = "区间无数据"
            return item
        n_susp = sum(1 for r in rows if r[3] == "0")
        n_st = sum(1 for r in rows if r[4] == "1")
        item.numbers = {"rows": len(rows), "suspended": n_susp, "st_days": n_st}
        if not any(r[3] for r in rows):
            item.status = WARN
            item.detail = "tradestatus 字段为空，无法判定停牌"
        else:
            item.status = PASS
            item.detail = (
                f"{len(rows)} 个交易日，停牌 {n_susp} 天，ST {n_st} 天"
                f"——字段可用（该票本期无停牌属正常）"
            )
    except Exception as exc:  # noqa: BLE001
        item.status = FAIL
        item.detail = f"{type(exc).__name__}: {exc}"
    return item


def check_limit_price(bs, probe_code: str = "sh.600519",
                      start: str = "2024-01-01", end: str = "2024-01-05") -> Item:
    """涨跌停价是否直供。

    BaoStock 不直接给 limit_up/limit_down，需自己按前收 × (1±幅度) 算。
    这条验证的是"能不能算准"——用 close/preclose 反推当日是否触及涨跌停，
    如果能取到 pctChg 与 preclose，说明算得出来。
    """
    item = Item("limit", f"涨跌停推算素材 (preclose/pctChg, {probe_code})")
    try:
        fields = "date,code,close,preclose,pctChg,isST"
        rows = _collect(bs.query_history_k_data_plus(
            probe_code, fields, start_date=start, end_date=end,
            frequency="d", adjustflag="3"))
        if not rows:
            item.status = WARN
            item.detail = "区间无数据"
            return item
        r = rows[0]
        item.numbers = {"close": r[2], "preclose": r[3], "pctChg": r[4]}
        if not r[3]:
            item.status = FAIL
            item.detail = "preclose 为空，无法推算涨跌停价"
        else:
            item.status = PASS
            item.detail = (
                f"preclose={r[3]} pctChg={r[4]} —— 可自行推算涨跌停价"
                "（BaoStock 不直供 limit_up，须按板块幅度算，注意 ST ±5%）"
            )
    except Exception as exc:  # noqa: BLE001
        item.status = FAIL
        item.detail = f"{type(exc).__name__}: {exc}"
    return item


# ----------------------------------------------------------------------
# 输出
# ----------------------------------------------------------------------


def render_console(items: list[Item]) -> str:
    lines = [
        "=" * 78,
        "T11 · BaoStock 数据源能力验证（Tushare 的零成本替代路径）",
        "=" * 78,
    ]
    for it in items:
        lines.append(f"[{it.status:5s}] {it.title}")
        if it.detail:
            for ln in it.detail.split("\n"):
                lines.append(f"         {ln.strip()}")
    lines.append("-" * 78)

    if not items:
        lines.append("结论：⏸ 未执行任何验证，不代表通过")
        lines.append("=" * 78)
        return "\n".join(lines)

    fails = [i for i in items if i.status == FAIL]
    warns = [i for i in items if i.status == WARN]
    blocks = [i for i in items if i.status == BLOCK]

    if fails:
        lines.append(f"结论：❌ {len(fails)} 项 FAIL —— 见下方处置建议")
    elif blocks:
        lines.append(f"结论：⏸ {len(blocks)} 项结论未知（限流/网络），不等于失败")
    elif warns:
        lines.append(f"结论：⚠️ 无 FAIL，{len(warns)} 项 WARN —— 可开工，报告里要标注")
    else:
        lines.append("结论：✅ 四项全过 —— BaoStock 可作 M01 数据源")
    lines.append("=" * 78)
    return "\n".join(lines)


ADVICE = {
    "delisted": [
        "退市股拿不到 → 不要开始拉历史数据，幸存者偏差会让回测收益系统性高估。",
        "先确认：是否 type 过滤错了（type=1 才是股票）、status=0 是否真是退市标记。",
    ],
    "adjust": [
        "复权不生效 → 因子会全错。检查 adjustflag 传的是字符串 '1' 而非整数 1。",
        "若该票无累计除权，换一只高分红票（如 sh.601398 工商银行）复核。",
    ],
    "suspend": [
        "tradestatus 为空 → 停牌日只能靠 vol=0 反推，边界会失真。",
    ],
    "limit": [
        "BaoStock 不直供涨跌停价，必须自己算：前收 ×(1±幅度)，ST ±5%、主板 ±10%。",
        "取整规则：沪深四舍五入到分，北交所向下取整——这条要从交易所规则原文确认。",
    ],
}


def write_markdown(items: list[Item], path: Path) -> None:
    lines = [
        "# T11 · BaoStock 数据源能力验证结果",
        "",
        f"> 验证时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "> 本文件由 `python scripts/check_baostock.py --write` 生成，可重跑覆盖。",
        "",
        "| 项 | 结果 | 说明 |",
        "| --- | --- | --- |",
    ]
    for it in items:
        detail = it.detail.replace("|", "\\|").replace("\n", "<br>")
        lines.append(f"| {it.title} | **{it.status}** | {detail} |")

    fails = [i for i in items if i.status == FAIL]
    lines += ["", "## 结论", ""]
    if fails:
        lines.append(f"**有 {len(fails)} 项 FAIL，BaoStock 不足以替代 Tushare。**")
    else:
        lines.append("无 FAIL，BaoStock 可作 M01 数据源（WARN 项需在文档标注）。")

    for it in items:
        if it.status in (FAIL, WARN, BLOCK) and it.key in ADVICE:
            lines += ["", f"### {it.title} 的处置", ""]
            lines += [f"- {a}" for a in ADVICE[it.key]]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="T11 BaoStock 数据源能力验证")
    ap.add_argument("--write", action="store_true", help="写 docs/T11-BaoStock验证结果.md")
    ap.add_argument("--probe-code", default="sh.600519", help="复权/停牌探针股票")
    ap.add_argument("--probe-date", default="2024-01-02", help="复权探针交易日，格式 YYYY-MM-DD")
    args = ap.parse_args(argv)

    try:
        import baostock as bs
    except ImportError:
        print("未安装 baostock：\n  python -m pip install baostock\n")
        return 2

    lg = bs.login()
    if lg.error_code != "0":
        print(f"BaoStock 登录失败：{lg.error_msg}")
        return 2
    print(f"BaoStock 登录成功｜探针 {args.probe_code}\n")

    items: list[Item] = []
    try:
        items.append(check_delisted(bs))
        items.append(check_adjust_factor(bs, args.probe_code, args.probe_date))
        items.append(check_suspend(bs, args.probe_code))
        items.append(check_limit_price(bs, args.probe_code))
    finally:
        bs.logout()

    print(render_console(items))

    for it in items:
        if it.status in (FAIL, WARN, BLOCK) and it.key in ADVICE:
            print(f"\n【{it.title} · 处置建议】")
            for a in ADVICE[it.key]:
                print(f"  - {a}")

    if args.write:
        out = PROJECT_ROOT / "docs" / "T11-BaoStock验证结果.md"
        write_markdown(items, out)
        print(f"\n已写入：{out.relative_to(PROJECT_ROOT)}")

    if any(i.status == FAIL for i in items):
        return 1
    if any(i.status == BLOCK for i in items):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
