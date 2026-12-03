"""Entry point.

    python -m yt_mcp                 # stdio  (Claude Desktop, local chatbots)
    python -m yt_mcp --transport http  # streamable HTTP (website, ChatGPT, cloud)

Nothing is ever printed to stdout in stdio mode: stdout carries the JSON-RPC
stream, so logs and progress go to stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from .config import get_settings
from .server import mcp

VERSION = "1.1.0"


def _json_response(status: int, payload: dict[str, Any]) -> tuple[bytes, list]:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    return body, headers


class HttpGuard:
    """Health checks plus an optional shared-secret bearer check.

    Pure ASGI so it wraps the MCP app without depending on its internals.
    """

    def __init__(self, app: Any, token: str = "") -> None:
        self.app = app
        self.token = token
        self.health_paths = {"/", "/healthz", "/health"}

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in self.health_paths:
            body, headers = _json_response(
                200, {"status": "ok", "server": "youtube-uploader", "version": VERSION}
            )
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": body})
            return

        if self.token:
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            sent = headers.get(b"authorization", b"").decode("latin-1")
            if sent != f"Bearer {self.token}":
                body, hdrs = _json_response(
                    401,
                    {
                        "error": "unauthorized",
                        "hint": "Send Authorization: Bearer <YT_MCP_BEARER_TOKEN>.",
                    },
                )
                await send(
                    {"type": "http.response.start", "status": 401, "headers": hdrs}
                )
                await send({"type": "http.response.body", "body": body})
                return

        await self.app(scope, receive, send)


def preflight() -> None:
    """Log what is and is not configured. Never exits: the server must start so
    /healthz answers and tool calls can return a readable error instead of a
    dead container."""
    settings = get_settings()
    problems: list[str] = []

    if not settings.has_client_credentials and not settings.client_secrets_file:
        problems.append(
            "no OAuth client (set YT_MCP_CLIENT_ID + YT_MCP_CLIENT_SECRET, or "
            "YT_MCP_CLIENT_SECRETS_FILE)"
        )
    if not settings.token_json and not settings.token_file.exists():
        problems.append(
            "no YouTube token (run `python -m yt_mcp.auth` and copy the JSON into "
            "YT_MCP_TOKEN_JSON)"
        )
    if settings.on_render and not settings.token_json:
        problems.append(
            "on Render without YT_MCP_TOKEN_JSON: the disk is wiped on every "
            "deploy and sleep, so the token file will not survive"
        )

    if problems:
        print("yt-mcp is up but not ready:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
    else:
        print("yt-mcp configuration looks complete.", file=sys.stderr)


def run_http(host: str, port: int, path: str, bearer: str) -> None:
    import uvicorn

    app = mcp.streamable_http_app(streamable_http_path=path)
    uvicorn.run(HttpGuard(app, token=bearer), host=host, port=port, log_level="info")


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        prog="yt-mcp", description="MCP server that uploads videos to YouTube."
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "sse"],
        default="stdio",
        help="stdio for desktop clients, http for websites and ChatGPT.",
    )
    parser.add_argument("--host", default=settings.http_host)
    parser.add_argument("--port", type=int, default=settings.http_port)
    parser.add_argument(
        "--path",
        default=settings.http_path,
        help="HTTP path for the MCP endpoint (default /mcp). Use a long random "
        "path if you cannot send an Authorization header.",
    )
    parser.add_argument("--version", action="version", version=f"yt-mcp {VERSION}")
    args = parser.parse_args()

    print(
        f"yt-mcp {VERSION} | transport={args.transport} | token={settings.token_file}"
        + (" | render" if settings.on_render else ""),
        file=sys.stderr,
    )
    if args.transport != "stdio":
        preflight()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    elif args.transport == "sse":
        mcp.run(transport="sse", host=args.host, port=args.port)
    else:
        external = os.environ.get("RENDER_EXTERNAL_URL", "")
        print(
            f"yt-mcp listening on http://{args.host}:{args.port}{args.path}"
            f"  (health: /healthz, bearer auth: "
            f"{'on' if settings.bearer_token else 'off'})",
            file=sys.stderr,
        )
        if external:
            print(
                f"public endpoint: {external}{args.path}",
                file=sys.stderr,
            )
        run_http(args.host, args.port, args.path, settings.bearer_token)


if __name__ == "__main__":
    main()
