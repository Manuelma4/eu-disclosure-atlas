import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import EXAMPLE_LEI, fi_doc, fi_row, make_lei
from fastapi.testclient import TestClient

from disclosure_atlas.api import create_app
from disclosure_atlas.api.readmodel import Snapshot
from disclosure_atlas.connectors.base import ParseContext
from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR
from disclosure_atlas.lake import Lake, UnknownSnapshot
from disclosure_atlas.models import Dataset
from disclosure_atlas.reference.fx import SCHEMA

STOCKHOLM = ZoneInfo("Europe/Stockholm")


def _published(hours_ago: float) -> str:
    return (datetime.now(STOCKHOLM) - timedelta(hours=hours_ago)).strftime("%d/%m/%Y %H:%M:%S")


def _load(lake: Lake, rows, fetched_at: datetime | None = None) -> None:
    connector = SwedenFIPDMR(http=object())
    doc = fi_doc(rows, fetched_at=fetched_at or datetime.now(UTC))
    lake.write_bronze(doc)
    records = list(connector.parse(doc, ParseContext(pseudonym_key=lake.pseudonym_key())))
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, records)


@pytest.fixture
def lake(tmp_path):
    lake = Lake(tmp_path / "lake")
    today = date.today()
    pq.write_table(
        pa.Table.from_pylist([{"date": today - timedelta(days=400), "currency": "SEK", "rate": 10.0}], schema=SCHEMA),
        lake.fx_path if lake.fx_path.parent.mkdir(parents=True, exist_ok=True) is None else lake.fx_path,
    )
    trade_day = (today - timedelta(days=1)).strftime("%d/%m/%Y 00:00:00")
    _load(lake, [
        fi_row(**{"Publication date": _published(1), "Transaction date": trade_day}),
        fi_row(**{"Publication date": _published(2), "Transaction date": trade_day, "Nature of transaction": "Disposal",
                  "Volume": "100.0", "Price": "50.0", "Person discharging managerial responsibilities": "Erik Example",
                  "Notifier": "Erik Example",
                  "Position": "Chief\xa0Financial\xa0Officer\xa0(CFO)"}),
        fi_row(**{"Publication date": _published(3), "Transaction date": "01/01/2026 00:00:00", "Volume": "10.0",
                  "Issuer": "Other Example AB", "LEI-code": "", "Trading venue": "Outside a trading venue"}),
    ])
    return lake


@pytest.fixture
def client(lake):
    return TestClient(create_app(str(lake.root), stream_poll_seconds=0.01))


def test_health_and_sources(client):
    health = client.get("/v1/health").json()
    assert health["status"] == "ok" and health["records"] == 3
    sources = {s["name"]: s for s in client.get("/v1/sources").json()}
    assert sources["se_fi_pdmr"]["records"] == 3 and sources["se_fi_pdmr"]["country"] == "SE"


