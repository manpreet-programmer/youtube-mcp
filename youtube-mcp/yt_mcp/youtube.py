"""Thin, testable wrapper over the YouTube Data API v3.

Only what an upload workflow needs: resumable upload with retry, a URL download
path for when the file lives elsewhere, and the small read/update calls.
"""

from __future__ import annotations

import mimetypes
import os
import sys
import random
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from .auth import get_credentials
from .config import get_settings

RETRIABLE_STATUS = {500, 502, 503, 504}
MAX_RETRIES = 5

# YouTube category ids, so the model does not have to guess.
CATEGORIES = {
    "1": "Film & Animation",
    "2": "Autos & Vehicles",
    "10": "Music",
    "15": "Pets & Animals",
    "17": "Sports",
    "19": "Travel & Events",
    "20": "Gaming",
    "22": "People & Blogs",
    "23": "Comedy",
    "24": "Entertainment",
    "25": "News & Politics",
    "26": "Howto & Style",
    "27": "Education",
    "28": "Science & Technology",
    "29": "Nonprofits & Activism",
}


def service():
    """Build an authenticated YouTube client. Cheap enough to call per tool."""
    return build(
        "youtube",
        "v3",
        credentials=get_credentials(),
        cache_discovery=False,
    )


def describe_http_error(exc: HttpError) -> str:
    """Turn a googleapiclient error into something a user can act on."""
    status = getattr(exc.resp, "status", None)
    reason = ""
    try:
        import json

        payload = json.loads(exc.content.decode("utf-8", "replace"))
        err = payload.get("error", {})
        reason = err.get("message", "")
        errors = err.get("errors") or []
        if errors:
            reason = f"{reason} [{errors[0].get('reason', '')}]"
    except Exception:  # noqa: BLE001 - best effort only
        reason = str(exc)

    if status == 403 and "quota" in reason.lower():
        return (
            f"YouTube API quota exceeded ({reason}). The free daily quota is "
            "10,000 units; one upload costs 1,600, so roughly 6 uploads per day. "
            "It resets at midnight Pacific Time. Request more for free at "
            "https://support.google.com/youtube/contact/yt_api_form"
        )
    if status == 401:
        return (
            f"Not authorised ({reason}). Re-run `python -m yt_mcp.auth` to grant "
            "fresh access."
        )
    return f"YouTube API error {status}: {reason}"


