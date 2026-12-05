from email.utils import formatdate

import httpx
import pytest

from disclosure_atlas import http


@pytest.mark.parametrize(('value', 'delay'), [
    (formatdate(1796472007, usegmt=True), 7),
    (formatdate(1796471990, usegmt=True), 0),
    ('12', 12),
    ('invalid date', 1),
])
def test_retries_observe_the_date_or_seconds_from_the_server(monkeypatch, value, delay):
    sleeps, responses = [], [503, 200]

    def reply(request):
        status = responses.pop(0)
        return httpx.Response(status, request=request, headers={'Retry-After': value})

    monkeypatch.setattr(http.time, 'time', lambda: 1796472000)
    monkeypatch.setattr(http.time, 'sleep', sleeps.append)
    client = http.PoliteClient(min_interval=0, retries=1)
    client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(reply))
    try:
        assert client.get('https://example.test/').status_code == 200
        assert sleeps == ([delay] if delay else [])
    finally:
        client.close()
