from datetime import UTC, datetime
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import fi_doc, fi_row

from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR
from disclosure_atlas.lake import Lake, UnknownSnapshot
from disclosure_atlas.models import Dataset, InsiderTransaction, NetShortPosition, arrow_schema

T1 = datetime(2026, 10, 3, 6, 0, tzinfo=UTC)
T2 = datetime(2026, 10, 4, 6, 0, tzinfo=UTC)


def load(lake, doc, ctx):
    connector = SwedenFIPDMR(http=object())
    lake.write_bronze(doc)
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, list(connector.parse(doc, ctx)))


def test_arrow_schema_covers_every_model_field():
    for model in (InsiderTransaction, NetShortPosition):
        assert arrow_schema(model).names == list(model.model_fields)


def test_empty_lake_exposes_empty_views(tmp_path):
    con = Lake(tmp_path).connect()
    assert con.execute("SELECT count(*) FROM insider_transactions").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM net_short_positions").fetchone()[0] == 0


def test_gold_keeps_latest_version_and_drops_superseded(tmp_path, ctx):
    lake = Lake(tmp_path)
    first = fi_row(Volume="2700.0")
    other = fi_row(Volume="5.0")
    load(lake, fi_doc([first, other], fetched_at=T1), ctx)
    # A later fetch shows the first row was revised and adds its corrected version.
    load(lake, fi_doc([fi_row(Volume="2700.0", Status="Revised"), fi_row(Volume="2750.0", Amendment="Yes")],
                      fetched_at=T2), ctx)
    con = lake.connect()
    assert con.execute("SELECT count(*) FROM silver_insider_transactions").fetchone()[0] == 4
    volumes = sorted(v for (v,) in con.execute("SELECT volume FROM insider_transactions").fetchall())
    assert volumes == [5.0, 2750.0]
    assert con.execute("SELECT bool_and(is_open_market) FROM insider_transactions").fetchone()[0] is True


def test_bronze_manifest_records_provenance(tmp_path, ctx):
    lake = Lake(tmp_path)
    load(lake, fi_doc([fi_row()]), ctx)
    manifest = (tmp_path / "bronze" / "se_fi_pdmr" / "_manifest.jsonl").read_text().splitlines()
    assert len(manifest) == 1 and '"sha256"' in manifest[0]


def test_export_writes_gold_parquet(tmp_path, ctx, monkeypatch):
    lake = Lake(tmp_path / "lake")
    load(lake, fi_doc([fi_row(), fi_row(Volume="1.0", Status="Cancelled")]), ctx)
    native = lake.connect()
    commands = []

    class RecordingCursor:
        def execute(self, sql):
            commands.append(sql)
            return native.execute(sql)

        def close(self):
            native.close()

    monkeypatch.setattr(lake, "connect", RecordingCursor)
    out = tmp_path / "out"
    try:
        counts = lake.export(out)
        assert counts == {"insider_transactions": 1, "net_short_positions": 0}
        populated = pq.read_table(out / "insider_transactions.parquet")
        empty = pq.read_table(out / "net_short_positions.parquet")
        assert "is_open_market" in populated.column_names and "pdmr_id" in populated.column_names
        assert populated.num_rows == counts["insider_transactions"]
        assert empty.num_rows == counts["net_short_positions"]
        assert len(commands) == len(Dataset)
        assert all(sql.startswith("COPY ") for sql in commands)
    finally:
        lake.close()

def test_each_document_is_one_ducklake_snapshot_with_provenance(tmp_path, ctx):
    lake = Lake(tmp_path)
    before = lake.current_snapshot()
    connector = SwedenFIPDMR(http=object())
    doc = fi_doc([fi_row(), fi_row(Volume="5.0")])
    records = list(connector.parse(doc, ctx))
    snapshot = lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, records,
                                 provenance={"sha256": doc.sha256, "parser": connector.parser_id})
    assert snapshot == before + 1 and lake.version() == str(snapshot)
    (info,) = lake.snapshots(since=before)
    assert info["extra"] == {"dataset": "insider_transactions", "source": "se_fi_pdmr", "records": 2,
                             "sha256": doc.sha256, "parser": connector.parser_id}
    assert lake.parsed_documents("se_fi_pdmr") == {(doc.sha256, connector.parser_id)}
    assert lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, []) is None
    assert lake.current_snapshot() == snapshot


