# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Export commands and downloads use synthetic artifacts under tmp_path only."""
import copy
import io
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from data.config import load_config
from data.pipeline_runtime import atomic_json, process_lock
from deck.services import downloads, exports
from deck.services.export_worker import execute


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    cfg = load_config('export_jobs', strict=True)
    monkeypatch.setattr(exports, 'BASE', tmp_path)
    monkeypatch.setattr(downloads, 'BASE', tmp_path)
    monkeypatch.setattr(exports, 'settings', lambda: copy.deepcopy(cfg))
    launches = []
    monkeypatch.setattr(exports.subprocess, 'Popen', lambda *a, **kw: launches.append((a, kw)) or SimpleNamespace(wait=lambda: 0))
    return cfg, launches


def body(request_id='synthetic-export-1', format='html'):
    return {'request_id': request_id, 'format': format}


def seed(base):
    (base/'logs').mkdir()
    (base/'report').mkdir()
    (base/'output/backtest_archive').mkdir(parents=True)
    (base/'logs/deck_decisions.json').write_text(json.dumps([
        {'code': 'SYNTH', 'action': 'undo', 'note': '=1+1 <script>alert(1)</script>', 'raw_quote': 'RAW_PRICE_SENTINEL'}]))
    (base/'report/data_audit_report.json').write_text(json.dumps({'items': [
        {'id': 'synthetic', 'category': 'coverage', 'name': 'synthetic check', 'status': 'WARN', 'detail': 'RAW_PRICE_SENTINEL'}]}))
    (base/'output/backtest_archive/synthetic.json').write_text(json.dumps({'name': 'synthetic', 'strategy': 'synthetic',
        'params': {'start': '2025-01-01', 'end': '2025-12-31'}, 'acceptance': {'verdict': '观察', 'active_sessions': 3},
        'returns': [{'date': '2025-01-02', 'ret': .001, 'raw_price': 'RAW_PRICE_SENTINEL'}]}))


def test_research_export_shares_legacy_acceptance_downgrade(isolated):
    from backtest.bt_report import load_archive
    seed(exports.BASE)
    path = exports.BASE/'output/backtest_archive/synthetic.json'
    payload = json.loads(path.read_text())
    payload.update(verdict='有效', acceptance={'version': 'acceptance-v2', 'verdict': '有效'})
    path.write_text(json.dumps(payload))
    before = path.read_bytes()
    view = load_archive(path)
    report = exports.collect(isolated[0])
    row = next(section for section in report['sections'] if section['key'] == 'research')['rows'][0]
    assert row['verdict'] == view['verdict'] != '有效'
    assert row['requires_rerun'] is True
    assert path.read_bytes() == before


def test_concurrent_retry_is_durable_and_not_reexecuted(isolated):
    with ThreadPoolExecutor(max_workers=8) as executor:
        result = list(executor.map(lambda _: exports.submit(body()), range(15)))
    assert len(isolated[1]) == 1
    assert sum(not row['deduplicated'] for row in result) == 1
    assert exports.status(request_id='synthetic-export-1')['job']['state'] == 'queued'
    with pytest.raises(exports.JobError) as error:
        exports.submit(body(format='xlsx'))
    assert error.value.status == 409
    with pytest.raises(exports.JobError) as error:
        exports.submit(body('another-export-1'))
    assert error.value.status == 429


@pytest.mark.parametrize('payload', [{}, {'request_id': '../bad', 'format': 'html'}, body(format='csv'), body(format={})])
def test_invalid_commands_never_spawn(isolated, payload):
    with pytest.raises(exports.JobError):
        exports.submit(payload)
    assert not isolated[1]


def test_missing_status_is_read_only(isolated):
    with pytest.raises(exports.JobError) as error:
        exports.status(request_id='missing-export-1')
    assert error.value.status == 404
    assert not (exports.BASE/'output').exists()


@pytest.mark.parametrize('fmt', ['html', 'xlsx'])
def test_permitted_projection_and_successful_download(isolated, fmt):
    seed(exports.BASE)
    job = exports.submit(body(format=fmt))['job']
    path = exports._directory(isolated[0])/(job['run_id']+'.json')
    execute(path)
    completed = exports.status(run_id=job['run_id'])['job']
    assert completed['state'] == 'succeeded'
    result = completed['result']
    file = exports.BASE/'output/exports'/result['filename']
    assert downloads.resolve_download('exports/'+file.name)[0] == file
    if fmt == 'html':
        text = file.read_text()
        assert 'RAW_PRICE_SENTINEL' not in text
        assert '<script>alert' not in text and '&lt;script&gt;' in text
    else:
        wb = load_workbook(file, data_only=False)
        note = wb['decisions']['F2']
        assert note.data_type == 's' and note.value.startswith('=1+1')
        assert 'RAW_PRICE_SENTINEL' not in repr([[cell.value for row in sheet for cell in row] for sheet in wb])
        wb.close()
    assert exports.submit(body(format=fmt))['job']['result'] == result
    assert len(isolated[1]) == 1


