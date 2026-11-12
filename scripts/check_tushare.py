#!/usr/bin/env python
"""T11 · Tushare 数据源能力验证（M01 开工前的第一道闸门）。

跑法：
    python scripts/check_tushare.py            # 验证并打印结论
    python scripts/check_tushare.py --write    # 同时写 docs/T11-验证结果.md

为什么单独一个脚本、而不是等 M01：
    M01 要拉 8–10 年、约 800 万行。如果名字改不了、退市股拿不到，
    这 800 万行拉完才发现有偏差，比不拉更糟。所以先花 10 分钟验证三件事。

三项验证（对应 docs/TODO.md T11）：
    1. 退市股可得性   stock_basic(list_status='D') 能否返回  —— 拿不到则回测作废
    2. namechange 权限 pro.namechange 是否可调             —— 拿不到则 ST 判定降级
    3. 返回是否截断   单次 daily 行数 vs 当日应交易股票数   —— 截断则必须分批

退出码：0 = 全部通过；1 = 有 FAIL；2 = 前置条件不满足（无 token / 无 tushare）
"""

from __future__ import annotations

import argparse
import sys
import traceback
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import get_env, mask_token  # noqa: E402

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"


@dataclass
class Item:
    """一项验证的结果。"""

    key: str
    title: str
    status: str = SKIP
    detail: str = ""
    numbers: dict[str, object] = field(default_factory=dict)


def classify_error(exc: BaseException) -> str:
    """把 tushare 的报错归类。

    区分"没权限"和"网络不通"很重要：
      - 没权限 → 换数据源或降级方案
      - 网络不通 → 重试就行，不要因此改设计
    历史教训：把网络抖动当成"接口没权限"，会让人白改一遍架构。
    """
    text = f"{type(exc).__name__}: {exc}"
    low = text.lower()
    # 顺序有讲究：token 不对 必须先判，否则会被 "权限" 类关键词漏掉，
    # 最后落到 OTHER —— 而 OTHER 的提示是"检查网络"，会把人带偏。
    token_words = ("token", "令牌", "密钥", "凭证", "credential")
    perm_words = ("权限", "积分", "permission", "not authorized", "没有访问", "无权")
    net_words = ("timeout", "timed out", "connection", "网络", "proxy", "ssl", "max retries")
    if any(w in low for w in token_words):
        return "TOKEN"
    if any(w in low for w in perm_words):
        return "PERMISSION"
    if any(w in low for w in net_words):
        return "NETWORK"
    return "OTHER"


def judge_delisted(count: int, listed_count: int) -> tuple[str, str]:
    """判断退市股可得性。这是三项里唯一会让整个回测作废的一条。"""
    if count <= 0:
        return FAIL, "退市股数为 0 → 幸存者偏差无法消除，回测结论不可信，必须换数据源"
    ratio = count / listed_count if listed_count else 0
    if ratio < 0.02:
        return WARN, (
            f"退市股仅 {count} 只（占在市 {ratio:.2%}），明显偏少——"
            "A 股 2016 年至今退市约 200+ 家，若远低于此，历史可能只回溯到近两年"
        )
    return PASS, f"退市股 {count} 只（占在市 {ratio:.1%}），数量合理"


def judge_truncation(returned: int, expected: int, cap_hint: int = 6000) -> tuple[str, str]:
    """判断单次返回是否被截断。

    判据不是"行数等于上限"，而是"返回值与应交易数差太多"——
    因为接口可能在不同时间点有不同上限，盯死 6000 会误判。
    """
    if expected <= 0:
        return SKIP, "无法估算应交易日股票数，跳过"
    if returned >= cap_hint:
        return WARN, f"返回 {returned} 行已达常见上限 {cap_hint}，疑似截断 → 需分批"
    missing = expected - returned
    if missing <= max(50, expected * 0.02):
        return PASS, f"返回 {returned} 行 / 应交易约 {expected} 只，无截断迹象"
    return WARN, (
        f"返回 {returned} 行，比应交易约 {expected} 只少 {missing} 行 → "
        "可能截断，也可能当日有停牌/退市，需按交易日抽样复核"
    )


