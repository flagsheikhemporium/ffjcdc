# 历史覆盖证据与代表策略复验（2026-11-04）

本次新增独立参考资料的核验、候选构建与已认证全集导入通道。当前资料仍不足以认证完整历史股票全集；没有把行情中已有证券、当前证券目录或不存在的北交所退市行当作历史完整性证明。整个通道不打开行情数据库，不写行情或ST字段。

## 可复现通道

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B data/historical_reference.py --start 2021-01-01 --end 2025-12-31
```

动态路径、市场范围及证据来源见 `config/historical_reference.yaml.example`。输出均为私有缓存：

- `data/cache/reference/historical_reference_audit.json`：原件SHA256实校、输入文件指纹、分市场数量、日历解码比较和具体缺证原因。
- `data/cache/reference/historical_universe_candidates.json`：5915条候选证券事件（5578条当前活跃目录 + 337条A股终止上市）。状态始终为 `unverified`，历史覆盖起止日为空。
- `reference/historical_universe.json` 仅在独立完整历史事件输入通过校验后更新。候选清单不会覆盖这一验收输入。导入失败保留旧证据，CLI返回非零。

当前24份证券目录/终止上市原件均通过SHA256复核。活跃目录5578条均有真实来源上市日期：SH 2318、SZ 2906、BJ 354。终止上市原文件373条，其中A股337条（SH 148、SZ 189），另36条B股按配置排除。

## 仍缺少的认证证据

|证据|实查结果|完成认证需要|
|---|---|---|
|历史证券全集|当前目录及SH/SZ终止名单均有原件；BJ终止资料缺失|全市场历史上市、终止上市、转板、重新上市与代码身份事件及覆盖证明，逐日对账|
|北交所身份日期|现有目录最早日期为2020-07-27；官方开市为2021-11-15|精选层平移事件、转板终止事件、920新旧代码映射及各批生效日期；不能统一替换或猜日期|
|独立交易日历|Sina原件重新解码与8796个规范化日期一致，1990-12-19至2026-12-31；声明范围仅SH/SZ|补北交所回测窗口各年官方开休市与补充通知，不能在配置中擅自加BJ|
|财报原始版本|现有免费财报保存当前提供版本的真实披露日，但没有证明被覆盖原始版本齐全|逐证券/报告期原始及修订公告、真实披露时间、版本数/分页完整性及原件哈希|

北交所[本所简介](https://www.bse.cn/company/introduce.html)明确开市日期为2021-11-15；[官方代码对照表](https://www.bseinfo.net/service/code_mapping.html)注明部分上市日期是原精选层挂牌日期。[Tushare利润表文档](https://tushare.pro/document/2?doc_id=33)提供`f_ann_date`、`update_flag`及`report_type=5`调整前合并报表，能作为原始版本采集线索；文档并不证明当前账户权限及全市场原始版本已取得。不能用普通最新报表或`finance_quality.pub_date`替代。

## 真实行情代表性复验

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B backtest/acceptance_run.py --start 2021-01-01 --end 2025-12-31 --strategies turn_low tech3 --jobs 2 --timeout 600 --output output/backtest_acceptance/20261104_historical_evidence
```

|策略|日数|年化收益|最大回撤|夏普|月胜率|新版验收|
|---|---:|---:|---:|---:|---:|---|
|turn_low|1212|13.89%|-22.57%|0.851|63.33%|观察|
|tech3|1212|5.57%|-19.24%|0.471|46.67%|观察|

两次均为`acceptance-v3`，执行账本违规0、缺失估值日0；2021–2025分年ST/turn字段非空率均100%。这只能证明当前被观察到的缓存字段覆盖，不能代替独立历史全集。结论维持观察，原因包括独立全集/日历范围缺证、日线成交近似；tech3另未通过夏普门槛。完整派生收益、逐年指标和行情/模型/配置指纹保留于 `output/backtest_acceptance/20261104_historical_evidence/`。

## Baostock批量名称不能作为历史ST证据

只读查询`query_all_stock(day)`的实证表明其`code_name`会回填当前名称：

|日期|002024的all_stock名称|同源日线显式isST|
|---|---|---:|
|2022-04-29|ST易购|0|
|2022-05-06|ST易购|1|

2024-01-02和2026-11-03的名称亦相同。2022年名单中的000004还返回当前“国华退”。SDK源码仅把日期传给远端接口，没有历史简称/ST语义保证，不能据名称推断历史ST。

深交所原始[公司公告2022-018](https://disc.static.szse.cn/download/disc/disk03/finalpage/2022-04-30/1aa921c2-c3d0-44d7-ae91-93dbbba9059d.PDF)明确2022-05-06起实施其他风险警示；与日线`isST`切换相符，与04-29名单名称相矛盾。因此本次明确不采用该批量捷径，没有写入任何ST行。

四日名单原始CSV、SHA256、选定样本、SDK函数指纹和日线显式isST证据保存在私有 `data/cache/reference/baostock_st_probe/evidence.json`。SDK分页`get_data()`在当前pandas上调用已移除`DataFrame.append`，调查改用SDK逐行迭代，不修改SDK或项目行为。

回归：`tests/test_historical_reference.py`、`tests/test_reference_data.py`、`tests/test_backtest_coverage.py`共42项通过；新增Python文件通过AST语法检查。页面/API回归由主任务统一执行，未重启服务。


---

[📡 free trading signals — daily picks](https://194-242-56-10.sslip.io/m/gh)
