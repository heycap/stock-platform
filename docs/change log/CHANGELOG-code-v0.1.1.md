# CHANGELOG · 代码 v0.1.1（2026-11-12）

> 本轮任务：**在 M01 开工前把常量表与文档同步**。
>
> 起因：架构师指出 `config/constants.py` 还是旧值，带着旧常量拉数据会多拉 1000+ 只双创、池子门槛差 10 倍混入垃圾票，拉完还得重拉。
>
> 验证后确认架构师判断正确，**而且实际范围比他列的大**——他说「改 2 处 + 新增 5 处」，实测是「改 2 处 + 新增 7 处 + 连带修 4 处」。

---

## 一、架构师列对的（2 改 + 5 增）

| # | 项 | 旧 | 新 |
| --- | --- | --- | --- |
| 1 | `MIN_AVG_AMOUNT_20D` | `5_000_000`（500 万） | **`50_000_000`（5000 万）** |
| 2 | `EXCLUDE_GEM` | `False` | **`True`** |
| 3 | `MIN_TICKET_FOR_RATE` | — | `COMMISSION_MIN / COMMISSION_RATE` = 20,000 |
| 4 | `CAPITAL` | — | 20,000 |
| 5 | `MIN_VIABLE_CAPITAL` | — | `MIN_TICKET_FOR_RATE × 8` = 160,000 |
| 6 | `POOL_MIN_TOTAL_MV` | — | 3,000,000,000（30 亿，暂定） |
| 7 | `POOL_REBALANCE` | — | `"month_end"` |

## 二、架构师漏列的（2 增 + 4 连带）

**补充新增 2 个**：文档 §十三.3 里还有两项没进代码，若只补 5 个仍不同步。

| 项 | 值 | 为什么不能漏 |
| --- | --- | --- |
| `ADV_WINDOW` | 20 | `resolve_pool` 算日均成交额要用；写死 20 在业务代码里会触发裸数字扫描 |
| `POOL_SNAPSHOT_TABLE` | `"pool_snapshot"` | 表名一旦在 M01/M06 各写一遍，改名时必漏一处 |

**连带修 4 处（这是漏掉会直接跑挂的地方）**：

| 位置 | 问题 | 处理 |
| --- | --- | --- |
| `constants.py` `STOP_LOSS_GEM = -0.12` | 战略 §4.3 已删除 −12% 分档（v1.4），代码还留着 | 改名 `STOP_LOSS_GEM_REFERENCE`，明确"参考值，不启用" |
| `constants.py` `STOP_LOSS_BY_BOARD` | 含 GEM/STAR 两档，与「已排除双创」矛盾 | **只留 `{MAIN: -0.07}`** |
| `validate.py` `validate_stop_loss_by_board()` | 硬性要求 GEM/STAR 档存在，改表后必失败 | 重写：改为校验「排除项为 True 时不得留档位」 |
| `tests/test_constants.py` | `test_stop_loss_by_board` 断言 GEM 存在；`known` 集合引用 `STOP_LOSS_GEM` | 重写 + 改名 |

---

## 三、一个设计上的改进：把「排除双创」从开关变成结构

**改动前**：`EXCLUDE_GEM = False` + 止损表含 GEM/STAR 档。靠人记住"不选双创"，靠注释提醒"别用 −12%"。

**改动后**：

```python
STOP_LOSS_BY_BOARD = {
    BOARD_MAIN: STOP_LOSS_MAIN,
}

def get_stop_loss(board: str) -> float:
    if board not in STOP_LOSS_BY_BOARD:
        raise NotImplementedError(...)   # 明确失败，不兜底
    return STOP_LOSS_BY_BOARD[board]
```

**为什么这样更好**：

| 方案 | 「误用」的后果 |
| --- | --- |
| 保留 GEM 档 + 注释"别用" | 某天有人写 `STOP_LOSS_BY_BOARD[board]`，静默拿到 −12%，在 10% 涨跌幅的主板上等于把止损放宽 5 个点，**没有任何报错** |
| 表里没有该键 | `KeyError` / 我们主动抛的 `NotImplementedError`，**问题立即暴露** |

这跟 `avg_cap` 那个教训同源：**不报错、不崩，只会悄悄让结论偏掉的错误，是最贵的**。所以宁可用"结构上不存在"来表达约束，而不是"文档上写了不要用"。

