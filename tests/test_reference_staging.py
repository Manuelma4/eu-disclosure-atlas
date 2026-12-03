from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from disclosure_atlas.reference.store import merge_write


def test_reference_cache_preserves_unrelated_staging_and_prior_data_on_failed_replace(tmp_path, monkeypatch):
    schema = pa.schema([("key", pa.string()), ("value", pa.int32())])
    target = tmp_path / "cache.parquet"
    sentinel = target.with_suffix(".parquet.tmp")
    sentinel.write_bytes(b"other staging artifact")

    assert merge_write(target, schema, "key", [{"key": "x", "value": 1}]) == 1
    assert sentinel.read_bytes() == b"other staging artifact"
    previous = target.read_bytes()

    replace = Path.replace

    def fail_cache(path, destination):
        if destination == target:
            raise OSError("replacement blocked")
        return replace(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_cache)
        with pytest.raises(OSError, match="replacement blocked"):
            merge_write(target, schema, "key", [{"key": "x", "value": 2}])

    assert target.read_bytes() == previous
    assert sentinel.read_bytes() == b"other staging artifact"
    assert set(tmp_path.iterdir()) == {target, sentinel}

    assert merge_write(target, schema, "key", [{"key": "x", "value": 2}, {"key": "y", "value": 3}]) == 2
    assert pq.read_table(target).to_pylist() == [{"key": "x", "value": 2}, {"key": "y", "value": 3}]
