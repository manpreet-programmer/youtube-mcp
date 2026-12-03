"""Smoke tests that do not need YouTube credentials.

Run:  python tests/smoke.py

Checks, in order:
1. the package imports and registers its tools
2. a real stdio MCP handshake against `python -m yt_mcp`
3. a tool call that needs no network (youtube_categories)
4. a tool call with no token, which must return a readable JSON error
5. the HTTP transport: /healthz, 401 without a bearer token, and a full
   streamable-HTTP handshake with the token
6. the resumable upload loop: chunk progress, retry on 503, final response
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name}  {detail}")


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("YT_MCP_")}
    env["PYTHONPATH"] = str(ROOT)
    env["YT_MCP_TOKEN_FILE"] = "/tmp/yt-mcp-nonexistent-token.json"
    env.update(extra)
    return env


async def test_stdio() -> None:
    print("\n[1] stdio transport")
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "yt_mcp"], env=_env(), cwd=str(ROOT)
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            check("stdio initialize", init.server_info.name == "youtube-uploader",
                  str(init.server_info))
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            check("stdio lists 12 tools", len(names) == 12, str(sorted(names)))
            for expected in ("upload_video", "upload_video_from_url",
                             "get_video_status", "delete_video"):
                check(f"tool registered: {expected}", expected in names)

            result = await session.call_tool("youtube_categories", {})
            payload = json.loads(result.content[0].text)
            check("youtube_categories returns ids",
                  payload["ok"] and payload["categories"]["27"] == "Education",
                  str(payload)[:120])

            result = await session.call_tool(
                "upload_video",
                {"video_path": "/tmp/does-not-exist.mp4", "title": "t"},
            )
            payload = json.loads(result.content[0].text)
            check("missing file -> readable error",
                  payload["ok"] is False and "File not found" in payload["error"],
                  str(payload)[:160])

            result = await session.call_tool("youtube_auth_status", {})
            payload = json.loads(result.content[0].text)
            check("no token -> authorized false",
                  payload["authorized"] is False, str(payload)[:160])


async def test_http() -> None:
    print("\n[2] HTTP transport")
    import httpx2
    import uvicorn

    from mcp.client.streamable_http import streamable_http_client
    from yt_mcp.__main__ import build_http_app

    token = "smoke-test-token"
    app = build_http_app("/mcp", token)
    config = uvicorn.Config(app, host="127.0.0.1", port=8931, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)

    async with httpx2.AsyncClient(timeout=10) as client:
        health = await client.get("http://127.0.0.1:8931/healthz")
        check("/healthz is 200", health.status_code == 200, health.text[:80])
        payload = health.json()
        check("health reports auth_required", payload.get("auth_required") is True, str(payload))
        check("health reports mcp_path", payload.get("mcp_path") == "/mcp", str(payload))
        check("health reports token state", payload.get("youtube_token_valid") is False,
              str(payload.get("youtube_token_problem"))[:80])

        denied = await client.post(
            "http://127.0.0.1:8931/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        check("no bearer -> 401", denied.status_code == 401, str(denied.status_code))
        check("401 names the auth scheme",
              denied.json().get("received_auth") == "none", denied.text[:120])

        # "API key" mode in most clients sends X-API-Key, not Authorization.
        via_api_key = await client.post(
            "http://127.0.0.1:8931/mcp",
            headers={"X-API-Key": token},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        check("X-API-Key accepted (not 401)", via_api_key.status_code != 401,
              str(via_api_key.status_code))

        via_api_key_scheme = await client.post(
            "http://127.0.0.1:8931/mcp",
            headers={"Authorization": f"Api-Key {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        check("Authorization: Api-Key accepted", via_api_key_scheme.status_code != 401,
              str(via_api_key_scheme.status_code))

        wrong = await client.post(
            "http://127.0.0.1:8931/mcp",
            headers={"X-API-Key": "wrong"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        check("wrong key -> 401", wrong.status_code == 401, str(wrong.status_code))

        unknown = await client.post(
            "http://127.0.0.1:8931/nope",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        check("wrong path -> 404 with hint",
              unknown.status_code == 404 and "/mcp" in unknown.json().get("hint", ""),
              unknown.text[:120])

    # Regression: the SDK's DNS-rebinding guard rejects any Host that is not
    # localhost, which made every deployed request fail with 421.
    async with httpx2.AsyncClient(timeout=10) as client:
        foreign_host = await client.post(
            "http://127.0.0.1:8931/mcp",
            headers={
                "Host": "yt-mcp.onrender.com",
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            },
        )
        check("public Host header accepted (no 421)", foreign_host.status_code == 200,
              f"{foreign_host.status_code} {foreign_host.text[:60]}")

    # With an explicit allow-list, only those hosts pass.
    strict_app = build_http_app("/mcp", "", allowed_hosts=("yt-mcp.onrender.com",))
    strict_server = uvicorn.Server(
        uvicorn.Config(strict_app, host="127.0.0.1", port=8933, log_level="warning")
    )
    strict_task = asyncio.create_task(strict_server.serve())
    for _ in range(100):
        if strict_server.started:
            break
        await asyncio.sleep(0.05)
    async with httpx2.AsyncClient(timeout=10) as client:
        allowed = await client.get("http://127.0.0.1:8933/healthz")
        check("allow-list server is up", allowed.status_code == 200, str(allowed.status_code))
        allowed_host = await client.post(
            "http://127.0.0.1:8933/mcp",
            headers={"Host": "yt-mcp.onrender.com", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "s", "version": "1"}}},
        )
        check("allow-listed host passes", allowed_host.status_code == 200,
              str(allowed_host.status_code))
        other_host = await client.post(
            "http://127.0.0.1:8933/mcp",
            headers={"Host": "evil.example.com", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "s", "version": "1"}}},
        )
        check("non-allow-listed host still rejected", other_host.status_code == 421,
              str(other_host.status_code))
    strict_server.should_exit = True
    await strict_task

    async with httpx2.AsyncClient(
        timeout=15, headers={"Authorization": f"Bearer {token}"}
    ) as client:
        async with streamable_http_client(
            "http://127.0.0.1:8931/mcp", http_client=client
        ) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                check("http initialize", init.server_info.name == "youtube-uploader")
                tools = await session.list_tools()
                check("http lists 12 tools", len(tools.tools) == 12,
                      str(len(tools.tools)))

    # A connector URL with no /mcp suffix must still work end to end.
    async with httpx2.AsyncClient(
        timeout=15, headers={"Authorization": f"Bearer {token}"}
    ) as client:
        async with streamable_http_client(
            "http://127.0.0.1:8931/", http_client=client
        ) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                check("root URL handshake (missing /mcp)", init.server_info.name == "youtube-uploader")
                tools = await session.list_tools()
                check("root URL serves 12 tools", len(tools.tools) == 12, str(len(tools.tools)))

    server.should_exit = True
    await task


def test_upload_retry() -> None:
    print("\n[3] resumable upload loop")
    from googleapiclient.errors import HttpError

    from yt_mcp import youtube as yt

    class FakeProgress:
        def __init__(self, value: float) -> None:
            self._value = value

        def progress(self) -> float:
            return self._value

    class FakeRequest:
        def __init__(self) -> None:
            self.calls = 0

        def next_chunk(self):
            self.calls += 1
            if self.calls == 1:
                return FakeProgress(0.5), None
            if self.calls == 2:
                raise HttpError(Resp(503), b'{"error": {"message": "backend"}}')
            return None, {"id": "abc123", "snippet": {"title": "t"},
                          "status": {"privacyStatus": "private"}}

    class Resp:
        def __init__(self, status: int) -> None:
            self.status = status
            self.reason = ""

    class FakeVideos:
        def __init__(self) -> None:
            self.request = FakeRequest()

        def insert(self, **kwargs):
            self.kwargs = kwargs
            return self.request

    class FakeService:
        def __init__(self) -> None:
            self._videos = FakeVideos()

        def videos(self):
            return self._videos

    fake = FakeService()
    yt.service = lambda: fake  # type: ignore[assignment]
    yt._backoff = lambda attempt: None  # type: ignore[assignment]

    tmp = Path("/tmp/yt-mcp-smoke.mp4")
    tmp.write_bytes(b"\x00" * 2048)
    result = yt.upload(tmp, title="Smoke test", privacy_status="unlisted")
    check("upload returns video id", result.get("id") == "abc123", str(result)[:100])
    check("upload retried after 503", fake._videos.request.calls == 3,
          f"calls={fake._videos.request.calls}")
    check("upload sent correct body",
          fake._videos.kwargs["body"]["status"]["privacyStatus"] == "unlisted",
          str(fake._videos.kwargs["body"])[:120])

    # Validation guards
    for kwargs, needle in (
        ({"privacy_status": "secret"}, "privacy_status must be"),
        ({"privacy_status": "private", "publish_at": "2026-01-01T00:00:00Z"}, ""),
        ({"category_id": "999"}, "Unknown category_id"),
    ):
        try:
            yt.upload(tmp, title="x", **kwargs)
            if needle:
                check(f"guard {needle}", False, "no error raised")
        except RuntimeError as exc:
            check(f"guard: {needle or 'scheduled ok'}", needle in str(exc), str(exc)[:80])

    tmp.unlink(missing_ok=True)


def test_download() -> None:
    """upload_video_from_url downloads to a temp file; check that path works."""
    print("\n[4] URL download path")
    import http.server
    import threading

    from yt_mcp import youtube as yt

    payload = b"\x00\x01fake-mp4-bytes" * 500
    tmpdir = Path("/tmp/yt-mcp-serve")
    tmpdir.mkdir(exist_ok=True)
    (tmpdir / "clip.mp4").write_bytes(payload)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(tmpdir), **kw)

        def log_message(self, *a):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 8932), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        with yt.downloaded("http://127.0.0.1:8932/clip.mp4") as path:
            check("downloads url to temp file", path.exists(), str(path))
            check("download keeps bytes intact", path.read_bytes() == payload,
                  f"{path.stat().st_size} vs {len(payload)}")
            check("temp file keeps .mp4 suffix", path.suffix == ".mp4", str(path))
        check("temp file removed after upload", not path.exists(), str(path))

        try:
            with yt.downloaded("http://127.0.0.1:8932/missing.mp4"):
                pass
            check("404 raises", False, "no error")
        except Exception as exc:
            check("404 raises a clear error", "404" in str(exc), str(exc)[:80])
    finally:
        httpd.shutdown()
        (tmpdir / "clip.mp4").unlink(missing_ok=True)


def test_token_parsing() -> None:
    """YT_MCP_TOKEN_JSON is pasted by hand into dashboards; it must be forgiving."""
    print("\n[5] token JSON parsing")
    from yt_mcp.auth import NotAuthorized, parse_token_json

    good = json.dumps(
        {
            "token": "ya29.x",
            "refresh_token": "1//r",
            "client_id": "c.apps.googleusercontent.com",
            "client_secret": "s",
            "token_uri": "https://oauth2.googleapis.com/token",
            "scopes": ["https://www.googleapis.com/auth/youtube"],
        },
        separators=(",", ":"),
    )

    for name, value in [
        ("clean single line", good),
        ("wrapped in single quotes", f"'{good}'"),
        ("wrapped in double quotes", f'"{good}"'),
        ("pasted KEY= prefix", f"YT_MCP_TOKEN_JSON={good}"),
        ("export prefix", f"export YT_MCP_TOKEN_JSON={good}"),
        ("BOM and whitespace", "\ufeff  " + good + "  "),
        ("smart quotes", good.replace('"', "\u201c", 1).replace('"', "\u201d", 1)),
    ]:
        try:
            parsed = parse_token_json(value)
            check(f"token accepted: {name}", parsed.get("refresh_token") == "1//r")
        except NotAuthorized as exc:
            check(f"token accepted: {name}", False, str(exc)[:80])

    # The CLI must be able to say "this file is usable" before a paste happens.
    import subprocess

    good_file = Path("/tmp/yt-mcp-token-good.txt")
    bad_file = Path("/tmp/yt-mcp-token-bad.txt")
    good_file.write_text(good + "\n")
    bad_file.write_text("youtube token goes here, paste it later" + "x" * 200)
    ok_run = subprocess.run(
        [sys.executable, "-m", "yt_mcp.auth", "--verify", str(good_file)],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    check("--verify accepts a good file", ok_run.returncode == 0 and "OK:" in ok_run.stdout,
          (ok_run.stdout + ok_run.stderr)[:100])
    bad_run = subprocess.run(
        [sys.executable, "-m", "yt_mcp.auth", "--verify", str(bad_file)],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    check("--verify rejects a placeholder file",
          bad_run.returncode == 2 and "not valid JSON" in bad_run.stderr,
          (bad_run.stdout + bad_run.stderr)[:100])

    for name, value, needle in [
        ("empty", "", "is empty"),
        ("placeholder", "pending", "not valid JSON"),
        ("truncated", good[:40], "not valid JSON"),
        ("no refresh token", '{"token":"ya29.x"}', "no 'refresh_token'"),
        ("bare access token", "ya29.fake", "not valid JSON"),
    ]:
        try:
            parse_token_json(value)
            check(f"token rejected: {name}", False, "no error raised")
        except NotAuthorized as exc:
            check(f"token rejected: {name}", needle in str(exc), str(exc)[:80])


async def main() -> int:
    print("yt-mcp smoke tests")
    await test_stdio()
    await test_http()
    test_upload_retry()
    test_download()
    test_token_parsing()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    for failure in FAIL:
        print("  !", failure)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
