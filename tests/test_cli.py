import pytest
from conftest import fi_doc, fi_row

from disclosure_atlas import cli, connectors
from disclosure_atlas.cli import main
from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR
from disclosure_atlas.pipeline import IngestReport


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


@pytest.mark.parametrize(
    ("option", "value"),
    [("--every", "0"), ("--every", "-1"), ("--lookback", "-1"), ("--lookback", "1000000000")],
)
def test_watch_rejects_invalid_limits_before_selecting_source(tmp_path, monkeypatch, capsys, option, value):
    def unexpected_source(*args):
        pytest.fail("Invalid watch limit reached the connector registry")

    monkeypatch.setattr(cli.connectors, "get", unexpected_source)
    workspace = tmp_path / "lake"
    assert main(["--lake", str(workspace), "watch", "se_fi_pdmr", option, value]) == 2
    assert option in capsys.readouterr().err
    assert not workspace.exists()


def test_watch_once_accepts_today_and_does_not_sleep(tmp_path, monkeypatch, capsys):
    ranges = []

    def record_ingest(connector, lake, start, end):
        ranges.append((start, end))
        return IngestReport(source=connector.name, start=start, end=end)

    def unexpected_sleep(*args):
        pytest.fail("watch --once attempted to sleep")

    monkeypatch.delenv("ATLAS_KAFKA_BOOTSTRAP", raising=False)
    monkeypatch.setattr(cli, "ingest", record_ingest)
    monkeypatch.setattr(cli.time, "sleep", unexpected_sleep)
    assert main(["--lake", str(tmp_path / "lake"), "watch", "se_fi_pdmr",
                 "--lookback", "0", "--every", "0", "--once"]) == 0
    assert len(ranges) == 1 and ranges[0][0] == ranges[0][1]
    assert "0 documents" in capsys.readouterr().out
