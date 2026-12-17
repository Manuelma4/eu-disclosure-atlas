"""Shared helpers for the entity reference caches: which identifiers the lake needs, and merge-on-write."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ..lake import Lake

LEI_SQL = """
    SELECT DISTINCT issuer_lei FROM insider_transactions WHERE issuer_lei IS NOT NULL
    UNION SELECT DISTINCT issuer_lei FROM net_short_positions WHERE issuer_lei IS NOT NULL
"""
ISIN_SQL = """
    SELECT DISTINCT isin FROM insider_transactions WHERE isin IS NOT NULL
    UNION SELECT DISTINCT isin FROM net_short_positions WHERE isin IS NOT NULL
"""


def lake_identifiers(lake: Lake, sql: str) -> set[str]:
    """Identifiers (LEIs or ISINs) used by the gold views, upper-cased."""
    con = lake.connect()
    try:
        return {str(value).strip().upper() for (value,) in con.execute(sql).fetchall() if value and str(value).strip()}
    finally:
        con.close()


def read_cache(path: Path, schema: pa.Schema) -> pa.Table:
    # The cache is one atomically replaced file. A directory is not a cache dataset.
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return schema.empty_table()
    with stream:
        return pq.read_table(stream, schema=schema)


def cached_keys(path: Path, schema: pa.Schema, key: str) -> set[str]:
    return set(read_cache(path, schema).column(key).to_pylist())


def merge_write(path: Path, schema: pa.Schema, key: str, records: Iterable[dict[str, Any]]) -> int:
    """Replace the cached rows of every key in ``records`` and keep the others; returns the total row count.

    Empty updates leave an existing cache intact. Writes go through a temporary file.
    """
    new = pa.Table.from_pylist(list(records), schema=schema)
    existing = path.is_file()
    old = read_cache(path, schema)
    if not len(new) and existing:
        return len(old)
    if len(new):
        old = old.filter(pc.invert(pc.is_in(old.column(key), value_set=new.column(key).unique())))
    table = pa.concat_tables([old, new]).sort_by([(key, "ascending")])
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix=".reference-cache-") as temporary:
        staged = Path(temporary) / path.name
        pq.write_table(table, staged, compression="zstd")
        staged.replace(path)
    return len(table)
