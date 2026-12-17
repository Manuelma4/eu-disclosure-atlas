from datetime import UTC, date, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import fi_doc, fi_row

from disclosure_atlas.connectors.base import ParseContext
from disclosure_atlas.connectors.se_fi_pdmr import SwedenFIPDMR
from disclosure_atlas.lake import Lake
from disclosure_atlas.models import Dataset
from disclosure_atlas.reference.fx import SCHEMA, parse_ecb_csv

ECB_SAMPLE = """Date,USD,JPY,SEK,CYP,
2026-10-02,1.1712,172.5,11.0020,N/A,
2026-09-30,1.1650,171.0,10.9000,N/A,
"""


def test_parse_ecb_csv_skips_missing_values():
    records = parse_ecb_csv(ECB_SAMPLE)
    assert {"date": date(2026, 10, 2), "currency": "SEK", "rate": 11.002} in records
    assert not [r for r in records if r["currency"] == "CYP"]
    assert len(records) == 6


def test_gold_amount_eur_uses_latest_rate_on_or_before_trade(tmp_path):
    lake = Lake(tmp_path)
    lake.fx_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(parse_ecb_csv(ECB_SAMPLE), schema=SCHEMA), lake.fx_path)
    rows = [
        fi_row(**{"Transaction date": "01/10/2026 00:00:00"}),  # weekend-style gap: uses 2026-09-30 rate
        fi_row(**{"Transaction date": "02/10/2026 00:00:00", "Volume": "100.0", "Price": "11.002"}),
        fi_row(**{"Transaction date": "02/10/2026 00:00:00", "Volume": "100.0", "Price": "1.0", "Currency": "EUR"}),
    ]
    doc = fi_doc(rows, fetched_at=datetime(2026, 10, 3, tzinfo=UTC))
    records = list(SwedenFIPDMR(http=object()).parse(doc, ParseContext(pseudonym_key=b"k")))
    lake.write_silver(Dataset.INSIDER_TRANSACTIONS, "se_fi_pdmr", records)
    amounts = dict(lake.connect().execute(
        "SELECT volume, amount_eur FROM insider_transactions WHERE currency = 'SEK'").fetchall())
    assert amounts[2750.0] == pytest.approx(2750 * 61.5 / 10.9)
    assert amounts[100.0] == pytest.approx(100.0)
    eur = lake.connect().execute("SELECT amount_eur FROM insider_transactions WHERE currency = 'EUR'").fetchone()[0]
    assert eur == pytest.approx(100.0)


@pytest.mark.parametrize("csv_text", [
    "",
    "Date,USD,\n2026-10-02,N/A,\n",
    "Date,USD,\n2026-10-02,0,\n",
    "Date,USD,\n2026-10-02,-1,\n",
    "Date,USD,\n2026-10-02,NaN,\n",
    "Date,USD,USD,\n2026-10-02,1.1,1.2,\n",
    "Date,USD,\n2026-10-02,1.1,\n2026-10-02,1.2,\n",
])
def test_refresh_preserves_cached_rates_for_invalid_input(tmp_path, csv_text):
    from io import BytesIO
    from types import SimpleNamespace
    from zipfile import ZipFile

    from disclosure_atlas.reference.fx import refresh_ecb_rates

    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("rates.csv", csv_text)
    response = SimpleNamespace(content=data.getvalue())
    cache = tmp_path / "ecb_fx.parquet"
    cache.write_bytes(b"previous artifact")

    with pytest.raises(ValueError, match="ECB rate"):
        refresh_ecb_rates(SimpleNamespace(fx_path=cache), http=SimpleNamespace(get=lambda url: response))

    assert cache.read_bytes() == b"previous artifact"


@pytest.mark.parametrize("borrowed", [False, True])
def test_ecb_closes_only_the_client_created_by_the_refresh(tmp_path, monkeypatch, borrowed):
    import io
    import zipfile
    from types import SimpleNamespace

    from disclosure_atlas.reference import fx

    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr("rates.csv", ECB_SAMPLE)
    closed = []
    http = SimpleNamespace(get=lambda url: SimpleNamespace(content=body.getvalue()),
                           close=lambda: closed.append(True))
    monkeypatch.setattr(fx, "PoliteClient", lambda: http)

    assert fx.refresh_ecb_rates(Lake(tmp_path), http=http if borrowed else None) == 6
    assert closed == ([] if borrowed else [True])
