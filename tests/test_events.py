"""Change-feed publisher, event contracts and schema registry, offline (fake bus, mocked registry)."""

import json
from datetime import UTC, datetime, timedelta

import duckdb
import httpx
import pytest
from conftest import EXAMPLE_LEI, fi_doc, fi_row

from disclosure_atlas.api.schemas import Transaction
from disclosure_atlas.cli import main
from disclosure_atlas.connectors.base import ParseContext
from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR
from disclosure_atlas.events.bus import DeliveryError
from disclosure_atlas.events.contracts import EVENT_TYPES, FILING_PUBLISHED, SNAPSHOT_COMMITTED, stale_contracts
from disclosure_atlas.events.publisher import ChangeFeedPublisher, from_env, parse_stream_id, stream_id
from disclosure_atlas.events.registry import SchemaRegistry
from disclosure_atlas.lake import Lake
from disclosure_atlas.models import Dataset


class FakeBus:
    def __init__(self, fail_on_flush: bool = False) -> None:
        self.pending: list[dict] = []
        self.delivered: list[dict] = []
        self.fail_on_flush = fail_on_flush

    def produce(self, topic, key, value, headers):
        self.pending.append({"topic": topic, "key": key, "value": json.loads(value), "headers": dict(headers)})

    def flush(self):
        if self.fail_on_flush:
            self.pending.clear()
            raise DeliveryError("broker unavailable")
        self.delivered += self.pending
        self.pending = []

    def on(self, topic):
        return [m for m in self.delivered if m["topic"] == topic]


def _load(lake: Lake, rows, fetched_at: datetime) -> None:
    connector = SwedenFIPDMR(http=object())
    doc = fi_doc(rows, fetched_at=fetched_at)
    records = list(connector.parse(doc, ParseContext(pseudonym_key=lake.pseudonym_key())))
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, records)


T0 = datetime(2026, 10, 2, 22, 0, tzinfo=UTC)
BUY = fi_row()
SELL = fi_row(**{"Nature of transaction": "Disposal", "Volume": "10.0"})
OTHER = fi_row(**{"Issuer": "Other Example AB", "LEI-code": "", "Volume": "5.0"})


@pytest.fixture
def lake(tmp_path):
    lake = Lake(tmp_path / "lake")
    _load(lake, [BUY], T0)
    return lake


def test_starts_at_end_then_publishes_only_new_rows(lake):
    bus = FakeBus()
    publisher = ChangeFeedPublisher(lake, bus)
    first = publisher.publish()
    assert first.filings == 0 and not bus.on(FILING_PUBLISHED.topic)

    _load(lake, [BUY, SELL, OTHER], T0 + timedelta(minutes=5))  # BUY again (unchanged), SELL and OTHER new
    second = publisher.publish()
    filings = bus.on(FILING_PUBLISHED.topic)
    assert second.filings == 2 and len(filings) == 2
    by_issuer = {m["value"]["issuer_name"]: m for m in filings}
    assert by_issuer["Example Robotics AB (publ)"]["key"] == EXAMPLE_LEI.encode()
    other = by_issuer["Other Example AB"]
    assert other["key"] == other["value"]["id"].encode()  # no LEI: keyed by record id
    for message in filings:
        Transaction.model_validate(message["value"])  # same payload as the REST API and SSE stream
        h = message["headers"]
        assert h["ce_specversion"] == b"1.0" and h["ce_type"] == FILING_PUBLISHED.type.encode()
        assert h["ce_id"] == message["value"]["id"].encode()

    snapshots = bus.on(SNAPSHOT_COMMITTED.topic)
    assert [s["value"]["filings_published"] for s in snapshots] == [0, 2]
    assert snapshots[1]["value"]["previous_snapshot"] == snapshots[0]["value"]["snapshot"]
    assert snapshots[1]["value"]["checkpoint"] == second.checkpoint

    assert publisher.publish().filings == 0  # nothing new: idempotent run


