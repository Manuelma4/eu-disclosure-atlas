from datetime import date
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pyarrow.parquet as pq
import pytest

from disclosure_atlas.reference.fx import refresh_ecb_rates

RATES = "Date,USD,\n2026-10-02,1.1712,\n"


def zipped_response(*files):
    body = BytesIO()
    with ZipFile(body, "w") as archive:
        for path, content in files:
            archive.writestr(path, content)
    return SimpleNamespace(get=lambda url: SimpleNamespace(content=body.getvalue()))


def test_ecb_archive_uses_csv_member_after_directory_and_text_entries(tmp_path):
    lake = SimpleNamespace(fx_path=tmp_path / "cache.parquet")
    http = zipped_response(("data/", ""), ("notes.txt", "Example documentation"), ("data/rates.CSV", RATES))

    assert refresh_ecb_rates(lake, http=http) == 1
    assert pq.read_table(lake.fx_path).to_pylist() == [{"date": date(2026, 10, 2), "currency": "USD", "rate": 1.1712}]


@pytest.mark.parametrize("files", [[("notes.txt", RATES)], [("first.csv", RATES), ("second.csv", RATES)]])
def test_bad_ecb_archive_layout_keeps_cached_bytes(tmp_path, files):
    lake = SimpleNamespace(fx_path=tmp_path / "cache.parquet")
    lake.fx_path.write_bytes(b"previous artifact")

    with pytest.raises(ValueError, match="exactly one CSV"):
        refresh_ecb_rates(lake, http=zipped_response(*files))

    assert lake.fx_path.read_bytes() == b"previous artifact"
