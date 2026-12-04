import pytest

from disclosure_atlas.cli import main
from disclosure_atlas.events.contracts import EVENT_TYPES


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_contract_regeneration_checks_all_targets_before_replacing_any(tmp_path, capsys, kind):
    first, second = [tmp_path / f"{event.name}.json" for event in EVENT_TYPES]
    first.write_text("previous contract\n", encoding="utf-8")
    reference = tmp_path / "outside.json"
    reference.write_text("separate artifact\n", encoding="utf-8")
    if kind == "directory":
        second.mkdir()
    else:
        second.symlink_to(reference)

    assert main(["contracts", "--out", str(tmp_path)]) == 2

    assert second.name in capsys.readouterr().err
    assert first.read_text(encoding="utf-8") == "previous contract\n"
    assert reference.read_text(encoding="utf-8") == "separate artifact\n"


def test_contracts_still_replace_existing_regular_files(tmp_path):
    for event in EVENT_TYPES:
        (tmp_path / f"{event.name}.json").write_text("{}\n", encoding="utf-8")
    assert main(["contracts", "--out", str(tmp_path)]) == 0
    assert main(["contracts", "--out", str(tmp_path), "--check"]) == 0


@pytest.mark.parametrize("existing", [False, True])
def test_contract_regeneration_restores_first_target_if_second_replace_fails(tmp_path, monkeypatch, capsys, existing):
    first, second = [tmp_path / f"{event.name}.json" for event in EVENT_TYPES]
    if existing:
        first.write_bytes(b"first previous generation\n")
    second.write_bytes(b"second previous generation\n")
    replace = type(first).replace

    def fail_second(stage, path):
        if path == second:
            raise OSError("second replacement blocked")
        return replace(stage, path)

    monkeypatch.setattr(type(first), "replace", fail_second)
    assert main(["contracts", "--out", str(tmp_path)]) == 2

    output = capsys.readouterr()
    assert output.out == ""
    assert "second replacement blocked" in output.err
    if existing:
        assert first.read_bytes() == b"first previous generation\n"
    else:
        assert not first.exists()
    assert second.read_bytes() == b"second previous generation\n"
    assert not list(tmp_path.glob(".contracts-*"))


def test_failed_restore_retains_the_original_contract_for_manual_recovery(tmp_path, monkeypatch, capsys):
    first, second = [tmp_path / f'{event.name}.json' for event in EVENT_TYPES]
    first.write_bytes(b'original first schema\n')
    second.write_bytes(b'original second schema\n')
    replace = type(first).replace

    def fail_install_and_restore(source, target):
        if target == second or (target == first and source.parent.name == 'originals'):
            raise OSError('injected I/O error')
        return replace(source, target)

    monkeypatch.setattr(type(first), 'replace', fail_install_and_restore)
    assert main(['contracts', '--out', str(tmp_path)]) == 2
    output = capsys.readouterr()
    backups = list(tmp_path.glob(f'.contracts-*/originals/{first.name}'))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b'original first schema\n'
    assert output.out == ''
    assert str(backups[0].parent.parent) in output.err
    assert second.read_bytes() == b'original second schema\n'
