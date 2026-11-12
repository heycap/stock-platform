# 代码侧变更 v0.1.6（2026-11-13）

> 起因：老板问「TUSHARE_TOKEN 未配置，需要我怎么做？」
> 答案不该是"你去配，配完告诉我"，而应该是**"你只需做两件事，其余我都装好了"**。
> 所以这一轮把 T11 从"待验证清单"变成了"一条命令"。

---

## 一、老板要做的只有两步

```bash
# ① 填 token（3 分钟，只需一次）
cp .env.example .env
#   打开 .env，把 TUSHARE_TOKEN= 后面换成你的密钥
#   密钥在 https://tushare.pro/ → 个人中心 → 接口 TOKEN

# ② 跑验证
python scripts/check_tushare.py --write
```

输出直接给结论：`✅ 三项全过 —— M01 可以开工拉数` / `❌ N 项 FAIL —— 不要先拉数`，并把结果写进 `docs/T11-验证结果.md` 留档。

**不需要**：设系统环境变量、装依赖、改代码、记命令。

---

## 二、新增 `scripts/check_tushare.py`（约 340 行）

验证四项，顺序有讲究：

| # | 项 | 为什么这个顺序 |
| --- | --- | --- |
| 1 | 积分档位 | **先看**。后面的失败才好判断是"没权限"还是"真没数据" |
| 2 | 退市股可得性 | 唯一会让回测作废的一项 |
| 3 | namechange 权限 | 拿不到则 ST 判定降级 |
| 4 | 单次返回截断 | 截断则 M01 必须分批 |

设计要点：

- **失败不吞异常、不猜**。每项独立 try/except，错误按 `TOKEN / PERMISSION / NETWORK / OTHER` 分类，各自给可执行的处置建议。
- **报错分类的顺序很关键**：`token` 关键词必须最先判，否则"您的token不对"会落到 OTHER，提示变成"检查网络"——把人往完全错的方向带。**这不是假设，是第一次接假 token 时真踩到的。**
- **判据用"差太多"而不是"等于上限"**：截断判据是 `返回行数 vs 应交易数` 的差额，不是死盯 6000。接口上限会变，盯死数字会误判。
- **token 永远脱敏**：输出里只有 `abcd****mnop`，有测试钉住。

---

## 三、`config/settings.py`：支持 `.env`（零依赖）

| 变化 | 说明 |
| --- | --- |
| 新增 `load_dotenv()` | 极简解析，支持 `KEY=v`、`export KEY=v`、引号、注释；不支持插值（用不上） |
| 新增 `get_env()` | **环境变量优先，其次 `.env`**；空字符串视为未设置 |
| 新增 `mask_token()` | 日志与脚本输出统一脱敏 |
| `require_tushare_token()` 报错信息重写 | 从"你自己 export"改成"复制 .env.example，填一行，重跑" |

`.env` 已在 `.gitignore`（第 10 行）；`.env.example` 未被忽略，只有占位符。

---

## 四、实测踩到两个依赖坑（都已修）

| 坑 | 表现 | 处理 |
| --- | --- | --- |
| **tushare 依赖声明不全** | 装完 1.4.29 后 `import tushare` 直接报 `No module named 'six'` | requirements 显式补 `six>=1.16` |
| **默认装到 pandas 3.1.1** | tushare 1.4.29 是 2024 年代码，大量用 pandas 1.x/2.x 写法；pandas 3.0 强制 Copy-on-Write 并移除旧 API | **降级并锁 `pandas>=2.2,<3`**，实测 2.3.3 + numpy 2.5.4 可用 |

第二个坑值得多说一句：**它不会立刻炸**。会炸在某个接口的某个字段上，表现为"某天某个字段变 NaN"，而那种 bug 不会指向版本，只会指向你的代码。所以宁可现在降级。

实测可用组合（已记入 TODO T18，M12 要冻结）：

```
Python 3.13.12 / pandas 2.3.3 / numpy 2.5.4 / tushare 1.4.29 / six 1.17.0
```

---

## 五、连通性已验证（用假 token 打真接口）

不是"代码写完了"，是**真发出去了请求**：

```
$ python scripts/check_tushare.py
tushare 版本：1.4.29
连通性失败 [TOKEN]：您的token不对，请确认。
token 无效或没复制全。去 https://tushare.pro/ 个人中心重新复制……
```

能拿到服务端这句回包，说明三件事都已成立：**网络通、包体正常、请求签名流程跑通**。剩下的只差一个有效 token。

---

## 六、测试 76 → 93（新增 17 条）

`tests/test_check_tushare.py` 只测判定逻辑，不测取数（取数靠真 token，属人工验证）。

其中 6 条是这次真踩出来的坑：

| 测试 | 钉住什么 |
| --- | --- |
| `test_empty_items_is_not_pass` | 无 token 时汇总曾打印"三项全过"——零项验证不可能全过 |
| `test_classify_invalid_token_counts_as_token_not_other` | "您的token不对"必须归 TOKEN，不能落到 OTHER |
| `test_delisted_zero_is_fail` | 0 只退市股必须是 FAIL 而不是 WARN |
| `test_truncation_small_gap_is_pass` | 少几十只是正常（停牌/新股），不该报警 |
| `test_delisted_zero_listed_does_not_crash` | 除零保护 |
| `test_token_masked_in_output` | 汇总里绝不能出现完整 token |

---

## 七、文档同步

| 文件 | 改动 |
| --- | --- |
| `docs/TODO.md` T11 | 加「怎么跑」+ 当前状态（依赖已装、连通已验证、只差 token）+ 两个依赖坑 |
| `docs/TODO.md` T18 | **新增**：依赖版本冻结（M12 前），含实测版本表 |
| `docs/站会纪要.md` | 阻碍 1 从"等老板提供"改成"两步可解 + 具体命令" |
| `README.md` | 仓库结构加 `.env.example` 与 `scripts/check_tushare.py` |
| `requirements.txt` | 解注释数据栈，锁定版本区间，写明两个坑的由来 |

---

## 八、下一步（token 到位后）

1. `python scripts/check_tushare.py --write` → 看结论
2. 若退市股 FAIL → **停止开发**，先解决数据源（换源或确认积分），不拉数
3. 若截断 WARN → M01 的 `sync_bars_range` 必须带分批 + checkpoint 断点续传
4. 若全过 → 按 T15 需要的三项实测（主板只数、成交额分位、退市股覆盖率）出数，再定市值门槛
