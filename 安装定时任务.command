#!/bin/bash
# 只生成待审阅plist；实际注册命令见 docs/macOS定时管道.md。
set -euo pipefail
cd "$(dirname "$0")"
exec .venv/bin/python scripts/render_automation_plists.py "$@"
