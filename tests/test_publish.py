"""Open-data releases on a synthetic lake (no real person or filing)."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest
from conftest import EXAMPLE_ISIN, EXAMPLE_LEI, fi_doc, fi_row

from disclosure_atlas.cli import main
from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR
from disclosure_atlas.lake import Lake
from disclosure_atlas.models import Dataset, NetShortPosition
from disclosure_atlas.publish import PrivacyCheckFailed, field_descriptions, publish
from disclosure_atlas.publish.sources import SOURCE_TERMS, terms_note

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
FETCHED = datetime(2026, 10, 3, 6, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def short(record_id: str, **overrides) -> NetShortPosition:
    fields = dict(
        record_id=record_id, source="se_fi_shorts", jurisdiction="SE", published_at=FETCHED,
        position_date=date(2026, 10, 2), holder_name="Example Capital LLP", holder_lei=EXAMPLE_LEI,
        issuer_name="Example Robotics AB", isin=EXAMPLE_ISIN, position_pct=0.61, fetched_at=FETCHED,
        parser="se_fi_shorts@1",
    )
    return NetShortPosition(**(fields | overrides))


@pytest.fixture
def lake(tmp_path, ctx):
    lake = Lake(tmp_path / "lake")
    connector = SwedenFIPDMR(http=object())
    doc = fi_doc([fi_row(), fi_row(Volume="10.0", **{"Nature of transaction": "Disposal"}),
                  fi_row(ISIN="SE0000000000")], fetched_at=FETCHED)
    lake.write_bronze(doc)
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, list(connector.parse(doc, ctx)))
    lake.write_silver(Dataset.NET_SHORT_POSITIONS, "se_fi_shorts", [
        short("s1"),
        short("s2", holder_name="p_0123456789abcdef0123", holder_is_natural_person=True, holder_lei=None),
        short("s3", position_date=date(2026, 9, 30), holder_lei="NOT-A-LEI"),
    ])
    return lake


def test_release_contents(lake, tmp_path):
    out = tmp_path / "release"
    release = publish(lake, out, now=NOW)
    assert release.rows == {"insider_transactions": 3, "net_short_positions": 3}
    assert release.version == f"2026.10.20-s{lake.current_snapshot()}"
    names = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    assert names == {
        "insider_transactions.parquet", "net_short_positions.parquet", "eu-disclosure-atlas.duckdb",
        "datapackage.json", "quality.json", "quality.md", "badge.json", "SHA256SUMS",
    }
    assert not any("bronze" in name for name in names)

    # Parquet, zstd, with the gold-only columns.
    meta = pq.ParquetFile(out / "insider_transactions.parquet").metadata
    assert meta.row_group(0).column(0).compression == "ZSTD"
    assert {"is_open_market", "amount_eur", "first_seen_at"} <= set(meta.schema.names)

    # One-line query on the DuckDB file, with reuse terms and release metadata inside.
    con = duckdb.connect(str(out / "eu-disclosure-atlas.duckdb"), read_only=True)
    assert con.execute("SELECT count(*) FROM net_short_positions").fetchone()[0] == 3
    assert con.execute("SELECT commercial_use FROM sources WHERE source = 'se_fi_pdmr'").fetchone()[0] is True
    assert con.execute("SELECT snapshot_id FROM release").fetchone()[0] == release.snapshot_id
    con.close()

    # Checksums cover every other file and match.
    sums = dict(reversed(line.split("  ")) for line in (out / "SHA256SUMS").read_text().splitlines())
    assert set(sums) == names - {"SHA256SUMS"}
    for name, digest in sums.items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest


def test_datapackage(lake, tmp_path):
    out = tmp_path / "release"
    release = publish(lake, out, now=NOW)
    package = json.loads((out / "datapackage.json").read_text())
    assert package["$schema"].startswith("https://datapackage.org/profiles/2.0/")
    assert package["atlas:snapshotId"] == release.snapshot_id
    insider = next(r for r in package["resources"] if r["name"] == "insider_transactions")
    assert insider["hash"] == f"sha256:{release.files['insider_transactions.parquet']}"
    fields = {f["name"]: f for f in insider["schema"]["fields"]}
    assert fields["nature"]["constraints"]["enum"][:2] == ["buy", "sell"]
    assert fields["transaction_date"]["type"] == "date"
    assert fields["published_at"]["type"] == "datetime"
    assert fields["is_open_market"]["type"] == "boolean"
    assert "Pseudonym" in fields["pdmr_id"]["description"]
    shorts = next(r for r in package["resources"] if r["name"] == "net_short_positions")
    assert {f["name"]: f for f in shorts["schema"]["fields"]}["published_at"]["description"]  # "As above"
    sources = {s.get("atlas:source"): s for s in package["sources"]}
    assert set(sources) >= {"se_fi_pdmr", "se_fi_shorts"}
    assert sources["se_fi_pdmr"]["atlas:attribution"].startswith("Source: Finansinspektionen")
    assert "FI open data" in sources["se_fi_pdmr"]["atlas:terms"]
    assert any(s["title"].startswith("European Central Bank") for s in package["sources"])


def test_freshness_changes_immediately_after_the_configured_elapsed_time():
    from datetime import timedelta

    from disclosure_atlas.publish.quality import STALE_AFTER_DAYS, _source_summary

    with duckdb.connect() as connection:
        connection.execute("""CREATE TABLE net_short_positions (
            source VARCHAR, published_at TIMESTAMPTZ, position_date DATE, fetched_at TIMESTAMPTZ,
            holder_name VARCHAR DEFAULT 'Example', holder_is_natural_person BOOLEAN DEFAULT false)""")
        threshold = NOW - timedelta(days=STALE_AFTER_DAYS)
        connection.executemany("INSERT INTO net_short_positions (source, published_at, position_date, fetched_at) "
                               "VALUES (?, ?, ?, ?)", [
            ("exactly_on_boundary", threshold, threshold.date(), NOW),
            ("one_second_over", threshold - timedelta(seconds=1), threshold.date(), NOW),
            ("fetched_fallback", None, threshold.date(), threshold - timedelta(seconds=1)),
        ])
        rows, violations = _source_summary(connection, Dataset.NET_SHORT_POSITIONS, NOW)
        assert violations == 0
        result = {row["source"]: (row["age_days"], row["stale"]) for row in rows}
    assert result == {
        "exactly_on_boundary": (STALE_AFTER_DAYS, False),
        "one_second_over": (STALE_AFTER_DAYS, True),
        "fetched_fallback": (STALE_AFTER_DAYS, True),
    }


def test_quality_report_counts_all_sources_without_a_separate_count(lake):
    from disclosure_atlas.publish.quality import quality_report

    with lake.connect() as con:
        con.execute("CREATE TEMP TABLE extra AS SELECT * FROM net_short_positions LIMIT 1")
        con.execute("UPDATE extra SET source = 'another', published_at = NULL")
        con.execute("CREATE TEMP TABLE net_short_positions AS SELECT * FROM net_short_positions UNION ALL FROM extra")
        con.execute("UPDATE net_short_positions SET holder_name = 'Example', holder_is_natural_person = NULL")
        report = quality_report(con, NOW)
    shorts = report["datasets"]["net_short_positions"]
    assert shorts["privacy"] == {"natural_person_holder_not_pseudonymized": 4}
    assert all("violations" not in row for row in shorts["freshness"])
    assert shorts["rows"] == 4
    assert {row["source"]: row["rows"] for row in shorts["freshness"]} == {"another": 1, "se_fi_shorts": 3}


def test_quality_report_counts_mixed_holder_classifications_across_sources(lake):
    from disclosure_atlas.publish.quality import quality_report

    with lake.connect() as con:
        con.execute("""
            CREATE TEMP TABLE net_short_positions AS
            SELECT seed.* REPLACE (s AS source, name AS holder_name, person AS holder_is_natural_person)
            FROM (SELECT * FROM net_short_positions LIMIT 1) seed
            CROSS JOIN (VALUES
                ('first', 'p_0123456789abcdef0123', true),
                ('first', 'p_0123456789ABCDEF0123', NULL),
                ('second', NULL, true),
                ('second', 'Example', false)
            ) holders(s, name, person)
        """)
        shorts = quality_report(con, NOW)["datasets"]["net_short_positions"]
    assert shorts["privacy"] == {"natural_person_holder_not_pseudonymized": 2}
    assert {row["source"]: row["rows"] for row in shorts["freshness"]} == {"first": 2, "second": 2}


def test_quality_report(lake, tmp_path):
    out = tmp_path / "release"
    publish(lake, out, now=NOW)
    report = json.loads((out / "quality.json").read_text())
    insider = report["datasets"]["insider_transactions"]
    (fresh,) = insider["freshness"]
    assert fresh["source"] == "se_fi_pdmr" and fresh["age_days"] == 17 and fresh["stale"] is True
    isin = next(r for r in insider["identifiers"] if r["column"] == "isin")
    assert isin["rows"] == 3 and isin["present"] == 2  # the connector drops the invalid ISIN
    assert isin["valid_rate"] == 1.0
    holder = next(r for r in report["datasets"]["net_short_positions"]["identifiers"] if r["column"] == "holder_lei")
    assert (holder["present"], holder["valid"]) == (2, 1)
    assert insider["duplicates"]["duplicate_record_ids"] == 0
    assert report["datasets"]["net_short_positions"]["privacy"] == {"natural_person_holder_not_pseudonymized": 0}
    markdown = (out / "quality.md").read_text()
    assert "| `se_fi_pdmr` |" in markdown and "stale" in markdown
    assert json.loads((out / "badge.json").read_text())["color"] == "orange"


@pytest.mark.parametrize("role", ["holder", "notifier"])
def test_release_privacy_rejects_names_with_unknown_classification(lake, tmp_path, ctx, role):
    # Simulate incomplete silver records that bypassed model validation.
    if role == "holder":
        record = short("unknown").model_copy(update={"holder_is_natural_person": None})
        dataset = Dataset.NET_SHORT_POSITIONS
        check = "natural_person_holder_not_pseudonymized"
    else:
        connector = SwedenFIPDMR(http=object())
        doc = fi_doc([fi_row()], fetched_at=FETCHED)
        original = next(iter(connector.parse(doc, ctx)))
        record = original.model_copy(update={
            "record_id": "unknown", "notifier_is_legal_entity": None, "notifier_name": "Example Name",
        })
        dataset = Dataset.INSIDER_TRANSACTIONS
        check = "notifier_name_of_natural_person"
    lake.write_silver(dataset, record.source, [record])
    out = tmp_path / "release"
    with pytest.raises(PrivacyCheckFailed, match=check):
        publish(lake, out, now=NOW)
    assert not out.exists()


def test_duplicates_by_business_key(lake, tmp_path):
    lake.write_silver(Dataset.NET_SHORT_POSITIONS, "se_fi_shorts", [short("s1-again")])
    publish(lake, tmp_path / "release", now=NOW)
    report = json.loads((tmp_path / "release" / "quality.json").read_text())
    assert report["datasets"]["net_short_positions"]["duplicates"] == {
        "duplicate_record_ids": 0, "business_key_groups": 1, "business_key_rows": 2,
    }


@pytest.mark.parametrize("name", ["Jane Example", "p_", "p_Example", "p_" + "0" * 19, "p_" + "0" * 21,
                                  "p_" + "g" * 20, "p_" + "0" * 20 + " Example"])
def test_release_requires_a_complete_natural_person_pseudonym(lake, tmp_path, name):
    lake.write_silver(Dataset.NET_SHORT_POSITIONS, "se_fi_shorts", [
        short("leak", holder_name=name, holder_is_natural_person=True, holder_lei=None),
    ])
    with pytest.raises(PrivacyCheckFailed, match="natural_person_holder_not_pseudonymized"):
        publish(lake, tmp_path / "release", now=NOW)
    assert not (tmp_path / "release").exists()


def test_release_pins_a_snapshot(lake, tmp_path):
    pinned = lake.current_snapshot()
    lake.write_silver(Dataset.NET_SHORT_POSITIONS, "se_fi_shorts", [short("s4", position_date=date(2026, 10, 5))])
    release = publish(lake, tmp_path / "release", as_of=pinned, now=NOW)
    assert release.snapshot_id == pinned and release.rows["net_short_positions"] == 3


def test_empty_lake_release(tmp_path):
    release = publish(Lake(tmp_path / "lake"), tmp_path / "release", now=NOW)
    assert release.rows == {"insider_transactions": 0, "net_short_positions": 0}
    assert json.loads((tmp_path / "release" / "badge.json").read_text())["color"] == "brightgreen"


@pytest.mark.parametrize(("options", "diagnostic"), [
    (["--as-of", "0"], "--as-of requires --out"),
    (["--out", "release", "--backfill"], "--backfill"),
])
def test_cli_rejects_mixed_publish_options(options, diagnostic, monkeypatch, tmp_path, capsys):
    def unexpected_lake(*args):
        pytest.fail("Invalid publish options opened the lake")

    monkeypatch.setattr("disclosure_atlas.cli.Lake", unexpected_lake)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as error:
        main(["publish", *options])

    assert error.value.code == 2
    assert diagnostic in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_cli_publish_out(lake, tmp_path, capsys):
    lake.close()
    assert main(["--lake", str(lake.root), "publish", "--out", str(tmp_path / "release")]) == 0
    assert "checksums in SHA256SUMS" in capsys.readouterr().out
    assert (tmp_path / "release" / "datapackage.json").exists()


def test_release_script_dry_run(lake, tmp_path):
    lake.close()
    out = tmp_path / "release"
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "release-data.sh"), "--lake", str(lake.root), "--out", str(out), "--dry-run"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "gh release create data-" in result.stdout and "--latest" in result.stdout
    notes = (out / "RELEASE_NOTES.md").read_text()
    assert "## Data-quality report" in notes and "/insider_transactions.parquet'" in notes


@pytest.mark.parametrize("arguments, option", [
    (["--out", "--dry-run"], "--out"),
    (["--lake", "--help"], "--lake"),
    (["--as-of"], "--as-of"),
    (["--out", ""], "--out"),
])
def test_release_script_rejects_missing_option_values(tmp_path, arguments, option):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command in ("gh", "disclosure-atlas"):
        executable = bin_dir / command
        executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$0\" >> external-calls\nexit 99\n")
        executable.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "release-data.sh"), *arguments],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2, result.stderr
    assert f"{option}: expected a value" in result.stderr
    assert not (tmp_path / "external-calls").exists()
    assert not (tmp_path / "dist").exists()


def test_every_documented_source_has_terms():
    for source in SOURCE_TERMS:
        assert terms_note(source), f"docs/sources/{source}.md has no Terms row"


def test_field_descriptions_cover_both_datasets():
    descriptions = field_descriptions()
    assert descriptions["insider_transactions"]["nature_raw"]
    assert descriptions["net_short_positions"]["source"] == descriptions["insider_transactions"]["source"]


def test_release_labels_the_snapshot_even_when_ingest_advances_during_connect(lake, tmp_path, monkeypatch):
    snapshot = lake.current_snapshot()
    connect = lake.connect

    def connect_and_advance(*, as_of=None):
        cursor = connect(as_of=as_of)
        lake.write_silver(Dataset.NET_SHORT_POSITIONS, "se_fi_shorts", [short("after-pin")])
        return cursor

    monkeypatch.setattr(lake, "connect", connect_and_advance)
    out = tmp_path / "release"
    release = publish(lake, out, now=NOW)
    assert lake.current_snapshot() > snapshot
    assert release.snapshot_id == snapshot
    assert release.rows["net_short_positions"] == 3
    assert pq.read_table(out / "net_short_positions.parquet").num_rows == 3
    assert json.loads((out / "quality.json").read_text())["snapshot_id"] == snapshot


@pytest.mark.parametrize("kind", ["file", "directory", "dangling symlink"])
def test_release_script_rejects_an_occupied_staging_path(tmp_path, kind):
    out = tmp_path / "release"
    target = tmp_path / "missing-target"
    if kind == "file":
        out.write_bytes(b"existing output")
    elif kind == "directory":
        out.mkdir()
    else:
        out.symlink_to(target, target_is_directory=True)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for command in ("gh", "disclosure-atlas"):
        executable = bin_dir / command
        executable.write_text("#!/bin/sh\ntouch external-call\nexit 99\n")
        executable.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "release-data.sh"), "--out", str(out), "--dry-run"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2, result.stderr
    assert "already exists; pass a new --out folder" in result.stderr
    assert not (tmp_path / "external-call").exists()
    assert not target.exists()
    if kind == "file":
        assert out.read_bytes() == b"existing output"
    elif kind == "directory":
        assert not list(out.iterdir())
    else:
        assert out.readlink() == target


def test_cli_publish_reports_an_unknown_snapshot_without_writing(lake, tmp_path, capsys):
    out = tmp_path / "release"
    try:
        assert main(["--lake", str(lake.root), "publish", "--out", str(out), "--as-of", "999999"]) == 2
    finally:
        lake.close()
    captured = capsys.readouterr()
    assert "snapshot 999999 does not exist" in captured.err
    assert captured.out == ""
    assert not out.exists()
