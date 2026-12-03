# yt-mcp — a free MCP server that uploads videos to YouTube

An MCP (Model Context Protocol) server that lets any MCP-speaking chatbot —
Claude Desktop, Claude Code, ChatGPT, Cursor, or your own website — upload
videos to your YouTube channel, check processing, set thumbnails, and manage
playlists.

Everything it uses is free: the YouTube Data API v3 has no cost, and the server
itself is ~700 lines of Python you can run on your own laptop or a free host.

```
Your chatbot / website
        │  MCP (stdio, or HTTPS)
        ▼
  yt-mcp  ──►  YouTube Data API v3  ──►  your channel
        ▲
        └── OAuth refresh token (you authorise once)
```

---

## What is free, and what the free tier really allows

| Thing | Cost | Limit you will actually hit |
|---|---|---|
| YouTube Data API v3 | Free | **10,000 quota units per day.** One upload (`videos.insert`) costs **1,600 units** → **~6 uploads/day**. Resets midnight Pacific Time. |
| Hosting the server | Free | Runs on your own machine, a Render free web service (see [DEPLOY-RENDER.md](DEPLOY-RENDER.md)), or a Cloudflare quick tunnel. |
| OAuth consent | Free | While the Google Cloud app is in **"Testing"**, refresh tokens expire after **7 days** and only listed test users can authorise. See [Caveats](#caveats-you-should-know). |

If you need more than ~6 uploads a day, Google raises the quota for free via
[this form](https://support.google.com/youtube/contact/yt_api_form) — it takes a
few days and needs a description of what your app does.

---

## Tools the chatbot gets

| Tool | What it does | Quota |
|---|---|---|
| `youtube_auth_status` | Is the token valid, and which channel does it upload to | 1 |
| `upload_video` | Upload a file already on the server | 1,600 |
| `upload_video_from_url` | Server downloads from a URL, then uploads | 1,600 |
| `get_video_status` | Processing state, privacy, views | 1 |
| `list_my_videos` | Recent uploads with ids and privacy | 2 |
| `update_video` | Change title/description/tags/privacy/schedule | 50 |
| `set_thumbnail` | Custom thumbnail (needs a verified channel) | 50 |
| `delete_video` | Delete, but only with `confirm=true` | 50 |
| `list_playlists` / `create_playlist` | Playlist management | 1 / 50 |
| `add_video_to_playlist` | Group a video into a playlist | 50 |
| `youtube_categories` | Valid `category_id` values | 0 |

Uploads default to **`privacy_status="private"`**, so a mistake never publishes
by accident. Scheduled publishing works with `publish_at` (RFC 3339, e.g.
`2026-12-25T10:00:00Z`) plus `privacy_status="private"`.

---

## Setup (about 10 minutes, once)

### 1. Get a Google OAuth client

1. Open [console.cloud.google.com](https://console.cloud.google.com/) and create
   a project (any name).
2. **APIs & Services → Library →** search **YouTube Data API v3** → **Enable**.
3. **APIs & Services → OAuth consent screen** → External → fill the app name and
   your email. Under **Test users**, add the Google account that owns the
   YouTube channel.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID →
   Desktop app**. Download the JSON.

> Why user OAuth and not a service account: YouTube videos belong to a *channel*,
> and a channel belongs to a Google account. Service accounts have no channel, so
> `videos.insert` fails for them. There is no free way around the consent screen.

### 2. Install

```bash
cd youtube-mcp
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env    # then edit .env
```

In `.env`, set at least:

```bash
YT_MCP_CLIENT_SECRETS_FILE=/absolute/path/to/client_secret_xxx.json
```

### 3. Authorise once

```bash
python -m yt_mcp.auth
```

A browser opens, you approve, and a refresh token is written to
`~/.config/yt-mcp/token.json`. On a machine with no browser (a server, Docker),
use the manual flow:

```bash
python -m yt_mcp.auth --manual
```

It prints a URL. Approve it, then paste back the full `http://localhost:8765/?code=...`
URL the browser lands on (that page will fail to load — the URL is what matters).

To move the token to another machine or a dashboard field, write it to a file and
check it first — copying a long line out of a terminal truncates easily:

```bash
python -m yt_mcp.auth --print-env --out token.txt
python -m yt_mcp.auth --verify token.txt   # must print: OK: usable token JSON
```

Check it worked — the token file should exist and contain a `refresh_token`:

```bash
ls -l ~/.config/yt-mcp/token.json
```

Then start the server and ask your chatbot to call `youtube_auth_status`; it
returns the channel title and id.

### 4. Run it

```bash
python -m yt_mcp                      # stdio — for desktop clients
python -m yt_mcp --transport http     # HTTP — for websites and ChatGPT
```

---

## Connecting it to a client

### Claude Desktop / Claude Code / Cursor (stdio)

`claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "youtube": {
      "command": "/absolute/path/to/youtube-mcp/.venv/bin/python",
      "args": ["-m", "yt_mcp"],
      "cwd": "/absolute/path/to/youtube-mcp",
      "env": {
        "YT_MCP_CLIENT_SECRETS_FILE": "/absolute/path/to/client_secret_xxx.json"
      }
    }
  }
}
```

Restart the app; the 12 tools appear. For Claude Code: `claude mcp add youtube
-- /absolute/path/to/.venv/bin/python -m yt_mcp`.

### Your own website / chatbot backend

Run the HTTP transport and call it from your backend with the MCP SDK client:

```bash
YT_MCP_BEARER_TOKEN=$(openssl rand -hex 24) python -m yt_mcp --transport http
# listening on http://0.0.0.0:8000/mcp
```

Node (Claude Agent SDK, OpenAI Agents SDK, LangChain MCP adapters — all accept a
remote MCP URL plus headers):

```js
const server = {
  type: "http",
  url: "https://your-host/mcp",
  headers: { Authorization: `Bearer ${process.env.YT_MCP_BEARER_TOKEN}` },
};
```

Python:

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import httpx2

async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
    async with streamable_http_client("https://your-host/mcp", http_client=http) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            result = await session.call_tool("upload_video_from_url", {
                "video_url": "https://cdn.example.com/ep12.mp4",
                "title": "Episode 12",
                "privacy_status": "unlisted",
            })
```

`GET /healthz` returns `{"status":"ok"}` for uptime checks and load balancers.

### ChatGPT (and other hosted clients)

ChatGPT connectors need a **public HTTPS URL**. Two free options:

1. **Cloudflare Tunnel** (quick, no account):
   `cloudflared tunnel --url http://localhost:8000` → gives
   `https://random-name.trycloudflare.com`. The URL changes on every restart.
2. **Deploy the container** to a free tier (Render, Fly.io, Railway) using the
   included `Dockerfile`.

Then in ChatGPT: Settings → Connectors → Advanced / Developer mode → **Create
connector** → paste `https://your-host/mcp`.

Hosted clients that cannot send an `Authorization` header only offer OAuth or
"no authentication". For those, use a secret path instead of a bearer token:

```bash
YT_MCP_HTTP_PATH=/mcp/$(openssl rand -hex 16) python -m yt_mcp --transport http
# then use https://your-host/mcp/9f3c...  as the connector URL
```

The path is the only secret, so treat it like a password and keep the endpoint
on HTTPS. Bearer auth (`YT_MCP_BEARER_TOKEN`) is the better option whenever your
client can send headers — it is the one to use from your own website.

> Note: custom connectors / developer mode are gated to paid ChatGPT plans. If
> you are on the free plan, use Claude Desktop, Cursor, or your own site instead
> — the server does not care which client it serves.

---

## Deploy on Render (free)

Render needs three changes from a laptop setup: it assigns the port, it wipes
the disk, and it needs a health check. All three are handled — see
**[DEPLOY-RENDER.md](DEPLOY-RENDER.md)** for the click-by-click version, and
`render.yaml` for the Blueprint.

The short version:

1. On your laptop: `python -m yt_mcp.auth` then `python -m yt_mcp.auth --print-env`.
2. Push the repo to GitHub (`.gitignore` keeps secrets out).
3. Render → **New → Blueprint** → pick the repo. Paste the values it asks for.
4. Endpoint: `https://<service>.onrender.com/mcp`, health: `/healthz`.

Secrets live in Render's **Environment** tab, never in the repo:

| Variable | Value |
|---|---|
| `YT_MCP_CLIENT_ID` | `installed.client_id` from your `client_secret_*.json` |
| `YT_MCP_CLIENT_SECRET` | `installed.client_secret` from the same file |
| `YT_MCP_TOKEN_JSON` | the single line from `--print-env` |
| `YT_MCP_HTTP_PATH` | `/mcp`, or a long random path for header-less clients |
| `YT_MCP_BEARER_TOKEN` | optional shared secret (`openssl rand -hex 32`) |
| `YT_MCP_ALLOWED_HOSTS` | optional Host allow-list; blank turns the check off |

Render-specific behaviour worth knowing: the free plan **spins down after 15
minutes idle** (~1 min to wake), the **disk is ephemeral** so the token must
come from `YT_MCP_TOKEN_JSON`, and the server binds `0.0.0.0:$PORT`
automatically.

The shared secret is accepted as `Authorization: Bearer <token>`,
`Authorization: Api-Key <token>`, a bare `Authorization: <token>`,
`X-API-Key: <token>` or `X-Auth-Token: <token>`, so a client's "API key" mode
works as-is. The MCP SDK's DNS-rebinding guard only accepts `localhost` as a Host header,
which is why a deployed service answers `421 Invalid Host header` unless it is
configured — v1.3.0 turns that check off for public deployments and lets you
restore it with `YT_MCP_ALLOWED_HOSTS`.

Every request is logged as `mcp request: <METHOD> <path> -> <result>
(auth=<scheme>)`, which tells you from Render's Logs tab whether the connector
reached the server and how it sent the key. See
[DEPLOY-RENDER.md](DEPLOY-RENDER.md#troubleshooting-the-connector-says-no-tools-available).

## Deploying with Docker

```bash
docker build -t yt-mcp .
docker run -p 8000:8000 --env-file .env -v "$PWD/data:/data" yt-mcp
```

Or `docker compose up -d`. The token lives at `/data/token.json`; mount that
volume or, on hosts with an ephemeral disk, paste the token file's contents into
`YT_MCP_TOKEN_JSON` and skip the volume.

---

## Caveats you should know

- **Refresh tokens expire in 7 days while the Google app is in "Testing".**
  Two ways out: (a) run `python -m yt_mcp.auth` again each week, or (b) publish
  the app (OAuth consent screen → **Publish app**). Publishing with the
  `youtube` scope normally triggers Google verification for public use, but for
  your own account it keeps working in the meantime with an "unverified app"
  warning. There is no free way to skip the consent screen entirely.
- **Client timeouts.** A 500 MB upload can take several minutes; some chat
  clients time out a tool call at 30–60 s. Prefer `upload_video_from_url` on a
  server you control, keep videos small, or call the server from your own
  backend where you set the timeout.
- **Unverified-app warning.** Users will see "Google hasn't verified this app"
  once. That is expected for a personal app; click *Advanced → Go to app*.
- **Custom thumbnails** need a verified channel (phone verification at
  youtube.com/verify).
- **`delete_video` is permanent.** The tool refuses unless `confirm=true` is
  passed, and the server's instructions tell the model to ask the user first.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `No YouTube token found` | Run `python -m yt_mcp.auth`; check `YT_MCP_TOKEN_FILE`. |
| `invalid_grant` on refresh | The 7-day Testing expiry — re-run the auth command. |
| `quotaExceeded` | 6 uploads/day used. Wait for midnight PT or request a free quota increase. |
| `The request is missing a valid API key` | YouTube Data API v3 is not enabled on the project. |
| `403 accessNotConfigured` | Same as above, or the OAuth client is the wrong project. |
| 401 from the HTTP endpoint | Missing or wrong `Authorization: Bearer ...`. |
| Connector URL rejected | Must be HTTPS and publicly reachable; tunnels and free hosts work. |

## Layout

```
yt_mcp/config.py       settings from environment variables, $PORT for Render
yt_mcp/auth.py         OAuth consent flow, token refresh, --print-env
yt_mcp/youtube.py      API wrapper: resumable upload with retry, URL download, CRUD
yt_mcp/server.py       the 12 MCP tools
yt_mcp/__main__.py     stdio / HTTP transports, bearer guard, /healthz, preflight
tests/smoke.py         protocol-level tests (no YouTube account needed)
render.yaml            Render Blueprint (free plan, health check, secret prompts)
DEPLOY-RENDER.md       step-by-step Render deployment guide
```

Run the tests:

```bash
python tests/smoke.py     # 51 checks: stdio, HTTP, auth headers, path fallback, Host header, token parsing, upload, download
```

## Licence

MIT — do what you like with it.