def test_checkpoint_does_not_move_when_delivery_fails(lake):
    publisher = ChangeFeedPublisher(lake, FakeBus())
    publisher.publish()
    before = publisher.load_checkpoint().position
    _load(lake, [SELL], T0 + timedelta(minutes=5))
    failing = ChangeFeedPublisher(lake, FakeBus(fail_on_flush=True))
    with pytest.raises(DeliveryError):
        failing.publish()
    assert failing.load_checkpoint().position == before
    retry_bus = FakeBus()
    assert ChangeFeedPublisher(lake, retry_bus).publish().filings == 1  # re-published, not lost


def test_backfill_publishes_history_in_order(lake):
    _load(lake, [SELL], T0 + timedelta(minutes=5))
    bus = FakeBus()
    report = ChangeFeedPublisher(lake, bus).publish(backfill=True)
    assert report.filings == 2
    positions = [parse_stream_id(f"{m['value']['first_seen_at']}|{m['value']['id']}")
                 for m in bus.on(FILING_PUBLISHED.topic)]
    assert positions == sorted(positions)


def test_contracts_are_committed_and_current(tmp_path, capsys):
    assert stale_contracts("contracts/events") == []
    out = tmp_path / "events"
    assert main(["contracts", "--out", str(out), "--check"]) == 1
    assert main(["contracts", "--out", str(out)]) == 0
    assert main(["contracts", "--out", str(out), "--check"]) == 0
    schema = json.loads((out / "filing-published.v1.json").read_text())
    assert schema["x-kafka-topic"] == "atlas.filings.v1"
    assert set(schema["required"]) >= {"id", "first_seen_at", "issuer_name"}


def test_schema_registry_sets_backward_compatibility_and_registers():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, json.loads(request.content)))
        if request.method == "POST":
            return httpx.Response(200, json={"id": len(calls)})
        return httpx.Response(200, json={"compatibility": "BACKWARD"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        registry = SchemaRegistry("http://registry:8081/", client)
        ids = registry.register_all()
        registry.close()
        assert not client.is_closed
    assert set(ids) == {e.subject for e in EVENT_TYPES}
    assert ("PUT", "/config/atlas.filings.v1-value", {"compatibility": "BACKWARD"}) in calls
    post = next(c for c in calls if c[0] == "POST")
    assert post[1] == "/subjects/atlas.filings.v1-value/versions" and post[2]["schemaType"] == "JSON"


def test_schema_registry_rejects_incompatible_change():
    registry = SchemaRegistry("http://registry", httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(409, json={"message": "incompatible"}))))
    with pytest.raises(RuntimeError, match="BACKWARD"):
        registry.register(FILING_PUBLISHED)