@pytest.mark.parametrize("path", ["/v1/stats/overview", f"/v1/issuers/{EXAMPLE_LEI}"])
def test_live_model_validator_matches_the_canonical_response(client, path):
    response = client.get(path)
    assert response.status_code == 200
    encoded = json.dumps(response.json(), sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    assert f"-live-{digest}-" in response.headers["etag"]
    cached = client.get(path, headers={"If-None-Match": response.headers["etag"]})
    assert cached.status_code == 304 and not cached.content


@pytest.mark.parametrize(("path", "items"), [
    ("/v1/stats/overview", "latest"),
    (f"/v1/issuers/{EXAMPLE_LEI}", "recent"),
])
def test_live_validator_tracks_nested_unicode_at_a_fixed_snapshot(client, monkeypatch, path, items):
    read_rows = Snapshot.rows
    name = "Énergie 東京"

    def with_issuer(self, sql, params=None):
        rows = read_rows(self, sql, params)
        for row in rows:
            if row.get("issuer_lei") == EXAMPLE_LEI:
                row.update(issuer_name=name, venue=None)
        return rows

    monkeypatch.setattr(Snapshot, "rows", with_issuer)
    initial = client.get(path)
    assert initial.status_code == 200
    trade = next(t for t in initial.json()[items] if t["issuer_lei"] == EXAMPLE_LEI)
    assert trade["issuer_name"] == name and trade["venue"] is None
    assert trade["first_seen_at"].endswith("Z")
    encoded = json.dumps(initial.json(), sort_keys=True, separators=(",", ":")).encode()
    assert f"-live-{hashlib.sha256(encoded).hexdigest()}-" in initial.headers["etag"]
    headers = {"If-None-Match": initial.headers["etag"]}
    cached = client.get(path, headers=headers)
    assert cached.status_code == 304 and not cached.content

    name = "Énergie 京都"
    changed = client.get(path, headers=headers)
    assert changed.status_code == 200 and changed.headers["etag"] != initial.headers["etag"]
    assert changed.headers["x-atlas-snapshot"] == initial.headers["x-atlas-snapshot"]
    assert changed.json() == json.loads(initial.text.replace("Énergie 東京", name))


def test_overview_uses_eur_amounts_and_orders_latest(client):
    body = client.get("/v1/stats/overview").json()
    assert body["transactions"] == 3 and body["countries"] == 1
    assert body["open_market_buys_30d"] == 1 and body["open_market_sells_30d"] == 1
    assert body["buy_eur_30d"] == pytest.approx(2750 * 61.5 / 10)
    assert body["largest_buys_30d"][0]["amount_eur"] == pytest.approx(16912.5)
    published = [t["published_at"] for t in body["latest"]]
    assert published == sorted(published, reverse=True)
    assert "anna" not in str(body).casefold() and "erik" not in str(body).casefold()


def test_overview_uses_one_cutoff_when_the_clock_crosses_during_a_request(client, monkeypatch):
    path = "/v1/stats/overview"
    initial = client.get(path).json()
    buy = initial["largest_buys_30d"][0]
    expires = datetime.fromisoformat(buy["published_at"]) + timedelta(days=30)
    before = expires - timedelta(seconds=1)
    after = expires + timedelta(seconds=1)
    clock = before
    crosses_during_request = True
    read_rows = Snapshot.rows

    def rows_at_clock(self, sql, params=None):
        reference = after if crosses_during_request and "ORDER BY amount_eur" in sql else clock
        sql = sql.replace("now()", f"TIMESTAMPTZ '{reference.isoformat()}'")
        return read_rows(self, sql, params)

    monkeypatch.setattr(Snapshot, "rows", rows_at_clock)
    before_cutoff = client.get(path)
    assert before_cutoff.status_code == 200
    assert before_cutoff.json()["open_market_buys_30d"] == 1
    assert before_cutoff.json()["buy_eur_30d"] == buy["amount_eur"]
    assert before_cutoff.json()["largest_buys_30d"] == [buy]

    crosses_during_request = False
    clock = expires
    boundary = client.get(path)
    assert boundary.json() == before_cutoff.json()
    assert boundary.headers["etag"] == before_cutoff.headers["etag"]

    clock = expires + timedelta(microseconds=1)
    refreshed = client.get(path, headers={"If-None-Match": before_cutoff.headers["etag"]})
    assert refreshed.status_code == 200
    assert refreshed.headers["x-atlas-snapshot"] == before_cutoff.headers["x-atlas-snapshot"]
    assert refreshed.headers["etag"] != before_cutoff.headers["etag"]
    assert refreshed.json()["open_market_buys_30d"] == 0
    assert refreshed.json()["buy_eur_30d"] is None
    assert refreshed.json()["largest_buys_30d"] == []
    cached = client.get(path, headers={"If-None-Match": refreshed.headers["etag"]})
    assert cached.status_code == 304 and not cached.content


def test_overview_revalidates_when_only_the_aggregate_changes(tmp_path, monkeypatch):
    lake = Lake(tmp_path / "lake")
    published = datetime(2026, 1, 5, 12, tzinfo=UTC)
    lake.fx_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([
        {"date": published.date(), "currency": "SEK", "rate": 10.0},
    ], schema=SCHEMA), lake.fx_path)
    # The first purchase is too small for the top eight and too old for the latest fifteen.
    rows = [
        fi_row(**{
            "Publication date": (published + timedelta(minutes=i)).astimezone(STOCKHOLM).strftime("%d/%m/%Y %H:%M:%S"),
            "Transaction date": "05/01/2026 00:00:00",
            "Volume": str(i + 1),
            "Price": "10.00",
        })
        for i in range(16)
    ]
    _load(lake, rows, fetched_at=published + timedelta(hours=1))
    clock = published + timedelta(days=30)
    query_rows = Snapshot.rows

    def rows_at_clock(self, sql, params=None):
        return query_rows(self, sql.replace("now()", f"TIMESTAMPTZ '{clock.isoformat()}'"), params)

    monkeypatch.setattr(Snapshot, "rows", rows_at_clock)
    path = "/v1/stats/overview"
    with TestClient(create_app(str(lake.root))) as client:
        first = client.get(path)
        original = first.json()
        assert original["open_market_buys_30d"] == 16
        assert original["buy_eur_30d"] == 136
        assert len(original["largest_buys_30d"]) == 8 and len(original["latest"]) == 15
        old = {"If-None-Match": first.headers["etag"]}
        assert client.get(path, headers=old).status_code == 304

        clock += timedelta(microseconds=1)
        changed = client.get(path, headers=old)
        assert changed.status_code == 200
        assert changed.headers["x-atlas-snapshot"] == first.headers["x-atlas-snapshot"]
        assert changed.headers["etag"] != first.headers["etag"]
        assert changed.json() == {**original, "open_market_buys_30d": 15, "buy_eur_30d": 135}
        assert client.get(path).json() == changed.json()
        cached = client.get(path, headers={"If-None-Match": changed.headers["etag"]})
        assert cached.status_code == 304 and not cached.content


