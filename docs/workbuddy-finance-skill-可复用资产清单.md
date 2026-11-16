# 可复用资产清单（避免重复造轮子）

> 来源：内置 skill `workbuddy-finance-skill`
> 路径：`C:/Tools/Workbuddy/resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills/workbuddy-finance-skill/`
> **M04 / M05 / M07 开工前先看这份，别从零写。**

## 最重要的一条：抄算法，不要抄代码

这些脚本里普遍带 `_fetch_okx()` —— **它们是给加密货币（OKX 交易所）写的**。

| 可以直接用的 | 必须替换的 |
| --- | --- |
| 指标计算公式（RSI / ADX / 布林 / OBV / K 线形态 / 缠论 / 谐波） | **数据入口**：`_fetch_okx()` → 我们的 `load_bars()`（只读 PIT 快照表） |

**如果直接 import 这些模块，就等于在 `src/m04_factors/` 里引了一个联网取数源**——违反铁律「因子只能读快照」，而且是比调 tushare 更离谱的一种（crypto 行情混进 A 股因子）。静态检查 `check_no_factor_online_source()` 应该拦得住，但别去试它。

正确做法：**把函数体抄过来，数据参数改成我们自己的 DataFrame**，删除或不再使用 `_fetch_okx`。

---

## 技术指标（M04 技术面子桶 / M05 打分）

`scripts/price-action/basic_indicators.py`（302 行）

| 函数 | 覆盖我们的哪个子桶 | 备注 |
| --- | --- | --- |
| `compute_rsi(close, period=14)` | 反转子桶 | 标准 Wilder RSI，可直接用 |
| `compute_adx(...)` | 趋势子桶 | 趋势强度，比单纯均线斜率稳 |
| `compute_bollinger(...)` | 波动子桶 | 带宽可做「挤压突破」的前置条件 |
| `compute_obv(close, volume)` | 量能子桶 | 量价配合，正好补我们技术面的量能格 |

**注意**：这几个都是纯函数（输入 Series/DataFrame，出 Series），签名干净，是四个文件里最好用的。**先抄这个。**

## 形态与结构（M04 候选，需过五道门才进池）

| 文件 | 内容 | 对我们有用吗 |
| --- | --- | --- |
| `candlestick_patterns.py`（590 行） | K 线形态识别 | 有价值：10 日窗口里「三红兵/锤子线/吞没」类信号在 A 股散户结构里确实有效。但**必须自己做 IC 检验**，形态类因子最容易过拟合 |
| `chan_theory.py`（225 行） | 缠论分型/笔/中枢 | 参考价值大于实用价值：逻辑难以量化成连续分值，与我们「截面排序」体系不好接 |
| `elliott_wave.py`（458 行） | 波浪计数 | **建议不用**：主观性强，无法稳定复现，与「可复现的确定式」冲突 |
| `harmonic_patterns.py`（510 行） | 谐波形态 | 同波浪，先放观察池 |
| `ichimoku.py`（195 行） | 一目均衡表 | 可用：云层位置/厚薄可做趋势强度因子 |
| `smart_money.py`（190 行） | 资金痕迹（SMC） | 概念与我们的「资金面 0.25」相近，但实现是按 K 线结构判的，**不是真实资金流**，别当成资金面用 |

## 量化引擎（M04 / M08）

| 文件 | 内容 | 怎么用 |
| --- | --- | --- |
| `quant/factor_multi.py`（202 行） | 多因子截面打分：动量/反转/波动/量比 → zscore → 等权 → TopN | **算法骨架可参考**，尤其 `zscore_cross_section()` 与我们 M05「加权前先截面 zscore」一致 |
| `quant/factor_fundamental.py`（127 行） | 基本面因子 | 看一眼即可，我们的基本面权重只有 0.07，且要 PIT，它没有 |
| `quant/volatility.py`（162 行） | 波动率类策略 | M08 做风险归因时可参考 |
| `quant/seasonality.py`（145 行） | 季节性 | 参考：「某月效应」在 A 股有过研究，可作为一个待检验假设 |
| `quant/pair_trading.py`（152 行） | 配对交易 | 暂不用：我们是单边选股，不做对冲 |
| `quant/minute_data.py`（146 行） | 分钟级 | 暂不用：我们只有日线 |

## ⚠️ 不能照搬的三处（口径冲突，以我们的文档为准）

| 它们的做法 | 我们的口径 | 冲突后果 |
| --- | --- | --- |
| 四因子**等权**打分 | **子桶内等权、桶间等权 + 加权前截面 zscore**（M05 §2） | 等权会让动量与反转互相抵消，维度分趋近 0 |
| 直接用 z 值排序取 TopN | **z 值 → 当日百分位 → 查校准曲线 → 评级**（M05 §2.5） | 跳过百分位，校准曲线跨日不可比 |
| 无交易成本、无涨跌停、无停牌处理 | M03 撮合模拟器统一处理 | 它们算出的"收益"是毛收益，不能直接对比我们的净收益 |

