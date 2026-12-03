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

from .auth import token_config_status
from .config import get_settings
from .server import mcp

from . import __version__

VERSION = __version__


def _json_response(status: int, payload: dict[str, Any]) -> tuple[bytes, list]:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    return body, headers


def _extract_token(headers: dict[bytes, bytes]) -> tuple[str, str]:
    """Find the shared secret wherever a client happens to put it.

    Different apps label "API key" differently. Accepting the common spellings
    removes a whole class of "connector shows no tools" failures. Never read
    from the query string: that would leak the secret into logs and referrers.
    """
    raw = headers.get(b"authorization", b"").decode("latin-1").strip()
    if raw:
        lowered = raw.lower()
        for prefix in ("bearer ", "api-key ", "apikey ", "token ", "key "):
            if lowered.startswith(prefix):
                return raw[len(prefix) :].strip(), prefix.strip().replace(" ", "")
        return raw, "authorization"

    for name in (b"x-api-key", b"api-key", b"apikey", b"x-auth-token"):
        value = headers.get(name, b"").decode("latin-1").strip()
        if value:
            return value, name.decode()

    return "", "none"


class HttpGuard:
    """Health checks, an optional shared-secret check, and a request log.

    Pure ASGI so it wraps the MCP app without depending on its internals.
    """

    def __init__(self, app: Any, token: str = "", mcp_path: str = "/mcp") -> None:
        self.app = app
        self.token = token
        self.mcp_path = mcp_path.rstrip("/") or "/mcp"
        self.health_paths = {"/healthz", "/health"}

    async def _reply(
        self, send: Any, status: int, payload: dict[str, Any]
    ) -> None:
        body, headers = _json_response(status, payload)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "").upper()
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        user_agent = headers.get(b"user-agent", b"").decode("latin-1")[:60]

        # Health check. Also tells you whether the deployed env var took effect.
        if path in self.health_paths:
            token_ok, token_problem = token_config_status()
            await self._reply(
                send,
                200,
                {
                    "status": "ok",
                    "server": "youtube-uploader",
                    "version": VERSION,
                    "auth_required": bool(self.token),
                    "mcp_path": self.mcp_path,
                    "youtube_token_valid": token_ok,
                    "youtube_token_problem": token_problem,
                },
            )
            return

        # A connector URL missing the /mcp suffix sends its POSTs to the root.
        # Answering that with health JSON looks like "no tools" in the client, so
        # serve the MCP app instead and say so in the log.
        accept = headers.get(b"accept", b"").decode("latin-1").lower()
        is_mcp_at_root = path.rstrip("/") == "" and (
            method in {"POST", "DELETE"} or "text/event-stream" in accept
        )
        if is_mcp_at_root:
            print(
                f"mcp request: {method} {path} -> treated as {self.mcp_path} "
                "(connector URL is missing the path suffix)",
                file=sys.stderr,
            )
            scope = dict(scope)
            scope["path"] = self.mcp_path
            scope["raw_path"] = self.mcp_path.encode()
            path = self.mcp_path

        if path not in (self.mcp_path, self.mcp_path + "/"):
            print(f"mcp request: {method} {path} -> 404 (wrong path)", file=sys.stderr)
            await self._reply(
                send,
                404,
                {
                    "error": "not_found",
                    "hint": f"The MCP endpoint is {self.mcp_path}. Put that in the "
                    "connector URL, e.g. https://your-service.onrender.com"
                    f"{self.mcp_path}",
                },
            )
            return

        if self.token:
            supplied, scheme = _extract_token(headers)
            if supplied != self.token:
                print(
                    f"mcp request: {method} {path} -> 401 "
                    f"(auth={scheme}, ua={user_agent!r})",
                    file=sys.stderr,
                )
                await self._reply(
                    send,
                    401,
                    {
                        "error": "unauthorized",
                        "received_auth": scheme,
                        "hint": "The server accepts the shared secret as "
                        "Authorization: Bearer <YT_MCP_BEARER_TOKEN>, "
                        "X-API-Key: <token>, or Authorization: Api-Key <token>.",
                    },
                )
                return
            print(
                f"mcp request: {method} {path} -> ok (auth={scheme})", file=sys.stderr
            )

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


def build_transport_security(allowed_hosts: tuple[str, ...]) -> Any:
    """DNS-rebinding protection, configured for a public deployment.

    The MCP SDK defaults to allowing only localhost as a Host header, so a
    deployed service answers every request with `421 Invalid Host header`. On a
    public endpoint behind a proxy the Host header is not attacker-controlled in
    a useful way, and the shared secret is what actually guards the endpoint, so
    protection is off by default. Set YT_MCP_ALLOWED_HOSTS to switch it on with
    an explicit allow-list.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    if not allowed_hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    hosts: list[str] = []
    for entry in allowed_hosts:
        clean = entry.split("://", 1)[-1].strip("/").lower()
        hosts.extend([clean, f"{clean}:*"] if ":" not in clean else [clean])

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=["*"],
    )


def build_http_app(
    path: str, bearer: str, allowed_hosts: tuple[str, ...] = ()
) -> Any:
    app = mcp.streamable_http_app(
        streamable_http_path=path,
        transport_security=build_transport_security(allowed_hosts),
    )
    return HttpGuard(app, token=bearer, mcp_path=path)


def run_http(
    host: str, port: int, path: str, bearer: str, allowed_hosts: tuple[str, ...] = ()
) -> None:
    import uvicorn

    uvicorn.run(
        build_http_app(path, bearer, allowed_hosts),
        host=host,
        port=port,
        log_level="info",
    )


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
        run_http(
            args.host,
            args.port,
            args.path,
            settings.bearer_token,
            settings.allowed_hosts,
        )


if __name__ == "__main__":
    main()