**注意区分**（这点容易搞混）：

| 表 | 保留范围 | 理由 |
| --- | --- | --- |
| `LIMIT_PCT_BY_BOARD` | **全部 5 个板块** | 涨跌幅是**交易所制度**，撮合引擎算涨跌停价必须知道，保留是对的 |
| `STOP_LOSS_BY_BOARD` | **只有 MAIN** | 止损是**策略参数**，只应含实际启用的档位 |

---

## 四、新增自检（原来这两块完全没有校验）

| 函数 | 拦什么 |
| --- | --- |
| `validate_pool_params()` | 成交额门槛 ≥5000 万；三个排除项必须为 True；`POOL_REBALANCE` 必须是 month_end（否则回测有前视）；`ADV_WINDOW ≥5` |
| `validate_capital_params()` | `MIN_TICKET_FOR_RATE` 必须由分项推导（不许手写）；`MIN_VIABLE_CAPITAL` 必须 = 临界单笔 × 8 |

`validate_all()` 已接入这两项，启动自检即生效。

---

## 五、测试：43 → 49 项

新增 6 项：

| 测试 | 钉住什么 |
| --- | --- |
| `test_get_stop_loss_raises_for_excluded_board` | 未启用板块必须抛异常，不得兜底 |
| `test_pool_excludes_gem_and_bse` | 三个排除项必须为 True |
| `test_pool_amount_threshold_not_missing_a_zero` | 5000 万 ≠ 500 万（**这条就是为防那次 10 倍错**） |
| `test_pool_rebalance_is_month_end` | 池子必须月末快照 |
| `test_min_ticket_for_rate_derived` | 临界单笔必须推导，不许手写 |
| `test_capital_below_min_viable` | 记录「2 万 < 16 万」这个事实 |

**最后一条的设计意图**：它不是"测试失败"，而是把约束钉在代码里。哪天补足资金、把 `CAPITAL` 改到 ≥16 万，这条会失败——提醒同步撤掉 M06 的「未达最小可行」告警。**用测试失败来触发文档同步**，比靠人记住可靠。

---

## 六、反向验证（证明测试不是空的）

只跑绿不算验过，必须证明**写错时能被抓住**。注入三种错误各跑一次：

| 注入的错误 | 被谁抓住 |
| --- | --- |
| `MIN_AVG_AMOUNT_20D` 改回 `5_000_000` | ① `test_pool_amount_threshold_not_missing_a_zero` ② `test_validate_all_passes` |
| 把 GEM 档悄悄加回 `STOP_LOSS_BY_BOARD` | ① `test_stop_loss_by_board` ② `test_get_stop_loss_raises_for_excluded_board` ③ `test_validate_all_passes` |
| `EXCLUDE_GEM` 改回 `False` | ① `test_pool_excludes_gem_and_bse` ② `test_validate_all_passes` |

三类全部被抓，每类至少两层（专项单测 + `validate_all`）。**恢复后 49 项全绿。**

---

## 七、同步的文档

| 文件 | 改动 |
| --- | --- |
| `docs/02` §五 | `STOP_LOSS_GEM` → `STOP_LOSS_GEM_REFERENCE`（标"不启用"）；新增说明「为什么涨跌幅表保留全部、止损表只留主板」 |
| `docs/02` §十三.3 | 补 `ADV_WINDOW`（原先只有 REBALANCE / SNAPSHOT_TABLE） |
| `docs/CHANGELOG-v1.4.md` | 其「遗留」表标注：**本轮已全部清除** |

---

## 八、遗留与风险

| 项 | 状态 |
| --- | --- |
| `POOL_MIN_TOTAL_MV = 30 亿` 仍是拍的 | ⚠️ **待 T15**。M01 出数后按「市值分位数 × 日均成交额」二维分布校准，代码注释已标"暂定" |
| `CAPITAL = 2 万 < MIN_VIABLE = 16 万` | ⚠️ 已知事实，不阻塞 P0–P3；P4 实盘前必须解决（T04 三条出路） |
| 历史数据尚未拉取 | P0 未开工，本轮只同步常量 |

**结论：M01 可以开工了。** 常量、校验、测试、文档四处已对齐，且有三类错误注入的反向验证作证。