def test_overview_revalidates_when_only_the_annual_late_share_changes(tmp_path, monkeypatch):
    lake = Lake(tmp_path / "lake")
    published = datetime(2025, 1, 15, 12, tzinfo=UTC)
    lake.fx_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([
        {"date": date(2025, 1, 1), "currency": "SEK", "rate": 10.0},
    ], schema=SCHEMA), lake.fx_path)
    _load(lake, [
        fi_row(**{"Publication date": "15/01/2025 13:00:00", "Transaction date": "01/01/2025 00:00:00"}),
        fi_row(**{"Publication date": "16/01/2025 13:00:00", "Transaction date": "16/01/2025 00:00:00"}),
    ], fetched_at=published + timedelta(days=2))
    clock = published + timedelta(days=365)
    query_rows = Snapshot.rows

    def rows_at_clock(self, sql, params=None):
        return query_rows(self, sql.replace("now()", f"TIMESTAMPTZ '{clock.isoformat()}'"), params)

    monkeypatch.setattr(Snapshot, "rows", rows_at_clock)
    path = "/v1/stats/overview"
    with TestClient(create_app(str(lake.root))) as client:
        first = client.get(path)
        original = first.json()
        assert original["late_share_365d"] == 0.5
        assert original["by_country"][0]["late_share"] == 0.5
        old = {"If-None-Match": first.headers["etag"]}
        assert client.get(path, headers=old).status_code == 304

        clock += timedelta(microseconds=1)
        changed = client.get(path, headers=old)
        assert changed.status_code == 200
        assert changed.headers["x-atlas-snapshot"] == first.headers["x-atlas-snapshot"]
        assert changed.headers["etag"] != first.headers["etag"]
        assert changed.json() == {**original, "late_share_365d": 0.0}
        assert client.get(path).content == changed.content
        cached = client.get(path, headers={"If-None-Match": changed.headers["etag"]})
        assert cached.status_code == 304 and not cached.content


def test_transactions_filters_and_cursor_pagination(client):
    sells = client.get("/v1/insider-transactions", params={"nature": "sell"}).json()
    assert [t["role"] for t in sells["items"]] == ["cfo"]
    first = client.get("/v1/insider-transactions", params={"limit": 2}).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = client.get("/v1/insider-transactions", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    ids = {t["id"] for t in first["items"] + second["items"]}
    assert len(ids) == 3
    detail = client.get(f"/v1/insider-transactions/{second['items'][0]['id']}").json()
    assert detail["id"] == second["items"][0]["id"]


def test_tied_rows_have_stable_order_and_etags(tmp_path):
    lake = Lake(tmp_path / "lake")
    today = date.today()
    trade_day = today - timedelta(days=1)
    lake.fx_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([
        {"date": trade_day, "currency": "SEK", "rate": 10.0},
    ], schema=SCHEMA), lake.fx_path)
    other_lei = make_lei("649300EXAMPLE00001")
    publication = _published(1)
    rows = [
        fi_row(**{
            "LEI-code": EXAMPLE_LEI if index < 6 else other_lei,
            "Publication date": publication,
            "Transaction date": trade_day.strftime("%d/%m/%Y 00:00:00"),
            "Position": "Chief Financial Officer (CFO)" if index % 2 else "Chief Executive Officer (CEO)",
            "Volume": "3000" if index == 0 else "2750",
        })
        for index in range(12)
    ]
    connector = SwedenFIPDMR(http=object())
    records = list(connector.parse(fi_doc(rows), ParseContext(pseudonym_key=lake.pseudonym_key())))
    records = [
        record.model_copy(update={"record_id": f"{index:032x}", "jurisdiction": "FR" if index < 6 else "SE"})
        for index, record in enumerate(records)
    ]
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, records)

    overview = "/v1/stats/overview"
    detail = f"/v1/issuers/{EXAMPLE_LEI}"
    listing = "/v1/issuers?limit=1"
    with TestClient(create_app(str(lake.root))) as client:
        initial = {path: client.get(path) for path in (overview, detail, listing)}
    assert all(response.status_code == 200 for response in initial.values())
    expected_buys = [records[0].record_id, *(record.record_id for record in reversed(records[5:]))]
    assert [row["id"] for row in initial[overview].json()["largest_buys_30d"]] == expected_buys
    assert [row["country"] for row in initial[overview].json()["by_country"]] == ["FR", "SE"]
    assert [row["role"] for row in initial[detail].json()["roles"]] == ["ceo", "cfo"]
    assert [row["lei"] for row in initial[listing].json()] == [EXAMPLE_LEI]

    with TestClient(create_app(str(lake.root))) as client:
        for path, response in initial.items():
            again = client.get(path)
            assert again.json() == response.json()
            assert again.headers["etag"] == response.headers["etag"]
            cached = client.get(path, headers={"If-None-Match": response.headers["etag"]})
            assert cached.status_code == 304 and not cached.content


