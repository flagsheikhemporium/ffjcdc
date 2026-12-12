# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Render reviewable launchd plists from configuration; never install or start jobs."""
import argparse
import json
import plistlib
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
from data.automation_runtime import settings
from data.pipeline_runtime import atomic_json


def render(*, base=BASE, config=None, schedules=None, output_dir=None):
    base = Path(base).resolve()
    config = config or settings()
    output = Path(output_dir) if output_dir else base / 'output/launchd'
    python = base / '.venv/bin/python'
    if not python.is_file():
        raise ValueError(f'项目虚拟环境不存在: {python}')
    plans = []
    for key in schedules or config['managed_schedules']:
        item = config['schedules'][key]
        template = base / item['template']
        value = plistlib.loads(template.read_bytes())
        replacements = {'__PROJECT__': str(base), '__PYTHON__': str(python), '__LABEL__': item['launchd_label']}
        def replace(node):
            if isinstance(node, str):
                if node == '__INTERVAL__':
                    interval = int(item['interval_s'])
                    if interval <= 0:
                        raise ValueError('interval_s必须为正数')
                    return interval
                for token, replacement in replacements.items():
                    node = node.replace(token, replacement)
                # Support older shipped path templates without embedding a user path.
                return node.replace('/Users/YOUR_USER/Projects/deepseek-harness-quant', str(base))
            if isinstance(node, list):
                return [replace(entry) for entry in node]
            if isinstance(node, dict):
                return {name: replace(entry) for name, entry in node.items()}
            return node
        value = replace(value)
        arguments = value['ProgramArguments']
        # Legacy templates used /usr/bin/env python3: scheduled jobs must use
        # the same verified project environment as CLI/tests.
        if arguments[:2] == ['/usr/bin/env', 'python3']:
            arguments[:2] = [str(python)]
        scripts = [argument for argument in arguments[1:] if argument.endswith('.py')]
        if not scripts or any(not Path(argument).is_file() for argument in scripts):
            raise ValueError(f'{key}: 脚本不存在')
        intervals = value.get('StartCalendarInterval')
        for row in intervals if isinstance(intervals, list) else [intervals] if intervals else []:
            if not isinstance(row, dict) or isinstance(row.get('Weekday'), list):
                raise ValueError(f'{key}: Weekday必须为整数；多个工作日使用字典数组')
        if value['Label'] != item['launchd_label']:
            raise ValueError(f'{key}: 配置与模板Label不一致')
        output.mkdir(parents=True, exist_ok=True)
        path = output / f"{item['launchd_label']}.plist"
        # Plist is configuration, not executable shell text.
        content = plistlib.dumps(value)
        pending = path.with_suffix('.plist.pending')
        pending.write_bytes(content)
        pending.replace(path)
        plans.append({'key': key, 'label': value['Label'], 'generated': str(path),
                      'install_target': str(Path.home() / 'Library/LaunchAgents' / path.name),
                      'run_at_load': bool(value.get('RunAtLoad')), 'arguments': arguments})
    atomic_json(output / 'review_plan.json', {'project': str(base), 'jobs': plans, 'installed': False})
    return plans


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schedule', action='append', help='config/automation.yaml中的schedule key；可重复')
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    print(json.dumps(render(schedules=args.schedule, output_dir=args.output_dir), ensure_ascii=False, indent=2))
    print('仅生成待审阅文件；未复制到LaunchAgents，未调用launchctl，未清除STOP。')


if __name__ == '__main__':
    main()