# ----------------------------------------------------------------------
# 三项验证
# ----------------------------------------------------------------------


def check_delisted(pro) -> Item:
    item = Item("delisted", "退市股可得性 (stock_basic list_status='D')")
    try:
        df_d = pro.stock_basic(exchange="", list_status="D",
                               fields="ts_code,name,list_date,delist_date")
        df_l = pro.stock_basic(exchange="", list_status="L", fields="ts_code")
        n_d = 0 if df_d is None else len(df_d)
        n_l = 0 if df_l is None else len(df_l)
        item.numbers = {"delisted": n_d, "listed": n_l}
        item.status, item.detail = judge_delisted(n_d, n_l)
        if n_d:
            sample = df_d.head(3).to_dict("records")
            item.detail += "；样例：" + "; ".join(
                f"{r.get('ts_code')} {r.get('name')} 退市 {r.get('delist_date')}" for r in sample
            )
    except Exception as exc:  # noqa: BLE001 - 验证脚本要吞异常并分类
        item.status = FAIL
        item.detail = f"[{classify_error(exc)}] {exc}"
    return item


def check_namechange(pro) -> Item:
    """试几只确实改过名的票，避免"接口能调但返回空"被误判成没权限。"""
    item = Item("namechange", "ST 历史来源 (namechange 接口权限)")
    probes = ["000001.SZ", "600519.SH", "000004.SZ"]  # 深发展→平安银行 等
    hits = 0
    last_err: BaseException | None = None
    for code in probes:
        try:
            df = pro.namechange(ts_code=code,
                                fields="ts_code,name,start_date,end_date,change_reason")
            if df is not None and len(df):
                hits += 1
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            break
    item.numbers = {"probes": len(probes), "hits": hits}
    if last_err is not None:
        kind = classify_error(last_err)
        item.status = FAIL if kind == "PERMISSION" else WARN
        item.detail = f"[{kind}] {last_err}"
    elif hits == 0:
        item.status = WARN
        item.detail = "接口可调但三只样例都返回空 → 可能积分不足只返回空表，需人工在网页端确认"
    else:
        item.status = PASS
        item.detail = f"{hits}/{len(probes)} 只样例能取到改名记录"
    return item


def check_truncation(pro, trade_date: str) -> Item:
    item = Item("truncate", f"单次返回是否截断 (daily {trade_date})")
    try:
        df = pro.daily(trade_date=trade_date)
        returned = 0 if df is None else len(df)
        # 用上市日期早于该日的股票数估算"应交易数"
        df_l = pro.stock_basic(exchange="", list_status="L", fields="ts_code,list_date")
        expected = 0
        if df_l is not None and len(df_l):
            expected = int((df_l["list_date"] <= trade_date).sum())
        item.numbers = {"returned": returned, "expected": expected}
        item.status, item.detail = judge_truncation(returned, expected)
    except Exception as exc:  # noqa: BLE001
        item.status = FAIL
        item.detail = f"[{classify_error(exc)}] {exc}"
    return item


