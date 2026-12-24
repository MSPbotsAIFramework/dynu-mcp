"""dynu_get_list_instances must call the documented GET /compute/instance path."""
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

pytestmark = pytest.mark.asyncio

from dynu_mcp import api_client
from dynu_mcp.api_client import DynuClient
from dynu_mcp.tools import compute


async def test_list_instances_uses_spec_path(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/compute/instance"):
            return httpx.Response(200, json={"instances": []})
        return httpx.Response(404, json={"message": "not found"})

    monkeypatch.setattr(api_client, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    app = FastMCP("t")
    compute.register(app, lambda: DynuClient("k", "https://api.example.test/v2"))
    out = await app.call_tool("dynu_get_list_instances", {})
    text = json.dumps(out, default=str)
    assert seen == ["/v2/compute/instance"], f"requested {seen}: {text[:200]}"
