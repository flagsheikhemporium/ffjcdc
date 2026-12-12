---
name: backtest-acceptance
description: 回测验收标准与引擎调用指南（canslim-quant 定稿口径）。T+1/成本/数据边界/口径披露清单 + 如何编写回测程序、调用回测引擎（bt_runner）、把结果放入回测归档（output/backtest_archive/）。当用户要求"回测/验证策略/上传回测/跑回测/把结果放进回测结果"时使用。
whenToUse: 用户提到回测、策略验证、回测验收、把策略跑一遍、结果放回测结果里、新增策略回测。
metadata:
  version: v1.0
  created: 2026-08-16
  scope: canslim-quant（主系统）
---

# 回测验收标准与引擎调用指南（v1.0）

> 用途：①让 AI 有统一标准判断"一个回测结果是否可接受"；②给 AI 完整的引擎调用方法，
> 使其能**编写回测程序 → 调用回测引擎 → 把结果放入回测结果归档**。

---

## 一、回测验收标准（定稿口径，逐项核对）

### 1. 执行口径（硬性）
- [ ] **T+1 对齐**：信号日（t）收盘选股 → 次日（t+1）**开盘价**买入；禁止当日收盘价成交（前视）
- [ ] **不可成交过滤**：按开盘/前收、历史板块与ST规则保守过滤涨跌停委托；禁止用当日最终high反推开盘可成交。停牌/缺失行情不ffill成可成交价格
- [ ] **涨跌停/退市**：ST 与退市股按策略域规则处理（保留或剔除要写明）

### 2. 成本模型（默认）
- [ ] 佣金 万 2.6（双边）+ 印花税 0.05% 卖出 + 滑点 0.1%
- [ ] 按实际买卖成交额扣佣金和滑点，仅卖出扣印花税；未变动头寸不收费，不向建仓前日期摊成本
- 卖出印花税按config/backtest.yaml(.example)分段：2023-08-28前0.1%，此后0.05%；旧归档的未分段结果须重新计算

### 3. 数据边界（必须披露）
- [ ] 行情：bars.db qfq 前复权；分年核查实际交易日、证券和字段覆盖，不把缓存非空率宣称为历史市场全集完整（turn 列 2019 前缺失）
- [ ] **2019 年前换手类因子结论一律作废**（覆盖不足，不可回补）
- [ ] 市值：hist_mv.db（实际首期按缓存核查，仅月份时滞后一月）｜ 财报：finance_ts.db（真实版本公告日 ann_date 对齐）

### 4. 样本与结论分级
- [ ] 样本 ≥ 60 个交易日；月频/季度调仓需覆盖 ≥ 1 个完整牛熊（建议 2021-2025 默认窗）
- [ ] 结论分级（与项目惯例一致）：
  | 分级 | 条件 |
  |---|---|
  | ✅ 有效 | 年化 > 0 且 夏普 > 配置门槛，样本达标且成交证据/口径全部通过 |
  | 🟡 观察 | 年化 > 0 但夏普/样本/成交证据不足；日线保守执行近似为观察 |
  | ❌ 无效 | 年化 ≤ 0，或存在前视/口径违规 |
- [ ] 展示：年化/回撤/夏普/索提诺/卡玛/胜率/期末净值（`bt_report.compute_metrics` 已计算）

### 5. 执行与样本披露
1. `backtest/core.py`使用共享持仓/现金账本，连续计算旧仓隔夜、新仓日内及持有期收益；新旧持仓相同不重复全换仓收费。
2. 日线涨跌停开盘保守拒单，不模拟集合竞价排队、冲击和容量，统一验收列为“观察”。不得将日线近似自动升级为“有效”。
3. 股票池按信号日之前已观察历史准入；市值表只有月份时滞后一个月使用，不按回测结束后的完整度/幸存状态筛池。
4. 缺失估值保留NaN，最后已知价仅用于账本延续，不视为可成交价；未确认的退市回收和底层退市覆盖必须披露。
5. `backtest_all_factors`和`BtEngine.backtest_classified`均使用同一执行账本；分类三池生成显式目标权重，右侧止损/高点回撤在收盘触发、次日开盘执行，跌停拒单后保留持仓并重试。
6. `bt_report.evaluate_acceptance`是归档/API唯一验收入口；新归档携带`acceptance-v2`和`ledger-v2`证据。旧归档不自动重标，应重跑验证。

---

## 二、引擎调用指南（AI 编写回测的标准姿势）

