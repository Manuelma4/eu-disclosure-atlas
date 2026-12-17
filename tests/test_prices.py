from datetime import UTC, date, datetime, timedelta

import duckdb
import pytest
from conftest import EXAMPLE_ISIN, EXAMPLE_LEI
from fastapi.testclient import TestClient
from test_api import lake  # noqa: F401  (shared fixture: synthetic Swedish filings)

from disclosure_atlas.api import create_app
from disclosure_atlas.reference.prices import (
    Bar,
    Listing,
    NoPrices,
    PriceStore,
    SyntheticProvider,
    pick_listing,
    provider_from_env,
)


class CountingProvider(SyntheticProvider):
    name = "counting"

    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def resolve(self, isin: str) -> Listing | None:
        self.calls += 1
        if self.fail:
            raise ConnectionError("provider down")
        return super().resolve(isin)


def test_pick_listing_prefers_the_home_market():
    quotes = [
        {"symbol": "EXR.F", "quoteType": "EQUITY", "exchange": "FRA"},
        {"symbol": "EXR-B.ST", "quoteType": "EQUITY", "exchange": "STO"},
        {"symbol": "EXR-B.ST", "quoteType": "OPTION"},
    ]
    assert pick_listing("SE0000000001", quotes) == Listing("EXR-B.ST", None, "STO")
    assert pick_listing("NL0000000001", quotes).ticker == "EXR.F"
    assert pick_listing("SE0000000001", [{"symbol": "X", "quoteType": "ETF"}]) is None


def test_synthetic_prices_are_deterministic_business_days():
    provider = SyntheticProvider()
    listing = provider.resolve(EXAMPLE_ISIN)
    assert listing.currency == "SEK"
    _, first = provider.history(listing, date(2026, 1, 1), date(2026, 3, 31))
    _, again = provider.history(listing, date(2026, 1, 1), date(2026, 3, 31))
    assert first == again and len(first) > 55
    assert all(b.date.weekday() < 5 and b.low <= b.close <= b.high for b in first)


def test_store_caches_under_the_lake_reference_area(tmp_path):
    from disclosure_atlas.lake import Lake

    provider = CountingProvider()
    store = PriceStore(Lake(tmp_path), provider)
    start = date.today() - timedelta(days=60)
    history = store.get(EXAMPLE_ISIN.lower(), start)
    assert history.listing.ticker.startswith("SYN-") and history.bars
    assert all(b.date >= start for b in history.bars)
    assert store.path(EXAMPLE_ISIN) == tmp_path / "reference" / "prices" / "counting" / f"{EXAMPLE_ISIN}.parquet"
    assert store.path(EXAMPLE_ISIN).exists()
    store.get(EXAMPLE_ISIN, start)
    assert provider.calls == 1  # second read served from the cache

    # A fresh store reads the cached file; when it is stale and the provider fails, stale data is served.
    failing = CountingProvider(fail=True)
    stale = PriceStore(Lake(tmp_path), failing, max_age=timedelta(0))
    stale.folder = store.folder
    assert stale.get(EXAMPLE_ISIN, start).bars == history.bars
    with pytest.raises(ConnectionError):
        stale.get("SE0000000002", start)


def test_provider_from_env(monkeypatch):
    monkeypatch.setenv("ATLAS_PRICE_PROVIDER", "synthetic")
    assert isinstance(provider_from_env(), SyntheticProvider)
    monkeypatch.setenv("ATLAS_PRICE_PROVIDER", "none")
    assert isinstance(provider_from_env(), NoPrices)


@pytest.fixture
def client(lake):  # noqa: F811
    store = PriceStore(lake, SyntheticProvider())
    return TestClient(create_app(str(lake.root), price_store=store))


def test_issuer_prices_endpoint(client):
    body = client.get(f"/v1/issuers/{EXAMPLE_LEI.lower()}/prices", params={"days": 90}).json()
    assert body["isin"] == EXAMPLE_ISIN and body["provider"] == "synthetic" and body["currency"] == "SEK"
    assert body["bars"] and body["bars"][0]["date"] >= (date.today() - timedelta(days=90)).isoformat()
    assert [(d["buys"], d["sells"]) for d in body["insider"]] == [(1, 1)]
    assert body["insider"][0]["buy_eur"] == pytest.approx(16912.5)
    missing = client.get("/v1/issuers/549300XXXXXXXXXXXX00/prices")
    assert missing.status_code == 404 and missing.json()["status"] == 404
    assert client.get(f"/v1/issuers/{EXAMPLE_LEI}/prices", params={"days": 5}).status_code == 422


