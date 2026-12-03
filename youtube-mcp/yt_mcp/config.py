"""Configuration, read once from environment variables.

Every setting has a safe default so the server can start with only
YT_MCP_CLIENT_SECRETS_FILE (or YT_MCP_CLIENT_ID / YT_MCP_CLIENT_SECRET) plus a
token file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "yt-mcp"

MB = 1024 * 1024


def load_dotenv(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from ./.env without adding a dependency.

    Real environment variables win, so a shell export always overrides the file.
    """
    env_file = path or Path.cwd() / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # --- Google OAuth client (the "app" identity) ---
    client_secrets_file: Path | None
    client_id: str
    client_secret: str
    # --- The user's refresh token ---
    token_file: Path
    token_json: str
    # --- OAuth bootstrap ---
    oauth_redirect_uri: str
    # --- Upload behaviour ---
    chunk_size: int
    max_download_bytes: int
    default_privacy: str
    default_category_id: str
    # --- HTTP transport ---
    http_host: str
    http_port: int
    http_path: str
    bearer_token: str
    on_render: bool
    allowed_hosts: tuple[str, ...]

    @property
    def has_client_credentials(self) -> bool:
        return bool(self.client_id and self.client_secret)


def _resolve_port() -> int:
    """YT_MCP_HTTP_PORT wins, then Render's PORT, then 8000.

    Render injects PORT=10000 and routes to it, so the server must listen there
    or the deploy is reported as failed.
    """
    for name in ("YT_MCP_HTTP_PORT", "PORT"):
        raw = _env(name)
        if raw:
            try:
                return int(raw)
            except ValueError as exc:
                raise RuntimeError(f"{name} must be an integer, got {raw!r}") from exc
    return 8000


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv()
    secrets = _env("YT_MCP_CLIENT_SECRETS_FILE")
    token_file = _env("YT_MCP_TOKEN_FILE")
    path = _env("YT_MCP_HTTP_PATH", "/mcp")

    return Settings(
        client_secrets_file=Path(secrets).expanduser() if secrets else None,
        client_id=_env("YT_MCP_CLIENT_ID"),
        client_secret=_env("YT_MCP_CLIENT_SECRET"),
        token_file=Path(token_file).expanduser()
        if token_file
        else DEFAULT_CONFIG_DIR / "token.json",
        token_json=_env("YT_MCP_TOKEN_JSON"),
        oauth_redirect_uri=_env("YT_MCP_OAUTH_REDIRECT_URI", "http://localhost:8765/"),
        chunk_size=_env_int("YT_MCP_CHUNK_SIZE", 8 * MB),
        max_download_bytes=_env_int("YT_MCP_MAX_DOWNLOAD_MB", 2048) * MB,
        default_privacy=_env("YT_MCP_DEFAULT_PRIVACY", "private"),
        default_category_id=_env("YT_MCP_DEFAULT_CATEGORY_ID", "22"),
        http_host=_env("YT_MCP_HTTP_HOST", "0.0.0.0"),
        http_port=_resolve_port(),
        http_path=path if path.startswith("/") else f"/{path}",
        bearer_token=_env("YT_MCP_BEARER_TOKEN"),
        on_render=_env("RENDER").lower() == "true",
        allowed_hosts=tuple(
            host.strip().lower()
            for host in _env("YT_MCP_ALLOWED_HOSTS").split(",")
            if host.strip()
        ),
    )