def test_worker_failure_and_running_lock_are_preserved(isolated):
    job = exports.submit(body())['job']
    path = exports._directory(isolated[0])/(job['run_id']+'.json')
    record = json.loads(path.read_text())
    record['state'] = 'running'
    atomic_json(path, record)
    with process_lock(path.with_suffix('.run.lock')):
        assert exports.status(run_id=job['run_id'])['job']['state'] == 'running'
    assert exports.status(run_id=job['run_id'])['job']['state'] == 'interrupted'
    next_job = exports.submit(body('synthetic-export-2'))['job']
    path = exports._directory(isolated[0])/(next_job['run_id']+'.json')
    def fail(*args):
        raise ValueError('synthetic failure')
    execute(path, runner=fail)
    assert exports.status(run_id=next_job['run_id'])['job']['state'] == 'failed'


@pytest.mark.parametrize('name', ['../AGENTS.md', '%2e%2e/AGENTS.md', 'backtest_archive/../AGENTS.md',
                                  'backtest_archive', 'backtest_archive/', '/backtest_archive/safe.json',
                                  'backtest_archive/safe.json/extra', 'backtest_archive\\safe.json',
                                  'backtest_archive/%00.json', 'backtest_archive/safe.db', 'unknown/safe.json'])
def test_download_traversal_and_nonfiles_are_denied(isolated, name):
    directory = exports.BASE/'output/backtest_archive'
    directory.mkdir(parents=True)
    (directory/'safe.json').write_text('{}')
    assert downloads.resolve_download(name) is None


def test_download_symlinks_and_unbound_exports_are_denied(isolated):
    root = exports.BASE
    directory = root/'output/backtest_archive'
    directory.mkdir(parents=True)
    (root/'public.txt').write_text('synthetic')
    (directory/'escape.html').symlink_to(root/'public.txt')
    assert downloads.resolve_download('backtest_archive/escape.html') is None
    (directory/'safe.json').write_text('{}')
    assert downloads.resolve_download('backtest_archive/safe.json')[0] == directory/'safe.json'
    (directory/'folder.json').mkdir()
    assert downloads.resolve_download('backtest_archive/folder.json') is None
    target = root/'output/exports'
    target.mkdir()
    filename = 'export_'+'a'*64+'.html'
    (target/filename).write_text('unbound')
    assert downloads.resolve_download('exports/'+filename) is None


def test_http_get_never_executes_and_post_uses_job_transport(isolated):
    from deck.deck_server import Handler
    class Fake(Handler):
        def __init__(self, path, body=None):
            self.path = path
            self.payload = body
        def _send_json(self, obj, code=200):
            return code, obj
        def _read_json(self):
            return self.payload
    assert Fake('/api/export_data').do_GET()[0] == 405
    assert Fake('/api/exports/runs').do_GET()[0] == 405
    assert Fake('/api/exports/catalog').do_GET()[0] == 200
    assert not isolated[1]
    code, response = Fake('/api/exports/runs', body()).do_POST()
    assert code == 202 and response['job']['state'] == 'queued'
    assert Fake('/api/exports/status?request_id=synthetic-export-1').do_GET()[1]['job']['run_id'] == response['job']['run_id']


def test_settings_rejects_fields_outside_permission_schema(monkeypatch):
    cfg = load_config('export_jobs', strict=True)
    cfg['sections'][0]['columns'].append('last_price')
    monkeypatch.setattr(exports, 'load_config', lambda *args, **kw: cfg)
    with pytest.raises(ValueError, match='许可'):
        exports.settings()


def test_worker_watchdog_terminates_a_real_isolated_process(tmp_path):
    # The child only sees an isolated job directory and a synthetic sleeping runner.
    cfg = load_config('export_jobs', strict=True)
    run_id = 'b' * 64
    directory = tmp_path/'output/export_jobs'
    path = directory/(run_id+'.json')
    atomic_json(path, {'run_id': run_id, 'request_id': 'synthetic-timeout', 'params': {'format': 'html'},
                       'state': 'queued', 'created_epoch': time.time(), 'max_active': 1, 'timeout_seconds': .05})
    script = """import sys,time
from pathlib import Path
from deck.services import exports
from deck.services.export_worker import execute
exports.BASE=Path(sys.argv[1])
execute(Path(sys.argv[2]), runner=lambda *args: time.sleep(10))
"""
    result = subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path), str(path)],
                            capture_output=True, timeout=5)
    assert result.returncode == 124
    assert json.loads(path.read_text())['state'] == 'timed_out'
    assert not (tmp_path/'output/exports').exists()


def test_download_open_rejects_symlink_replacement(isolated, monkeypatch):
    directory = exports.BASE/'output/backtest_archive'
    directory.mkdir(parents=True)
    file = directory/'safe.json'
    file.write_text('synthetic allowed')
    assert downloads.read_download('backtest_archive/safe.json')[0] == b'synthetic allowed'
    outside = exports.BASE/'outside.txt'
    outside.write_text('synthetic forbidden')
    original = downloads.resolve_download
    def replaced(name):
        artifact = original(name)
        file.unlink()
        file.symlink_to(outside)
        return artifact
    monkeypatch.setattr(downloads, 'resolve_download', replaced)
    with pytest.raises(OSError):
        downloads.read_download('backtest_archive/safe.json')