@pytest.mark.parametrize("key, value", [("dataset", "another"), ("source", "other"), ("records", 99)])
def test_provenance_cannot_override_silver_commit_facts(tmp_path, ctx, key, value):
    lake = Lake(tmp_path)
    connector = SwedenFIPDMR(http=object())
    records = list(connector.parse(fi_doc([fi_row()]), ctx))
    before = lake.current_snapshot()
    with pytest.raises(ValueError, match="reserved"):
        lake.write_silver(connector.dataset, connector.name, records, provenance={key: value})
    assert lake.current_snapshot() == before
    assert lake.write_silver(connector.dataset, connector.name, records, provenance={"partition": "day"}) == before + 1


@pytest.mark.parametrize("mixed", [False, True])
def test_silver_rejects_rows_from_another_dataset(tmp_path, ctx, mixed):
    lake = Lake(tmp_path)
    connector = SwedenFIPDMR(http=object())
    trade, = connector.parse(fi_doc([fi_row()]), ctx)
    short = NetShortPosition(record_id="s1", source="synthetic", jurisdiction="SE", position_date=T1.date(),
                             holder_name="Fund", issuer_name="Issuer", position_pct=0.7, fetched_at=T1, parser="v1")
    before = lake.current_snapshot()
    with pytest.raises(ValueError, match="dataset"):
        lake.write_silver(connector.dataset, "synthetic", [trade, short] if mixed else [short])
    assert lake.current_snapshot() == before
    assert lake.write_silver(Dataset.NET_SHORT_POSITIONS, "synthetic", [short]) == before + 1


def test_time_travel_reads_an_earlier_snapshot(tmp_path, ctx):
    lake = Lake(tmp_path)
    load(lake, fi_doc([fi_row()], fetched_at=T1), ctx)
    first = lake.current_snapshot()
    load(lake, fi_doc([fi_row(Volume="5.0")], fetched_at=T2), ctx)
    assert lake.connect().execute("SELECT count(*) FROM insider_transactions").fetchone()[0] == 2
    assert lake.connect(as_of=first).execute("SELECT count(*) FROM insider_transactions").fetchone()[0] == 1
    with pytest.raises(UnknownSnapshot):
        lake.connect(as_of=lake.current_snapshot() + 1)


def test_migrate_loads_parquet_silver_once(tmp_path, ctx):
    connector = SwedenFIPDMR(http=object())
    records = list(connector.parse(fi_doc([fi_row(), fi_row(Volume="5.0")]), ctx))
    folder = tmp_path / "silver" / "insider_transactions" / "se_fi_pdmr"
    folder.mkdir(parents=True)
    table = pa.Table.from_pylist([r.model_dump() for r in records], schema=arrow_schema(InsiderTransaction))
    pq.write_table(table.drop_columns(["status_raw"]), folder / "20261003T060000000000Z-abc.parquet")
    lake = Lake(tmp_path)
    assert lake.migrate() == {"insider_transactions": 2, "net_short_positions": 0}
    assert lake.migrate() == {"insider_transactions": 0, "net_short_positions": 0}
    con = lake.connect()
    assert con.execute("SELECT count(*), count(status_raw) FROM insider_transactions").fetchone() == (2, 0)


def test_lake_location_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_CATALOG", str(tmp_path / "elsewhere.ducklake"))
    monkeypatch.setenv("ATLAS_DATA_PATH", str(tmp_path / "files") + "/")
    lake = Lake(tmp_path / "lake")
    assert lake.version() == str(lake.current_snapshot())
    assert (tmp_path / "elsewhere.ducklake").exists() and (tmp_path / "files").is_dir()


