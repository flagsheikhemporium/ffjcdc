import plistlib
import shutil
from copy import deepcopy
from pathlib import Path

import pytest

from data.automation_runtime import settings
from scripts.render_automation_plists import render


def test_render_is_review_only_uses_project_environment_and_config_interval(tmp_path):
    root = Path(__file__).resolve().parent.parent
    (tmp_path / '.venv/bin').mkdir(parents=True)
    (tmp_path / '.venv/bin/python').touch()
    (tmp_path / 'dev_auto.py').touch()
    (tmp_path / 'deck').mkdir()
    (tmp_path / 'deck/ensure_deck.py').touch()
    (tmp_path / 'scripts/macos').mkdir(parents=True)
    config = deepcopy(settings())
    config['schedules']['deck_guard']['interval_s'] = 77
    for key in config['managed_schedules']:
        source = root / config['schedules'][key]['template']
        shutil.copy(source, tmp_path / config['schedules'][key]['template'])
    plans = render(base=tmp_path, config=config)
    assert len(plans) == 2
    for plan in plans:
        data = plistlib.loads(Path(plan['generated']).read_bytes())
        assert data['ProgramArguments'][0] == str(tmp_path / '.venv/bin/python')
        assert 'launcher.py' not in str(data)
    guard = plistlib.loads((tmp_path / 'output/launchd/com.dshquant.deck-guard.plist').read_bytes())
    assert guard['StartInterval'] == 77 and guard['RunAtLoad']
    assert 'false' in (tmp_path / 'output/launchd/review_plan.json').read_text()


def test_renderer_rejects_invalid_weekday_array(tmp_path):
    (tmp_path / '.venv/bin').mkdir(parents=True)
    (tmp_path / '.venv/bin/python').touch()
    (tmp_path / 'job.py').touch()
    (tmp_path / 'job.plist').write_bytes(plistlib.dumps({'Label': 'test', 'ProgramArguments': ['__PYTHON__', '__PROJECT__/job.py'],
                                                       'StartCalendarInterval': {'Weekday': [1, 2]}}))
    cfg = {'managed_schedules': ['job'], 'schedules': {'job': {'template': 'job.plist', 'launchd_label': 'test'}}}
    with pytest.raises(ValueError, match='Weekday'):
        render(base=tmp_path, config=cfg)
    assert not (tmp_path / 'output/launchd').exists()
