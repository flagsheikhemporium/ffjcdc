# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Task transport tests use temporary output and never run the real engine."""
import copy
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from data.config import load_config
from deck.services import backtests


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    cfg = load_config("backtest_jobs", strict=True)
    monkeypatch.setattr(backtests, "BASE", tmp_path)
    monkeypatch.setattr(backtests, "settings", lambda: copy.deepcopy(cfg))
    from backtest import bt_runner
    monkeypatch.setattr(bt_runner, "list_strategies", lambda: {
        "synthetic": {"name": "合成策略", "instant": True, "defaults": {"topn": 7, "stocks": 350}},
        "batch": {"name": "合成批处理", "instant": False}})
    launches = []
    def spawn(*args, **kwargs):
        launches.append((args, kwargs))
        return SimpleNamespace(wait=lambda: 0)
    monkeypatch.setattr(backtests.subprocess, "Popen", spawn)
    return cfg, launches


def body(request_id="synthetic-request-1", **kwargs):
    return {"request_id": request_id, "strategy": "synthetic", **kwargs}


def test_concurrent_retries_create_one_durable_job(isolated):
    with ThreadPoolExecutor(max_workers=8) as executor:
        jobs = list(executor.map(lambda _: backtests.submit(body()), range(12)))
    assert len(isolated[1]) == 1
    assert len({r["job"]["run_id"] for r in jobs}) == 1
    assert sum(not r["deduplicated"] for r in jobs) == 1
    job = backtests.status(request_id="synthetic-request-1")["job"]
    assert job["params"]["topn"] == 7 and job["params"]["stocks"] == 350
    assert job["state"] == "queued"
    assert "pid" not in job


def test_conflicting_id_and_capacity_are_rejected_without_launch(isolated):
    backtests.submit(body())
    with pytest.raises(backtests.JobError) as error:
        backtests.submit(body(topn=9))
    assert error.value.status == 409
    with pytest.raises(backtests.JobError) as error:
        backtests.submit(body("another-request-2"))
    assert error.value.status == 429
    assert len(isolated[1]) == 1


@pytest.mark.parametrize("params", [{"strategy": "missing"}, {"strategy": []}, {"strategy": "batch"},
                                    {"topn": True}, {"stocks": "3.5"}, {"start": "bad"},
                                    {"start": "2025-01-01", "end": "2024-01-01"}, {"topn": 99999}])
def test_invalid_parameters_never_spawn(isolated, params):
    with pytest.raises(backtests.JobError):
        backtests.submit(body(**params))
    assert not isolated[1]


def test_query_missing_id_has_no_side_effects(isolated):
    with pytest.raises(backtests.JobError) as error:
        backtests.status(request_id="missing-request-1")
    assert error.value.status == 404
    assert not (backtests.BASE / "output").exists()


def test_restart_replays_completed_job_and_does_not_launch(isolated):
    original = backtests.submit(body())["job"]
    directory = backtests._directory(isolated[0])
    path = directory / (original["run_id"] + ".json")
    record = json.loads(path.read_text())
    record.update(state="succeeded", result={"synthetic": True})
    path.write_text(json.dumps(record))
    assert backtests.submit(body())["job"]["result"] == {"synthetic": True}
    assert len(isolated[1]) == 1


def test_worker_success_and_failure_write_only_temp_job(isolated):
    from deck.services.backtest_worker import execute
    job = backtests.submit(body())["job"]
    path = backtests._directory(isolated[0]) / (job["run_id"] + ".json")
    execute(path, runner=lambda **params: {"value": float("nan"), "params": params})
    result = backtests.status(run_id=job["run_id"])["job"]
    assert result["state"] == "succeeded" and result["result"]["value"] is None
    next_job = backtests.submit(body("another-request-2"))["job"]
    def failed(**params):
        raise ValueError("合成缺少覆盖")
    execute(backtests._directory(isolated[0]) / (next_job["run_id"] + ".json"), runner=failed)
    assert backtests.status(run_id=next_job["run_id"])["job"]["state"] == "failed"
    assert not (backtests.BASE / "data").exists()


def test_watchdog_survives_without_http_server_and_terminates_only_own_group(tmp_path):
    # A synthetic sleeper runs in its own process group. No market data or engine.
    path = tmp_path / "job.json"
    path.write_text(json.dumps({"params": {}, "max_active": 1, "timeout_seconds": 0.05, "state": "queued"}))
    code = "from deck.services.backtest_worker import execute; import sys,time; execute(sys.argv[1], runner=lambda **kw: time.sleep(5))"
    result = subprocess.run([sys.executable, "-B", "-c", code, str(path)],
                            cwd=Path(__file__).resolve().parents[1], start_new_session=True, timeout=10)
    assert result.returncode != 0
    assert json.loads(path.read_text())["state"] == "timed_out"


@pytest.fixture
def server(isolated, monkeypatch):
    from deck.deck_server import Handler
    monkeypatch.setattr(Handler, "log_message", lambda *args: None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:" + str(httpd.server_address[1])
    httpd.shutdown()
    httpd.server_close()
    thread.join()


def request(server, path, data=None):
    req = Request(server + path, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json"})
    try:
        response = urlopen(req, timeout=3)
    except HTTPError as error:
        response = error
    with response:
        content = response.read()
        return response.status, json.loads(content) if response.headers.get_content_type() == "application/json" else content


def test_http_read_routes_are_safe_and_post_is_accepted_once(server, isolated):
    assert request(server, "/api/live/backtest_run?strategy=synthetic")[0] == 405
    assert not isolated[1]
    code, accepted = request(server, "/api/backtests/runs", body())
    assert code == 202 and accepted["job"]["state"] == "queued"
    assert request(server, "/api/backtests/status?request_id=synthetic-request-1")[0] == 200
    assert request(server, "/api/backtests/runs", body())[1]["deduplicated"]
    assert len(isolated[1]) == 1
    for path in ("/backtest", "/factors", "/control", "/v2/components/backtest.js"):
        assert request(server, path)[0] == 200
    code, catalog = request(server, "/api/live/backtest_strategies")
    assert code == 200 and catalog["form"]["defaults"] == isolated[0]["form"]["defaults"]


def test_http_invalid_post_and_missing_status_are_not_server_errors(server, isolated):
    assert request(server, "/api/backtests/runs", {"strategy": "synthetic"})[0] == 400
    assert request(server, "/api/backtests/status?request_id=missing-request")[0] == 404
    assert not isolated[1]