def test_publish_command_requires_bootstrap(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ATLAS_KAFKA_BOOTSTRAP", raising=False)
    assert main(["--lake", str(tmp_path / "lake"), "publish"]) == 2


def test_watch_once_publishes_after_ingest(tmp_path, monkeypatch, capsys):
    bus = FakeBus()
    monkeypatch.setattr("disclosure_atlas.events.publisher.from_env",
                        lambda lake, env: ChangeFeedPublisher(lake, bus))
    monkeypatch.setattr(SwedenFIPDMR, "fetch", lambda self, start, end: iter([fi_doc([BUY, SELL])]))
    assert main(["--lake", str(tmp_path / "lake"), "watch", "se_fi_pdmr", "--once"]) == 0
    assert len(bus.on(FILING_PUBLISHED.topic)) == 2  # empty lake at start: everything ingested is new
    assert "published 2 filings" in capsys.readouterr().out


@pytest.mark.parametrize("registration_status", [200, 409])
def test_publisher_setup_closes_its_registry_client(lake, monkeypatch, registration_status):
    def respond(request):
        status = 200 if request.method == "PUT" else registration_status
        return httpx.Response(status, json={"id": 1})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    bus = FakeBus()
    monkeypatch.setattr("disclosure_atlas.events.registry.httpx.Client", lambda **_: client)
    monkeypatch.setattr("disclosure_atlas.events.bus.KafkaBus", lambda _bootstrap: bus)
    config = {"ATLAS_KAFKA_BOOTSTRAP": "offline", "ATLAS_SCHEMA_REGISTRY_URL": "https://registry.test"}
    try:
        if registration_status == 409:
            with pytest.raises(RuntimeError, match="BACKWARD"):
                from_env(lake, config)
        else:
            assert from_env(lake, config).bus is bus
        assert client.is_closed
    finally:
        client.close()


@pytest.mark.parametrize("fail_on_flush", [False, True])
def test_filing_publisher_closes_its_read_connections(lake, monkeypatch, fail_on_flush):
    connect = lake.connect
    opened = []

    def track_connection(*, as_of=None):
        connection = connect(as_of=as_of)
        opened.append(connection)
        return connection

    monkeypatch.setattr(lake, "connect", track_connection)
    publisher = ChangeFeedPublisher(lake, FakeBus(fail_on_flush=fail_on_flush))
    try:
        if fail_on_flush:
            with pytest.raises(DeliveryError):
                publisher.publish(backfill=True)
            assert publisher.load_checkpoint() is None
        else:
            assert publisher.publish().filings == 0
        assert len(opened) == (1 if fail_on_flush else 2)
        for connection in opened:
            with pytest.raises(duckdb.ConnectionException, match="closed"):
                connection.execute("SELECT 1")
    finally:
        for connection in opened:
            connection.close()


def test_event_setup_and_delivery_release_each_owned_client_on_the_same_run(lake, monkeypatch):
    registry = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"id": 1})))
    bus = FakeBus()
    connect = lake.connect
    opened = []

    def broker(_bootstrap):
        assert registry.is_closed
        return bus

    def read_connection(*, as_of=None):
        connection = connect(as_of=as_of)
        opened.append(connection)
        return connection

    monkeypatch.setattr("disclosure_atlas.events.registry.httpx.Client", lambda **_: registry)
    monkeypatch.setattr("disclosure_atlas.events.bus.KafkaBus", broker)
    monkeypatch.setattr(lake, "connect", read_connection)
    config = {"ATLAS_KAFKA_BOOTSTRAP": "offline", "ATLAS_SCHEMA_REGISTRY_URL": "https://registry.test"}
    try:
        publisher = from_env(lake, config)
        result = publisher.publish(backfill=True)
        assert result.filings == 1 and publisher.load_checkpoint().position == result.checkpoint
        assert len(bus.on(FILING_PUBLISHED.topic)) == len(bus.on(SNAPSHOT_COMMITTED.topic)) == 1
        assert len(opened) == 1
        with pytest.raises(duckdb.ConnectionException, match="closed"):
            opened[0].execute("SELECT 1")
    finally:
        for connection in opened:
            connection.close()
        registry.close()


