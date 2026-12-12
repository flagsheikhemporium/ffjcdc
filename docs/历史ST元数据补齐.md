# 历史 ST 元数据补齐

`data/st_metadata.py` 只使用 Baostock 按证券代码、历史日期返回的 `isST`，不根据现名、当前 ST 列表或相邻交易日推断历史。配置来自 `config/st_metadata.yaml.example`，本地可用同名 `.yaml` 覆盖。源码与配置可发布，原始响应、报价原行、计划及备份仅留在本地 `output/st_metadata`，不得随代码分发。

```bash
.venv/bin/python -B -m data.st_metadata --status
.venv/bin/python -B -m data.st_metadata --dry-run
.venv/bin/python -B -m data.st_metadata --apply-plan /absolute/path/to/plan.json --preview
```

下载默认只读。每轮最多 24 个证券日期窗口、总预算 120 秒、每请求 20 秒，供应商并发为 1；日期窗口最长 31 个自然日。网络操作在可终止子进程中运行；超时销毁子进程，连续失败按配置熔断，明确黑名单在第一条失败时立即熔断。checkpoint 在发请求前持久化；成功、失败或中断均向后轮转，不会每次从同一批开始。尾部走完再重试前部失败项。更改配置中的日期范围可分段处理，缺失标记不会被当成 0。

采集持有与日线管道相同的 `daily_pipeline.lock`。已有任务运行时返回 `status=busy`，退出码 3；没有跳过运行锁的入口。根管道如需自动化，应作为独立有界任务安排，不能在已经持锁的步骤内重入。全部参数在配置中读取，不依赖当前股票名或写死证券清单。

审阅计划固定目标数据库绝对路径。每个补齐项都包含完整 `daily_bar` 原行、精确 `(code,date,adjust)`、原始元数据响应路径及 SHA256。仅允许在相同主键的 `is_st IS NULL` 原行上填入实际返回的 0/1；已有 0/1 不覆盖，空响应、空标记、错误代码、重复日期、超出请求区间均不会被扩散到其他日期。下载不创建行情库，预览用 SQLite `mode=ro`。

明确写入与回滚命令：

```bash
.venv/bin/python -B -m data.st_metadata --apply-plan /absolute/path/to/reviewed/plan.json
.venv/bin/python -B -m data.st_metadata --rollback /absolute/path/to/backup.json --preview
.venv/bin/python -B -m data.st_metadata --rollback /absolute/path/to/backup.json
```

真实写入先核验响应 SHA256、完整原行和表结构，再进入整批事务；先落盘完整备份，随后以原行逐列 CAS 更新唯一 `is_st` 字段。任何一个原行发生变化，整批拒绝。SQLite authorizer 拒绝其他列、其他表的写入与 DDL，并拒绝触发器动作；隐藏触发器也不能修改报价。重复执行同一计划可识别已完成行；反向 CAS 仅在当前行仍等于已提交目标行时恢复原始 NULL，不撤销后续人工或其他任务修改。

2026-11-03 真实只读样本验证：000004.SZ 在 2025-04-28 返回非 ST，4 月 29 日返回停牌，4 月 30 日及 5 月 6 日返回 ST，与[发行人公告的生效日期](https://static.cninfo.com.cn/finalpage/2025-04-29/1223381918.PDF)一致。首轮 24 只实际采集 336 条日期，包含 322 条非 ST、14 条 ST。完整实际元数据响应留在本地证据目录；这些样本不能认证其他日期或市场。

采集开始时沪深未知标记共 68,807 条，默认一轮只处理其中少量窗口，需要多轮才能覆盖；北交所另外 4,650 条未知尚无已验证来源，保持未知。已知报价缺口、SH 完整目录、历史退市样本与财报原始版本等问题不由本工具消除；不放松任何验收阈值，也不把历史覆盖缺口升级为有效。状态摘要的待写数量来自最近计划及已提交备份，明确标注为归档口径，不能代替实时全库审计。
