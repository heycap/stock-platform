# M02 · PIT 快照与事件表

> 阶段：**P0 核心** | 对应战略：§8 P0 出口条件、§10.5 事件窗口、§11 B5/B6
> 预计代码量：约 350 行
> ⚠️ **这是最容易做错、也最容易毁掉全部回测结果的模块。**

---

## 1. 目标与边界

**做什么**：
1. 每日抓取全量财务数据，落 `fina_pit`，**只追加不覆盖**
2. 每日抓取公司事件，落 `event_calendar`
3. 维护 `fina_snapshot_meta` 健康台账
4. 提供 `get_fina_asof(ts_code, trade_date)` —— **唯一合法的财务数据读取入口**

**不做什么**：不计算任何财务因子（那是 M04）。

---

## 2. 为什么必须自建快照（把道理讲透，不然会被当多余）

数据源（Tushare 等）的财务接口**只保留最新修正值**。举例：

```
2024-04-25  某公司公告 2023 年报：净利润 10.0 亿
2025-04-20  该公司追溯调整（会计政策变更）：2023 年净利润改为 9.2 亿
```

如果你在 2026 年回测 2024 年 5 月的策略，直接查接口拿到的是 **9.2 亿**——而 2024 年 5 月的你根本不知道这个数，当时市场看到的是 10.0 亿。

**这就是前视偏差，而且是最隐蔽的一种**：它不会报错，不会让回测崩，只会让回测悄悄变好看。

唯一解法：**每天抓一次，把当天看到的版本存下来，带 `snapshot_date`**。回测时只查 `snapshot_date <= 回测日` 的那一版。

### 2.1 ⚠️ 但自建快照救不了历史（2026-11-16 补，最容易误判的一条）

**快照只保证"入库后不变"，不保证"入库时拿到的是当时原始值"。**

系统 2026 年上线，2026 年才开始抓。你抓到的 2018 年财报，**已经是 2026 年修订过的版本**，
只是给它打上了 `snapshot_date = 2026-xx-xx` 的戳。回测 2018 年时按 `snapshot_date <= 2018-xx-xx`
过滤，这些数据一条都进不来——**过滤是对的，但结果是"历史财务全空"**。

于是只剩两条路，都必须承认代价：

| 路 | 做法 | 结果 |
| --- | --- | --- |
| ❌ 错误的路 | 不按 `snapshot_date` 过滤，直接用 | 前视偏差，回测系统性偏乐观，且**看不出来** |
| ✅ 走第一轮 | 承认历史财务不可用，回测只用量价+资金流 | 财务维度弃权，权重归一化重分配 |

**所以本项目的回测分两轮**（见 `M08` §0 与 `01` §五）：

- **轮 1（现在能做）**：层 1 量价 + 层 2 资金流，财务/估值/消息/AI **全部弃权**，
  走 `R_p = Σ(w·R)/Σw` 归一化，权重自动重分配。验证核心量价与资金假设。
- **轮 2（攒够真 PIT 后）**：从上线日起每日落盘原始公告与财报快照（追加不覆盖），
  攒满 **6–12 个月**后启用完整六维。

**两条判断必须写死，防止自欺**：

1. **轮 1 不过 → 策略不成立**。剩 0.30 权重救不回来，不用等轮 2。
2. **轮 1 过 ≠ 轮 2 会过**。财务维度还没验，轮 1 通过只说明"量价+资金有 alpha"。

**顺带一条便宜的防护**：`daily_basic` 的 `pe`/`pb` 同样不可用于历史——
它们是用**当前**财报算的。要 PE 就自己拿 `daily.close / (当时可得 EPS)` 重算，
成本不高，能挡住最脏的一处。**不许直接读 `pe_ttm` 字段做历史回测。**

## 3. 接口契约

```python
# src/m02_snapshot/fina.py
def snapshot_fina(trade_date: str) -> IngestResult:
    """拉全市场财务，写入 fina_pit（snapshot_date=trade_date）。
    同日重跑：先删当日 snapshot 再写，保证幂等。"""

def update_snapshot_meta(trade_date: str, count: int, status: str, err: str = None) -> None: ...

# src/m02_snapshot/events.py
def snapshot_events(trade_date: str, horizon_days: int = 90) -> IngestResult:
    """抓未来 90 天 + 过去 5 天的事件，覆盖禁买窗口所需范围。"""

# src/m02_snapshot/reader.py  —— 最重要
def get_fina_asof(ts_code: str, trade_date: str, fields: list[str] | None = None) -> dict | None:
    """返回 trade_date 当天「已知」的最新一期财务。
    实现必须同时满足：ann_date <= trade_date AND snapshot_date <= trade_date。"""

def get_events_in_window(ts_code: str, start: str, end: str) -> list[dict]: ...

def is_in_no_buy_window(ts_code: str, trade_date: str) -> tuple[bool, str | None]:
    """宪法 17 的执法函数。返回 (是否禁买, 原因)。"""

# src/m02_snapshot/health.py
def check_pit_continuity(days: int = 30) -> dict:
    """P0 验收用：最近 N 个交易日快照是否连续无断档。"""
```

## 4. 实现步骤