def test_relative_and_absolute_roots_open_the_same_catalog(tmp_path, monkeypatch, ctx):
    """Regression: a catalog created through a relative root must open through the absolute one (and back)."""
    monkeypatch.chdir(tmp_path)
    relative = Lake("lake")
    load(relative, fi_doc([fi_row()]), ctx)
    relative.close()
    absolute = Lake(tmp_path / "lake")
    assert absolute.root == relative.root
    assert absolute.connect().execute("SELECT count(*) FROM insider_transactions").fetchone()[0] == 1


@pytest.mark.parametrize("setup_fails", [False, True])
def test_connect_only_hands_off_successfully_configured_cursors(tmp_path, monkeypatch, setup_fails):
    cursor = Mock()
    engine = Mock(first_snapshot=1)
    engine.views.return_value = "pinned_test_view"
    engine.con.cursor.return_value = cursor
    monkeypatch.setattr(Lake, "_engine", property(lambda _lake: engine))
    monkeypatch.setattr(Lake, "current_snapshot", lambda _lake: 4)

    lake = Lake(tmp_path)
    if setup_fails:
        cursor.execute.side_effect = RuntimeError("search path unavailable")
        with pytest.raises(RuntimeError, match="search path unavailable"):
            lake.connect(as_of=2)
        cursor.close.assert_called_once_with()
    else:
        assert lake.connect(as_of=2) is cursor
        cursor.close.assert_not_called()
    cursor.execute.assert_called_once_with("SET search_path = 'memory.pinned_test_view'")
    engine.views.assert_called_once_with(2, lake.fx_path)


@pytest.mark.parametrize("damage", ["truncated", "same_size", "wrong_size", "boolean_size"])
def test_bronze_read_checks_manifest_before_replaying_bytes(tmp_path, damage):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()])
    path = lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    assert lake.read_bronze(entry) == doc
    if damage == "truncated":
        path.write_bytes(doc.content[:-1])
    elif damage == "same_size":
        path.write_bytes(bytes([doc.content[0] ^ 1]) + doc.content[1:])
    elif damage == "boolean_size":
        entry["bytes"] = True
    else:
        entry["bytes"] += 1
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.read_bronze(entry)


@pytest.mark.parametrize("damage", ["duplicate_size", "duplicate_parser", "wrong_source", "non_object"])
def test_bronze_manifest_rejects_ambiguous_replay_entries(tmp_path, damage):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()])
    lake.write_bronze(doc)
    path = lake.bronze / doc.source / "_manifest.jsonl"
    original = path.read_text(encoding="utf-8")
    if damage == "duplicate_size":
        entry = '{"bytes": 0, ' + original[1:]
    elif damage == "duplicate_parser":
        entry = '{"meta": {"parser":"first","parser":"last"}, ' + original[1:]
    elif damage == "wrong_source":
        entry = original.replace(f'"source": "{doc.source}"', '"source": "other"')
    else:
        entry = "[]"
    path.write_text(original + "\n" + entry, encoding="utf-8")
    entries = lake.bronze_manifest(doc.source)
    assert lake.read_bronze(next(entries)) == doc
    with pytest.raises(ValueError, match="bronze manifest"):
        next(entries)


@pytest.mark.parametrize("field", ["meta", "params"])
@pytest.mark.parametrize("invalid", [[], ["unexpected"], False, "text", None])
def test_bronze_manifest_requires_objects_before_partition_selection(tmp_path, field, invalid):
    import json

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()])
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    # Older captures can omit these fields entirely.
    entry.pop(field, None)
    path = lake.bronze / doc.source / "_manifest.jsonl"
    path.write_text(json.dumps(entry) + "\n" + json.dumps({**entry, field: invalid}), encoding="utf-8")
    entries = lake.bronze_manifest(doc.source)
    assert lake.read_bronze(next(entries)) == doc
    with pytest.raises(ValueError, match="bronze manifest"):
        next(entries)


def test_bronze_replay_keeps_identical_bytes_bound_to_the_source(tmp_path):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()])
    original = lake.write_bronze(doc)
    other = lake.write_bronze(replace(doc, source="other"))
    entry, = lake.bronze_manifest(doc.source)
    assert lake.read_bronze(entry) == doc
    # Identical sizes and digests do not establish which source supplied the file.
    alias = original.parent / "alias.csv"
    alias.symlink_to(other)
    for path in (str(other.relative_to(lake.root)), str(original), str(alias.relative_to(lake.root)), None):
        with pytest.raises(ValueError, match="bronze path"):
            lake.read_bronze({**entry, "path": path})


