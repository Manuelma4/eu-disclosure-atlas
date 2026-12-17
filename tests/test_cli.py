import sys
from types import SimpleNamespace

from pathlib import Path
from types import SimpleNamespace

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
    assert main(["--lake", lake, "ingest", "se_fi_pdmr", "--start", "2026-10-01", "--end", "2026-10-01"]) == 0
    assert "2 records" in capsys.readouterr().out
    assert main(["--lake", lake, "snapshots"]) == 0
    snapshots = capsys.readouterr().out.splitlines()
    assert len(snapshots) > 1
    assert main(["--lake", lake, "snapshots", "--last", "1"]) == 0
    assert capsys.readouterr().out.splitlines() == snapshots[-1:]
    assert main(["--lake", lake, "stats"]) == 0
    assert "se_fi_pdmr" in capsys.readouterr().out
    assert main(["--lake", lake, "query", "SELECT nature, count(*) AS n FROM insider_transactions GROUP BY 1"]) == 0
    assert "sell" in capsys.readouterr().out
    assert main(["--lake", lake, "export", "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "insider_transactions.parquet").exists()


@pytest.mark.parametrize("count", ["0", "-1"])
def test_snapshots_rejects_nonpositive_count_before_opening_lake(monkeypatch, capsys, count):
    def unexpected_lake(*args):
        pytest.fail("Invalid snapshot count opened the lake")

    monkeypatch.setattr(cli, "Lake", unexpected_lake)
    with pytest.raises(SystemExit) as error:
        main(["snapshots", "--last", count])

    assert error.value.code == 2
    assert "--last" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "diagnostic"),
    [
        (["--start", "2026-10-02", "--end", "2026-10-01"], "--start must be on or before --end"),
        (["--days", "0"], "--days"),
        (["--days", "1000000000"], "--days"),
    ],
)
def test_ingest_rejects_invalid_date_window_before_selecting_source(tmp_path, monkeypatch, capsys, arguments, diagnostic):
    def unexpected_source(*args):
        pytest.fail("Invalid ingestion window reached the connector registry")

    monkeypatch.setattr(cli.connectors, "get", unexpected_source)
    workspace = tmp_path / "lake"
    assert main(["--lake", str(workspace), "ingest", "se_fi_pdmr", *arguments]) == 2
    assert diagnostic in capsys.readouterr().err
    assert not workspace.exists()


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


def test_query_rejects_negative_display_limit_before_opening_lake(tmp_path, monkeypatch, capsys):
    def unexpected_lake(*args):
        pytest.fail("Invalid display limit opened the lake")

    monkeypatch.setattr(cli, "Lake", unexpected_lake)
    workspace = tmp_path / "lake"
    with pytest.raises(SystemExit) as error:
        main(["--lake", str(workspace), "query", "SELECT 1", "--max-rows", "-1"])

    assert error.value.code == 2
    assert "--max-rows" in capsys.readouterr().err
    assert not workspace.exists()


@pytest.mark.parametrize("limit", ["0", "1"])
def test_query_accepts_nonnegative_display_limits(tmp_path, capsys, limit):
    workspace = tmp_path / "lake"
    assert main(["--lake", str(workspace), "query", "SELECT 123 AS fixture_marker", "--max-rows", limit]) == 0
    assert "fixture_marker" in capsys.readouterr().out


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


@pytest.mark.parametrize("args", [
    ["fx", "--ids", "TEST"],
    ["fx", "--refresh"],
    ["lei", "--all"],
    ["firds", "--refresh"],
    ["firds", "--all", "--ids", "TEST"],
    ["figi", "--ids", " , "],
])
def test_reference_rejects_ignored_options_before_opening_the_lake(args, capsys, monkeypatch):
    def unexpected_lake(*args):
        pytest.fail("reference command opened the lake with ignored options")

    monkeypatch.setattr("disclosure_atlas.cli.Lake", unexpected_lake)
    assert main(["reference", *args]) == 2
    assert "reference:" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["ingest", "watch"])
