"""Both MCP protocol eras on the one /mcp endpoint.

A client picks the era itself: a session-based client (initialize handshake,
protocol revisions up to 2025-11-25) and a stateless 2026-07-28 client must both
get the same tools, the same lean/full surface and the same per-request
credentials.
"""

import base64
import contextlib
import os
import sys

import httpx2
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

import mssql_mcp.tools as tools
from mssql_mcp.db import QueryResult

MODERN = "2026-07-28"
ALL_TOOLS = {
    "execute_sql", "list_schemas", "list_tables", "schema_discovery", "describe_table",
    "get_database_info", "get_policy_info", "check_db_connection", "get_relationships",
    "sample_table", "distinct_values", "list_databases",
}


def _client(url: str, mode: str, headers: dict | None = None) -> Client:
    http = httpx2.AsyncClient(headers=headers or {})
    return Client(streamable_http_client(url, http_client=http), mode=mode)


def _modern_post(url: str, method: str, params: dict | None = None, headers: dict | None = None):
    """One raw 2026-07-28 request, as a stateless client sends it."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": meta}}
    hdrs = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": method,
        **(headers or {}),
    }
    # The target travels in Mcp-Name too, and must match the body.
    target = (params or {}).get("uri") or (params or {}).get("name")
    if target:
        hdrs["Mcp-Name"] = target
    return httpx2.post(url, json=body, headers=hdrs)


async def test_auto_client_negotiates_2026_07_28(base_url):
    async with Client(base_url) as client:
        assert client.protocol_version == MODERN


async def test_legacy_client_uses_the_handshake(base_url):
    async with _client(base_url, "legacy") as client:
        assert client.protocol_version in HANDSHAKE_PROTOCOL_VERSIONS
        assert "SQL Server" in (client.instructions or "")


@pytest.mark.parametrize("mode", ["legacy", MODERN])
@pytest.mark.parametrize("query, expected", [("", ALL_TOOLS), ("?mode=full", ALL_TOOLS), ("?mode=lean", {"execute_sql"})])
async def test_tool_surface_per_connection(base_url, mode, query, expected):
    async with _client(base_url + query, mode) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == expected


def test_modern_results_carry_cache_hints(base_url, monkeypatch):
    async def fake_schema(sql, **kwargs):
        return QueryResult(columns=["s", "t", "c", "d"], rows=[("dbo", "Users", "Id", "int")])

    monkeypatch.setattr(tools, "execute_schema_query", fake_schema)

    listed = _modern_post(base_url, "tools/list").json()["result"]
    assert listed["resultType"] == "complete"
    assert (listed["ttlMs"], listed["cacheScope"]) == (3_600_000, "public")

    digest = _modern_post(base_url, "resources/read", {"uri": "schema://digest"}).json()["result"]
    assert (digest["ttlMs"], digest["cacheScope"]) == (300_000, "private")
    assert "dbo.Users: Id int" in digest["contents"][0]["text"]


@pytest.mark.parametrize("era", ["legacy", MODERN])
def test_foreign_origin_is_refused(base_url, era):
    evil = {"Origin": "http://evil.example"}
    if era == MODERN:
        resp = _modern_post(base_url, "tools/list", headers=evil)
    else:
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}}
        resp = httpx2.post(base_url, json=body, headers={
            "Accept": "application/json, text/event-stream", **evil})
    assert resp.status_code == 403


def test_loopback_origin_is_allowed(base_url):
    port = base_url.split(":")[2].split("/")[0]
    resp = _modern_post(base_url, "tools/list", headers={"Origin": f"http://127.0.0.1:{port}"})
    assert resp.status_code == 200


@pytest.mark.parametrize("mode", ["legacy", MODERN])
async def test_credential_headers_reach_the_query(base_url, mode, monkeypatch):
    seen = []

    @contextlib.contextmanager
    def record(**creds):
        seen.append(creds)
        yield

    async def fake_query(sql, **kwargs):
        return QueryResult(columns=["n"], rows=[(1,)])

    monkeypatch.setattr(tools, "request_credentials", record)
    monkeypatch.setattr(tools, "execute_query", fake_query)

    headers = {
        "X-MSSQL-User": "alice",
        # Non-Latin-1 values travel base64-encoded in the -B64 variant.
        "X-MSSQL-Password-B64": base64.b64encode("jelszó".encode()).decode(),
    }
    async with _client(base_url, mode, headers) as client:
        result = await client.call_tool("execute_sql", {"sql": "SELECT 1 AS n"})

    assert not result.is_error
    assert seen == [{"user": "alice", "password": "jelszó"}]


async def test_stdio_transport():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mssql_mcp.cli", "--transport", "stdio"],
        env=dict(os.environ),  # carries the stub MSSQL_CONNECTION_STRING
    )
    async with Client(params) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == ALL_TOOLS