def test_issuer_name_and_country_use_the_same_latest_filing(tmp_path, monkeypatch):
    publication = _published(1)
    doc = fi_doc([
        fi_row(Issuer="Alpha AB", **{"Publication date": publication}),
        fi_row(Issuer="Beta AB", **{"Publication date": publication}),
        fi_row(Issuer="Earlier AB", **{"Publication date": _published(2)}),
        fi_row(Issuer="Undated AB", **{"Publication date": ""}),
    ])
    lake = Lake(tmp_path / "lake")
    connector = SwedenFIPDMR(http=object())
    parsed = list(connector.parse(doc, ParseContext(pseudonym_key=lake.pseudonym_key())))
    records = [
        row.model_copy(update={"record_id": f"{index:032x}", "jurisdiction": country})
        for index, (row, country) in enumerate(zip(parsed, ("SE", "FI", "FR", "DE"), strict=True))
    ]
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, connector.name, records)
    read_rows = Snapshot.rows
    previous = None
    for direction in ("ASC", "DESC"):
        def rows_in_input_order(self, sql, params=None, *, direction=direction):
            if "arg_max(issuer_name" in sql:
                sql = sql.replace(
                    "FROM insider_transactions",
                    f"FROM (SELECT * FROM insider_transactions ORDER BY record_id {direction}) filings",
                )
            return read_rows(self, sql, params)

        monkeypatch.setattr(Snapshot, "rows", rows_in_input_order)
        with TestClient(create_app(str(lake.root))) as client:
            listing = client.get("/v1/issuers", params={"limit": 1})
            detail = client.get(f"/v1/issuers/{EXAMPLE_LEI}")
            assert listing.status_code == detail.status_code == 200
            for response, issuer in ((listing, listing.json()[0]), (detail, detail.json())):
                assert (issuer["name"], issuer["country"]) == ("Beta AB", "FI")
                assert issuer["transactions"] == 4
                cached = client.get(str(response.url), headers={"If-None-Match": response.headers["etag"]})
                assert cached.status_code == 304 and not cached.content
            current = [(response.json(), response.headers["etag"]) for response in (listing, detail)]
            if previous is not None:
                assert current == previous
            previous = current


def test_pinned_transaction_pages_exclude_an_interleaved_commit(client, lake):
    route = "/v1/insider-transactions"
    filters = {"q": "robotics"}
    original = client.get(route, params=filters).json()
    original_ids = [item["id"] for item in original["items"]]
    assert len(original_ids) == 2

    first = client.get(route, params={**filters, "limit": 1})
    assert first.status_code == 200
    first_page = first.json()
    snapshot = first_page["snapshot"]
    assert first.headers["x-atlas-snapshot"] == snapshot
    assert [item["id"] for item in first_page["items"]] == original_ids[:1]
    assert first_page["next_cursor"]

    # Insert a row between the original two so an unpinned continuation
    # would encounter it after the first page's cursor.
    _load(lake, [fi_row(**{"Publication date": _published(1.5), "Volume": "1.0"})])
    latest = lake.version()
    assert latest != snapshot
    continuation = {**filters, "limit": 1, "cursor": first_page["next_cursor"]}
    newer = client.get(route, params={**continuation, "as_of": latest})
    assert newer.status_code == 200
    newer_page = newer.json()
    assert newer_page["snapshot"] == latest and newer_page["next_cursor"]
    assert len(newer_page["items"]) == 1 and newer_page["items"][0]["id"] not in original_ids

    second = client.get(route, params={**continuation, "as_of": snapshot})
    assert second.status_code == 200
    assert second.headers["x-atlas-snapshot"] == snapshot
    second_page = second.json()
    assert second_page["snapshot"] == snapshot
    assert [item["id"] for item in second_page["items"]] == original_ids[1:]
    assert second_page["next_cursor"] is None


def test_etag_round_trip_and_new_data_changes_it(client, lake):
    first = client.get("/v1/insider-transactions")
    etag = first.headers["etag"]
    assert first.headers["x-atlas-snapshot"] in etag and "s-maxage" in first.headers["cache-control"]
    assert client.get("/v1/insider-transactions", headers={"If-None-Match": etag}).status_code == 304
    _load(lake, [fi_row(**{"Publication date": _published(0.5), "Volume": "1.0"})])
    import time

    time.sleep(2.1)  # the read model re-checks the lake version every 2 seconds
    refreshed = client.get("/v1/insider-transactions", headers={"If-None-Match": etag})
    assert refreshed.status_code == 200 and refreshed.headers["etag"] != etag
    assert len(refreshed.json()["items"]) == 4


@pytest.mark.parametrize(("validators", "status"), [
    (['"unrelated,opaque"', "{strong}"], 304),
    (['"unrelated,opaque", {weak}'], 304),
    (["*"], 304),
    (["{weak}, malformed"], 200),
    (['"unrelated"'], 200),
])
def test_if_none_match_validators(client, validators, status):
    path = "/v1/insider-transactions"
    first = client.get(path)
    weak = first.headers["etag"]
    headers = [("If-None-Match", value.format(weak=weak, strong=weak.removeprefix("W/")))
               for value in validators]
    conditional = client.get(path, headers=headers)
    assert conditional.status_code == status
    if status == 304:
        assert not conditional.content
        for header in ("etag", "cache-control", "x-atlas-snapshot"):
            assert conditional.headers[header] == first.headers[header]


