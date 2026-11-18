# Tushare 中转 token 验证结果

> 生成时间：2026-11-17 12:39
> 由 `python scripts/check_tushare_token.py --write` 生成，可重跑覆盖。
> **中转模式不是官方直连**，结论只代表当下可用，需定期重跑。

| 项 | 结果 | 说明 |
| --- | --- | --- |
| 中转连通性与 token 有效性 | **PASS** | http://tus.sxdata.top/tu_share/ 可达，trade_cal 返回 10 行 |
| 接口权限清单 | **PASS** | 8/8 可用：stock_basic(100), daily(5329), daily_basic(5329), adj_factor(40), moneyflow(5089), stk_limit(5377), suspend_d(17), limit_list_d(75) |
| limit 截断与上限 | **WARN** | limit=9000 未被拒绝（该行为时好时坏，中转校验不稳定）——不能靠超限被拒兜底，必须自己写死 limit=6000 |
| adj_factor 可靠性（结论：改用 daily 自算） | **PASS** | adj_factor 按日仅 40 行（当天除权股）；按码 600000=239 行 vs 600519=**16 行**，同一接口返回密度不一致 → **不可靠**。daily 同票 242 行（完整）。→ **M01 不依赖 adj_factor，改从 daily 的 pre_close 链自算复权** |
| 单位口径（物理校验） | **PASS** | daily 5329/5329 = 100.0% 通过（vol 手 / amount 千元）；moneyflow 四级合计/成交额 = 1.000 → 万元 |
| 复权因子跨源变化率一致性 | **SKIP** | 库内无 600519 的同区间数据，跳过跨源比较 |
| 退市股可得性 | **PASS** | 344 只（BaoStock 为 342，差 +2 需按代码核对，见 TODO T4）。样例：000003.SZ 000003；000004.SZ 000004；000005.SZ 000005 |
| 全量拉数耗时估算 | **PASS** | 2184 个交易日 × 5 接口（全部按日批量）= 10920 次；复权从 daily 自算，无需逐只拉因子（5923 只省掉）。合计 **10920 次** → 按 30–42 次/分 ≈ **6.1–4.3 小时** |

## 结论

无 FAIL，M01 可用此前置条件拉数（WARN 项需在报告标注）。
