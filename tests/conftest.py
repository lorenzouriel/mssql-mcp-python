"""Shared fixtures: a real streamable-HTTP server on a free loopback port.

No SQL Server is needed: the protocol tests only list tools/resources, and the
tool-call tests stub the database layer.
"""

import os
import socket
import threading
import time

# Settings are read at import time; give the required one a dummy value.
os.environ.setdefault("MSSQL_CONNECTION_STRING", "Driver={stub};Server=stub")
os.environ.setdefault("LOG_FORMAT", "text")

import pytest  # noqa: E402
import uvicorn  # noqa: E402

from mssql_mcp.tools import get_transport_security, mcp  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def base_url():
    port = _free_port()
    app = mcp.streamable_http_app(transport_security=get_transport_security())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)
