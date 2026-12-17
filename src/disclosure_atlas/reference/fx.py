"""ECB euro foreign exchange reference rates (1 EUR = rate × currency), daily since 1999.

Gold uses them with an ASOF join, so a transaction gets the latest rate published on or before its date.
"""

from __future__ import annotations

import csv
import io
import math
import zipfile
from contextlib import closing, nullcontext
from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq

from ..http import PoliteClient
from ..lake import Lake

ECB_HISTORY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
SCHEMA = pa.schema([("date", pa.date32()), ("currency", pa.string()), ("rate", pa.float64())])


def parse_ecb_csv(text: str) -> list[dict[str, object]]:
    rows = csv.reader(io.StringIO(text))
    header = next(rows, [])
    if not header or header[0].strip() != "Date":
        raise ValueError("ECB rate history is missing its date header")
    currencies = [value.strip() for value in header[1:]]
    active_currencies = [currency for currency in currencies if currency]
    if len(set(active_currencies)) != len(active_currencies):
        raise ValueError("ECB rate history contains duplicate currencies")

    records: list[dict[str, object]] = []
    dates: set[date] = set()
    for row in rows:
        if not row or not row[0].strip():
            continue
        day = date.fromisoformat(row[0].strip())
        if day in dates:
            raise ValueError(f"ECB rate history contains duplicate date {day}")
        dates.add(day)
        for currency, value in zip(currencies, row[1:], strict=False):
            value = value.strip()
            if currency and value and value != "N/A":
                rate = float(value)
                if not math.isfinite(rate) or rate <= 0:
                    raise ValueError(f"ECB rate for {currency} on {day} must be finite and positive")
                records.append({"date": day, "currency": currency, "rate": rate})
    if not records:
        raise ValueError("ECB rate history contains no usable rates")
    return records


def refresh_ecb_rates(lake: Lake, http: PoliteClient | None = None) -> int:
    """Download the full ECB history and store it as lake/reference/ecb_fx.parquet; returns row count."""
    with closing(PoliteClient()) if http is None else nullcontext(http) as client:
        response = client.get(ECB_HISTORY_URL)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        members = [entry for entry in archive.infolist() if not entry.is_dir()
                   and entry.filename.lower().endswith(".csv")]
        if len(members) != 1:
            raise ValueError("ECB rates archive must contain exactly one CSV file")
        text = archive.read(members[0]).decode("utf-8")
    records = parse_ecb_csv(text)
    lake.fx_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(records, schema=SCHEMA), lake.fx_path, compression="zstd")
    return len(records)