def test_bronze_replay_rejects_an_aliased_source_directory(tmp_path):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()])
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    # A peer source can have an identical timestamp, filename and digest.
    peer = replace(doc, source="other")
    lake.write_bronze(peer)
    folder = lake.bronze / doc.source
    folder.rename(tmp_path / "original")
    folder.symlink_to(lake.bronze / peer.source, target_is_directory=True)
    with pytest.raises(ValueError, match="bronze path"):
        lake.read_bronze(entry)
    peer_entry, = lake.bronze_manifest(peer.source)
    assert lake.read_bronze(peer_entry) == peer


def test_bronze_replay_binds_the_capture_instant_even_for_identical_payloads(tmp_path):
    lake = Lake(tmp_path)
    first, later = (fi_doc([fi_row()], fetched_at=instant) for instant in (T1, T2))
    original = lake.write_bronze(first)
    second = lake.write_bronze(later)
    entry, other = lake.bronze_manifest(first.source)
    assert lake.read_bronze(other) == later
    assert lake.read_bronze({**entry, "fetched_at": "2026-10-03T06:00:00Z"}) == first
    with pytest.raises(ValueError, match="capture"):
        lake.read_bronze({**entry, "path": other["path"]})
    original.rename(tmp_path / "original")
    original.symlink_to(second)
    with pytest.raises(ValueError, match="capture"):
        lake.read_bronze(entry)


@pytest.mark.parametrize("timestamp", [None, "2026-10-03", "2026-02-31T06:00:00Z", "2026-10-03T06:00:00",
                                       "2026-10-03T06:00:00.0000001Z", "2026-10-03T06:00:00+01:00"])
def test_bronze_replay_rejects_ambiguous_or_shifted_capture_times(tmp_path, timestamp):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    with pytest.raises(ValueError, match="capture"):
        lake.read_bronze({**entry, "fetched_at": timestamp})


def test_bronze_writer_uses_utc_for_the_partition_and_timestamp(tmp_path):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=datetime.fromisoformat("2026-11-01T00:01:02.123456+01:00"))
    path = lake.write_bronze(doc)
    assert path.relative_to(lake.bronze / doc.source).as_posix().startswith("2026/10/20261031T230102123456Z-")
    entry, = lake.bronze_manifest(doc.source)
    assert entry["fetched_at"] == "2026-10-31T23:01:02.123456+00:00"
    assert lake.read_bronze(entry) == doc
    with pytest.raises(ValueError, match="capture"):
        lake.write_bronze(fi_doc([fi_row()], fetched_at=T1.replace(tzinfo=None)))
    assert list(lake.bronze_manifest(doc.source)) == [entry]


def test_bronze_replay_requires_the_digest_in_the_capture_name(tmp_path):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    original = lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    # The bytes and manifest digest still agree after a mislabeled copy.
    wrong = original.with_name(original.name.replace(doc.sha256[:12], "0123456789ab"))
    wrong.write_bytes(original.read_bytes())
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.read_bronze({**entry, "path": str(wrong.relative_to(tmp_path))})
    assert lake.read_bronze(entry) == doc


@pytest.mark.parametrize("field, value", [("params", []), ("meta", ["bad"]), ("meta", []),
                                          ("params", {1: "first", "1": "second"})])
def test_bronze_writer_rejects_unreadable_metadata_before_storing_bytes(tmp_path, field, value):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.write_bronze(replace(doc, **{field: value}))
    assert not (lake.bronze / doc.source).exists()
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    assert lake.read_bronze(entry) == doc


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_bronze_manifest_requires_finite_numbers_before_capture_and_on_replay(tmp_path, token):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    folder = lake.bronze / doc.source
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.write_bronze(replace(doc, params={"bounds": [float(token)]}))
    assert not folder.exists()

    valid = replace(doc, meta={"limits": [1.25, "NaN"]})
    lake.write_bronze(valid)
    entry, = lake.bronze_manifest(doc.source)
    assert lake.read_bronze(entry) == valid
    manifest = folder / "_manifest.jsonl"
    manifest.write_text(manifest.read_text().replace("1.25", token))
    with pytest.raises(ValueError, match="bronze manifest"):
        list(lake.bronze_manifest(doc.source))


