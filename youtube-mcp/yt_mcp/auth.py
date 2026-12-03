"""Google OAuth 2.0 for YouTube uploads.

Two jobs:

1. ``python -m yt_mcp.auth`` — one-time browser (or manual) consent that writes
   a token file containing a long-lived refresh token.
2. ``get_credentials()`` — called by every tool: loads the token, refreshes it
   when it has expired, and writes the refreshed token back.

Why user OAuth and not a service account: YouTube videos are owned by a
*channel*, and channels belong to Google accounts. Service accounts have no
channel, so `videos.insert` fails for them. There is no way around the consent
screen.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import get_settings

# `youtube` covers upload, read, update, delete, thumbnails and playlists.
# Ask for the narrowest scope that still does the whole job.
SCOPES = ["https://www.googleapis.com/auth/youtube"]

TOKEN_URI = "https://oauth2.googleapis.com/token"


class NotAuthorized(RuntimeError):
    """Raised when there is no usable token on disk."""


def _client_config() -> dict:
    """Build an installed-app client config from a JSON file or env vars."""
    settings = get_settings()

    if settings.client_secrets_file:
        if not settings.client_secrets_file.exists():
            raise RuntimeError(
                f"YT_MCP_CLIENT_SECRETS_FILE points at a missing file: "
                f"{settings.client_secrets_file}"
            )
        data = json.loads(settings.client_secrets_file.read_text(encoding="utf-8"))
        # Google hands out either {"installed": {...}} or {"web": {...}}.
        block = data.get("installed") or data.get("web") or data
        return {"installed": block}

    if settings.has_client_credentials:
        return {
            "installed": {
                "client_id": settings.client_id,
                "client_secret": settings.client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": TOKEN_URI,
                "redirect_uris": ["http://localhost"],
            }
        }

    raise RuntimeError(
        "No Google OAuth client configured. Set YT_MCP_CLIENT_SECRETS_FILE to the "
        "client_secret_*.json you downloaded from Google Cloud, or set "
        "YT_MCP_CLIENT_ID and YT_MCP_CLIENT_SECRET."
    )


def _save_token_file(creds: Credentials) -> None:
    settings = get_settings()
    settings.token_file.parent.mkdir(parents=True, exist_ok=True)
    payload = json.loads(creds.to_json())
    tmp = settings.token_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(settings.token_file)


SMART_QUOTES = str.maketrans(
    {"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u00a0": " "}
)


def parse_token_json(raw: str) -> dict:
    """Parse YT_MCP_TOKEN_JSON, tolerating the usual copy-paste accidents.

    Pasting a long JSON string into a dashboard field goes wrong in predictable
    ways: wrapping quotes, a pasted `YT_MCP_TOKEN_JSON=` prefix, a byte-order
    mark, or smart quotes from a chat app. Fix what is fixable and give a precise
    message for what is not.
    """
    text = raw.strip().lstrip("\ufeff").strip()
    if not text:
        raise NotAuthorized(
            "YT_MCP_TOKEN_JSON is empty. Paste the single line printed by "
            "`python -m yt_mcp.auth --print-env`."
        )

    head = text[:40]
    if head.startswith(("export ", "YT_MCP_TOKEN_JSON")) and "=" in head:
        text = text.split("=", 1)[1].strip()

    text = text.translate(SMART_QUOTES)

    # One layer of wrapping quotes, e.g. "{\"token\": ...}" pasted from a shell.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        inner = text[1:-1].strip()
        if inner.startswith("{"):
            text = inner

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise NotAuthorized(
            "YT_MCP_TOKEN_JSON is set but is not valid JSON "
            f"({exc.msg} at character {exc.pos}). "
            f"It is {len(raw)} characters long, starts with {text[:1]!r}, "
            f"and contains 'refresh_token': {'refresh_token' in text}. "
            "It must be the single line printed by "
            "`python -m yt_mcp.auth --print-env`: it starts with { and ends "
            "with }. If it is a placeholder such as 'pending', replace it."
        ) from exc

    if not isinstance(data, dict):
        raise NotAuthorized(
            "YT_MCP_TOKEN_JSON parsed as JSON but is not an object; it must be "
            "the {\"token\": ...} line from --print-env."
        )
    if not data.get("refresh_token"):
        raise NotAuthorized(
            "YT_MCP_TOKEN_JSON has no 'refresh_token' field, so it cannot be "
            "refreshed. Re-run `python -m yt_mcp.auth --print-env` and paste the "
            "whole line."
        )
    return data


def token_config_status() -> tuple[bool, str | None]:
    """(usable, problem) without touching the network. Used by /healthz."""
    settings = get_settings()
    if settings.token_json:
        try:
            parse_token_json(settings.token_json)
            return True, None
        except NotAuthorized as exc:
            return False, str(exc)
    if settings.token_file.exists():
        return True, None
    return False, "no YT_MCP_TOKEN_JSON and no token file"


def get_credentials() -> Credentials:
    """Return working credentials, refreshing them if needed."""
    settings = get_settings()
    creds: Credentials | None = None

    # 1. Token passed inline (handy on hosts with an ephemeral filesystem).
    if settings.token_json:
        creds = Credentials.from_authorized_user_info(
            parse_token_json(settings.token_json), SCOPES
        )
    # 2. Token file written by `python -m yt_mcp.auth`.
    elif settings.token_file.exists():
        creds = Credentials.from_authorized_user_file(
            str(settings.token_file), SCOPES
        )

    if creds is None:
        raise NotAuthorized(
            "No YouTube token found. Run `python -m yt_mcp.auth` once on a machine "
            "with a browser (or use --manual on a server), then restart the MCP "
            f"server. Expected token file: {settings.token_file}"
        )

    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:  # noqa: BLE001 - surfaced to the user verbatim
            raise NotAuthorized(
                "The stored YouTube token could not be refreshed "
                f"({exc}). Re-run `python -m yt_mcp.auth`."
            ) from exc
        # Only persist when the token came from the file, never from env.
        if not settings.token_json:
            _save_token_file(creds)

    if not creds.valid:
        raise NotAuthorized(
            "The stored YouTube token is invalid or has no refresh token. "
            "Re-run `python -m yt_mcp.auth` with prompt=consent."
        )

    return creds


def _extract_code(pasted: str) -> str:
    """Accept a bare code, or the whole redirect URL pasted from the browser."""
    pasted = pasted.strip()
    if "code=" in pasted:
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(pasted).query)
        if "code" in query:
            return query["code"][0]
    return pasted


def run_oauth_flow(manual: bool = False, port: int = 0) -> Credentials:
    """Run consent once and store the refresh token."""
    settings = get_settings()
    config = _client_config()

    if manual:
        flow = InstalledAppFlow.from_client_config(
            config, SCOPES, redirect_uri=settings.oauth_redirect_uri
        )
        auth_url, _ = flow.authorization_url(
            access_type="offline", prompt="consent", include_granted_scopes="true"
        )
        print("\n1. Open this URL in any browser and approve access:\n", file=sys.stderr)
        print(f"\n{auth_url}\n", file=sys.stderr)
        print(
            "2. The browser will land on a localhost page that probably fails to "
            "load. Copy the FULL url from the address bar and paste it below.\n",
            file=sys.stderr,
        )
        pasted = input("Redirect URL (or just the code): ")
        flow.fetch_token(code=_extract_code(pasted))
        creds = flow.credentials
    else:
        flow = InstalledAppFlow.from_client_config(config, SCOPES)
        creds = flow.run_local_server(
            port=port,
            open_browser=True,
            authorization_prompt_message="Open this URL to authorise YouTube upload:\n{url}",
            success_message="Done. You can close this tab and go back to the terminal.",
        )

    if not creds.refresh_token:
        raise RuntimeError(
            "Google did not return a refresh token. Remove the app's access at "
            "https://myaccount.google.com/permissions and run this again."
        )

    _save_token_file(creds)
    print(f"\nToken saved to {settings.token_file}", file=sys.stderr)
    return creds


def token_summary() -> dict:
    """Non-secret facts about the stored token, for the status tool."""
    settings = get_settings()
    info: dict = {
        "token_file": str(settings.token_file),
        "token_file_exists": settings.token_file.exists(),
        "token_from_env": bool(settings.token_json),
    }
    try:
        creds = get_credentials()
        info["authorized"] = True
        info["scopes"] = list(creds.scopes or SCOPES)
        info["expiry"] = creds.expiry.isoformat() if creds.expiry else None
        info["has_refresh_token"] = bool(creds.refresh_token)
    except Exception as exc:  # noqa: BLE001
        info["authorized"] = False
        info["error"] = str(exc)
    return info


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="One-time YouTube authorisation for the MCP server."
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Print a URL and paste the redirect back (no browser on this machine).",
    )
    parser.add_argument(
        "--port", type=int, default=0, help="Local port for the browser flow."
    )
    parser.add_argument(
        "--print-env",
        action="store_true",
        help="Print the YT_MCP_TOKEN_JSON value to paste into Render's "
        "environment variables, then exit.",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        help="With --print-env, also write the value to FILE. Use this and copy "
        "from the file, so a wrapped terminal line cannot truncate the paste.",
    )
    parser.add_argument(
        "--verify",
        metavar="FILE",
        help="Check that FILE holds a usable token JSON and exit. No network, no "
        "authorisation. Run this before pasting into a dashboard.",
    )
    args = parser.parse_args()

    if args.verify:
        path = Path(args.verify).expanduser()
        if not path.exists():
            print(f"FAIL: no such file: {path}", file=sys.stderr)
            raise SystemExit(2)
        raw = path.read_text(encoding="utf-8")
        try:
            data = parse_token_json(raw)
        except NotAuthorized as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        print(
            "OK: usable token JSON.\n"
            f"  characters: {len(raw.strip())}\n"
            f"  refresh_token present: yes\n"
            f"  scopes: {', '.join(data.get('scopes') or []) or '(none listed)'}\n"
            "Paste the whole line into YT_MCP_TOKEN_JSON."
        )
        return

    try:
        creds = run_oauth_flow(manual=args.manual, port=args.port)
    except RuntimeError as exc:
        print(f"\nAuthorisation failed: {exc}\n", file=sys.stderr)
        raise SystemExit(2) from exc
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130) from None

    if args.print_env:
        # Single line, no indentation: this is pasted into a dashboard field.
        line = json.dumps(json.loads(creds.to_json()), separators=(",", ":"))
        print(line)
        if args.out:
            target = Path(args.out).expanduser()
            target.write_text(line + "\n", encoding="utf-8")
            os.chmod(target, 0o600)
            print(
                f"\nWritten to {target} ({len(line)} characters). Open it in a text "
                "editor, select the whole line, and paste that into Render.",
                file=sys.stderr,
            )
        print(
            "\nPaste the line above as the value of YT_MCP_TOKEN_JSON on your host. "
            "Treat it like a password: it grants upload access to this channel.",
            file=sys.stderr,
        )
        return

    print(
        json.dumps(
            {
                "authorized": True,
                "scopes": list(creds.scopes or SCOPES),
                "token_file": str(get_settings().token_file),
            },
            indent=2,
        )
    )
    print(
        "\nTip: on a server with no persistent disk, copy the token file's contents "
        "into the YT_MCP_TOKEN_JSON environment variable (or re-run this command "
        "with --print-env to get a single line to paste).",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
