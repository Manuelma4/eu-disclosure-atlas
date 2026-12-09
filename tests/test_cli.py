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
