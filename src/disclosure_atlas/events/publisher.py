"""Change-feed publisher: new gold rows -> atlas.filings.v1, each run -> atlas.snapshots.v1.

No dual writes (docs/decisions/0011): the lake is committed first, then this publisher reads the gold rows
whose stream position `(first_seen_at, record_id)` is after the stored checkpoint, publishes them, waits for
the broker's acknowledgements and only then moves the checkpoint. A crash can re-publish, never lose; the
event id is the record id, so consumers deduplicate.
"""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ..api.schemas import TX_COLUMNS
from ..lake import Lake
from ..models import Dataset
from .bus import Bus
from .contracts import FILING_PUBLISHED, SNAPSHOT_COMMITTED, FilingPublished, SnapshotCommitted, headers

PAGE_SIZE = 1_000


def stream_id(first_seen_at: datetime, record_id: str) -> str:
    """Position of a filing in the live stream: the SSE event id (same format as the Python API)."""
    return f"{first_seen_at.isoformat()}|{record_id}"


def parse_stream_id(value: str) -> tuple[datetime, str]:
    message = "Invalid change-feed checkpoint position"
    if not isinstance(value, str):
        raise ValueError(message)
    seen, sep, record = value.partition("|")
    if not sep or not record.strip():
        raise ValueError(message)
    try:
        instant = datetime.fromisoformat(seen)
    except ValueError as error:
        raise ValueError(message) from error
    if instant.utcoffset() is None:
        raise ValueError(message)
    return instant, record


def _unique_checkpoint_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Repeated publisher checkpoint field: {key}")
        fields[key] = value
    return fields


@dataclass
class Checkpoint:
    position: str | None = None  # stream id of the last published filing
    snapshot: str | None = None  # lake version read by the last run
    updated_at: str | None = None


@dataclass
class RunReport:
    filings: int
    snapshot: str
    checkpoint: str | None

    def summary(self) -> str:
        return f"published {self.filings} filings (snapshot {self.snapshot}, checkpoint {self.checkpoint})"


