"""T-725 review: withheld keys, paging, write-once and outcome wording, classes, descriptions."""
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from dynu_mcp.api_client import DynuClient
from dynu_mcp.tools import generated as G
from dynu_mcp.tools import generated_ops as GO
from dynu_mcp.tools import paging
from test_generated import FACTORY, BY, _text, _args, respx

P = re.compile(GO.DROP_PATTERN, re.IGNORECASE)
APP = FastMCP("t")
G.register(APP, FACTORY, check_grant=lambda n: True, guard=paging.guard, shape=paging.shape,
           served=("read", "restricted_read", "write", "high_risk"))
LIST = "dynu_compute_instance_task_get_id"


@pytest.mark.parametrize("key", [
    "password", "ipUpdatePassword", "apiKey", "api-key", "api key", "token", "secret", "unitPrice", "revenue", "margin", "budget",
    "custom_fields", "customFields", "notes", "request_body", "requestBody", "command", "script", "connection_string", "trace",
    "webhookUrl", "external_link", "published_id", "report_access", "email", "emailAddress", "phone", "mobile", "userName",
    "user-name", "login", "hourlyRate", "recipients"])
def test_dropped_keys(key):
    assert P.search(key.lower()), key


@pytest.mark.parametrize("key", ["cost_centre", "costCentre", "exchange_rate", "tax_rate", "hostname", "name", "state", "ipv4Address",
                                 "recordType", "id", "domainName", "ttl", "nodeName"])
def test_kept_keys(key):
    assert not P.search(key.lower()), key


def test_nested_slim_and_pairs():
    out = G.slim({"a": [{"id": 1, "customFields": [{"name": "Margin", "value": "1"}], "x": {"webhookUrl": "u", "cost_centre": "c"}}]})
    assert out == {"a": [{"id": 1, "x": {"cost_centre": "c"}}]}


def test_classes_and_notes():
    assert BY["dynu_compute_instance_vncget_id"]["cls"] == "restricted_read"
    assert GO.UNTESTED is True
    for o in BY.values():
        assert o["summary"]
        if o["method"] == "DELETE":
            assert "permanent" in o["summary"].lower()


@pytest.mark.asyncio
async def test_no_confirm_param_and_untested_note():
    tools = await APP.list_tools()
    for t in tools:
        assert "confirm" not in json.dumps(t.inputSchema)
        assert "[not yet tested with a live account]" in t.description
        assert t.meta["requiresExplicitGrant"] is True


@pytest.mark.asyncio
async def test_local_paging_and_limit_cap():
    rows = [{"id": i} for i in range(120)]
    with respx.mock() as m:
        route = m.route().mock(return_value=httpx.Response(200, json={"statusCode": 200, "tasks": rows}))
        out = json.loads(_text(await APP.call_tool(LIST, {"id": 1})))
        assert len(out["tasks"]) == 50 and "offset=50" in out["next_page"]
        assert not route.calls.last.request.url.params
        out = json.loads(_text(await APP.call_tool(LIST, {"id": 1, "limit": 10, "offset": 115})))
        assert len(out["tasks"]) == 5 and "next_page" not in out
    with respx.mock(assert_all_called=False) as m:
        route = m.route().mock(return_value=httpx.Response(200, json={}))
        assert "invalid_argument" in _text(await APP.call_tool(LIST, {"id": 1, "limit": 51}))
        assert "invalid_argument" in _text(await APP.call_tool(LIST, {"id": 1, "offset": -1}))
        assert route.call_count == 0


def _post():
    return BY["dynu_dns_group_post"]


@pytest.mark.asyncio
async def test_write_429_sent_once_not_executed():
    op = _post()
    with respx.mock() as m:
        route = m.route().mock(return_value=httpx.Response(429, json={"message": "slow"}))
        out = json.loads(_text(await APP.call_tool(op["name"], _args(op))))["error"]
    assert route.call_count == 1 and out["retryable"] is True and "Not executed" in out["message"] and out["code"] == "rate_limited"


@pytest.mark.asyncio
@pytest.mark.parametrize("resp", [httpx.Response(500, json={}), httpx.Response(200, content=b""),
                                  httpx.Response(302, headers={"Location": "http://x/y"}), httpx.Response(503, text="x")])
async def test_write_unclear_outcomes(resp):
    op = _post()
    with respx.mock() as m:
        route = m.route().mock(return_value=resp)
        out = json.loads(_text(await APP.call_tool(op["name"], _args(op))))["error"]
    assert route.call_count == 1 and out["retryable"] is False and "may have already been made" in out["message"]


@pytest.mark.asyncio
async def test_write_4xx_keeps_vendor_reason_and_204_ok():
    op = _post()
    with respx.mock() as m:
        m.route().mock(return_value=httpx.Response(400, json={"exception": {"message": "Name already used"}}))
        out = json.loads(_text(await APP.call_tool(op["name"], _args(op))))["error"]
    assert out["code"] == "invalid_argument" and "Name already used" in out["message"] and out["retryable"] is False
    with respx.mock() as m:
        m.route().mock(return_value=httpx.Response(204))
        assert json.loads(_text(await APP.call_tool(op["name"], _args(op)))) == {"ok": True}


@pytest.mark.asyncio
async def test_get_typed_write_sent_once():
    op = BY["dynu_domain_lock_get_id"]
    with respx.mock() as m:
        route = m.route().mock(return_value=httpx.Response(500, json={}))
        out = json.loads(_text(await APP.call_tool(op["name"], _args(op))))["error"]
    assert route.call_count == 1 and out["retryable"] is False


@pytest.mark.asyncio
async def test_write_timeout_unclear():
    op = _post()
    orig = httpx.AsyncClient.send

    async def boom(self, request, **kw):
        raise httpx.ReadTimeout("t")

    httpx.AsyncClient.send = boom
    try:
        out = json.loads(_text(await APP.call_tool(op["name"], _args(op))))["error"]
    finally:
        httpx.AsyncClient.send = orig
    assert out["retryable"] is False and "may have already been made" in out["message"]
