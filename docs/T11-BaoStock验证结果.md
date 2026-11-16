# T11 · BaoStock 数据源能力验证结果

> 验证时间：2026-11-16 22:11
> 本文件由 `python scripts/check_baostock.py --write` 生成，可重跑覆盖。

| 项 | 结果 | 说明 |
| --- | --- | --- |
| 退市股可得性 (query_stock_basic status=0) | **PASS** | 退市股 342 只（占全部股票 6.1%），数量合理。样例：sh.600001 邯郸钢铁 退市 2009-12-29；sh.600002 齐鲁石化 退市 2006-04-24；sh.600003 ST东北高 退市 2010-02-26 |
| 后复权 (adjustflag=1 vs 3, sh.600519) | **PASS** | 后复权 11743.36 vs 不复权 1685.01，比值 6.9693 |
| 停牌状态 (tradestatus, sh.600519 2024-01) | **PASS** | 22 个交易日，停牌 0 天，ST 0 天——字段可用（该票本期无停牌属正常） |
| 涨跌停推算素材 (preclose/pctChg, sh.600519) | **PASS** | preclose=1726.0000 pctChg=-2.374900 —— 可自行推算涨跌停价（BaoStock 不直供 limit_up，须按板块幅度算，注意 ST ±5%） |

## 结论

无 FAIL，BaoStock 可作 M01 数据源（WARN 项需在文档标注）。