def test_issuer_price_provider_failure_without_cache_returns_bad_gateway(lake):
    store = PriceStore(lake, CountingProvider(fail=True))
    client = TestClient(create_app(str(lake.root), price_store=store))

    response = client.get(f"/v1/issuers/{EXAMPLE_LEI}/prices")

    assert response.status_code == 502
    assert response.json()["detail"] == "The price provider is not reachable"
    assert not store.path(EXAMPLE_ISIN).exists()


def test_prices_without_provider_return_empty_bars(lake):  # noqa: F811
    client = TestClient(create_app(str(lake.root), price_store=PriceStore(lake, NoPrices())))
    body = client.get(f"/v1/issuers/{EXAMPLE_LEI}/prices").json()
    assert body["bars"] == [] and body["ticker"] is None and body["provider"] == "none"


def test_parquet_export_supports_range_requests(client, lake, tmp_path):  # noqa: F811
    listing = {f["dataset"]: f for f in client.get("/v1/exports").json()}
    assert listing["insider_transactions"]["rows"] == 3 and listing["net_short_positions"]["rows"] == 0
    full = client.get("/v1/exports/insider_transactions.parquet")
    assert full.status_code == 200 and full.headers["content-type"] == "application/vnd.apache.parquet"
    assert full.headers["accept-ranges"] == "bytes" and full.content[:4] == b"PAR1"
    tail = client.get("/v1/exports/insider_transactions.parquet", headers={"Range": "bytes=-8"})
    assert tail.status_code == 206 and tail.content == full.content[-8:]
    assert client.head("/v1/exports/insider_transactions.parquet").status_code == 200
    assert client.get("/v1/exports/secret.parquet").status_code == 422

    path = tmp_path / "gold.parquet"
    path.write_bytes(full.content)
    rows = duckdb.sql(f"SELECT count(*), max(amount_eur) FROM '{path}'").fetchone()
    assert rows[0] == 3 and rows[1] == pytest.approx(16912.5)
    assert len(list((lake.root / "exports").iterdir())) == 1


def test_bar_shape_matches_api_model():
    from disclosure_atlas.api.prices import PriceBar

    bar = Bar(date=datetime.now(UTC).date(), open=1.0, high=2.0, low=0.5, close=1.5, volume=None)
    assert PriceBar(**bar.__dict__).close == 1.5


@pytest.mark.network
def test_yfinance_resolves_a_swedish_isin(tmp_path):
    from disclosure_atlas.lake import Lake
    from disclosure_atlas.reference.prices import YFinanceProvider

    store = PriceStore(Lake(tmp_path), YFinanceProvider())
    history = store.get("SE0000115446", date.today() - timedelta(days=30))  # a large Stockholm-listed issuer
    assert history.listing.ticker.endswith(".ST") and history.listing.currency == "SEK"
    assert len(history.bars) > 10


def test_cache_refresh_failure_keeps_the_old_cache_and_foreign_staging(tmp_path, monkeypatch):
    from pathlib import Path

    from disclosure_atlas.lake import Lake
    from disclosure_atlas.reference import prices

    store = PriceStore(Lake(tmp_path), CountingProvider(), max_age=timedelta(seconds=-1))
    start = date.today() - timedelta(days=14)
    original = store.get(EXAMPLE_ISIN, start)
    target = store.path(EXAMPLE_ISIN)
    before = target.read_bytes()
    foreign = target.with_suffix('.tmp')
    foreign.write_bytes(b'other writer staging')

    def interrupt(table, path, **options):
        Path(path).write_bytes(b'partial parquet')
        raise OSError('injected write failure')

    with monkeypatch.context() as patch:
        patch.setattr(prices.pq, 'write_table', interrupt)
        assert store.get(EXAMPLE_ISIN, start) == original
    assert target.read_bytes() == before
    assert foreign.read_bytes() == b'other writer staging'
    assert set(target.parent.iterdir()) == {target, foreign}
    assert store.get(EXAMPLE_ISIN, start).bars == original.bars


