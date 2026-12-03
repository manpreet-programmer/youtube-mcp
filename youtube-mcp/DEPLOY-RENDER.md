# Deploying yt-mcp on Render (free tier)

This is the version tuned for Render: the server reads its port from `PORT`,
keeps no state on disk, and takes every credential from environment variables.

Everything below is free. One free web service uses 750 instance hours a month,
enough for one service running all month.

---

## 0. What changes on Render, and why

| Render fact | What the project does about it |
|---|---|
| Render sets `PORT` (default `10000`) and routes to it | `yt_mcp/config.py` reads `YT_MCP_HTTP_PORT`, then `PORT`, then `8000` |
| The service must bind `0.0.0.0` | default host is `0.0.0.0` |
| The disk is **ephemeral** — wiped on every deploy, restart and sleep | the token is passed in `YT_MCP_TOKEN_JSON`, never as a file |
| Free services **spin down after 15 min idle** and take ~1 min to wake | `/healthz` exists for the health check; see [Keeping it awake](#keeping-it-awake) |
| No file uploads into the service | use `upload_video_from_url` — the server fetches the video itself |

---

## 1. Get the four values (on your own machine, once)

```bash
cd youtube-mcp
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# a) Authorise your channel; a browser opens
python -m yt_mcp.auth

# b) Write the token to a file (do not copy from the terminal: a wrapped
#    line truncates, and a truncated value fails later with a confusing error)
python -m yt_mcp.auth --print-env --out token.txt

# c) Prove the file is usable before you paste it anywhere
python -m yt_mcp.auth --verify token.txt
```

Step (c) must print `OK: usable token JSON` with a `refresh_token present: yes`
line. If it prints `FAIL`, the file is wrong and pasting it will only produce
another error — fix it here first.

Then open `token.txt` in a text editor, select the whole single line, and paste
that into Render. Do not paste from the terminal: long lines wrap, and copying a
wrapped line usually truncates it.

You now have:

1. **`YT_MCP_CLIENT_ID`** — from the `client_secret_*.json` you downloaded from
   Google Cloud (`installed.client_id`).
2. **`YT_MCP_CLIENT_SECRET`** — `installed.client_secret` from the same file.
3. **`YT_MCP_TOKEN_JSON`** — the single line `--print-env` printed.
4. **`YT_MCP_BEARER_TOKEN`** — make one with `openssl rand -hex 32` (optional,
   see step 4).

> Do the authorisation on your laptop, not on Render. The browser step needs a
> browser, and a token file written inside a Render container disappears on the
> next deploy.

---

## 2. Push the code to GitHub

Render deploys from a Git repo.

```bash
cd youtube-mcp
git init && git add . && git commit -m "yt-mcp for Render"
git remote add origin https://github.com/<you>/yt-mcp.git
git push -u origin main
```

`.gitignore` already excludes `.env`, `token.json`, `client_secret_*.json` and
`data/`, so no secret goes up.

---

## 3. Create the service

**Option A — Blueprint (uses `render.yaml`, recommended)**

1. Render Dashboard → **New → Blueprint** → pick the repo → **Apply**.
2. Render prompts for each `sync: false` variable. Paste the values from step 1.
3. It builds (`pip install -r requirements.txt`) and starts.

**Option B — manual web service**

| Field | Value |
|---|---|
| Type | Web Service |
| Runtime | Python 3 |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `python -m yt_mcp --transport http --host 0.0.0.0 --port $PORT` |
| Health Check Path | `/healthz` |
| Plan | Free |

Then add the same environment variables under **Environment**.

> **Secrets go in Render's Environment tab, never in `render.yaml` or the code.**
> `render.yaml` only names the variables; the values live in Render and are
> encrypted at rest there. Anything committed to a public repo is public forever.

---

## 4. Check it came up

```bash
curl https://<your-service>.onrender.com/healthz
# {"status":"ok","server":"youtube-uploader","version":"1.3.3","auth_required":true,"mcp_path":"/mcp"}
```

Then read the **Logs** tab. On boot you should see:

```
yt-mcp 1.3.3 | transport=http | token=/data/token.json | render
yt-mcp configuration looks complete.
yt-mcp listening on http://0.0.0.0:10000/mcp
public endpoint: https://<your-service>.onrender.com/mcp
```

If it says **"yt-mcp is up but not ready"**, the missing item is listed under it —
usually `YT_MCP_TOKEN_JSON` not pasted, or `YT_MCP_CLIENT_ID`/`SECRET` swapped.

A real end-to-end test: call `youtube_auth_status` from your MCP client. It
returns your channel title. That proves the token, the client ID and the
network path in one call.

---

## 5. Connect your chatbot

Your endpoint is:

```
https://<your-service>.onrender.com/mcp
```

**Clients that can send headers** (your own website backend, Claude Code,
Cursor, LangChain / OpenAI Agents SDK):

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import httpx2

HEADERS = {"Authorization": "Bearer <YT_MCP_BEARER_TOKEN>"}
async with httpx2.AsyncClient(headers=HEADERS, timeout=120) as http:
    async with streamable_http_client("https://<svc>.onrender.com/mcp", http_client=http) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            print(await session.call_tool("youtube_auth_status", {}))
```

**ChatGPT connectors / clients that cannot send headers:** set
`YT_MCP_HTTP_PATH` to a long random path instead, e.g.
`/mcp/8f3c1d9a4b7e2f60a5c3d1e9b4a7c2f8`, redeploy, and paste the full URL
`https://<svc>.onrender.com/mcp/8f3c...` into the connector. Treat that URL as a
password.

---

---

## Troubleshooting: the connector says "no tools available"

The Render **Logs** tab now names the cause. Read the last line that starts with
`mcp request:`.

| Log line | Meaning | Fix |
|---|---|---|
| `POST / -> treated as /mcp` | Your connector URL has no `/mcp` on the end | Works anyway now, but add `/mcp` to be tidy |
| `POST /mcp -> 401 (auth=none)` | The client sent no key | Paste the key into the connector's auth field |
| `POST /mcp -> 401 (auth=bearer)` | Key sent, but it does not match | The value in Render and the value in the connector differ, or the redeploy has not finished |
| `POST /mcp -> 404 (wrong path)` | URL path is something else entirely | Use `https://<svc>.onrender.com/mcp` |
| `-> ok (auth=x-api-key)` then a client error | Auth fine, problem is elsewhere | Check the next lines for a 500 |
| `youtube_token_valid: false` in `/healthz` | The token variable is set but unusable; `youtube_token_problem` says why | Re-paste the single line from `python -m yt_mcp.auth --print-env` |
| `not valid JSON (Expecting value at character 0)` | The value is a placeholder, or the paste lost its first `{` | Paste the whole line, no quotes, no `YT_MCP_TOKEN_JSON=` prefix |
| `421 Invalid Host header` | You are on v1.2.0 or older: the MCP SDK only allows `localhost` as a Host header | Update to v1.3.0, which disables that check for public deployments |

Nothing in the log at all when you press Refresh means the request never left the
client: wrong URL, or the free instance is asleep (hit `/healthz` first, wait
~50 s).

**Accepted auth headers** — the server takes the shared secret in any of these,
so "API key" mode in most clients works without changes:

```
Authorization: Bearer <token>
Authorization: Api-Key <token>
Authorization: <token>
X-API-Key: <token>
Api-Key: <token>
X-Auth-Token: <token>
```

Query-string keys (`?api_key=`) are deliberately **not** accepted: they leak into
logs and browser history.

**Host-header allow-list (optional).** v1.3.0 turns the SDK's DNS-rebinding check
off by default, because a public Render URL is never `localhost` and the shared
secret already guards the endpoint. To switch the check back on with an explicit
list, set `YT_MCP_ALLOWED_HOSTS` to comma-separated hosts:

```bash
YT_MCP_ALLOWED_HOSTS=yt-mcp.onrender.com,yt-mcp.example.com
```

Anything not on that list then gets `421`, which is the correct behaviour if you
want to reject unexpected hostnames.

**Checking the token without the connector.** `/healthz` now reports
`youtube_token_valid` (true/false) and `youtube_token_problem` (a one-line
reason). Open it in a browser after each change — that is faster than a
round trip through the chat client. The server also tolerates the usual paste
accidents: surrounding quotes, a pasted `YT_MCP_TOKEN_JSON=` prefix, a
byte-order mark, and smart quotes.

**Quick isolation test.** Set `YT_MCP_BEARER_TOKEN` to an empty string, redeploy,
and set the connector's authentication to *None*. If the tools appear, the
problem was the auth header, not the URL. Add the key back once you have
confirmed the path.

## Keeping it awake

A free service spins down after 15 minutes with no traffic, and the next request
waits ~1 minute. That matters for an MCP client, which will usually give up
before the container wakes.

Cheap fixes, all free:

- A pinger hitting `https://<svc>.onrender.com/healthz` every 10 minutes
  (cron-job.org, UptimeRobot free tier, or a GitHub Actions schedule).
- Or upgrade the service to the cheapest paid instance, which never sleeps.

Note that 750 instance hours/month is roughly one always-on service, so a pinger
will use most of the free allowance. That is expected.

---

## Gotchas specific to this setup

- **7-day token expiry.** While your Google Cloud app is in *Testing* status the
  refresh token dies after 7 days. Fix: OAuth consent screen → **Publish app**,
  or re-run `python -m yt_mcp.auth --print-env` and update `YT_MCP_TOKEN_JSON`
  weekly.
- **~6 uploads a day.** YouTube's free quota is 10,000 units/day; one upload is
  1,600. Resets midnight Pacific.
- **Long uploads.** A big file can outlast a proxy or client timeout. Prefer
  smaller files, or call the server from your own backend where you control the
  timeout.
- **Memory.** Free instances have 512 MB. The URL download streams to a temp
  file, so the video is not held in RAM, but keep `YT_MCP_MAX_DOWNLOAD_MB`
  sensible (default 2048).
- **Logs are your friend.** `print` in a tool goes to stderr, which Render shows
  in the Logs tab; nothing is written to stdout, because stdout carries the MCP
  protocol stream.
