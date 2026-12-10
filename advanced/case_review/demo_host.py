"""Minimal MCP Apps host for the demo (stand-in for ext-apps ``examples/basic-host``).

The browser page plays the host role of the MCP Apps protocol (ui/initialize, tool-input,
tool-result, tools/call, size-changed) and renders ``ui://case-review/review.html`` in a sandboxed
iframe. This backend only relays MCP requests to the ``case-review`` server through an in-process
MCP client; it does not read outputs/ itself.

    python advanced/case_review/demo_host.py [--port 8765]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import build_server  # noqa: E402

ALLOWED = {"tools/list", "tools/call", "resources/read"}


def build_app(root: Path) -> Starlette:
    server = build_server(root)

    async def index(_: Request) -> FileResponse:
        return FileResponse(Path(__file__).with_name("demo_host.html"))

    async def mcp_proxy(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        method, params = body.get("method"), body.get("params") or {}
        if method not in ALLOWED:
            return JSONResponse({"error": f"method {method!r} not allowed"}, status_code=400)
        async with Client(server) as client:
            if method == "tools/list":
                result = await client.list_tools()
            elif method == "tools/call":
                result = await client.call_tool(params["name"], params.get("arguments") or {})
            else:
                result = await client.read_resource(params["uri"])
        return JSONResponse(result.model_dump(mode="json", by_alias=True, exclude_none=True))

    return Starlette(routes=[Route("/", index), Route("/mcp", mcp_proxy, methods=["POST"])])


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(build_app(Path(args.root)), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