def test_price_override_rejects_an_invalid_isin_before_store_access(lake, monkeypatch):  # noqa: F811
    store = PriceStore(lake, SyntheticProvider())
    original_get = store.get
    calls = []

    def record(isin, *args):
        calls.append(isin)
        return original_get(isin, *args)

    monkeypatch.setattr(store, 'get', record)
    client = TestClient(create_app(str(lake.root), price_store=store))
    route = f'/v1/issuers/{EXAMPLE_LEI}/prices'
    for value in ('UNKNOWN', ''):
        response = client.get(route, params={'isin': value, 'days': 90})
        assert response.status_code == 422
    assert calls == []
    response = client.get(route, params={'isin': EXAMPLE_ISIN.lower(), 'days': 90})
    assert response.status_code == 200 and response.json()['isin'] == EXAMPLE_ISIN
    assert calls == [EXAMPLE_ISIN]


def test_price_cache_refuses_non_isin_keys_before_provider_access(tmp_path):
    from disclosure_atlas.lake import Lake

    provider = CountingProvider()
    store = PriceStore(Lake(tmp_path), provider)
    with pytest.raises(ValueError, match='Invalid price cache ISIN'):
        store.get('UNKNOWN', date(2026, 12, 1))
    with pytest.raises(ValueError, match='Invalid price cache ISIN'):
        store.path('UNKNOWN')
    assert provider.calls == 0
    assert not store.folder.exists()


def test_yfinance_discards_missing_closes_and_caches_finite_fields(lake, monkeypatch):  # noqa: F811
    import sys
    from types import SimpleNamespace

    from disclosure_atlas.reference.prices import YFinanceProvider

    today = datetime.combine(date.today(), datetime.min.time())
    rows = [
        (today - timedelta(days=3), {"Close": float("inf")}),
        (today - timedelta(days=2), {"Close": None}),
        (today - timedelta(days=1), {"Open": float("-inf"), "High": 11.0, "Low": 8.0,
                                      "Close": 10.0, "Volume": float("nan")}),
    ]
    ticker = SimpleNamespace(history=lambda **kwargs: SimpleNamespace(iterrows=lambda: iter(rows)),
                             history_metadata={"currency": "SEK"})
    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(Ticker=lambda symbol: ticker))
    provider = YFinanceProvider()
    monkeypatch.setattr(provider, "_polite", lambda: None)
    monkeypatch.setattr(provider, "resolve", lambda isin: Listing("FIXTURE.ST", None))
    store = PriceStore(lake, provider)
    expected = Bar(date=(today - timedelta(days=1)).date(), open=None, high=11.0, low=8.0, close=10.0, volume=None)

    loaded = store.get(EXAMPLE_ISIN, date.today() - timedelta(days=7))
    assert loaded.bars == [expected]
    assert PriceStore(lake, provider).get(EXAMPLE_ISIN, date.today() - timedelta(days=7)).bars == [expected]
    client = TestClient(create_app(str(lake.root), price_store=store))
    response = client.get(f"/v1/issuers/{EXAMPLE_LEI}/prices")
    assert response.status_code == 200
    assert response.json()["bars"] == [{**expected.__dict__, "date": expected.date.isoformat()}]


def test_corrupt_price_cache_is_replaced_only_after_successful_refresh(tmp_path):
    from disclosure_atlas.lake import Lake

    provider = CountingProvider(fail=True)
    store = PriceStore(Lake(tmp_path), provider)
    path = store.path(EXAMPLE_ISIN)
    path.parent.mkdir(parents=True)
    damaged = b"incomplete Parquet fixture"
    path.write_bytes(damaged)
    start = date.today() - timedelta(days=30)

    with pytest.raises(ConnectionError, match="provider down"):
        store.get(EXAMPLE_ISIN, start)
    assert path.read_bytes() == damaged

    provider.fail = False
    result = store.get(EXAMPLE_ISIN, start)
    assert result.bars
    assert path.read_bytes().startswith(b"PAR1")
    assert store.get(EXAMPLE_ISIN, start).bars == result.bars
    assert provider.calls == 2