def test_bronze_rejects_non_replayable_suffixes(tmp_path):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    for invalid in ("csv", ".csv/part", ".csv\\part", None):
        with pytest.raises(ValueError, match="bronze suffix"):
            lake.write_bronze(replace(doc, suffix=invalid))
    assert not (lake.bronze / doc.source).exists()


def test_bronze_replays_the_complete_capture_suffix(tmp_path):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    captures = [replace(doc, suffix=suffix) for suffix in ("", ".csv", ".csv.gz")]
    for capture in captures:
        lake.write_bronze(capture)
    assert [lake.read_bronze(entry) for entry in lake.bronze_manifest(doc.source)] == captures


def test_silver_document_cannot_mark_another_sources_rows_as_parsed(tmp_path, ctx):
    lake = Lake(tmp_path)
    connector = SwedenFIPDMR(http=object())
    doc = fi_doc([fi_row()])
    trade, = connector.parse(doc, ctx)
    other = trade.model_copy(update={"source": "other", "record_id": "other-id"})
    provenance = {"sha256": doc.sha256, "parser": connector.parser_id}
    before = lake.current_snapshot()
    with pytest.raises(ValueError, match="source"):
        lake.write_silver(connector.dataset, connector.name, [trade, other], provenance=provenance)
    assert lake.current_snapshot() == before
    assert lake.parsed_documents(connector.name) == set()
    # Synthetic evaluation combines sources without claiming a Bronze document.
    assert lake.write_silver(connector.dataset, "synthetic", [trade, other]) == before + 1
    assert lake.write_silver(connector.dataset, connector.name, [trade], provenance=provenance) == before + 2
    assert lake.parsed_documents(connector.name) == {(doc.sha256, connector.parser_id)}


@pytest.mark.parametrize("source", ["", "  ", ".", "se/fi", "se\\fi", "se_fi_pdmr/"])
def test_bronze_source_identifies_a_single_directory(tmp_path, source):
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    with pytest.raises(ValueError, match="bronze source"):
        lake.write_bronze(replace(doc, source=source))
    assert not lake.bronze.exists()
    with pytest.raises(ValueError, match="bronze source"):
        list(lake.bronze_manifest(source))
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    with pytest.raises(ValueError, match="bronze source"):
        lake.read_bronze({**entry, "source": source})
    assert lake.read_bronze(entry) == doc


def test_silver_validates_replay_keys_before_commit(tmp_path, ctx):
    lake = Lake(tmp_path)
    connector = SwedenFIPDMR(http=object())
    doc = fi_doc([fi_row()])
    trade, = connector.parse(doc, ctx)
    before = lake.current_snapshot()
    for change in ({"parser": ["v1"]}, {"parser": None}, {"parser": " "},
                   {"sha256": []}, {"sha256": "x" * 64}, {"sha256": doc.sha256[:-1]}):
        provenance = {"sha256": doc.sha256, "parser": connector.parser_id, **change}
        with pytest.raises(ValueError, match="replay key"):
            lake.write_silver(connector.dataset, connector.name, [trade], provenance=provenance)
        assert lake.current_snapshot() == before
        assert lake.parsed_documents(connector.name) == set()
    # Older captures can omit the parser and use the empty fallback.
    lake.write_silver(connector.dataset, connector.name, [trade], provenance={"sha256": doc.sha256})
    assert lake.parsed_documents(connector.name) == {(doc.sha256, "")}


def test_invalid_historical_replay_key_stops_only_its_source(tmp_path, monkeypatch):
    lake = Lake(tmp_path)
    bad = {"source": "other", "sha256": "a" * 64, "parser": ["v1"]}
    monkeypatch.setattr(lake, "snapshots", lambda: [{"extra": bad}])
    assert lake.parsed_documents("se_fi_pdmr") == set()
    with pytest.raises(ValueError, match="replay key"):
        lake.parsed_documents("other")