def test_checkpoint_write_failure_preserves_previous_position_and_other_files(lake, monkeypatch):
    from pathlib import Path

    from disclosure_atlas.events.publisher import Checkpoint

    checkpoint_path = lake.root / "events" / "checkpoint.json"
    publisher = ChangeFeedPublisher(lake, FakeBus(), checkpoint_path)
    publisher.save_checkpoint(Checkpoint(position=stream_id(T0, "previous")))
    old_bytes = checkpoint_path.read_bytes()
    sibling = checkpoint_path.with_suffix(".tmp")
    sibling.write_text("unrelated output", encoding="utf-8")
    replacement = Checkpoint(position=stream_id(T0, "new-position"))

    def fail_before_install(path, target):
        assert path.is_file() and target == checkpoint_path
        raise OSError("fixture replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_before_install)
        with pytest.raises(OSError, match="fixture replace failure"):
            publisher.save_checkpoint(replacement)
    assert checkpoint_path.read_bytes() == old_bytes
    assert sibling.read_text(encoding="utf-8") == "unrelated output"
    assert set(checkpoint_path.parent.iterdir()) == {checkpoint_path, sibling}
    assert replacement.updated_at is None

    publisher.save_checkpoint(replacement)
    assert publisher.load_checkpoint() == replacement
    assert replacement.updated_at is not None
    assert sibling.read_text(encoding="utf-8") == "unrelated output"


def test_acknowledged_filing_replays_after_checkpoint_replace_failure(lake, monkeypatch):
    from pathlib import Path

    publisher = ChangeFeedPublisher(lake, FakeBus())
    publisher.start_at_end()
    checkpoint = publisher.checkpoint_path
    before = checkpoint.read_bytes()
    sibling = checkpoint.with_suffix(".tmp")
    sibling.write_text("unrelated", encoding="utf-8")
    _load(lake, [SELL], T0 + timedelta(minutes=5))
    connect = lake.connect
    opened = []

    def track_connection(*, as_of=None):
        con = connect(as_of=as_of)
        opened.append(con)
        return con

    def fail_install(staged, destination):
        assert staged.is_file() and destination == checkpoint
        assert len(publisher.bus.on(FILING_PUBLISHED.topic)) == 1
        raise OSError("simulated checkpoint replacement failure")

    monkeypatch.setattr(lake, "connect", track_connection)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_install)
        with pytest.raises(OSError, match="simulated checkpoint replacement failure"):
            publisher.publish()
    assert checkpoint.read_bytes() == before and sibling.read_text() == "unrelated"
    assert set(checkpoint.parent.iterdir()) == {checkpoint, sibling}
    assert not publisher.bus.on(SNAPSHOT_COMMITTED.topic)
    assert len(opened) == 1
    with pytest.raises(duckdb.ConnectionException, match="closed"):
        opened[0].execute("SELECT 1")

    [first] = publisher.bus.on(FILING_PUBLISHED.topic)
    retry_bus = FakeBus()
    retry = ChangeFeedPublisher(lake, retry_bus).publish()
    [replayed] = retry_bus.on(FILING_PUBLISHED.topic)
    assert first["headers"]["ce_id"] == replayed["headers"]["ce_id"]
    assert first["value"] == replayed["value"]
    assert retry.filings == 1 and publisher.load_checkpoint().position == retry.checkpoint
    assert len(retry_bus.on(SNAPSHOT_COMMITTED.topic)) == 1


def test_change_feed_reports_only_rows_from_the_announced_snapshot(lake, monkeypatch):
    announce = lake.version()
    connect = lake.connect
    held = False

    def commit_before_read(*, as_of=None):
        nonlocal held
        if not held:
            held = True
            _load(lake, [SELL], T0 + timedelta(minutes=5))
        return connect(as_of=as_of)

    monkeypatch.setattr(lake, "connect", commit_before_read)
    bus = FakeBus()
    publisher = ChangeFeedPublisher(lake, bus)
    first = publisher.publish(backfill=True)
    assert lake.version() != announce
    assert first.snapshot == announce and first.filings == 1
    assert len(bus.on(FILING_PUBLISHED.topic)) == 1
    assert bus.on(SNAPSHOT_COMMITTED.topic)[0]["value"]["snapshot"] == announce

    followup = publisher.publish(backfill=True)
    assert followup.snapshot == lake.version() and followup.filings == 1
    assert len(bus.on(FILING_PUBLISHED.topic)) == 2


def test_checkpoint_seed_records_the_snapshot_it_read(lake, monkeypatch):
    announce = lake.version()
    connect = lake.connect

    def commit_after_open(*, as_of=None):
        cursor = connect(as_of=as_of)
        _load(lake, [SELL], T0 + timedelta(minutes=5))
        return cursor

    monkeypatch.setattr(lake, "connect", commit_after_open)
    publisher = ChangeFeedPublisher(lake, FakeBus())
    checkpoint = publisher.start_at_end()
    assert lake.version() != announce
    assert checkpoint.snapshot == announce
    assert parse_stream_id(checkpoint.position)[0] == T0
    assert publisher.load_checkpoint() == checkpoint


