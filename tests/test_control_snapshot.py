# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Snapshot absence is explicit, never silently rendered as zero holdings."""
from deck.services.control_snapshot import snapshot


def config(*providers):
    return {"sections": [{"key": provider, "provider": provider, "label": provider,
                          "source": "/api/" + provider, "collection": "rows", "limit": 10,
                          "fields": [{"key": "code", "label": "代码"}]} for provider in providers]}


def test_missing_source_has_no_count_and_preserves_other_sections():
    result = snapshot(providers={"holdings": lambda: {"error": "数据库未就绪"},
                                 "pitch": lambda: {"rows": [{"code": "SYNTH"}], "date": "2026-11-02"}},
                      config=config("holdings", "pitch"))
    assert result["availability"] == "partial"
    assert result["sections"][0]["available"] is False and "count" not in result["sections"][0]
    assert result["sections"][1]["count"] == 1
    assert result["sections"][0]["source"] == "/api/holdings"
    assert result["data_date"] == "2026-11-02"
    assert "数据库未就绪" in result["text"]


def test_valid_empty_list_is_distinct_from_missing_list():
    result = snapshot(providers={"empty": lambda: {"rows": [], "date": "2026-11-02"}, "missing": lambda: {"ok": True}},
                      config=config("empty", "missing"))
    assert result["sections"][0]["available"] and result["sections"][0]["count"] == 0
    assert not result["sections"][1]["available"] and "count" not in result["sections"][1]


def test_stale_partial_data_carries_source_date_without_claiming_complete():
    result = snapshot(providers={"a": lambda: {"rows": [], "_meta": {"available": True, "stale": True,
        "sources": {"artifact": {"source": "synthetic.json", "data_date": "2020-01-01"}}}},
        "b": lambda: {"rows": [], "date": "2026-11-02"}}, config=config("a", "b"))
    assert result["availability"] == "partial" and result["_meta"]["stale"]
    assert result["data_date"] is None and result["data_dates"] == ["2020-01-01", "2026-11-02"]
    assert result["sections"][0]["sources"]["artifact"]["source"] == "synthetic.json"


def test_all_failed_sources_are_unavailable():
    def failed():
        raise ValueError("synthetic")
    result = snapshot(providers={"a": failed}, config=config("a"))
    assert result["availability"] == "unavailable" and not result["_meta"]["available"]
    assert result["sections"][0]["error"] == "synthetic"
