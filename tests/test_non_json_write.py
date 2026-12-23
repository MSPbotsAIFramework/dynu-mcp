"""A 200 that is not JSON confirms nothing for a write; reads keep returning the raw text."""
import json

import httpx
import pytest

pytestmark = pytest.mark.asyncio

from dynu_mcp import api_client
from dynu_mcp.api_client import DynuClient, DynuWriteError


@pytest.fixture
def html_client(monkeypatch):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html>maintenance</html>")

    monkeypatch.setattr(api_client, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return DynuClient("k", "https://api.example.test/v2")


async def test_write_non_json_200_is_unknown(html_client):
    with pytest.raises(DynuWriteError) as ei:
        await api_client.SpecClient(html_client).request("POST", "/dns/1", json_body={})
    err = json.loads(ei.value.to_envelope())["error"]
    assert err["retryable"] is False
    assert "check the current state" in err["message"]


async def test_read_non_json_200_unchanged(html_client):
    out = await api_client.SpecClient(html_client).request("GET", "/dns")
    assert out == {"raw_response": "<html>maintenance</html>"}
