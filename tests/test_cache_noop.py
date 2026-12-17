import pyarrow as pa
import pyarrow.parquet as pq

from disclosure_atlas.reference.store import merge_write


def test_empty_cache_merge_leaves_existing_file_unmodified(tmp_path, monkeypatch):
    schema = pa.schema([("key", pa.string()), ("value", pa.int32())])
    target = tmp_path / "cache.parquet"
    assert merge_write(target, schema, "key", [{"key": "x", "value": 1}]) == 1
    original = target.read_bytes()
    write = pq.write_table

    def unexpected_write(*args, **kwargs):
        raise AssertionError("an empty merge rewrote the populated cache")

    with monkeypatch.context() as patch:
        patch.setattr(pq, "write_table", unexpected_write)
        assert merge_write(target, schema, "key", []) == 1

    assert target.read_bytes() == original
    assert pq.write_table is write
    fresh = tmp_path / "empty.parquet"
    assert merge_write(fresh, schema, "key", []) == 0
    assert pq.read_table(fresh).to_pylist() == []