**Step 1 · 建表**
```sql
CREATE TABLE IF NOT EXISTS fina_pit (
    ts_code TEXT NOT NULL,
    ann_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    report_type TEXT,
    roe REAL, or_yoy REAL, netprofit_yoy REAL,
    grossprofit_margin REAL, netprofit_margin REAL,
    debt_to_assets REAL, ocf_to_or REAL,
    goodwill REAL, total_assets REAL,
    PRIMARY KEY (ts_code, end_date, snapshot_date)
);
CREATE INDEX IF NOT EXISTS idx_fina_asof ON fina_pit(ts_code, ann_date, snapshot_date);
```

**Step 2 · 抓取逻辑（关键在幂等）**
```
1. 拉全市场财务数据（一次性拉全量，不是逐股拉，避免 5000 次请求）
2. 只保留 ann_date 非空的记录（ann_date 为空 = 未公告，不能进库）
3. DELETE FROM fina_pit WHERE snapshot_date = :today   ← 幂等保证
4. INSERT 全量
5. UPDATE fina_snapshot_meta
```

**Step 3 · 事件抓取**
- 来源：交易所公告接口（免费）
- 需要识别的类型：
  | 事件 | 识别方式 |
  | --- | --- |
  | 定期报告 | 公告标题含「年报/半年报/季报/业绩预告/业绩快报」 |
  | 限售解禁 | 公告标题含「解除限售/上市流通」 |
  | 减持 | 含「减持计划/减持股份」 |
  | 股东大会 | 含「股东大会」 |
  | 分红 | 含「权益分派/分红派息」 |
- 解析出 `event_date`（不是公告日，是**事件发生日**）
- 置信度低的记为 `importance=1`，不确定的宁可不记（漏记比错记安全：漏记只是少禁买一次，错记会误伤）

**Step 4 · PIT 读取函数（这一段的 SQL 是整个系统最关键的 20 行）**
```python
def get_fina_asof(ts_code, trade_date, fields=None):
    sql = """
    SELECT * FROM fina_pit
    WHERE ts_code = ?
      AND ann_date <= ?
      AND snapshot_date <= ?
    ORDER BY end_date DESC, snapshot_date DESC
    LIMIT 1
    """
    return conn.execute(sql, (ts_code, trade_date, trade_date)).fetchone()
```

> 注意 `ORDER BY end_date DESC` 在前：优先取最新报告期；同报告期取最新快照。
>
> **但这里有个微妙问题**：如果某公司 2024Q1 在 4/28 公告、2023 年报在 4/20 公告，而回测日是 4/25——此时最新报告期是 2023 年报，`end_date DESC` 排序正确。如果反过来（2024Q1 先公告），也能正确取到 Q1。逻辑成立。

**Step 5 · 连续性与健康检查**
```python
def check_pit_continuity(days=30):
    open_days = 最近 days 个交易日的 trade_cal
    for d in open_days:
        row = fina_snapshot_meta[d]
        if not row or row.status != 'SUCCESS':
            gaps.append(d)
    return {"continuous": len(gaps)==0, "gaps": gaps,
            "coverage_avg": mean(ts_code_count)}
```

## 5. 验收（P0 硬门禁）

```bash
python -m src.m02_snapshot.health --check 30
# 期望：{"continuous": true, "gaps": [], "coverage_avg": 4800+}
```

单测必过：

```python
def test_no_lookahead_fina():
    """构造：20240101 已有 ann_date=20240301 的记录。
    查 get_fina_asof(code, '20240201') 必须返回 None 或更早的记录，绝不能返回 3 月那条。"""

def test_snapshot_idempotent():
    """同日跑两次 snapshot_fina，fina_pit 行数不变。"""

def test_ann_date_not_null():
    """fina_pit 里 ann_date 为空的记录数必须为 0。"""

def test_event_window_logic():
    """财报事件 T-3~T+1 内 is_in_no_buy_window 返回 True，T-4 和 T+2 返回 False。"""
```

## 6. 坑（逐条都是真实会踩的）

| 坑 | 后果 | 防法 |
| --- | --- | --- |
| **用 `end_date` 判断可见性** | 财报在 4/30 才公告，但代码从 1/1 就"看到了" | 只能用 `ann_date` |
| **忘记 `snapshot_date` 过滤** | 用了未来修正版 | 读取函数里硬编码两个条件，不许调用方传 |
| **重跑产生重复行** | 同一快照日多倍数据 | 先 DELETE 当日再 INSERT |
| **ann_date 为空也入库** | 未公告数据被当成已知 | 入库前过滤 |
| **事件日期用公告日** | 禁买窗口整体偏移 | 事件表存**事件发生日**，另存公告日备用 |
| **只抓当日不抓未来** | 禁买窗口只能看一天 | 每次抓未来 90 天 |
| **覆盖率骤降不告警** | 某天只抓到 200 只，因子全歪 | 与 20 日均值比，波动 >10% 置 PARTIAL |
| **财务数据只有年报** | 季度因子失效 | 确认接口含季报；报告期缺失时用前一期并标记 `is_stale` |

## 7. 与战略的一致性检查

| 战略要求 | 本模块如何满足 |
| --- | --- |
| §8「PIT 快照连续 30 个交易日无断档」 | `check_pit_continuity(30)` |
| §8「所有因子只读快照表，禁止直连供应商」 | `reader.py` 是唯一入口，M04 只能调它 |
| §10.5「事件表是 P0 必做项」 | `event_calendar` + `is_in_no_buy_window()` |
| §11 B5「事件表自建，不采购」 | 交易所公告接口，免费 |

## 8. 依赖

M00、M01（需要 `trade_cal` 和 `stock_basic`）