**判断标准**：算法照抄，**口径一律以 `docs/02-全局常量与参数.md` 和模块文档为准**。这些脚本是通用框架，我们是 7 只 / 12 天 / 2 万元特化的，参数不能通用。

## 方法论 references（写因子和策略前读）

| reference | 用在哪 |
| --- | --- |
| `references/quant-factor-research.md` | **M04 五道门的理论依据**：IC/IR、分层回测、单调性、因子衰减 |
| `references/market-state.md` | **M07 状态机**：市场广度、赚钱效应怎么算 |
| `references/abnormal-detection.md` | 放量异动归因，可做消息面因子的输入 |
| `references/trade-plan.md` | 与我们 §4.2/§4.3 的入场退出规则对照，看有没有漏的条件 |
| `references/daily-briefing.md` | **M10 报告**的盘前/收盘结构参考 |
| `references/html-report-style.md` | M10 出 HTML 报告时的样式与图表规范 |

## 用之前必须做的三件事

1. **换数据入口**：删 `_fetch_okx`，改成本地快照 DataFrame（列名对齐 `docs/03-数据契约.md`）
2. **过五道门**：任何抄来的指标都要走 §3.3 的 IC / 单调 / 稳定 / 增量 / 口径唯一性检验，**没过的进观察池，不进打分**
3. **登记来源**：在因子元数据里写清「算法来源：workbuddy-finance-skill/price-action」，出问题时能回溯

## 取数技能（对话取数，**不是**入库）

上面几节讲的是「指标怎么算」。这一节讲「数从哪来」——两件事，别混。

本机可用的取数技能有四个，都由 AI 在识别到金融问题时**自动加载**，老板不需要手动喊：

| 技能 | 来源路径 | 能力 | 前提 |
| --- | --- | --- | --- |
| `workbuddy-finance-skill` | `…/workbuddy-builtin/skills/workbuddy-finance-skill/` | 金融总入口：红线、检索路由、输出规范；另含 `scripts/` 算法与 `references/` 方法论 | 无 |
| `westock-data` | `…/cache/cb_teams_marketplace/finance-data/1.7.0/skills/westock-data/` | 腾讯自选股：K 线（`--fq hfq` 后复权）、资金流区间、停复牌、龙虎榜、财报、交易日历、板块估值 | **需装 `westock` CLI** |
| `westock-screener` | 同上目录 `westock-screener/` | 全市场批量筛选（自然语言 → 条件） | 同上 |
| `neodata-financial-search` | 同上目录 `neodata-financial-search/` | 自然语言问金融数据，130+ 工具，含研报舆情 | **需授权 token** |

### ⚠️ 技能不能替代 M01（这条最要紧）

| | 对话取数（技能） | 项目入库（M01 自己写） |
| --- | --- | --- |
| 谁触发 | AI 看你说什么 | 定时任务，无人值守 |
| 数据落哪 | 屏幕 | SQLite，约 800 万行 |
| 可重复吗 | 每次现问 | 必须幂等 + 断点续传 |
| 干什么用 | 现在想看一眼某个数 | 回测要 8 年全历史 |

M01 要拉「主板全量 3200 只 × 8 年 + 后复权 + 涨跌停 + 停牌状态」，这是 ETL，技能做不了。
**正确用法：技能用来做 T11 验证**（退市股有没有、后复权对不对、字段长什么样），
验完之后 M01 仍然要自己写。二者互补，不能互相替代。

### ⚠️ 两个技能的路由规则互相打架

- `workbuddy-finance-skill` 规定优先级：已连接的金融 MCP → `domain_search` → WebSearch
- `westock-data` 规定：命中能力域时**禁止**用 web_search、HTTP 直连或**其它金融 Skill** 替代

两份来自不同团队（一个产品内置、一个插件市场），开发时互不知情。
实际使用中会冲突，需要人工判断：**查单只票的行情/资金流，用 westock；查规则、研报、制度，用 finance-skill 的检索链。**

### 不能指望技能做的三件事

1. **批量历史入库** —— 见上表
2. **替代 T11 的数据源结论** —— 技能能取到数 ≠ 数据源适合做 8 年回测（限流、字段缺失、口径变更都不在技能层面暴露）
3. **当权威** —— 技能返回的仍是二手数据；口径冲突时以交易所规则原文和 `docs/03-数据契约.md` 为准

---

## 一句话

**能省的是"指标怎么算"，不能省的是"这个指标在我们的池子里有没有用"。**前者抄，后者必须自己测。