@pytest.mark.parametrize(("collection", "items", "key"), [
    ("insider-transactions", "items", "id"),
    ("issuers", None, "lei"),
])
def test_if_none_match_wildcard_requires_an_existing_resource(client, collection, items, key):
    path = f"/v1/{collection}"
    records = client.get(path).json()
    if items is not None:
        records = records[items]
    headers = {"If-None-Match": "*"}
    assert client.get(f"{path}/{records[0][key]}", headers=headers).status_code == 304
    assert client.get(f"{path}/does-not-exist", headers=headers).status_code == 404


def test_issuers_search_and_detail(client):
    issuers = client.get("/v1/issuers", params={"q": "robotics"}).json()
    assert [i["name"] for i in issuers] == ["Example Robotics AB (publ)"]
    lei = issuers[0]["lei"]
    detail = client.get(f"/v1/issuers/{lei.lower()}").json()
    assert detail["transactions"] == 2 and detail["distinct_buyers_90d"] == 1 and detail["distinct_sellers_90d"] == 1
    assert {r["role"] for r in detail["roles"]} == {"ceo", "cfo"}
    assert detail["monthly"][0]["buys"] == 1 and detail["monthly"][0]["sells"] == 1
    assert detail["net_open_market_eur_365d"] == pytest.approx(16912.5 - 500.0)


def test_errors_are_problem_details(client):
    missing = client.get("/v1/issuers/549300XXXXXXXXXXXX00")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")
    assert missing.json()["status"] == 404
    invalid = client.get("/v1/insider-transactions", params={"limit": 0})
    assert invalid.status_code == 422 and invalid.json()["status"] == 422
    assert client.get("/v1/insider-transactions", params={"cursor": "%%%"}).status_code == 400


def test_stream_replays_after_position(client):
    old = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with client.stream("GET", "/v1/stream", params={"since": f"{old}|"}) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        events = []
        for line in response.iter_lines():
            if line.startswith("event: "):
                events.append(line.removeprefix("event: "))
            if len(events) == 3:
                break
    assert events == ["filing", "filing", "filing"]


def test_openapi_document_describes_the_api(client):
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "EU Disclosure Atlas API"
    assert {"/v1/insider-transactions", "/v1/issuers/{lei}", "/v1/stats/overview", "/v1/stream"} <= set(spec["paths"])


def test_flow_buckets_buys_and_sells(client):
    weeks = client.get("/v1/stats/flow", params={"bucket": "week", "days": 30}).json()
    assert sum(w["buys"] for w in weeks) == 1 and sum(w["sells"] for w in weeks) == 1
    assert client.get("/v1/stats/flow", params={"bucket": "year"}).status_code == 422


def test_as_of_time_travel_on_transactions_and_issuers(client, lake):
    pinned = client.get("/v1/insider-transactions").headers["x-atlas-snapshot"]
    _load(lake, [fi_row(**{"Publication date": _published(0.5), "Volume": "1.0"})])
    old = client.get("/v1/insider-transactions", params={"as_of": pinned})
    assert old.status_code == 200 and len(old.json()["items"]) == 3 and old.json()["snapshot"] == pinned
    assert "immutable" in old.headers["cache-control"]
    lei = client.get("/v1/issuers", params={"q": "robotics", "as_of": pinned}).json()[0]["lei"]
    assert client.get(f"/v1/issuers/{lei}", params={"as_of": pinned}).json()["transactions"] == 2
    item = old.json()["items"][0]["id"]
    assert client.get(f"/v1/insider-transactions/{item}", params={"as_of": pinned}).status_code == 200
    missing = client.get("/v1/insider-transactions", params={"as_of": 10_000})
    assert missing.status_code == 404 and missing.json()["status"] == 404


