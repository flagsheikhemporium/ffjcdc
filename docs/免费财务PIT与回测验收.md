# 免费财务输入与收益验收

默认验收只运行配置中 `instant: true` 的策略，每个策略独立子进程、设置超时；不运行全因子，不抓取或修改日线。

```sh
.venv/bin/python -B backtest/acceptance_run.py --start 2021-01-01 --end 2025-12-31 --timeout 600
```

结果位于 `output/backtest_acceptance/<timestamp>/status.json` 与 `report.md`。成功策略保存面板、模型源码、有效配置 SHA256，原始历史归档保留；报告提供连续持仓收益的分年切片、实际缓存覆盖及阻断原因。含阻断或失败的批次以非零退出码结束。

财务输入缺失时，可获取真实带版本披露日的免费利润表：

```sh
.venv/bin/python -B data/fetch_financial_pit.py --start 2019-03-31 --end 2025-09-30
```

该命令受 `config/financial_sources.yaml.example` 及本地覆盖约束：默认最多 32 个季度、每季最多 20 页、4 个请求线程、单请求 15 秒、总时限 240 秒。采用参数列表调用 curl，`shell=False`，核对全分页行数后才将该季度标记完成；缺失营收、非法日期的行排除并计数。

只写 `finance_ts.db` 的专用表 `financials_pit_free` 与 `financials_pit_downloads`。保存证券、报告期、版本披露日、收入、净利润、来源、版本政策、下载时间及原行哈希。不会改写 `finance.db`、`finance_quality.db` 或日线库。同一公告日期出现不同值时，读取端拒绝任意选择版本。

来源使用东方财富 `RPT_DMSK_FN_INCOME`：`REPORT_DATE` 为报告期，`NOTICE_DATE` 为该当前版本披露日。实测它可能比原始公告日晚一年或更久。例如同一股票、同一历史报告期，业绩表 `RPT_LICO_FN_CPD` 同时给出较早 `NOTICE_DATE` 和较晚 `UPDATE_DATE`，利润表 `NOTICE_DATE` 对应后者。把当前修订值配上较早原公告日会造成前视；适配器保留较晚版本披露日，绝不推断原版值。

免费接口文档见 [AKShare 财务与主营](https://akshare.akfamily.xyz/data/stock/stock_finance.html)，个股报表实现见 [AKShare 官方源码](https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_three_report_em.py)。字段语义仍需按实际下载证据复核，不能仅凭接口存在认定完整 PIT。

当前免费快照不能恢复被覆盖的原始历史版本。它提供可追溯、保守迟滞的输入，历史截面仍有缺口；回测最多为“观察”。缺整季或月末可评分股票少于目标持股数时直接阻断，不能为了生成收益而放宽验收或补造公告日期。

旧 `finance.db.finance_report` 没有公告日期；旧 AkShare 质量脚本可能把报告期写进 `finance_quality.db.quality.pub_date`。两个库均不能直接用于修补历史公告日期，也不能通过代码和报告期连接来伪装成 PIT。

若完整 2021—2025 窗口被阻断，可以对已经证明覆盖的窗口另行回测；窗口必须显式记录，不能冒充完整区间结果：

```sh
.venv/bin/python -B backtest/acceptance_run.py --strategies script1 --start 2021-04-01 --end 2025-12-31 --timeout 600
```

此窗口是否仍满足覆盖由运行时检查决定。历史 ST、退市证券全集、集合竞价排队、冲击和容量尚未全部独立验证；非空率与收益为正均不会自动升级验收等级。


---

📡 daily picks: [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
