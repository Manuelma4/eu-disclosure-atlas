import sys
from types import SimpleNamespace

import pytest
from conftest import fi_doc, fi_row

from disclosure_atlas import connectors
from disclosure_atlas.cli import main
from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR


def test_registry_discovers_connectors():
    assert "se_fi_pdmr" in connectors.all_connectors()
    with pytest.raises(KeyError):
        connectors.get("xx_missing")


def test_sources_lists_sweden(capsys):
    assert main(["sources"]) == 0
    assert "se_fi_pdmr" in capsys.readouterr().out


def test_ingest_stats_query_export_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(SwedenFIPDMR, "fetch", lambda self, start, end: iter([fi_doc([fi_row(), fi_row(
        **{"Nature of transaction": "Disposal", "Volume": "10.0"})])]))
    lake = str(tmp_path / "lake")
    assert main(["--lake", lake, "ingest", "se_fi_pdmr", "--start", "2026-10-01", "--end", "2026-10-02"]) == 0
    assert "2 records" in capsys.readouterr().out
    assert main(["--lake", lake, "stats"]) == 0
    assert "se_fi_pdmr" in capsys.readouterr().out
    assert main(["--lake", lake, "query", "SELECT nature, count(*) AS n FROM insider_transactions GROUP BY 1"]) == 0
    assert "sell" in capsys.readouterr().out
    assert main(["--lake", lake, "export", "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "insider_transactions.parquet").exists()


def test_signal_scoring_rejects_a_negative_window(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "disclosure_atlas.ml.scoring", None)
    root = tmp_path / "lake"
    assert main(["--lake", str(root), "signals", "score", "--days", "-1"]) == 2
    assert "--days must be zero or greater" in capsys.readouterr().err
    assert not root.exists()


@pytest.mark.parametrize("days", [0, 7])
def test_signal_scoring_passes_nonnegative_windows(tmp_path, monkeypatch, days, capsys):
    windows = []

    def score(lake, *, days):
        windows.append(days)
        return {"status": "ok", "rows": 0, "model": {"name": "fixture", "version": "1"},
                "snapshot": 1, "drift": {"status": "not measured"}}

    monkeypatch.setitem(sys.modules, "disclosure_atlas.ml.scoring", SimpleNamespace(score=score))
    assert main(["--lake", str(tmp_path / "lake"), "signals", "score", "--days", str(days)]) == 0
    assert windows == [days]
    assert "scored 0 events" in capsys.readouterr().out
