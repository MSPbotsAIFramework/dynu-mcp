"""SpecClient retry policy: state-changing calls retry only on 429; GET keeps the existing retry set."""
import httpx
import pytest

from dynu_mcp import api_client
from dynu_mcp.api_client import DynuClient, DynuError, SpecClient


@pytest.fixture
def calls(monkeypatch):
    class Seen(list):
        plan: dict

    seen = Seen()
    plan = {"statuses": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        st = plan["statuses"].pop(0) if plan["statuses"] else 200
        return httpx.Response(st, json={"ok": st == 200})

    monkeypatch.setattr(api_client, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", _fast)
    seen.plan = plan
    return seen


def _client():
    return SpecClient(DynuClient("k", "https://api.dynu.com/v2"))


@pytest.mark.asyncio
async def test_write_not_retried_on_500(calls):
    calls.plan["statuses"] = [500, 200]
    with pytest.raises(DynuError):
        await _client().request("POST", "/dns", json_body={"a": 1})
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_write_not_retried_on_429(calls):
    calls.plan["statuses"] = [429, 200]
    with pytest.raises(DynuError) as e:
        await _client().request("POST", "/dns", json_body={"a": 1})
    assert len(calls) == 1 and e.value.retryable is True


@pytest.mark.asyncio
async def test_get_typed_state_change_not_retried_on_500(calls):
    calls.plan["statuses"] = [503, 200]
    with pytest.raises(DynuError):
        await _client().request("GET", "/monitor/1/pause", side_effect=True)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_plain_get_retries_5xx_and_sends_spec_header(calls):
    calls.plan["statuses"] = [503, 200]
    assert await _client().request("GET", "/dns", headers={"X-Test": "1", "API-Key": "evil"}) == {"ok": True}
    assert len(calls) == 2
    assert calls[-1].headers["X-Test"] == "1" and calls[-1].headers["API-Key"] == "k"
    assert str(calls[-1].url) == "https://api.dynu.com/v2/dns"
