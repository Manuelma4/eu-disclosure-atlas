"""Message bus: a tiny producer interface, implemented by Kafka (confluent-kafka) and by a fake in tests."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any, Protocol


ENQUEUE_TIMEOUT_SECONDS = 60
DELIVERY_FAILURE_SAMPLE_SIZE = 5
DELIVERY_FAILURE_MAX_CHARS = 512


class Bus(Protocol):
    def produce(self, topic: str, key: bytes, value: bytes, headers: list[tuple[str, bytes]]) -> None: ...

    def flush(self) -> None:
        """Block until every produced message is acknowledged; raise if any delivery failed."""
        ...


class DeliveryError(RuntimeError):
    pass


@dataclass
class KafkaBus:
    """Idempotent Kafka producer: acks from all in-sync replicas, no duplicates on retries, ordered per key."""

    bootstrap: str
    client_id: str = "disclosure-atlas-publisher"
    extra: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        try:
            from confluent_kafka import Producer
        except ImportError as exc:  # pragma: no cover - depends on the optional extra
            raise RuntimeError("Kafka publishing needs the events extra: pip install -e '.[events]'") from exc
        self._failed_deliveries = 0
        self._error_sample: list[str] = []
        self._producer = Producer({
            "bootstrap.servers": self.bootstrap,
            "client.id": self.client_id,
            "enable.idempotence": True,
            "acks": "all",
            "compression.type": "zstd",
            "linger.ms": 20,
            "delivery.timeout.ms": 120_000,
            **(self.extra or {}),
        })

    def _on_delivery(self, err: Any, msg: Any) -> None:
        if err is not None:
            self._failed_deliveries += 1
            if len(self._error_sample) < DELIVERY_FAILURE_SAMPLE_SIZE:
                detail = f"{msg.topic()}: {err}"
                if len(detail) > DELIVERY_FAILURE_MAX_CHARS:
                    detail = detail[:DELIVERY_FAILURE_MAX_CHARS - 3] + "..."
                self._error_sample.append(" ".join(detail.splitlines()))

    def produce(self, topic: str, key: bytes, value: bytes, headers: list[tuple[str, bytes]]) -> None:
        deadline = monotonic() + ENQUEUE_TIMEOUT_SECONDS
        while True:
            try:
                self._producer.produce(topic, key=key, value=value, headers=headers, on_delivery=self._on_delivery)
                break
            except BufferError as error:
                remaining = deadline - monotonic()
                if remaining > 0:
                    self._producer.poll(min(0.5, remaining))
                if monotonic() >= deadline:
                    raise DeliveryError(f"Producer queue remained full for {ENQUEUE_TIMEOUT_SECONDS:g} s") from error
        self._producer.poll(0)

    def flush(self) -> None:
        remaining = self._producer.flush(60)
        problems = []
        if remaining:
            problems.append(f"{remaining} messages not acknowledged after 60 s")
        if count := self._failed_deliveries:
            deliveries = "delivery" if count == 1 else "deliveries"
            problems.append(f"{count} Kafka {deliveries} failed: " + "; ".join(self._error_sample))
            # Retain known failures through timeout until the queue drains.
            if not remaining:
                self._failed_deliveries = 0
                self._error_sample = []
        if problems:
            raise DeliveryError("; ".join(problems))