def guess_mimetype(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith(("video/", "application/octet-stream")):
        return guessed
    return "video/*"


@contextmanager
def downloaded(url: str) -> Iterator[Path]:
    """Stream a remote video to a temp file and yield its path.

    The MCP client only sends text, so a chatbot that has a video URL needs the
    server to fetch the bytes itself.
    """
    try:
        import httpx
    except ImportError:  # newer MCP SDKs ship httpx2 instead
        import httpx2 as httpx  # type: ignore[no-redef]

    settings = get_settings()
    suffix = ""
    match = re.search(r"\.(mp4|mov|mkv|webm|avi|flv|m4v)(?:\?|$)", url, re.I)
    if match:
        suffix = f".{match.group(1).lower()}"

    fd, tmp_name = tempfile.mkstemp(prefix="yt-mcp-", suffix=suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with httpx.stream(
            "GET", url, follow_redirects=True, timeout=httpx.Timeout(60.0, read=None)
        ) as response:
            response.raise_for_status()
            written = 0
            with tmp_path.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                    written += len(chunk)
                    if written > settings.max_download_bytes:
                        raise RuntimeError(
                            f"Video is larger than the {settings.max_download_bytes // (1024 * 1024)} MB "
                            "download limit. Raise YT_MCP_MAX_DOWNLOAD_MB, or upload "
                            "from a local path instead."
                        )
                    handle.write(chunk)
        if written == 0:
            raise RuntimeError(f"The URL returned no data: {url}")
        yield tmp_path
    finally:
        tmp_path.unlink(missing_ok=True)


def _backoff(attempt: int) -> None:
    time.sleep(min(2 ** attempt + random.random(), 30))


def upload(
    path: Path,
    *,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy_status: str | None = None,
    category_id: str | None = None,
    made_for_kids: bool = False,
    publish_at: str | None = None,
    license: str = "youtube",
    notify_subscribers: bool = True,
    language: str | None = None,
    default_audio_language: str | None = None,
) -> dict[str, Any]:
    """Resumable upload. Returns the created video resource."""
    settings = get_settings()

    if not path.exists():
        raise RuntimeError(f"File not found: {path}")
    if path.stat().st_size == 0:
        raise RuntimeError(f"File is empty: {path}")

    privacy = (privacy_status or settings.default_privacy).lower()
    if privacy not in {"public", "private", "unlisted"}:
        raise RuntimeError(
            f"privacy_status must be public, private or unlisted, got {privacy!r}"
        )
    if publish_at and privacy != "private":
        raise RuntimeError(
            "publish_at (scheduled publish) requires privacy_status='private'."
        )

    category = str(category_id or settings.default_category_id)
    if category not in CATEGORIES:
        raise RuntimeError(
            f"Unknown category_id {category!r}. Valid ids: "
            + ", ".join(f"{k}={v}" for k, v in CATEGORIES.items())
        )

    snippet: dict[str, Any] = {
        "title": title[:100],
        "description": description[:5000],
        "categoryId": category,
    }
    if tags:
        # YouTube rejects a single tag over 30 chars or 500 chars in total.
        clean = [t.strip()[:30] for t in tags if t.strip()][:30]
        if clean:
            snippet["tags"] = clean
    if language:
        snippet["defaultLanguage"] = language
    if default_audio_language:
        snippet["defaultAudioLanguage"] = default_audio_language

    status: dict[str, Any] = {
        "privacyStatus": privacy,
        "selfDeclaredMadeForKids": bool(made_for_kids),
        "license": license if license in {"youtube", "creativeCommon"} else "youtube",
    }
    if publish_at:
        status["publishAt"] = publish_at

    media = MediaFileUpload(
        str(path),
        mimetype=guess_mimetype(path),
        chunksize=settings.chunk_size,
        resumable=True,
    )

    request = service().videos().insert(
        part="snippet,status",
        body={"snippet": snippet, "status": status},
        media_body=media,
        notifySubscribers=bool(notify_subscribers),
    )

    response: dict[str, Any] | None = None
    attempt = 0
    while response is None:
        try:
            progress, response = request.next_chunk()
            if progress is not None:
                pct = int(progress.progress() * 100)
                print(f"  upload {pct}%", file=sys.stderr, flush=True)
        except HttpError as exc:
            if getattr(exc.resp, "status", None) in RETRIABLE_STATUS and attempt < MAX_RETRIES:
                attempt += 1
                _backoff(attempt)
                continue
            raise RuntimeError(describe_http_error(exc)) from exc
        except (ConnectionError, TimeoutError, OSError) as exc:
            if attempt < MAX_RETRIES:
                attempt += 1
                _backoff(attempt)
                continue
            raise RuntimeError(f"Upload failed after {MAX_RETRIES} retries: {exc}") from exc

    return response


def set_thumbnail(video_id: str, image_path: Path) -> dict[str, Any]:
    if not image_path.exists():
        raise RuntimeError(f"Thumbnail not found: {image_path}")
    if image_path.stat().st_size > 2 * 1024 * 1024:
        raise RuntimeError("Thumbnail must be under 2 MB (YouTube's limit).")

    media = MediaFileUpload(str(image_path), mimetype="image/png", resumable=False)
    try:
        return (
            service()
            .thumbnails()
            .set(videoId=video_id, media_body=media)
            .execute()
        )
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc


def get_video(video_id: str) -> dict[str, Any]:
    try:
        response = (
            service()
            .videos()
            .list(part="snippet,status,processingDetails,statistics", id=video_id)
            .execute()
        )
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc
    items = response.get("items", [])
    if not items:
        raise RuntimeError(f"No video found with id {video_id!r}.")
    return items[0]


def uploads_playlist_id() -> str:
    try:
        response = service().channels().list(part="contentDetails", mine=True).execute()
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc
    items = response.get("items", [])
    if not items:
        raise RuntimeError("This Google account has no YouTube channel.")
    return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]


def list_my_videos(max_results: int = 25) -> list[dict[str, Any]]:
    playlist = uploads_playlist_id()
    try:
        response = (
            service()
            .playlistItems()
            .list(
                part="snippet,contentDetails,status",
                playlistId=playlist,
                maxResults=max(1, min(int(max_results), 50)),
            )
            .execute()
        )
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc

    out = []
    for item in response.get("items", []):
        snippet = item.get("snippet", {})
        out.append(
            {
                "video_id": item.get("contentDetails", {}).get("videoId"),
                "title": snippet.get("title"),
                "published_at": snippet.get("publishedAt"),
                "privacy_status": item.get("status", {}).get("privacyStatus"),
                "url": "https://youtu.be/"
                + str(item.get("contentDetails", {}).get("videoId")),
            }
        )
    return out


def update_video(video_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Patch-style update: read the current resource, merge, then update.

    videos.update replaces the whole part it is given, so an unmerged call
    silently wipes the fields you did not send.
    """
    current = get_video(video_id)
    snippet = dict(current.get("snippet", {}))
    status = dict(current.get("status", {}))

    for key in ("title", "description", "tags", "categoryId", "defaultLanguage"):
        if key in changes and changes[key] is not None:
            snippet[key] = changes[key]
    for key in ("privacyStatus", "selfDeclaredMadeForKids", "license", "embeddable"):
        if key in changes and changes[key] is not None:
            status[key] = changes[key]
    if changes.get("publishAt"):
        status["publishAt"] = changes["publishAt"]
        status["privacyStatus"] = "private"

    # These keys are read-only on update and make the API reject the call.
    for junk in ("publishedAt", "channelId", "thumbnails", "localized"):
        snippet.pop(junk, None)

    body = {"id": video_id, "snippet": snippet, "status": status}
    try:
        return service().videos().update(part="snippet,status", body=body).execute()
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc


def delete_video(video_id: str) -> dict[str, Any]:
    try:
        service().videos().delete(id=video_id).execute()
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc
    return {"deleted": True, "video_id": video_id}


def add_to_playlist(video_id: str, playlist_id: str) -> dict[str, Any]:
    body = {
        "snippet": {
            "playlistId": playlist_id,
            "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }
    }
    try:
        return (
            service()
            .playlistItems()
            .insert(part="snippet", body=body)
            .execute()
        )
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc


def list_playlists() -> list[dict[str, Any]]:
    try:
        response = (
            service()
            .playlists()
            .list(part="snippet,contentDetails", mine=True, maxResults=50)
            .execute()
        )
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc
    return [
        {
            "playlist_id": item["id"],
            "title": item["snippet"]["title"],
            "items": item.get("contentDetails", {}).get("itemCount"),
        }
        for item in response.get("items", [])
    ]


def create_playlist(title: str, description: str = "", privacy: str = "private") -> dict[str, Any]:
    body = {
        "snippet": {"title": title, "description": description},
        "status": {"privacyStatus": privacy},
    }
    try:
        return service().playlists().insert(part="snippet,status", body=body).execute()
    except HttpError as exc:
        raise RuntimeError(describe_http_error(exc)) from exc