def test_pinned_issuer_revalidation_checks_existence_at_the_requested_snapshot(tmp_path, monkeypatch):
    lake = Lake(tmp_path / "lake")
    filing = fi_row()
    _load(lake, [filing])
    params = {"as_of": lake.current_snapshot()}
    new_lei = make_lei("649300EXAMPLE00001")
    _load(lake, [dict(filing, Status="Revised"), fi_row(**{"LEI-code": new_lei})])
    old_path, new_path = (f"/v1/issuers/{lei.lower()}" for lei in (EXAMPLE_LEI, new_lei))
    with TestClient(create_app(str(lake.root))) as client:
        first = client.get(old_path, params=params)
        assert first.status_code == 200
        assert client.get(old_path).status_code == 404
        assert client.get(new_path).status_code == 200

        queries = []
        read_rows = Snapshot.rows

        def record_queries(self, sql, params=None):
            queries.append(" ".join(sql.split()))
            return read_rows(self, sql, params)

        monkeypatch.setattr(Snapshot, "rows", record_queries)
        tag = first.headers["etag"]
        conditions = (
            {"If-None-Match": tag},
            {"If-None-Match": tag.removeprefix("W/")},
            {"If-None-Match": "*"},
            [("If-None-Match", 'W/"another"'), ("If-None-Match", tag)],
        )
        for headers in conditions:
            queries.clear()
            response = client.get(old_path, params=params, headers=headers)
            assert response.status_code == 304 and not response.content
            for header in ("etag", "cache-control", "x-atlas-snapshot"):
                assert response.headers[header] == first.headers[header]
            assert len(queries) == 1 and "HAVING count(*) > 0" in queries[0] and "GROUP BY" not in queries[0]

        missing = client.get(new_path, params=params, headers={"If-None-Match": "*"})
        assert missing.status_code == 404
        assert missing.headers["content-type"] == "application/problem+json"
        assert all(header not in missing.headers for header in ("etag", "cache-control", "x-atlas-snapshot"))
        prefix, _, _ = tag.rpartition("-")
        url_hash = hashlib.sha1(str(missing.url).encode()).hexdigest()[:10]
        missing_tag = f'{prefix}-{url_hash}"'
        exact = client.get(new_path, params=params, headers={"If-None-Match": missing_tag})
        assert exact.status_code == 404 and exact.content == missing.content
        assert all(header not in exact.headers for header in ("etag", "cache-control", "x-atlas-snapshot"))

        def unavailable(self, snapshot_id):
            raise UnknownSnapshot(f"snapshot {snapshot_id} has no retained commit timestamp")

        monkeypatch.setattr(Lake, "snapshot_time", unavailable)
        expired = client.get(old_path, params=params, headers={"If-None-Match": first.headers["etag"]})
        assert expired.status_code == 404
        assert expired.headers["content-type"] == "application/problem+json"
        assert "etag" not in expired.headers


def test_pinned_issuer_windows_use_snapshot_time(tmp_path, monkeypatch):
    lake = Lake(tmp_path / "lake")
    now = datetime.now(STOCKHOLM)
    lake.fx_path.parent.mkdir(parents=True)
    rates = [{"date": now.date() - timedelta(days=401), "currency": "SEK", "rate": 10.0}]
    pq.write_table(pa.Table.from_pylist(rates, schema=SCHEMA), lake.fx_path)
    rows = []
    for days, volume in [(120, "75"), (400, "50")]:
        published = now - timedelta(days=days)
        rows.append(fi_row(**{
            "Publication date": published.strftime("%d/%m/%Y %H:%M:%S"),
            "Transaction date": (published - timedelta(days=1)).strftime("%d/%m/%Y %H:%M:%S"),
            "Volume": volume, "Price": "2.0", "Currency": "EUR",
        }))
    _load(lake, rows)
    pinned = lake.current_snapshot()

    def historical_time(self, snapshot_id):
        assert snapshot_id == pinned
        return now - timedelta(days=60)

    monkeypatch.setattr(Lake, "snapshot_time", historical_time)

    with TestClient(create_app(str(lake.root))) as client:
        latest = client.get("/v1/issuers").json()[0]
        lei = latest["lei"]
        assert latest["net_open_market_eur_365d"] == 150
        assert client.get(f"/v1/issuers/{lei}").json()["distinct_buyers_90d"] == 0
        params = {"as_of": pinned}
        listing = client.get("/v1/issuers", params={**params, "limit": 1})
        assert listing.json()[0]["net_open_market_eur_365d"] == 250
        detail = client.get(f"/v1/issuers/{lei}", params=params)
        assert detail.json()["net_open_market_eur_365d"] == 250
        assert detail.json()["distinct_buyers_90d"] == 1
        for response in (listing, detail):
            assert response.status_code == 200
            assert response.headers["cache-control"] == "public, no-cache"
            url = str(response.url)
            old_hash = hashlib.sha1(url.encode()).hexdigest()[:10]
            for variant in ("", "issuer-clock-", "issuer-clock-order-"):
                old_headers = {"If-None-Match": f'W/"{pinned}-{variant}{old_hash}"'}
                refreshed = client.get(url, headers=old_headers)
                assert refreshed.status_code == 200
                assert refreshed.json() == response.json()
                assert refreshed.headers["etag"] == response.headers["etag"]
            cached = client.get(url, headers={"If-None-Match": response.headers["etag"]})
            assert cached.status_code == 304 and not cached.content


