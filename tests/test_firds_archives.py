import io
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest

from disclosure_atlas.reference.firds import parse_firds_zip


def archive_with(*names):
    archive_bytes = io.BytesIO()
    with ZipFile(archive_bytes, 'w') as archive:
        for number, name in enumerate(names):
            archive.writestr(name, '<Batch><RefData><FinInstrmGnlAttrbts>'
                             f'<Id>EXAMPLE{number}</Id></FinInstrmGnlAttrbts></RefData></Batch>')
    return archive_bytes.getvalue()


def test_duplicate_xml_member_names_are_rejected_before_yielding_records():
    fetched_at = datetime(2026, 12, 4, tzinfo=UTC)
    with pytest.warns(UserWarning, match='Duplicate name'):
        malformed = archive_with('batch.xml', 'batch.xml')
    with pytest.raises(ValueError, match='Duplicate FIRDS XML member: batch.xml'):
        next(parse_firds_zip(malformed, None, fetched_at))
    assert [row['isin'] for row in parse_firds_zip(archive_with('first.xml', 'second.XML'), None, fetched_at)] == [
        'EXAMPLE0', 'EXAMPLE1',
    ]
