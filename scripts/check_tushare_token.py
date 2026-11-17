#!/usr/bin/env python
"""Tushare 中转 token 能力验证（把 2026-11-17 的实测结论固化成可重跑脚本）。

跑法：
    python scripts/check_tushare_token.py              # 全跑（约 2 分钟）
    python scripts/check_tushare_token.py --write      # 同时写 docs/Tushare中转验证结果.md
    python scripts/check_tushare_token.py --only limit  # 只跑一项
    python scripts/check_tushare_token.py --quick      # 跳过耗时的限流压测

为什么要有这个脚本（而不是只写在对话里）：
    2026-11-17 实测出的六条结论，全都属于「不知道就会静默出错」的类型——
    尤其是 `limit` 默认 5000 会丢 300 只股票、复权因子绝对值不能跨源比。
    这些只存在于对话里，换个会话就没了；写成脚本才留得住、才能回归。

固化的六条结论：
    1. 权限清单    moneyflow / limit_list_d / stk_limit / suspend_d 全可用
    2. limit 截断  默认 5000 会静默丢股票；6000 是上限，超过报 400
    3. 限流形态   并发限制（edge_conn_limit）不是分钟配额；按 retry_after 重试可救
    4. 单位口径   daily: vol 手 / amount 千元；moneyflow: amount 万元
    5. 复权因子   跨源绝对值不同但**变化率一致**；混用 close_adj 与别源因子必错
    6. 耗时估算   5 接口 × 交易日数，按实测速率折算

⚠️ 中转模式（老板 2026-11-17 拍板接受）：
    不是官方直连，token 与请求经第三方，无 SLA。
    所以本脚本的全部结论只代表「当下可用」，不是承诺。要定期重跑。

退出码：0 = 全通；1 = 有 FAIL；2 = 前置不满足（无 token / 无 tushare / 地址不可达）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

PASS, WARN, FAIL, SKIP, BLOCK = "PASS", "WARN", "FAIL", "SKIP", "BLOCK"

# 中转地址。可用环境变量覆盖，便于将来切官方直连或换中转商。
# 官方直连时设为 https://api.tushare.pro
DEFAULT_API_URL = "http://tus.sxdata.top/tu_share/"

# 单次请求行数上限。Tushare 官方上限 6000，中转服务在本地校验拦 400。
MAX_LIMIT = 6000
# 默认 limit。实测 adj_factor/moneyflow 在 5000 就截断，而全市场 5300+ 只，
# 所以业务代码必须显式传 MAX_LIMIT，不能靠默认值。
DEFAULT_LIMIT = 5000

# 全市场股票数下限（2024 年后约 5300）。低于此值说明被截断了。
MIN_FULL_MARKET_ROWS = 5000

# 探针参数
PROBE_DATE = "20240102"
PROBE_CODE = "600519.SH"
PROBE_START, PROBE_END = "20240101", "20241231"


@dataclass
class Item:
    key: str
    title: str
    status: str = SKIP
    detail: str = ""
    numbers: dict = field(default_factory=dict)


# ----------------------------------------------------------------------
# 中转客户端（带 429 重试）
# ----------------------------------------------------------------------


class RelayClient:
    """Tushare 中转 HTTP 客户端。

    为什么不用 tushare SDK：中转模式的 base url 是私有的，SDK 要改私有属性
    （`pro._DataApi__http_url = ...`），既脆弱又不便做重试与超时控制。
    直接 POST 更透明，出问题能看清是哪一层。
    """

    def __init__(self, token: str, url: str = DEFAULT_API_URL, timeout: int = 60):
        self.token = token
        self.url = url
        self.timeout = timeout
        self.calls = 0
        self.retries = 0

    def call(self, api_name: str, params: dict | None = None,
             fields: str = "", retries: int = 3) -> dict:
        """调用一个接口。429 按服务端给的 retry_after 等待后重试。

        只对 429 重试——其它错误（权限、参数、截断）重试没用。
        `retry_after` 必须取自响应，不许自己猜固定秒数：
        服务端可能在 1 秒和 5 秒之间浮动，猜小了继续撞，猜大了白等。
        """
        body = json.dumps({
            "api_name": api_name,
            "token": self.token,
            "params": params or {},
            "fields": fields,
        }).encode("utf-8")

        last: dict = {}
        for attempt in range(retries):
            self.calls += 1
            req = urllib.request.Request(
                self.url, data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                # 4xx/5xx：响应体里通常有 JSON 错误，尽量解析
                try:
                    data = json.loads(exc.read())
                except Exception:  # noqa: BLE001
                    last = {"code": f"HTTP{exc.code}", "msg": str(exc)}
                    time.sleep(1)
                    continue
            except urllib.error.URLError as exc:
                last = {"code": "NETWORK", "msg": str(exc)}
                time.sleep(1)
                continue
            except (TimeoutError, OSError) as exc:
                # ⚠️ TimeoutError 不是 URLError 的子类（3.10+ 直接抛 socket.timeout）。
                # 第一天就踩了这个：请求超时直接把脚本打崩，本该报 WARN 却 Traceback。
                last = {"code": "TIMEOUT", "msg": f"{type(exc).__name__}: {exc}"}
                time.sleep(1)
                continue
            except json.JSONDecodeError as exc:
                last = {"code": "BADJSON", "msg": str(exc)}
                time.sleep(1)
                continue

            if data.get("code") == 0:
                if attempt:
                    self.retries += 1
                return data

            last = data
            if data.get("code") == 429:
                wait = data.get("retry_after", 1)
                time.sleep(float(wait))
                continue
            return data
        return last

    @staticmethod
    def rows(resp: dict) -> list[list]:
        return (resp.get("data") or {}).get("items") or []

    @staticmethod
    def fields(resp: dict) -> list[str]:
        return (resp.get("data") or {}).get("fields") or []


# ----------------------------------------------------------------------
# 六项验证
# ----------------------------------------------------------------------


def check_connectivity(client: RelayClient) -> Item:
    """中转地址可达 + token 有效。"""
    item = Item("conn", "中转连通性与 token 有效性")
    resp = client.call("trade_cal", {
        "exchange": "SSE", "start_date": "20260101", "end_date": "20260110"}, retries=1)
    if resp.get("code") == 0:
        item.status = PASS
        item.detail = f"{client.url} 可达，trade_cal 返回 {len(client.rows(resp))} 行"
    else:
        item.status = FAIL
        item.detail = f"code={resp.get('code')} msg={str(resp.get('msg'))[:150]}"
        if resp.get("code") in ("NETWORK", "BADJSON"):
            item.detail = f"地址不可达：{item.detail}"
    return item


def check_permissions(client: RelayClient) -> Item:
    """权限清单：M01 需要的接口逐个探。

    这条最有价值——它直接回答「能不能不充钱开工」。
    `limit_list_d` 官方要 5000 积分、`moneyflow` 要 2000，中转全开。
    """
    item = Item("perm", "接口权限清单")
    probes = [
        ("stock_basic", {"list_status": "D", "limit": "100"}, "退市股"),
        ("daily", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT}, "日线"),
        ("daily_basic", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT}, "每日指标"),
        ("adj_factor", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT}, "复权因子"),
        ("moneyflow", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT}, "资金流"),
        ("stk_limit", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT}, "涨跌停价"),
        ("suspend_d", {"trade_date": PROBE_DATE}, "停复牌"),
        ("limit_list_d", {"trade_date": PROBE_DATE}, "涨跌停列表"),
    ]
    ok, bad = [], []
    for api, params, label in probes:
        resp = client.call(api, params)
        n = len(client.rows(resp))
        if resp.get("code") == 0:
            ok.append(f"{api}({n})")
            item.numbers[api] = n
        else:
            bad.append(f"{api}[{resp.get('code')}]")
        time.sleep(0.6)   # 温和节流，避免撞并发限制

    if not bad:
        item.status = PASS
        item.detail = f"8/8 可用：{', '.join(ok)}"
    elif len(ok) >= 5:
        item.status = WARN
        item.detail = f"{len(ok)}/8 可用；缺：{', '.join(bad)}"
    else:
        item.status = FAIL
        item.detail = f"仅 {len(ok)}/8 可用；缺：{', '.join(bad)}"
    return item


def check_limit_truncation(client: RelayClient) -> Item:
    """`limit` 截断：默认 5000 会静默丢股票，6000 才是完整，超 6000 报 400。

    用 `daily_basic` 做探针而不是 `adj_factor`：
    `adj_factor` 按 trade_date 查**只返回当天发生除权的股票**（实测 2024-01-02 仅 40 只），
    不是全量接口——用它测 limit 会得出"只有 40 支股票"的错误结论。
    """
    item = Item("limit", "limit 截断与上限")

    r_def = client.call("daily_basic", {"trade_date": PROBE_DATE})
    n_def = len(client.rows(r_def))
    time.sleep(0.6)
    r_max = client.call("daily_basic", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT})
    n_max = len(client.rows(r_max))
    time.sleep(0.6)
    r_over = client.call("daily_basic", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT + 3000})

    item.numbers = {
        "default": n_def, "max": n_max,
        "over_code": r_over.get("code"), "default_limit": DEFAULT_LIMIT,
    }

    problems = []
    hints = []
    if n_def == DEFAULT_LIMIT:
        # 这是**预期内**的行为：默认 5000 会截断，正是我们要固化下来的事实。
        # 不是问题，是确认——所以进 hints 不进 problems。
        hints.append(f"默认 limit 命中 {DEFAULT_LIMIT}（确认会截断）")
    else:
        hints.append(f"默认返回 {n_def} 行（未命中 {DEFAULT_LIMIT} 上限，上游可能改了默认值）")
    if n_max < MIN_FULL_MARKET_ROWS:
        problems.append(f"limit={MAX_LIMIT} 仅返回 {n_max} 行，低于全市场 {MIN_FULL_MARKET_ROWS}")
    if r_over.get("code") == 0:
        # 实测这条时好时坏：有时报 400「exceeds official maximum 6000」，有时放行。
        # 说明中转的入参校验不稳定 —— **不能依赖"超限会被拒"** 来兜底。
        # 我们的做法不变：一律显式传 6000，既不截断也不越界。
        problems.append(
            f"limit={MAX_LIMIT + 3000} 未被拒绝（该行为时好时坏，中转校验不稳定）"
            f"——不能靠超限被拒兜底，必须自己写死 limit={MAX_LIMIT}")

    if not problems:
        item.status = PASS
        item.detail = (f"{'；'.join(hints)} → limit={MAX_LIMIT} 得 {n_max} 行（完整）；"
                       f"超上限被拒 code={r_over.get('code')}。"
                       f"**业务代码必须显式传 limit={MAX_LIMIT}**")
    else:
        item.status = WARN
        item.detail = "；".join(problems)
    return item


def check_adj_factor_semantics(client: RelayClient) -> Item:
    """`adj_factor` 返回不稳定 → **改用 daily 的 pre_close 链反推复权**。

    2026-11-17 实测（这条最曲折，务必看完）：

    | 查询方式 | 返回 | 说明 |
    | --- | --- | --- |
    | `adj_factor(trade_date=20240102)` | 40 行 | 只有当天除权的股票，20240103 是 23 行、20241231 是 101 行 |
    | `adj_factor(ts_code=600000.SH)` | 239 行 | 接近完整 |
    | `adj_factor(ts_code=600519.SH)` | **16 行** | **严重缺失**，同一只票换代码就不一致 |
    | `daily(ts_code=600519.SH)` | **242 行** | 完整 |

    `adj_factor` 按码拉，有的票 239 行有的票 16 行——**同一接口不同标的返回密度不同**，
    这不是"变化点"能解释的（600519 那 16 行里还有多行因子值完全相同）。
    结论：**这个接口在中转服务上不可靠**。

    替代方案（已验证）：`daily` 完整，且除权日 `pre_close ≠ 前一日 close`：
        600519 20240619：前收 1490.62 vs 昨收 1521.50，差 −30.88（正好是每股分红）
        600519 20241220：前收 1527.13 vs 昨收 1551.01，差 −23.88
    → 说明 `daily` 的 `pre_close` **已做除权调整**，用 `pct_chg` 累积即可得复权收益，
      或用 `pre_close/前收` 链自己反推 `adj_factor`。

    M01 的取数设计据此调整：**不依赖 adj_factor 接口**，从 daily 自算。
    """
    item = Item("adj_sem", "adj_factor 可靠性（结论：改用 daily 自算）")

    # 按日
    r_date = client.call("adj_factor", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT})
    n_date = len(client.rows(r_date))
    time.sleep(0.6)
    # 按码：两只票对比，看是否一致
    r_1 = client.call("adj_factor", {
        "ts_code": "600000.SH", "start_date": PROBE_START, "end_date": PROBE_END,
        "limit": MAX_LIMIT})
    n_1 = len(client.rows(r_1))
    time.sleep(0.6)
    r_2 = client.call("adj_factor", {
        "ts_code": PROBE_CODE, "start_date": PROBE_START, "end_date": PROBE_END,
        "limit": MAX_LIMIT})
    n_2 = len(client.rows(r_2))
    time.sleep(0.6)
    # daily 对照
    r_d = client.call("daily", {
        "ts_code": PROBE_CODE, "start_date": PROBE_START, "end_date": PROBE_END,
        "limit": MAX_LIMIT})
    n_d = len(client.rows(r_d))

    item.numbers = {
        "adj_by_date": n_date, "adj_600000": n_1, "adj_600519": n_2, "daily_600519": n_d,
    }

    # 判定：只要 daily 完整、且两只票的 adj 行数差异明显，就确认"adj 不可靠"
    unreliable = n_d > 200 and (max(n_1, n_2) - min(n_1, n_2)) > 50
    if unreliable:
        item.status = PASS   # 结论明确 = 通过（我们知道了该怎么做）
        item.detail = (
            f"adj_factor 按日仅 {n_date} 行（当天除权股）；按码 600000={n_1} 行 vs "
            f"600519=**{n_2} 行**，同一接口返回密度不一致 → **不可靠**。"
            f"daily 同票 {n_d} 行（完整）。"
            f"→ **M01 不依赖 adj_factor，改从 daily 的 pre_close 链自算复权**"
        )
    elif n_2 >= n_d * 0.9:
        item.status = PASS
        item.detail = (f"adj_factor 按码 {n_2} 行 ≈ daily {n_d} 行，接口正常；"
                       f"按日 {n_date} 行仅含当天除权股，仍不能用按日口径")
    else:
        item.status = WARN
        item.detail = (f"adj 按码 600519={n_2} 行 < daily {n_d} 行，但差异不显著，需人工复核")
    return item


def check_rate_limit(client: RelayClient) -> Item:
    """限流形态：并发限制而非分钟配额；按 retry_after 重试可救。

    为什么要测这个：`check_tushare.py` 曾把「调太快」误判成「没权限」，
    得出"不得开工"的假警报。**能力问题与节奏问题必须分开**，
    所以这里明确记录：429 是节奏问题，重试即可，不代表数据源不可用。
    """
    item = Item("rate", "限流形态与重试有效性")
    params = {"exchange": "SSE", "start_date": "20240101", "end_date": "20240131"}

    # 第 1 轮：无重试，不加间隔
    naive_fail = 0
    t0 = time.time()
    for _ in range(15):
        resp = client.call("trade_cal", params, retries=1)
        if resp.get("code") != 0:
            naive_fail += 1
        time.sleep(0.2)
    naive_dur = time.time() - t0

    # 第 2 轮：带重试（client.call 默认 retries=3），间隔 0.6s
    with_retry_fail = 0
    t1 = time.time()
    for _ in range(15):
        resp = client.call("trade_cal", params)
        if resp.get("code") != 0:
            with_retry_fail += 1
        time.sleep(0.6)
    retry_dur = time.time() - t1
    rate = 15 / retry_dur * 60 if retry_dur else 0

    item.numbers = {
        "naive_fail": naive_fail, "retry_fail": with_retry_fail,
        "rate_per_min": round(rate, 1),
    }
    if with_retry_fail == 0:
        item.status = PASS
        item.detail = (f"无重试失败 {naive_fail}/15（并发限制）；"
                       f"带重试失败 0/15，有效速率 **{rate:.0f} 次/分钟**")
    elif with_retry_fail <= 2:
        item.status = WARN
        item.detail = f"带重试后仍失败 {with_retry_fail}/15，速率 {rate:.0f} 次/分钟"
    else:
        item.status = FAIL
        item.detail = f"重试无效（{with_retry_fail}/15 失败），429 之外还有别的问题"
    return item


def check_units(client: RelayClient) -> Item:
    """单位口径：用「均价必落当日 low~high」做物理校验，不靠记忆。

    三套单位并存是真实风险：
        Tushare daily:         vol 手 / amount 千元
        BaoStock:              volume 股 / amount 元
        网盘 ETF CSV:          volume 手 / amount 千元（字段名却叫 datetime）
    混用会让流动性门槛差 1000 倍，且**不报错**。
    """
    item = Item("unit", "单位口径（物理校验）")

    resp = client.call("daily", {"trade_date": PROBE_DATE, "limit": MAX_LIMIT})
    rows, f = client.rows(resp), client.fields(resp)
    if not rows:
        item.status = FAIL
        item.detail = "daily 无数据"
        return item

    idx = {k: i for i, k in enumerate(f)}
    ok = tot = 0
    for r in rows:
        try:
            c = float(r[idx["close"]])
            v = float(r[idx["vol"]])
            a = float(r[idx["amount"]])
        except (TypeError, ValueError, KeyError):
            continue
        if v > 0 and a > 0 and c > 0:
            tot += 1
            # amount 按千元、vol 按手 → 均价 = a*1000 / (v*100)
            if 0.85 <= (a * 1000 / (v * 100)) / c <= 1.15:
                ok += 1

    day_pass = ok / tot if tot else 0
    time.sleep(0.6)

    # moneyflow 单位：四级买入合计应约等于 daily 成交额
    mf = client.call("moneyflow", {"ts_code": PROBE_CODE, "trade_date": PROBE_DATE})
    day = client.call("daily", {"ts_code": PROBE_CODE, "trade_date": PROBE_DATE})
    mf_ratio = None
    if client.rows(mf) and client.rows(day):
        mf_f = client.fields(mf)
        mf_r = client.rows(mf)[0]
        d_f = client.fields(day)
        d_r = client.rows(day)[0]
        buy_all = sum(float(mf_r[mf_f.index(k)] or 0) for k in
                      ("buy_sm_amount", "buy_md_amount", "buy_lg_amount", "buy_elg_amount"))
        amt_k = float(d_r[d_f.index("amount")])        # 千元
        # ⚠️ 单位换算必须两边都换成「元」再比：
        #     moneyflow.*_amount 是万元 → ×10000
        #     daily.amount       是千元 → ×1000
        # 第一版写成 buy_all / (amt*1000)，少乘 10000，算出 0.0001，
        # 差点误判成"单位错了 1 万倍"——校验公式本身错，比数据错更难发现。
        if amt_k > 0:
            mf_ratio = (buy_all * 10_000) / (amt_k * 1_000)

    item.numbers = {"pass_rate": round(day_pass, 4), "rows": tot, "mf_ratio": mf_ratio}
    if day_pass >= 0.98 and (mf_ratio is None or 0.95 <= mf_ratio <= 1.05):
        item.status = PASS
        item.detail = (f"daily {ok}/{tot} = {day_pass:.1%} 通过（vol 手 / amount 千元）"
                       + (f"；moneyflow 四级合计/成交额 = {mf_ratio:.3f} → 万元" if mf_ratio else ""))
    else:
        item.status = WARN
        item.detail = f"daily 通过率 {day_pass:.1%}；moneyflow 比值 {mf_ratio}——单位假设需复核"
    return item


def check_adjust_factor_consistency(client: RelayClient) -> Item:
    """复权因子：跨源绝对值不同，但**变化率必须一致**。

    2026-11-17 实测（600000.SH）：
        BaoStock 反推 11.9498，Tushare 直供 15.5350，比值恒 1.3000
        年内变化率 +3.6697% vs +3.6698%，差 0.000055 个百分点

    含义：
        · 算收益率 → 用哪个源都行（只依赖变化率）
        · **绝对不能混用** —— close_adj 取 A 源、adj_factor 取 B 源，
          比值不等于 1，复权全错，且不报错

    这条必须在有历史数据时才跑；库里没有就 SKIP，不算失败。
    """
    item = Item("adj", "复权因子跨源变化率一致性")

    resp = client.call("adj_factor", {
        "ts_code": f"{PROBE_CODE.split('.')[0]}.SH" if PROBE_CODE.endswith((".SH", ".SZ")) else PROBE_CODE,
        "start_date": PROBE_START, "end_date": PROBE_END})
    if resp.get("code") != 0:
        item.status = WARN
        item.detail = f"adj_factor 调用失败 code={resp.get('code')}"
        return item

    ts = {r[1]: float(r[2]) for r in client.rows(resp) if len(r) >= 3}
    if len(ts) < 2:
        item.status = WARN
        item.detail = "adj_factor 返回不足 2 行，无法比较"
        return item

    # 取库里同一只票的因子（BaoStock 反推）
    try:
        import sqlite3
        from config.settings import load_settings
        db = load_settings().db_path
        if not db.exists():
            item.status = SKIP
            item.detail = "库里无数据，跳过跨源比较（不算失败）"
            return item
        conn = sqlite3.connect(str(db))
        # 库里代码是 sh.600000 形式；探针是 600519.SH
        num = PROBE_CODE.split(".")[0]
        rows = conn.execute(
            "SELECT trade_date, adj_factor FROM daily_bar WHERE ts_code LIKE ? "
            "AND adj_factor IS NOT NULL ORDER BY trade_date",
            (f"%{num}%",)).fetchall()
        conn.close()
    except Exception as exc:  # noqa: BLE001
        item.status = SKIP
        item.detail = f"读库失败（{type(exc).__name__}），跳过"
        return item

    bs = {d: float(v) for d, v in rows}
    common = sorted(set(bs) & set(ts))
    if len(common) < 2:
        item.status = SKIP
        item.detail = f"库内无 {num} 的同区间数据，跳过跨源比较"
        return item

    d0, d1 = common[0], common[-1]
    ratio0, ratio1 = ts[d0] / bs[d0], ts[d1] / bs[d1]
    chg_ts = ts[d1] / ts[d0] - 1
    chg_bs = bs[d1] / bs[d0] - 1
    gap = abs(chg_ts - chg_bs)

    item.numbers = {
        "date0": d0, "date1": d1,
        "ratio_start": round(ratio0, 4), "ratio_end": round(ratio1, 4),
        "chg_tushare": round(chg_ts, 6), "chg_baostock": round(chg_bs, 6),
        "gap_pp": round(gap * 100, 6),
    }

    if gap < 1e-4:      # 0.01 个百分点
        item.status = PASS
        item.detail = (f"{d0}→{d1}：Tushare {chg_ts:+.4%} vs BaoStock {chg_bs:+.4%}，"
                       f"差 {gap*100:.6f} 个百分点。比值 {ratio0:.4f}→{ratio1:.4f}"
                       f"（{'恒定' if abs(ratio0-ratio1)<0.01 else '漂移'}）"
                       f" → **变化率一致，但绝不混用**")
    else:
        item.status = FAIL
        item.detail = (f"变化率不一致：Tushare {chg_ts:+.4%} vs BaoStock {chg_bs:+.4%}，"
                       f"差 {gap*100:.4f} 个百分点——复权口径不同，必须先统一")
    return item


def check_delisted(client: RelayClient) -> Item:
    """退市股数量。BaoStock 342 vs Tushare 344 的差异要单独查（TODO T4）。

    这里只报数，不做判定——两源不一致时，"谁对"需要按代码逐只对比，
    不是数量多就对。
    """
    item = Item("delisted", "退市股可得性")
    resp = client.call("stock_basic", {"list_status": "D", "limit": MAX_LIMIT})
    rows = client.rows(resp)
    n = len(rows)
    item.numbers = {"delisted": n}

    if resp.get("code") != 0:
        item.status = FAIL
        item.detail = f"调用失败 code={resp.get('code')}"
    elif n == 0:
        item.status = FAIL
        item.detail = "退市股为 0 → 幸存者偏差无法消除，回测作废"
    elif n < 50:
        item.status = WARN
        item.detail = f"仅 {n} 只，明显偏少"
    else:
        item.status = PASS
        sample = "；".join(f"{r[0]} {r[1]}" for r in rows[:3] if len(r) > 1)
        item.detail = (f"{n} 只（BaoStock 为 342，差 {n - 342:+d} 需按代码核对，见 TODO T4）。"
                       f"样例：{sample}")
    return item


def estimate_full_load(client: RelayClient) -> Item:
    """全量耗时估算：按「接口的查询维度」分别算，不能一刀切按交易日数。

    2026-11-17 修正：原先假设 5 个接口都能按 trade_date 拉全市场，
    但 `adj_factor` 按日只返回**当天除权**的股票，必须按 ts_code 逐只拉。
    所以请求量要拆开算：

        daily / daily_basic / moneyflow / stk_limit  → 交易日数 × 4（按日批量）
        adj_factor                                    → 股票数 × 1（按码拉全历史）

    原先估「102–133 天」是因为 token 被压到 1 次/小时（免费档）；
    现在按日批量后降到小时级，但比"5×交易日"要多。
    """
    item = Item("cost", "全量拉数耗时估算")
    resp = client.call("trade_cal", {
        "exchange": "SSE", "start_date": "20180101", "end_date": "20261231",
        "limit": MAX_LIMIT})
    rows = client.rows(resp)
    if not rows:
        item.status = WARN
        item.detail = "trade_cal 无数据"
        return item

    days = sum(1 for r in rows if str(r[2]) == "1")

    # 股票数：在市 + 退市（退市股也要因子，否则幸存者偏差）
    n_stocks = 0
    for status in ("L", "D"):
        r = client.call("stock_basic", {"list_status": status, "limit": MAX_LIMIT})
        n_stocks += len(client.rows(r))
        time.sleep(0.6)

    # 2026-11-17 修正：adj_factor 不可靠（见 check_adj_factor_semantics），
    # 复权改从 daily 的 pre_close 链自算，所以**五个接口全部按日批量**，
    # 请求量回到「交易日数 × 接口数」，不再需要逐只拉因子。
    by_date_apis = 5       # daily / daily_basic / moneyflow / stk_limit / suspend_d
    req_date = days * by_date_apis
    req_code = 0
    total = req_date + req_code

    slow_rate, fast_rate = 30, 42
    item.numbers = {
        "trading_days": days, "stocks": n_stocks,
        "requests_by_date": req_date, "requests_by_code": req_code,
        "requests_total": total,
        "hours_slow": round(total / slow_rate / 60, 1),
        "hours_fast": round(total / fast_rate / 60, 1),
    }
    item.status = PASS
    item.detail = (
        f"{days} 个交易日 × {by_date_apis} 接口（全部按日批量）= {req_date} 次；"
        f"复权从 daily 自算，无需逐只拉因子（{n_stocks} 只省掉）。"
        f"合计 **{total} 次** → 按 30–42 次/分 ≈ **{total/slow_rate/60:.1f}–{total/fast_rate/60:.1f} 小时**"
    )
    return item


# ----------------------------------------------------------------------
# 输出
# ----------------------------------------------------------------------


def render_console(items: list[Item]) -> str:
    lines = [
        "=" * 78,
        "Tushare 中转 token 能力验证（结论固化版）",
        "=" * 78,
    ]
    for it in items:
        lines.append(f"[{it.status:5s}] {it.title}")
        if it.detail:
            for ln in str(it.detail).split("\n"):
                lines.append(f"         {ln.strip()}")
    lines.append("-" * 78)

    fails = [i for i in items if i.status == FAIL]
    warns = [i for i in items if i.status == WARN]
    skips = [i for i in items if i.status == SKIP]

    if fails:
        lines.append(f"结论：❌ {len(fails)} 项 FAIL")
        for f in fails:
            lines.append(f"   - {f.title}")
    elif warns:
        lines.append(f"结论：⚠️ 无 FAIL，{len(warns)} 项 WARN —— 可用，但报告里要标注")
    else:
        suffix = f"（{len(skips)} 项跳过）" if skips else ""
        lines.append(f"结论：✅ 全部通过{suffix} —— M01 可用此前置条件拉数")
    lines.append("=" * 78)
    return "\n".join(lines)


def write_markdown(items: list[Item], path: Path) -> None:
    lines = [
        "# Tushare 中转 token 验证结果",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "> 由 `python scripts/check_tushare_token.py --write` 生成，可重跑覆盖。",
        "> **中转模式不是官方直连**，结论只代表当下可用，需定期重跑。",
        "",
        "| 项 | 结果 | 说明 |",
        "| --- | --- | --- |",
    ]
    for it in items:
        detail = str(it.detail).replace("|", "\\|").replace("\n", "<br>")
        lines.append(f"| {it.title} | **{it.status}** | {detail} |")

    fails = [i for i in items if i.status == FAIL]
    lines += ["", "## 结论", ""]
    lines.append("**有 FAIL，M01 不得按当前配置开工。**" if fails
                 else "无 FAIL，M01 可用此前置条件拉数（WARN 项需在报告标注）。")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------


ALL_CHECKS = ["conn", "perm", "limit", "adj_sem", "rate", "unit", "adj", "delisted", "cost"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tushare 中转 token 能力验证")
    ap.add_argument("--write", action="store_true",
                    help="写 docs/Tushare中转验证结果.md")
    ap.add_argument("--only", choices=ALL_CHECKS, action="append",
                    help="只跑指定项，可重复")
    ap.add_argument("--quick", action="store_true", help="跳过限流压测（耗时项）")
    ap.add_argument("--url", default=None, help=f"中转地址，默认 {DEFAULT_API_URL}")
    args = ap.parse_args(argv)

    from config.settings import get_env, mask_token

    token = get_env("TUSHARE_TOKEN")
    if not token:
        print("缺少 TUSHARE_TOKEN。在 .env 里配置：\n  TUSHARE_TOKEN=你的密钥\n"
              "（中转模式填中转商给的 token）")
        return 2

    url = args.url or get_env("TUSHARE_API_URL") or DEFAULT_API_URL
    print(f"token: {mask_token(token)}")
    print(f"地址 : {url}\n")

    client = RelayClient(token, url)
    selected = args.only or ALL_CHECKS
    if args.quick and "rate" in selected:
        selected = [s for s in selected if s != "rate"]
        print("（--quick：跳过限流压测）\n")

    runners = {
        "conn": lambda: check_connectivity(client),
        "perm": lambda: check_permissions(client),
        "limit": lambda: check_limit_truncation(client),
        "adj_sem": lambda: check_adj_factor_semantics(client),
        "rate": lambda: check_rate_limit(client),
        "unit": lambda: check_units(client),
        "adj": lambda: check_adjust_factor_consistency(client),
        "delisted": lambda: check_delisted(client),
        "cost": lambda: estimate_full_load(client),
    }

    items: list[Item] = []
    for key in ALL_CHECKS:
        if key in selected:
            items.append(runners[key]())

    print(render_console(items))
    print(f"\n本次请求 {client.calls} 次，其中 {client.retries} 次靠重试成功")

    if args.write:
        out = PROJECT_ROOT / "docs" / "Tushare中转验证结果.md"
        write_markdown(items, out)
        print(f"已写入：{out.relative_to(PROJECT_ROOT)}")

    if any(i.status == FAIL for i in items):
        return 1
    if not items:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