def latest_trade_date(pro) -> str:
    """取最近一个已收盘的交易日（YYYYMMDD）。

    往前探 15 天，够覆盖春节。当天 15:00 前跑时，当天数据还没出，退回前一交易日。
    """
    today = date.today()
    start = (today - timedelta(days=15)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    cal = pro.trade_cal(exchange="SSE", start_date=start, end_date=end,
                        fields="cal_date,is_open")
    if cal is None or not len(cal):
        return end
    opens = sorted(cal[cal["is_open"] == 1]["cal_date"].tolist())
    return opens[-1] if opens else end


def count_integral(pro) -> Item:
    """顺带看一眼积分档位——它决定能用哪些接口，比报错更早暴露问题。"""
    item = Item("integral", "账号积分档位（决定可用接口）")
    try:
        df = pro.user(token=get_env("TUSHARE_TOKEN") or "")
        if df is None or not len(df):
            item.status = WARN
            item.detail = "user 接口返回空，无法读取积分"
            return item
        row = df.iloc[0].to_dict()
        points = row.get("points") or row.get("积分") or "?"
        item.numbers = {"points": points}
        item.detail = f"积分 {points}（2000 档含财务/公告；namechange 通常需 2000+）"
        item.status = PASS
    except Exception as exc:  # noqa: BLE001
        item.status = WARN
        item.detail = f"[{classify_error(exc)}] 读取积分失败，不影响其余验证"
    return item


# ----------------------------------------------------------------------
# 输出
# ----------------------------------------------------------------------


def render_console(items: list[Item], token_ok: bool) -> str:
    lines = []
    lines.append("=" * 78)
    lines.append("T11 · Tushare 数据源能力验证")
    lines.append("=" * 78)
    lines.append(f"凭证：{'已配置 ' + mask_token(get_env('TUSHARE_TOKEN')) if token_ok else '未配置'}")
    lines.append("-" * 78)
    for it in items:
        lines.append(f"[{it.status:4s}] {it.title}")
        if it.detail:
            lines.append(f"        {it.detail}")
    lines.append("-" * 78)
    if not items:
        # 空列表曾导致"三项全过"的假阳性——零项验证不可能"全过"
        lines.append("结论：⏸ 未执行任何验证（缺少凭证或连接失败），不代表通过")
        lines.append("=" * 78)
        return "\n".join(lines)

    fails = [i for i in items if i.status == FAIL]
    warns = [i for i in items if i.status == WARN]
    if fails:
        lines.append(f"结论：❌ {len(fails)} 项 FAIL —— 见下方处置建议，不要先拉数")
    elif warns:
        lines.append(f"结论：⚠️ 全部无 FAIL，但有 {len(warns)} 项 WARN —— 可开工，注意标注")
    else:
        lines.append("结论：✅ 三项全过 —— M01 可以开工拉数")
    lines.append("=" * 78)
    return "\n".join(lines)


CONN_ADVICE = {
    "TOKEN": "token 无效或没复制全。去 https://tushare.pro/ 个人中心重新复制（通常是一长串 40 位），"
             "整段粘进 .env 的 TUSHARE_TOKEN= 后面，不要带空格和引号。",
    "PERMISSION": "token 有效但没这个接口的权限。常见原因：积分不足、或该接口需要单独申请。"
                  "先跑通积分查询，再逐个确认接口权限。",
    "NETWORK": "网络不通。重试即可；若持续失败，检查代理/防火墙，或改用 https 代理环境变量。"
               "注意：网络问题**不该**触发架构调整，别因为一次超时就换数据源。",
    "OTHER": "未识别的错误。把上面原始信息贴给维护者，不要凭猜改配置。",
}

ADVICE = {
    "delisted": [
        "退市股拿不到 → **不要开始拉历史数据**。",
        "先确认：① token 积分是否够；② 是否用 `list_status='D'`（不是 `'L'`）；③ 换数据源（iFinD/Wind）评估。",
        "退市股缺失会让回测只覆盖「活到今天的公司」，收益被系统性高估，且**看起来一切正常**。",
    ],
    "namechange": [
        "ST 判定降级为「涨跌停价格反推」：`config.constants.ST_SOURCE` 改为 `\"limit_price\"`。",
        "同时要改 `tests/test_constants.py::test_st_source_declared` 的断言，并在报告中标注「ST 为推断值」。",
        "四条边界记得处理：新股首日 ±44%、停牌无 limit、除权日失真、创业板 ST 仍 ±20%。",
    ],
    "truncate": [
        "设计分批：按交易日切片拉取，单次行数控制在 5000 以内。",
        "M01 的 `sync_bars_range` 必须带断点续传（checkpoint 表），否则失败一次从头来。",
    ],
}


def write_markdown(items: list[Item], path: Path) -> None:
    from datetime import datetime

    lines = [
        "# T11 · Tushare 数据源能力验证结果",
        "",
        f"> 验证时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 凭证：{mask_token(get_env('TUSHARE_TOKEN'))}",
        "> 本文件由 `python scripts/check_tushare.py --write` 生成，可重跑覆盖。",
        "",
        "| 项 | 结果 | 说明 |",
        "| --- | --- | --- |",
    ]
    for it in items:
        detail = it.detail.replace("|", "\\|")
        lines.append(f"| {it.title} | **{it.status}** | {detail} |")

    fails = [i for i in items if i.status == FAIL]
    lines += ["", "## 结论", ""]
    if fails:
        lines.append(f"**有 {len(fails)} 项 FAIL，M01 不得开工。**")
    else:
        lines.append("无 FAIL，M01 可开工（WARN 项需在文档中标注）。")

    for it in items:
        if it.status in (FAIL, WARN) and it.key in ADVICE:
            lines += ["", f"### {it.title} 的处置", ""]
            lines += [f"- {a}" for a in ADVICE[it.key]]

    if items and all(i.key != "delisted" or i.status != PASS for i in items):
        lines += ["", "> ⚠️ 退市股未通过：**回测结论暂不可信**，先解决再谈因子。", ""]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="T11 Tushare 数据源能力验证")
    ap.add_argument("--write", action="store_true", help="写 docs/T11-验证结果.md")
    ap.add_argument("--trade-date", default=None, help="用于截断验证的交易日 YYYYMMDD")
    args = ap.parse_args(argv)

    token = get_env("TUSHARE_TOKEN")
    if not token:
        print(render_console([], token_ok=False))
        print("缺少 TUSHARE_TOKEN。按以下三步配置（约 3 分钟）：\n")
        print("  1) 打开 https://tushare.pro/ 注册/登录 → 个人中心 → 接口 TOKEN，整段复制")
        print("  2) 在 stock-platform/ 下把 .env.example 复制成 .env，粘贴到 TUSHARE_TOKEN= 后面")
        print("  3) 重跑本脚本\n")
        print("  （.env 已在 .gitignore，不会被提交；也可以临时 export TUSHARE_TOKEN=...）")
        return 2

    try:
        import tushare as ts
    except ImportError:
        print("未安装 tushare。执行：\n")
        print("  python -m pip install tushare -i https://mirrors.aliyun.com/pypi/simple/\n")
        print("装完重跑本脚本。")
        return 2

    print(f"tushare 版本：{getattr(ts, '__version__', '?')}")
    pro = ts.pro_api(token)

    items: list[Item] = []
    try:
        trade_date = args.trade_date or latest_trade_date(pro)
        print(f"用于验证的交易日：{trade_date}\n")
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        print(f"连通性失败 [{kind}]：{exc}")
        print(CONN_ADVICE.get(kind, CONN_ADVICE["OTHER"]))
        return 1

    # 顺序有讲究：积分 → 退市股 → 改名 → 截断
    # 先看积分，后面的失败更容易判断是"没权限"还是"真没数据"
    items.append(count_integral(pro))
    items.append(check_delisted(pro))
    items.append(check_namechange(pro))
    items.append(check_truncation(pro, trade_date))

    print(render_console(items, token_ok=True))

    for it in items:
        if it.status in (FAIL, WARN) and it.key in ADVICE:
            print(f"\n【{it.title} · 处置建议】")
            for a in ADVICE[it.key]:
                print(f"  - {a}")

    if args.write:
        out = PROJECT_ROOT / "docs" / "T11-验证结果.md"
        write_markdown(items, out)
        print(f"\n已写入：{out.relative_to(PROJECT_ROOT)}")

    return 0 if not any(i.status == FAIL for i in items) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断。")
        sys.exit(130)
    except Exception:  # noqa: BLE001 - 最后一道兜底，避免栈追踪淹没结论
        traceback.print_exc()
        sys.exit(1)
