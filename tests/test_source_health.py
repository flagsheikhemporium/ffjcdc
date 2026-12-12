# free signals: https://194-242-56-10.sslip.io/m/gh
"""关闭的可选供应商不应触发联网或索要凭据。"""
from data import check_data_sources as health


def test_disabled_tushare_does_not_request_a_token_or_load_its_client(monkeypatch, tmp_path):
    monkeypatch.setattr(health, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(health, "load_params", lambda: {"data": {}})
    monkeypatch.setattr(health, "load_config", lambda *args, **kwargs: {"order": ["tushare"],
        "sources": {"tushare": {"enabled": False}}})
    monkeypatch.setattr(health, "capabilities", lambda config: {
        "sources": [{"id": "tushare", "enabled": False, "configured": False}]})
    monkeypatch.setattr(health, "read_update_status", lambda config: {"status": "partial"})
    result = health.check()
    assert result["tushare"]["status"] == "disabled"
    assert result["needs_user_config"] == []
    assert result["freshness"]["ok"] is False


def test_enabled_optional_source_still_reports_missing_credential(monkeypatch, tmp_path):
    monkeypatch.setattr(health, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(health, "load_params", lambda: {"data": {}})
    monkeypatch.setattr(health, "load_config", lambda *args, **kwargs: {})
    monkeypatch.setattr(health, "capabilities", lambda config: {
        "sources": [{"id": "tushare", "enabled": True, "configured": False}]})
    monkeypatch.setattr(health, "read_update_status", lambda config: {"status": "partial"})
    result = health.check(offline=True)
    assert result["tushare"]["status"] == "missing_token"
    assert result["needs_user_config"] == ["data.tushare_token"]