def test_unknown_source_is_a_cli_usage_error(command, capsys, tmp_path):
    root = tmp_path / "lake"
    with pytest.raises(SystemExit) as error:
        main(["--lake", str(root), command, "fake-connector"])
    assert error.value.code == 2
    diagnostic = capsys.readouterr().err
    assert "fake-connector" in diagnostic and "se_fi_pdmr" in diagnostic
    assert not root.exists()


@pytest.mark.parametrize(("catalog", "backend"), [
    ("postgres:synthetic-catalog", "PostgreSQL"),
    ("sqlite:synthetic-catalog", "SQLite"),
    ("md:synthetic-catalog", "MotherDuck"),
    ("synthetic-catalog.ducklake", "DuckDB file"),
])
def test_migration_reports_backend_and_snapshot_without_storage_configuration(catalog, backend, capsys, monkeypatch):
    lake = SimpleNamespace(catalog=catalog, data_path="synthetic-location", silver=Path("silver"),
                           migrate=lambda: {"filings": 2}, version=lambda: 17)
    monkeypatch.setattr("disclosure_atlas.cli.Lake", lambda _: lake)
    assert main(["migrate-lake"]) == 0
    captured = capsys.readouterr().out
    assert "filings: 2 rows loaded" in captured
    assert f"DuckLake catalog backend {backend}, snapshot 17" in captured
    assert catalog not in captured and "synthetic-location" not in captured


@pytest.mark.parametrize("arguments", [["query", "SELECT 1"], ["stats"]])
@pytest.mark.parametrize("display_fails", [False, True])
def test_query_and_stats_close_their_cursor(monkeypatch, arguments, display_fails):
    from unittest.mock import Mock

    from disclosure_atlas import cli

    cursor = Mock()
    display = cursor.sql.return_value.show
    if display_fails:
        display.side_effect = ValueError("display failed")
    lake = Mock()
    lake.connect.return_value = cursor
    monkeypatch.setattr(cli, "Lake", lambda _path: lake)

    if display_fails:
        with pytest.raises(ValueError, match="display failed"):
            main(arguments)
    else:
        assert main(arguments) == 0
    display.assert_called_once()
    cursor.close.assert_called_once_with()



@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--end", "2026-10-02", "--days", "0"], "--days must be positive"),
        (["--end", "2026-10-02", "--days", "-1"], "--days must be positive"),
        (["--end", "0001-01-01", "--days", "2"], "outside the supported date range"),
        (["--start", "2026-10-03", "--end", "2026-10-02"], "--start must be on or before --end"),
    ],
)
def test_ingest_rejects_invalid_date_window_before_lookup_or_lake(tmp_path, monkeypatch, capsys, options, message):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid date window must be rejected before lookup or lake setup")

    monkeypatch.setattr("disclosure_atlas.cli.connectors.get", unexpected)
    monkeypatch.setattr("disclosure_atlas.cli.Lake", unexpected)
    assert main(["--lake", str(tmp_path / "lake"), "ingest", "se_fi_pdmr", *options]) == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "lake").exists()


@pytest.mark.parametrize("kind", ["file", "parent file", "dangling symlink"])
def test_export_rejects_unusable_destination_before_opening_lake(tmp_path, monkeypatch, capsys, kind):
    existing = tmp_path / "existing"
    if kind == "dangling symlink":
        existing.symlink_to(tmp_path / "missing")
    else:
        existing.write_text("preserve this", encoding="utf-8")
    output = existing / "child" if kind == "parent file" else existing

    def unexpected_lake(*args, **kwargs):
        pytest.fail("invalid output should be rejected before opening the lake")

    monkeypatch.setattr("disclosure_atlas.cli.Lake", unexpected_lake)

    assert main(["--lake", str(tmp_path / "lake"), "export", "--out", str(output)]) == 2
    assert "output path requires a directory" in capsys.readouterr().err
    if kind == "dangling symlink":
        assert existing.is_symlink() and not (tmp_path / "missing").exists()
    else:
        assert existing.read_text(encoding="utf-8") == "preserve this"