### 1. 动态回测（推荐：即时跑 + 自动归档）
```python
# 在 canslim-quant 仓库根运行
from backtest.bt_runner import run_backtest, list_strategies

print(list_strategies())                       # 策略目录（前端菜单同源）
r = run_backtest(strategy="tech3", topn=5, stocks=300,
                 start="2021-01-01", end="2025-12-31")
print(r["metrics"])                            # 年化/回撤/夏普/索提诺/卡玛/胜率…
```
- 已注册策略：`tech3`（技术三因子·月频）`script1`（大市值三因子·月频）
  `turn_low`（低换手防御·40 交易日）`factor_all`（因子全量·批处理）
- **每次运行自动归档**：历史 `output/backtest_archive/bt_{name}_{ts}.json` + 最新 `latest_{key}.json`
  → 前端 /backtest 页「历史记录」自动列出（无需手动放置）

### 2. 注册新策略（把 AI 写的策略接进菜单/引擎）
在 `config/strategies.yaml`（缺失时读取`.yaml.example`）登记策略：
1. `strategies`或兼容`extra`中增加元数据；声明`factor_list=[{name, sign}]`或受支持的`scorer`。
2. `rebalance`设置`M`/`Q`/正整数；换手率分位策略使用配置中的`top_pct`。
3. 业务目录、因子方向、执行费用、价格限制和验收门槛均来自配置，不再在代码维护注册表副本。

### 3. 独立回测脚本（自定义流程时）
```python
import sys; sys.path.insert(0, r"<canslim-quant 根>")
from data.cache import DailyCache            # 唯一数据读取接口
from backtest.bt_report import archive, compute_metrics

# ... 自己算 returns（pd.Series，index=交易日）与 benchmark ...
metrics = compute_metrics(returns)
archive(returns, params={"name": "我的策略", "strategy": "my_custom"},
        benchmark=bench, name="my_custom", category="策略",
        factors=["因子A", "因子B"], # verdict由统一验收函数决定，调用方不能手动升级

        save_html=True)                       # 可选 HTML 报告
```
- 归档文件自动写入 `output/backtest_archive/`（时间戳命名防覆盖）
- 前端 /backtest → 历史记录 → 分类筛选（策略/复刻/因子）+ 有效/无效 + 关键词搜索即可看到

### 4. 手动放置结果（第三方/外部回测）
- 格式：JSON 对齐 `bt_report.archive` payload（含 `metrics/params/dates/nav/benchmark/factors/verdict`）
- 放 `output/backtest_archive/bt_{name}_{YYYYMMDD_HHMMSS}.json`
- 或直接调用 `archive()`（推荐，保证格式正确）

---

## 三、验收动作模板（AI 判断结果时按此输出）

```
【回测验收】策略 <name>（<参数>）
- T+1/成本/一字板：✅/❌ <说明>
- 数据边界：✅/❌ <窗口/字段说明>
- 指标：年化 x% / 回撤 y% / 夏普 z / 样本 n 天
- 结论：✅有效 / 🟡观察 / ❌无效
- 披露：<口径近似清单>
- 归档：output/backtest_archive/<file>（已/未归档）
```

---

## 四、有界真实缓存验收与免费财务输入

```sh
# 默认即时策略（排除全因子），每策略最多600秒；不抓取行情或改行情库
.venv/bin/python -B backtest/acceptance_run.py --start 2021-01-01 --end 2025-12-31 --timeout 600
# 先完整获取营收同比所需报告期；仅写finance_ts.db专用免费源表
.venv/bin/python -B data/fetch_financial_pit.py --start 2019-03-31 --end 2025-09-30
```

- 免费源/分页、并发、时限由`config/financial_sources.yaml.example`及本地覆盖配置。逐季核对全分页总数，记录排除字段缺失行；只有整季完整下载才标记完成。回测窗口缺整季或月末可评分数量不足时阻断。
- 东方财富利润表`RPT_DMSK_FN_INCOME.NOTICE_DATE`对应当前版本披露日，可能比原始年报/季报晚一年或更久。不能把业绩表的原公告日与后来修订营收组合。
- 该免费快照缺少被覆盖的原始历史版本，只能保守地从当前版本披露日起使用；存在历史截面缺口，归档最多“观察”，不声称已恢复完整PIT历史。
- `finance.db`没有公告日期，不得推断；`finance_quality.db.pub_date`可能由旧AkShare脚本填成报告期，不得用于补公告日期。
- 输出`output/backtest_acceptance/<timestamp>/status.json`及`report.md`，含真实运行状态、分年收益/覆盖、面板/模型/配置SHA256。旧归档保留。批次含阻断/失败返回非零退出码，不把缺数据伪装为完成收益。

## 参考
- 引擎：`canslim-quant/backtest/bt_runner.py`、`bt_report.py`（归档/指标）
- 因子全量回测：`canslim-quant/backtest/backtest_all_factors.py`
- 数据读取：`canslim-quant/data/cache.py`
- 前端：`/backtest`（策略目录 API：`/api/live/backtest_strategies`）


---

📡 free trading signals — daily picks → [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