@pytest.mark.parametrize(("path", "window"), [
    ("/v1/stats/overview", 30),
    ("/v1/stats/flow?days=7", 7),
    ("/v1/issuers", 365),
    (f"/v1/issuers/{EXAMPLE_LEI}", 90),
])
def test_live_etag_changes_when_a_record_leaves_its_window(tmp_path, monkeypatch, path, window):
    lake = Lake(tmp_path / "lake")
    before = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
    after = before + timedelta(seconds=2)
    transaction_day = before.date() - timedelta(days=window)
    publication = before - timedelta(days=window) + timedelta(seconds=1)
    lake.fx_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([
        {"date": transaction_day, "currency": "SEK", "rate": 10.0},
    ], schema=SCHEMA), lake.fx_path)
    _load(lake, [fi_row(**{
        "Publication date": publication.astimezone(STOCKHOLM).strftime("%d/%m/%Y %H:%M:%S"),
        "Transaction date": transaction_day.strftime("%d/%m/%Y 00:00:00"),
    })], fetched_at=before)
    clock = before
    query_rows = Snapshot.rows

    def rows_at_clock(self, sql, params=None):
        sql = sql.replace("now()", f"TIMESTAMPTZ '{clock.isoformat()}'")
        sql = sql.replace("current_date", f"DATE '{clock.date().isoformat()}'")
        return query_rows(self, sql, params)

    monkeypatch.setattr(Snapshot, "rows", rows_at_clock)

    with TestClient(create_app(str(lake.root))) as client:
        first = client.get(path)
        assert first.status_code == 200
        old_headers = {"If-None-Match": first.headers["etag"]}
        assert client.get(path, headers=old_headers).status_code == 304
        historical_params = {"as_of": first.headers["x-atlas-snapshot"]}
        historical = client.get(path, params=historical_params) if path.startswith("/v1/issuers") else None

        clock = after
        fresh = client.get(path)
        assert fresh.status_code == 200
        assert fresh.headers["x-atlas-snapshot"] == first.headers["x-atlas-snapshot"]
        assert fresh.json() != first.json()
        changed = client.get(path, headers=old_headers)
        assert changed.status_code == 200
        assert changed.json() == fresh.json()
        assert changed.headers["etag"] != first.headers["etag"]

        cached = client.get(path, headers={"If-None-Match": changed.headers["etag"]})
        assert cached.status_code == 304 and not cached.content
        for header in ("etag", "cache-control", "x-atlas-snapshot"):
            assert cached.headers[header] == changed.headers[header]
        if historical is not None:
            again = client.get(path, params=historical_params)
            assert historical.status_code == again.status_code == 200
            assert historical.json() == again.json()
            assert historical.headers["etag"] == again.headers["etag"]
            assert again.headers["cache-control"] == "public, no-cache"
            assert client.get(path, params=historical_params, headers={
                "If-None-Match": historical.headers["etag"],
            }).status_code == 304


def test_export_writes_and_serves_parquet_in_a_quoted_lake_path(tmp_path):
    lake = Lake(tmp_path / "Manuel's lake")
    _load(lake, [fi_row(**{"Publication date": _published(1)})])
    with TestClient(create_app(str(lake.root))) as client:
        index = client.get("/v1/exports")
        assert index.status_code == 200
        assert {file["rows"] for file in index.json()} == {0, 1}
        response = client.get("/v1/exports/insider_transactions.parquet", headers={"Range": "bytes=0-3"})
        assert response.status_code == 206
        assert response.content == b"PAR1"


def test_signals_keep_optional_values_json_safe_and_exclude_invalid_required_features(tmp_path):
    base = {
        "country": "SE", "isin": "SE0000000001", "issuer_name": "Example Issuer A",
        "issuer_lei": None, "nature": "buy", "publication_date": date(2026, 9, 1),
        "amount_eur": 120.0, "n_lines": 1, "is_buy": 1.0, "role_seniority": 0.0, "log_amount_eur": 2.0,
        "n_insiders": 1.0, "cluster_insiders_30d": 1.0, "filing_lag_days": 1.0,
        "log_traded_value_60d": 0.0, "momentum_20d": 0.0, "score": 0.25,
    }
    lake = Lake(tmp_path / "lake")
    ml = lake.root / "ml"
    ml.mkdir(parents=True)
    rows = [dict(base | changes, event_id=f"feature-{index}",
                 published_at=datetime(2026, 9, 1, index, tzinfo=UTC))
            for index, changes in enumerate([
                {},
                {"log_amount_eur": float("inf"), "momentum_20d": float("-inf"), "amount_eur": float("nan")},
                {"filing_lag_days": float("inf")},
                {"role_seniority": None},
            ])]
    pq.write_table(pa.Table.from_pylist(rows), ml / "signals.parquet")
    (ml / "signals.json").write_text("{}")
    with TestClient(create_app(str(lake.root))) as client:
        response = client.get("/v1/signals?limit=2")
    assert response.status_code == 200
    repaired, unchanged = response.json()["items"]
    assert [repaired["event_id"], unchanged["event_id"]] == ["feature-1", "feature-0"]
    assert repaired["amount_eur"] is None
    assert repaired["features"]["log_amount_eur"] is None
    assert repaired["features"]["momentum_20d"] is None
    assert repaired["features"]["log_traded_value_60d"] == 0.0
    assert unchanged["amount_eur"] == 120.0
    assert unchanged["features"]["log_amount_eur"] == 2.0


