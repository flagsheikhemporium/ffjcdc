> 📊 **free trading signals — daily picks** · [daily picks](https://194-242-56-10.sslip.io/m/gh)

# DeepSeek HARNESS Quant

A natural-language-driven A-share quant system. Low frequency. Subjective decisions + hard-coded engine + data adjudication.

AI does not predict individual stocks. This is a hard constraint, not an option.

```
驱动层  语言模型        控制 · 挖因子 · 审计 · 牛散蒸馏
执行层  写死引擎        评分 · 回测 · 风控 · 扫描（确定性 Python，可复现）
事实层  数据系统        PIT · T+1 · 覆盖率分年核查（可证伪）
```

## Getting Started

New users should start with [一键部署](docs/一键部署.md). Once the AI API is connected, the AI guide handles data sources, configuration, and validation, so you do not need to read the rest of this page.

## Connecting the DeepSeek API

After the API is connected, the language model takes over the driver layer. Control, factor mining, auditing, and live modification are all unlocked. Without it, you get only the hard-coded engine and no AI.

**Prerequisite**: The full package (zip) includes the HARNESS runtime; the single-file build (exe) does not include HARNESS, so the AI console is unavailable. The system requires Node.js 18+ (https://nodejs.org). If it is missing, HARNESS is skipped automatically and the quant system runs as usual.

**Fastest path**: Double-click `接入API.cmd`, paste the Key, and it writes and validates it automatically.

```bash
# 1. 获取 Key
#    https://platform.deepseek.com/api_keys

# 2. 复制凭据模板，填入 Key（或直接用接入API.cmd）
copy harness\home\.credentials.yaml.example harness\home\.credentials.yaml
#    编辑 .credentials.yaml：
#    DEEPSEEK_API_KEY: sk-<your-key>

# 3. 启动（打印「启动 DeepSeek HARNESS」即集成成功）
python launcher.py
#    http://127.0.0.1:8787/control
```

Once connected, just talk to it:

- **Control the system**: Send “1” to trigger autonomous progress (audit / repair / archive; the system evolves itself)
- **Mine factors**: Say “研究散户情绪量化” — the AI breaks down the hypothesis → generates factors → runs nine-step validation → adds them to the pool or falsifies them
- **Audit**: Have the AI self-check for look-ahead bias, coverage, collinearity, and overfitting
- **Niu San**: Chat with 7 Niu San personas to pick stocks; decisions automatically enter the forward pool for validation
- **Live modification**: Dynamic Cordis plugin hot updates let you change system behavior at runtime without recompiling

Daily bars support free Baostock → AkShare with automatic switching by default, and Tushare is optional. See [免费日线接入](docs/免费日线接入.md) for details. Financial reports, minute data, and other data capabilities are validated separately according to data-source permissions.

## Architecture

| Module | Responsibility |
|---|---|
| data/ | Data acquisition + local cache + Point-in-Time (cache.py is the only read interface) |
| factors/ | Factor engine + opportunity scanning + forward pool (five pools validated at T+1/5/20/60) |
| strategy/ | Decision chain (L0 timing → L2 Pitch approval → T+1 execution) + portfolio construction |
| risk/ | Seven risk controls (data audit / factor health / FRC de-risking / Beneish / auction / single-factor / L0 gating) |
| backtest/ | Backtest engine (T+1 open / one-price limit-board filter / cost model / conclusion grading) |
| etf/ | ETF mapping (strategy exposure → tradable configuration) |
| execution/ | Auto-order extension boundary (TODO, disabled by default, no real orders) |
| deck/ ui_v2/ | Web decision desk (9 pages, zero hard-coding on the front end) |
| harness/ | DeepSeek HARNESS runtime (AI console / Niu San bridge / dynamic plugins) |
| config/ | Strategy registry / ETF pool / thresholds, all configurable + .example templates |

## Factors

The factor system = **core engine (this repository) + empirical conclusions (the main system’s factor pool)**. Local A-share empirical results for 123+ factors (PIT / T+1 / by year) come from the main system’s factor pool; numerical conclusions such as ICIR are shown in the table below. This repository includes the core factor engine (`factors/`) + a classic indicator pool + the nine-step pool-entry/falsification methodology (skill), so you can reproduce results under the same methodology. All 17+ falsification conclusions are publicly archived.

| Dimension | Representative | Empirical |
|---|---|---|
| Turnover | turn_mid_prox / turnover / turn_std20 | turn_mid_prox ICIR 0.87 |
| Low volatility | lowvol / std20 / downside_vol | Main force for defensive base positions |
| Reversal | reversal20 / o2c intraday reversal family | limup_ex_5 ICIR 1.24 |
| Liquidity | amihud | 0.43, long-short Sharpe 1.12 |
| Lottery/skewness | max_ret20 / skew20 / rmax | max_ret20 0.64 |
| Amplitude/momentum | amp20 / open_prem_20 | open_prem_20 0.96 |
| Low-frequency fundamentals | f_score / sue / accruals / asset_growth / bp | f_score 120-day 0.49 |
| Short-term limit up/down | limit_up_* / consec_limit_down | limit-down de-risking 0.97 |
| Institutional behavior | lhb_jg_cnt_20 / shebao_chg | lhb 0.90 |
| Industry level | ind_crowd_60 / ind_rs_20 | crowding 0.30 |
| Alpha101 | alpha015 / alpha050 / alpha006 / alpha003 / alpha044 | alpha015 0.76 |

Sources: academic replication · open-source strategy library reproduction · event-driven empirical research · Niu San distillation · AI automated mining · institutional capital behavior.

## Skills

12 skill files that package methodology + assets + pitfall notes, loaded by the AI on demand.

- Factor mining: factor-mining-workflow · alpha-gpt-factor-mining · alpha-gpt-researcher · backtest-acceptance
- Niu San distillation: niu-san-distillation + 林园 / 陈小群 / 章盟主 / 赵老哥 / 炒股养家 / 冯柳
- System maintenance: github-maintainer

## Installation and Running

```bash
# 源码
python -m pip install -r requirements.txt
cp config/params.yaml.example config/params.yaml   #
> **下载注意**：从 Release 页 **Assets 区**下载 `DSHQuant-v1.0.9-Release.zip`（完整包，含 HARNESS 运行时）。
> **不要**下载页面底部的 "Source code (zip)" —— 那是源码包，harness/node_modules 被排除，没有 AI 控制台。
> 判断：解压后 `harness\node_modules` 文件夹存在 = 完整包；不存在 = 下错了。

运行要求：Python 3.10+（源码）/ 无（exe）。HARNESS 控制台需 Node.js 18+（可选）。

## 数据

数据由用户自行获取。系统不分发数据。

免费日线支持腾讯（沪深京）、Baostock与新浪备源；详见[免费日线接入](docs/免费日线接入.md)。数据审计阈值由 `config/audit.yaml.example` 提供，复制为同名 `.yaml` 可覆盖；缺失数据与未知ST不会被静默判为正常。

- 行情来自第三方（Tushare 等）。仓库只含获取脚本，不含真实行情或演示行情库。
- 换手率 2019 年前缺失，2019 前换手类结论作废。
- 配置：`config/params.yaml.example`（Tushare token）。
- 数据源诊断：`python data/check_data_sources.py`（脱敏，检测 token 过期/缺失/网络问题）。
- 自动下单：见 `docs/自动交易TODO.md`；当前没有券商委托能力，`/api/execution/status` 默认关闭。

## 许可

MIT。仅供研究学习。不构成投资建议。

## 文档

[资产盘点](docs/资产盘点.md) · [架构说明](docs/架构.md) · [一键部署](docs/一键部署.md) · [快速开始](docs/快速开始.md) · [HARNESS 接入](docs/HARNESS接入.md) · [数据说明](docs/数据说明.md) · [分钟数据接入](docs/分钟数据接入说明.md)

更新机制：`scripts/update.py`（manifest 驱动，用户配置保护，应用前自动备份）。


---

### 📡 Daily signals

- free trading signals — daily picks → https://194-242-56-10.sslip.io/m/gh
- [Get the picks →](https://194-242-56-10.sslip.io/m/gh)