def test_repeated_checkpoint_position_stops_before_read_or_delivery(lake, monkeypatch):
    bus = FakeBus()
    publisher = ChangeFeedPublisher(lake, bus)
    publisher.checkpoint_path.parent.mkdir(parents=True)
    checkpoint = b'{"position":null,"position":null,"snapshot":null,"updated_at":null}\n'
    publisher.checkpoint_path.write_bytes(checkpoint)

    def unexpected_connection(**_):
        pytest.fail("the ambiguous checkpoint was used for a lake read")

    monkeypatch.setattr(lake, "connect", unexpected_connection)
    with pytest.raises(ValueError, match="Repeated publisher checkpoint field: position"):
        publisher.publish(backfill=True)
    assert not bus.delivered and not bus.pending
    assert publisher.checkpoint_path.read_bytes() == checkpoint


@pytest.mark.parametrize("position", ["", "2026-10-02|row-1", "2026-10-02T22:00:00|row-1", "2026-10-02T22:00:00Z|"])
def test_invalid_checkpoint_position_stops_without_ack_or_rewriting(lake, position):
    bus = FakeBus()
    publisher = ChangeFeedPublisher(lake, bus)
    publisher.checkpoint_path.parent.mkdir(parents=True)
    original = json.dumps({"position": position, "snapshot": lake.version()}).encode("utf-8")
    publisher.checkpoint_path.write_bytes(original)

    with pytest.raises(ValueError, match="Invalid change-feed checkpoint position"):
        publisher.publish(backfill=True)
    assert bus.delivered == bus.pending == []
    assert publisher.checkpoint_path.read_bytes() == original

@pytest.mark.parametrize("snapshot", [123, []])
def test_bad_previous_snapshot_cannot_advance_a_checkpoint(lake, snapshot):
    bus = FakeBus()
    publisher = ChangeFeedPublisher(lake, bus)
    publisher.checkpoint_path.parent.mkdir(parents=True)
    original = json.dumps({"snapshot": snapshot, "position": None}).encode("utf-8")
    publisher.checkpoint_path.write_bytes(original)

    with pytest.raises(ValueError, match="Invalid change-feed checkpoint snapshot"):
        publisher.publish(backfill=True)
    assert bus.delivered == bus.pending == []
    assert publisher.checkpoint_path.read_bytes() == original

@pytest.mark.parametrize("position", ["", "2026-10-02T22:00:00|filing-1"])
def test_seed_refuses_an_invalid_retained_position(lake, position):
    publisher = ChangeFeedPublisher(lake, FakeBus())
    publisher.checkpoint_path.parent.mkdir(parents=True)
    before = json.dumps({"snapshot": lake.version(), "position": position}).encode("utf-8")
    publisher.checkpoint_path.write_bytes(before)

    with pytest.raises(ValueError, match="Invalid change-feed checkpoint position"):
        publisher.start_at_end()
    assert publisher.checkpoint_path.read_bytes() == before

@pytest.mark.parametrize("timestamp", [False, 12, "", "2026-12-12", "2026-12-12T08:30:00"])
def test_checkpoint_rejects_an_invalid_retained_timestamp(lake, timestamp):
    publisher = ChangeFeedPublisher(lake, FakeBus())
    publisher.checkpoint_path.parent.mkdir(parents=True)
    before = json.dumps({"updated_at": timestamp}).encode()
    publisher.checkpoint_path.write_bytes(before)
    with pytest.raises(ValueError, match="Invalid change-feed checkpoint timestamp"):
        publisher.start_at_end()
    assert publisher.checkpoint_path.read_bytes() == before


@pytest.mark.parametrize("document", [None, [], 42, {"unknown_field": None}])
def test_malformed_checkpoint_document_stops_initialization(lake, document):
    publisher = ChangeFeedPublisher(lake, FakeBus())
    publisher.checkpoint_path.parent.mkdir(parents=True)
    before = json.dumps(document).encode("utf-8")
    publisher.checkpoint_path.write_bytes(before)

    with pytest.raises(ValueError, match="Invalid change-feed checkpoint document"):
        publisher.start_at_end()
    assert publisher.checkpoint_path.read_bytes() == before
