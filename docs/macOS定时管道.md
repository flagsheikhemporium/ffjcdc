# macOS 定时巡检与 Deck 守护

运行参数、任务注册表、巡检端点和守护端口来自 `config/automation.yaml.example`，本地用 `config/automation.yaml` 覆盖。没有本地配置也可运行；新配置实时读取。定时任务必须使用项目 `.venv/bin/python`。

## 已确认的历史故障

2026-09-14 的 DevDriver 从 03:12:37 运行到 08:53:42，共 5 小时 41 分钟。轻量审计耗时约 33 分钟，随后直接在主进程执行因子池同步和评估耗时约 3 小时；60 分钟检查直到所有任务结束才执行。另有局部 `import subprocess` 遮蔽全局变量、子任务失败被吞、时间戳锁过期可被第二进程覆盖等问题。

本次将 DevDriver 收敛为配置中的健康探测、已有完整审计报告与行情日期检查、笔记监控。巡检不会重扫整库，也不会将已有报告当成新的交易验收；交易前数据审计仍独立执行。行情更新、全量因子评估和 M3 验证由专用任务负责。每个巡检子进程受其时限与本轮剩余预算共同约束，超时仅回收本任务进程组；失败和问题报告分别记录，默认不因开发文档没变化而熔断。`--update` 兼容入口也遵守 STOP；`--ui` 旧全量重建入口已停用。

`STOP.md` 和 `logs/breaker_state.json` 均来自 2026-09-14 08:53:42 的旧超时熔断。macOS 上熔断只暂停实际执行，launchd 注册仍保留；状态 API 分别显示注册、启用、最后退出码与暂停原因，查询权限失败显示“未知”。本次修复没有删除这两个文件，也没有变更系统任务注册。

## 待审阅文件与检查

```bash
.venv/bin/python dev_auto.py --plan
.venv/bin/python dev_auto.py --status
.venv/bin/python deck/ensure_deck.py --check
.venv/bin/python scripts/render_automation_plists.py
plutil -lint output/launchd/com.dshquant.devdriver.plist output/launchd/com.dshquant.deck-guard.plist
```

渲染器只写 `output/launchd/`，提供 `review_plan.json`；不会复制文件、调用 launchctl 或清除 STOP。`安装定时任务.command` 同样只渲染。默认生成 DevDriver（每 4 小时）与 DeckGuard（每 30 分钟）两项，可通过配置调整；其他模板可显式指定，例如 `--schedule factor_daily`。多工作日任务的 `StartCalendarInterval` 必须为字典数组，每个字典的 `Weekday` 是整数；模板和仓库部署样本已修正原来的无效数组写法。

DeckGuard 独立于 DevDriver 的 STOP。它检查 `/api/system_live` 的 Deck 身份字段；健康则保持现状，端口空闲才启动 `deck/deck_server.py`，已有端口占用但不健康时记录需人工核查。不会按进程名批量终止服务，也不启动 HARNESS 或浏览器。`--check` 完全只读，不写守护报告。

## 审阅后注册命令

先核对 `output/launchd/review_plan.json` 的解释器、项目路径、参数和目标路径，确认没有 `com.dshquant.deck` 常驻任务与 Guard 同时管理端口。以下是人工执行命令，本次没有执行：

```bash
mkdir -p "$HOME/Library/LaunchAgents"
cp output/launchd/com.dshquant.deck-guard.plist "$HOME/Library/LaunchAgents/"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.dshquant.deck-guard.plist"
launchctl print "gui/$(id -u)/com.dshquant.deck-guard"
```

Guard 的 `RunAtLoad=true` 会立即检查；若端口空闲将启动 Deck，若已有健康服务则不替换。若任务已注册，先审阅旧配置并备份，再 `launchctl bootout "gui/$(id -u)/com.dshquant.deck-guard"` 后重新 bootstrap。不要使用按名字杀进程或 `kickstart -k` 来试错。

DevDriver 已注册时，Python 代码变更会在下次触发加载；只有 plist 路径、间隔或环境变更才需要先备份、bootout，再复制审阅结果并 bootstrap。独立核验根因修复后，如明确决定恢复巡检，再执行：

```bash
.venv/bin/python dev_auto.py --reset
.venv/bin/python dev_auto.py --sched
```

`--reset` 只移除项目熔断标记，并在 Windows 尝试启用计划任务；在 macOS 不安装或启用 launchd 任务。`--sched` 会检查配置中的只读证据并写监控报告/笔记队列。若数据管道持锁，巡检会跳过并保留锁拥有者。

如采用 `com.dshquant.deck.plist.example` 的常驻服务器模式，应停用 DeckGuard 并确认现有手动服务的所有权；该模板直接运行 Deck，不使用会打开浏览器的 launcher。默认渲染方案采用 Guard，不安装常驻模式。