class ChangeFeedPublisher:
    def __init__(self, lake: Lake, bus: Bus, checkpoint_path: Path | None = None) -> None:
        self.lake = lake
        self.bus = bus
        self.checkpoint_path = checkpoint_path or lake.root / "events" / "checkpoint.json"

    # Checkpoint ---------------------------------------------------------------------------------------------
    def load_checkpoint(self) -> Checkpoint | None:
        if not self.checkpoint_path.exists():
            return None
        checkpoint = json.loads(self.checkpoint_path.read_text(encoding="utf-8"),
                                object_pairs_hook=_unique_checkpoint_fields)
        try:
            loaded = Checkpoint(**checkpoint)
        except TypeError as error:
            raise ValueError("Invalid change-feed checkpoint document") from error
        if loaded.snapshot is not None and not isinstance(loaded.snapshot, str):
            raise ValueError("Invalid change-feed checkpoint snapshot")
        if loaded.position is not None:
            parse_stream_id(loaded.position)
        if loaded.updated_at is not None:
            message = "Invalid change-feed checkpoint timestamp"
            try:
                instant = datetime.fromisoformat(loaded.updated_at)
            except (TypeError, ValueError) as error:
                raise ValueError(message) from error
            if instant.utcoffset() is None:
                raise ValueError(message)
        return loaded

    def save_checkpoint(self, checkpoint: Checkpoint) -> None:
        self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        updated_at = datetime.now(UTC).isoformat()
        payload = {**asdict(checkpoint), "updated_at": updated_at}
        with TemporaryDirectory(dir=self.checkpoint_path.parent, prefix=".checkpoint-") as directory:
            staged = Path(directory) / self.checkpoint_path.name
            staged.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            staged.replace(self.checkpoint_path)
        checkpoint.updated_at = updated_at

    def start_at_end(self, *, snapshot: str | None = None) -> Checkpoint:
        """Initialise a missing checkpoint at the newest gold row, so history is not re-published.
        Use `backfill=True` on `publish` to replay everything instead."""
        if (existing := self.load_checkpoint()) is not None:
            return existing
        if snapshot is None:
            snapshot = self.lake.version()
        with closing(self.lake.connect(as_of=snapshot)) as con:
            row = con.execute(
                "SELECT first_seen_at, record_id FROM insider_transactions "
                "ORDER BY first_seen_at DESC, record_id DESC LIMIT 1"
            ).fetchone()
        checkpoint = Checkpoint(position=stream_id(row[0], row[1]) if row else None, snapshot=snapshot)
        self.save_checkpoint(checkpoint)
        return checkpoint

    # Publishing ---------------------------------------------------------------------------------------------
    def _page(self, con: Any, position: str | None) -> list[dict[str, Any]]:
        where, params = "", []
        if position is not None:
            seen, record = parse_stream_id(position)
            where = "WHERE first_seen_at > ? OR (first_seen_at = ? AND record_id > ?)"
            params = [seen, seen, record]
        result = con.execute(
            f"SELECT {TX_COLUMNS} FROM insider_transactions {where} ORDER BY first_seen_at, record_id LIMIT ?",
            [*params, PAGE_SIZE],
        )
        columns = [d[0] for d in result.description]
        return [dict(zip(columns, row, strict=True)) for row in result.fetchall()]

    def publish(self, backfill: bool = False) -> RunReport:
        snapshot = self.lake.version()
        checkpoint = (self.load_checkpoint() or Checkpoint()) if backfill else self.start_at_end(snapshot=snapshot)
        previous_snapshot = checkpoint.snapshot
        total = 0
        with closing(self.lake.connect(as_of=snapshot)) as con:
            while rows := self._page(con, checkpoint.position):
                for row in rows:
                    event = FilingPublished(**row)
                    self.bus.produce(
                        FILING_PUBLISHED.topic,
                        key=(event.issuer_lei or event.id).encode(),
                        value=event.model_dump_json().encode(),
                        headers=headers(FILING_PUBLISHED, event.id, event.first_seen_at, subject=event.issuer_lei),
                    )
                self.bus.flush()  # acknowledged by the broker before the checkpoint moves
                checkpoint.position = stream_id(rows[-1]["first_seen_at"], rows[-1]["id"])
                self.save_checkpoint(checkpoint)
                total += len(rows)

        committed = SnapshotCommitted(
            dataset=Dataset.INSIDER_TRANSACTIONS.value,
            snapshot=snapshot,
            previous_snapshot=previous_snapshot,
            committed_at=datetime.now(UTC),
            filings_published=total,
            checkpoint=checkpoint.position,
        )
        self.bus.produce(
            SNAPSHOT_COMMITTED.topic,
            key=committed.dataset.encode(),
            value=committed.model_dump_json().encode(),
            headers=headers(SNAPSHOT_COMMITTED, f"{committed.dataset}:{snapshot}:{committed.committed_at.timestamp()}",
                            committed.committed_at, subject=committed.dataset),
        )
        self.bus.flush()
        checkpoint.snapshot = snapshot
        self.save_checkpoint(checkpoint)
        return RunReport(filings=total, snapshot=snapshot, checkpoint=checkpoint.position)


def from_env(lake: Lake, environ: dict[str, str]) -> ChangeFeedPublisher | None:
    """Publisher configured by ATLAS_KAFKA_BOOTSTRAP (and optional ATLAS_SCHEMA_REGISTRY_URL), or None."""
    bootstrap = environ.get("ATLAS_KAFKA_BOOTSTRAP")
    if not bootstrap:
        return None
    from .bus import KafkaBus

    if registry_url := environ.get("ATLAS_SCHEMA_REGISTRY_URL"):
        from .registry import SchemaRegistry

        with closing(SchemaRegistry(registry_url)) as registry:
            registry.register_all()
    return ChangeFeedPublisher(lake, KafkaBus(bootstrap))