@pytest.mark.parametrize(("field", "bad"), [
    ("url", None), ("url", ["origin"]), ("content_type", 7), ("params", []), ("meta", False),
])
def test_bronze_request_metadata_types_apply_to_direct_replay(tmp_path, field, bad):
    import json
    from dataclasses import replace

    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()])
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.write_bronze(replace(doc, **{field: bad}))
    assert not (lake.bronze / doc.source).exists()
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    broken = {**entry, field: bad}
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.read_bronze(broken)
    path = lake.bronze / doc.source / "_manifest.jsonl"
    path.write_text(json.dumps(broken) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bronze manifest"):
        list(lake.bronze_manifest(doc.source))
    assert lake.read_bronze(entry) == doc


@pytest.mark.parametrize("alias", ["source", "month", "capture", "manifest"])
def test_bronze_capture_rejects_redirected_writes(tmp_path, alias):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    original = lake.write_bronze(doc)
    folder = lake.bronze / doc.source
    manifest = folder / "_manifest.jsonl"
    target = {"source": folder, "month": original.parent, "capture": original, "manifest": manifest}[alias]
    saved = tmp_path / "saved"
    target.rename(saved)
    target.symlink_to(saved, target_is_directory=saved.is_dir())
    before = manifest.read_bytes()
    if alias == "capture":
        saved.write_bytes(b"unrelated")
    with pytest.raises(ValueError, match="bronze path"):
        lake.write_bronze(doc)
    assert manifest.read_bytes() == before
    assert original.read_bytes() == (b"unrelated" if alias == "capture" else doc.content)


@pytest.mark.parametrize("target", ["manifest_dir", "linked_manifest", "linked_capture"])
def test_bronze_checks_destination_types_before_capture(tmp_path, target):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    capture = lake.write_bronze(doc)
    manifest = lake.bronze / doc.source / "_manifest.jsonl"
    capture.unlink()
    manifest.unlink()
    other = tmp_path / "other"
    other.write_bytes(b"keep")
    if target == "manifest_dir":
        manifest.mkdir()
    else:
        (capture if target == "linked_capture" else manifest).hardlink_to(other)
    with pytest.raises(ValueError, match="bronze path"):
        lake.write_bronze(doc)
    assert other.read_bytes() == b"keep"
    assert capture.exists() == (target == "linked_capture")
    if target == "manifest_dir":
        manifest.rmdir()
    else:
        (capture if target == "linked_capture" else manifest).unlink()
    assert lake.write_bronze(doc) == lake.write_bronze(doc) == capture
    assert len(list(lake.bronze_manifest(doc.source))) == 2


@pytest.mark.parametrize("field", ["meta", "params"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), {1: "first", "1": "second"}])
def test_direct_bronze_read_requires_replayable_nested_metadata(tmp_path, field, value):
    lake = Lake(tmp_path)
    doc = fi_doc([fi_row()], fetched_at=T1)
    lake.write_bronze(doc)
    entry, = lake.bronze_manifest(doc.source)
    with pytest.raises(ValueError, match="bronze manifest"):
        lake.read_bronze({**entry, field: {"bounds": [value]}})
    valid = {"bounds": [1.25, None, "NaN"]}
    assert getattr(lake.read_bronze({**entry, field: valid}), field) == valid


@pytest.mark.parametrize("ending", [b"", b"  ", b"\r\n", b"\n"])
def test_bronze_append_preserves_a_complete_last_record(tmp_path, ending):
    lake = Lake(tmp_path)
    first, second = (fi_doc([fi_row()], fetched_at=stamp) for stamp in (T1, T2))
    lake.write_bronze(first)
    manifest = lake.bronze / first.source / "_manifest.jsonl"
    original = manifest.read_bytes().rstrip(b"\n") + ending
    manifest.write_bytes(original)
    lake.write_bronze(second)
    assert manifest.read_bytes().startswith(original)
    assert len(manifest.read_bytes().splitlines()) == 2
    assert [lake.read_bronze(row) for row in lake.bronze_manifest(first.source)] == [first, second]