@pytest.mark.parametrize("timestamp", [b"2026-09-01T10:00:00", b"unreadable-time", b"\xff"])
def test_cache_with_an_unknown_fetch_time_still_supplies_stale_bars(tmp_path, timestamp):
    import pyarrow.parquet as pq

    from disclosure_atlas.lake import Lake

    provider = CountingProvider()
    store = PriceStore(Lake(tmp_path), provider)
    start = date.today() - timedelta(days=30)
    before = store.get(EXAMPLE_ISIN, start)
    assert before.bars
    path = store.path(EXAMPLE_ISIN)
    table = pq.read_table(path)
    metadata = dict(table.schema.metadata)
    metadata[b"atlas.fetched_at"] = timestamp
    metadata[b"foreign.binary"] = b"\xff"
    pq.write_table(table.replace_schema_metadata(metadata), path)
    stale_bytes = path.read_bytes()

    provider.fail = True
    stale = store.get(EXAMPLE_ISIN, start)
    assert stale.bars == before.bars and stale.fetched_at is None
    assert path.read_bytes() == stale_bytes

    provider.fail = False
    refreshed = store.get(EXAMPLE_ISIN, start)
    assert refreshed.bars == before.bars and refreshed.fetched_at is not None
    assert refreshed.fetched_at.utcoffset() == timedelta(0)
    assert provider.calls == 3


def test_price_cache_ignores_unrelated_binary_parquet_metadata(tmp_path):
    import pyarrow.parquet as pq

    from disclosure_atlas.lake import Lake

    provider = CountingProvider()
    store = PriceStore(Lake(tmp_path), provider)
    start = date.today() - timedelta(days=30)
    original = store.get(EXAMPLE_ISIN, start)
    path = store.path(EXAMPLE_ISIN)
    table = pq.read_table(path)
    metadata = dict(table.schema.metadata)
    metadata[b"foreign.\xff"] = b"\x00\xff"
    metadata[b"atlas.unused"] = b"\xff"
    pq.write_table(table.replace_schema_metadata(metadata), path)
    stored = path.read_bytes()

    restored = store.get(EXAMPLE_ISIN, start)

    assert restored == original
    assert path.read_bytes() == stored
    assert provider.calls == 1


@pytest.mark.parametrize(("dataset", "sort_fields"), [
    ("insider_transactions", "published_at TIMESTAMP, issuer_lei VARCHAR"),
    ("net_short_positions", "position_date DATE"),
])
def test_parquet_export_orders_tied_rows_by_record_id(tmp_path, dataset, sort_fields):
    from contextlib import contextmanager
    from types import SimpleNamespace

    import pyarrow.parquet as pq
    from fastapi import FastAPI

    from disclosure_atlas.api.exports import exports_router
    from disclosure_atlas.api.readmodel import Snapshot

    def export(request_order, folder):
        @contextmanager
        def snapshot():
            with duckdb.connect() as connection:
                connection.execute(f"CREATE TABLE {dataset}(record_id VARCHAR, {sort_fields})")
                connection.executemany(f"INSERT INTO {dataset} (record_id) VALUES (?)",
                                       [(record_id,) for record_id in request_order])
                yield Snapshot("synthetic", connection)

        app = FastAPI()
        app.include_router(exports_router(SimpleNamespace(snapshot=snapshot), folder))
        with TestClient(app) as client:
            response = client.get(f"/v1/exports/{dataset}.parquet")
        assert response.status_code == 200
        return pq.read_table(folder / "synthetic" / f"{dataset}.parquet").column("record_id").to_pylist()

    assert export(["b", "a"], tmp_path / "reverse") == export(["a", "b"], tmp_path / "forward") == ["a", "b"]


def test_failed_parquet_export_removes_only_its_staged_file(tmp_path):
    import re
    from contextlib import contextmanager
    from pathlib import Path
    from types import SimpleNamespace

    from fastapi import FastAPI

    from disclosure_atlas.api.exports import exports_router

    root = tmp_path / "exports"
    preserved = root / "synthetic" / "other.json"
    preserved.parent.mkdir(parents=True)
    preserved.write_text("untouched", encoding="utf-8")

    attempted = []

    class PartialExport:
        version = "synthetic"

        @property
        def cursor(self):
            return self

        def one(self, _query):
            return {"n": 0}

        def execute(self, query):
            destination = Path(re.search(r" TO '([^']+)'", query)[1])
            attempted.append(destination)
            destination.write_bytes(b"partial Parquet")
            raise OSError("fixture disk error")

    @contextmanager
    def snapshot():
        yield PartialExport()

    app = FastAPI()
    app.include_router(exports_router(SimpleNamespace(snapshot=snapshot), root))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/v1/exports/insider_transactions.parquet")
    assert response.status_code == 500
    assert len(attempted) == 1 and not attempted[0].exists()
    assert list(preserved.parent.iterdir()) == [preserved]
    assert preserved.read_text(encoding="utf-8") == "untouched"
