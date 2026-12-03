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