def test_signals_skip_invalid_scores_before_limiting_the_result(tmp_path):
    base = {
        "country": "SE", "isin": "SE0000000001", "issuer_name": "Example Issuer A",
        "issuer_lei": None, "nature": "buy", "publication_date": date(2026, 9, 1),
        "amount_eur": 120.0, "n_lines": 1, "is_buy": 1.0, "role_seniority": 0.0, "log_amount_eur": 2.0,
        "n_insiders": 1.0, "cluster_insiders_30d": 1.0, "filing_lag_days": 1.0,
        "log_traded_value_60d": None, "momentum_20d": None,
    }
    lake = Lake(tmp_path / "lake")
    ml = lake.root / "ml"
    ml.mkdir(parents=True)
    rows = [dict(base, event_id=f"fixture-{index}", score=score,
                 published_at=datetime(2026, 9, 1, index, tzinfo=UTC))
            for index, score in enumerate([0.0, 1.0, None, float("nan"), float("inf"), -0.1, 1.1])]
    pq.write_table(pa.Table.from_pylist(rows), ml / "signals.parquet")
    (ml / "signals.json").write_text("{}")
    with TestClient(create_app(str(lake.root))) as client:
        response = client.get("/v1/signals?limit=2")
        assert response.status_code == 200
        assert [(row["event_id"], row["score"]) for row in response.json()["items"]] == [
            ("fixture-1", 1.0), ("fixture-0", 0.0)
        ]
        response = client.get("/v1/signals?min_score=0.1&limit=1")
        assert [(row["event_id"], row["score"]) for row in response.json()["items"]] == [("fixture-1", 1.0)]


@pytest.mark.parametrize("damage", ["invalid JSON", "wrong metadata shape", "missing feature"])
def test_signals_report_broken_artifacts_as_unavailable(tmp_path, damage):
    lake = Lake(tmp_path / "lake")
    ml = lake.root / "ml"
    ml.mkdir(parents=True)
    fields = {
        "event_id": ["example"], "country": ["SE"], "isin": ["SE0000000001"], "issuer_name": ["Example"],
        "issuer_lei": [None], "nature": ["buy"], "publication_date": [date(2026, 9, 1)],
        "published_at": [datetime(2026, 9, 1, tzinfo=UTC)], "amount_eur": [120.0], "n_lines": [1],
        "score": [0.25], "is_buy": [1], "role_seniority": [0], "n_insiders": [1.0], "cluster_insiders_30d": [1],
        "filing_lag_days": [1.0], "log_amount_eur": [2.0], "log_traded_value_60d": [None], "momentum_20d": [0.0],
    }
    meta = {"invalid JSON": "{broken", "wrong metadata shape": "[]"}.get(damage, "{}")
    (ml / "signals.json").write_text(meta, encoding="utf-8")
    pq.write_table(pa.table(fields), ml / "signals.parquet")
    with TestClient(create_app(str(lake.root)), raise_server_exceptions=False) as client:
        valid = client.get("/v1/signals")
        if damage == "missing feature":
            assert valid.status_code == 200 and len(valid.json()["items"]) == 1
            del fields["log_amount_eur"]
            pq.write_table(pa.table(fields), ml / "signals.parquet")
        response = client.get("/v1/signals")
    assert response.status_code == 503
    assert response.json()["detail"] in ("Signal metadata is unavailable", "Signal scores are unavailable")


@pytest.mark.parametrize("typed", [True, False])
def test_signals_read_empty_scoring_output_with_filters(tmp_path, typed):
    lake = Lake(tmp_path / "lake")
    ml = lake.root / "ml"
    ml.mkdir(parents=True)
    columns = {
        "event_id": pa.string(), "country": pa.string(), "isin": pa.string(), "issuer_name": pa.string(),
        "issuer_lei": pa.string(), "nature": pa.string(), "publication_date": pa.date32(),
        "published_at": pa.timestamp("us", tz="UTC"), "amount_eur": pa.float64(), "n_lines": pa.int64(),
        "is_buy": pa.int64(), "role_seniority": pa.int64(), "log_amount_eur": pa.float64(),
        "n_insiders": pa.int64(), "cluster_insiders_30d": pa.int64(), "filing_lag_days": pa.float64(),
        "log_traded_value_60d": pa.float64(), "momentum_20d": pa.float64(),
    }
    fields = {name: pa.array([], type=kind if typed else pa.null()) for name, kind in columns.items()}
    pq.write_table(pa.table(dict(fields, score=pa.array([], type=pa.float64()))), ml / "signals.parquet")
    (ml / "signals.json").write_text('{"snapshot":7}', encoding="utf-8")
    with TestClient(create_app(str(lake.root)), raise_server_exceptions=False) as client:
        for query in ("", "?country=SE&since=2026-09-01&min_score=0.25"):
            response = client.get("/v1/signals" + query)
            assert response.status_code == 200
            assert response.json()["items"] == []
            assert response.json()["snapshot"] == "7"
