"""The MCP server: tool definitions the chatbot actually calls."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, Callable

from mcp.server.mcpserver import MCPServer

from . import __version__
from . import youtube as yt
from .auth import token_summary
from .config import get_settings

INSTRUCTIONS = """\
This server uploads videos to a YouTube channel and manages the uploaded videos.

Typical flow:
1. Call `upload_video` with a local file path, or `upload_video_from_url` when you
   only have a link.
2. Uploads default to privacy_status="private" so nothing goes public by accident.
   Set "public" or "unlisted" only when the user asked for it.
3. Check processing with `get_video_status` a minute after uploading; a new video
   is "uploaded" then "processing" before it is playable.
4. The free YouTube API quota is 10,000 units per day and one upload costs 1,600
   units, so about 6 uploads a day. If a call fails with a quota error, tell the
   user and stop retrying until the quota resets at midnight Pacific Time.
"""

mcp = MCPServer(
    name="youtube-uploader",
    version=__version__,
    instructions=INSTRUCTIONS,
)


def tool_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return a readable JSON error instead of crashing the tool call."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return json.dumps(fn(*args, **kwargs), indent=2, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - the model must see the reason
            return json.dumps(
                {"ok": False, "error": str(exc), "error_type": type(exc).__name__},
                indent=2,
                ensure_ascii=False,
            )

    return wrapper


def _upload_result(video: dict[str, Any]) -> dict[str, Any]:
    video_id = video.get("id", "")
    status = video.get("status", {})
    return {
        "ok": True,
        "video_id": video_id,
        "url": f"https://youtu.be/{video_id}",
        "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
        "title": video.get("snippet", {}).get("title"),
        "privacy_status": status.get("privacyStatus"),
        "upload_status": status.get("uploadStatus"),
        "publish_at": status.get("publishAt"),
        "note": "Processing can take a few minutes for HD. "
        "Call get_video_status to check.",
    }


@mcp.tool(
    name="youtube_auth_status",
    description="Check whether the server can act on the YouTube channel: token "
    "state, scopes, and the channel it uploads to.",
)
@tool_errors
def youtube_auth_status() -> str:
    info = token_summary()
    if not info.get("authorized"):
        return {"ok": False, **info}

    channel = yt.service().channels().list(part="snippet,statistics", mine=True).execute()
    items = channel.get("items", [])
    if not items:
        return {"ok": False, **info, "error": "Token works but the account has no channel."}

    ch = items[0]
    return {
        "ok": True,
        **info,
        "channel": {
            "id": ch["id"],
            "title": ch["snippet"]["title"],
            "subscribers": ch.get("statistics", {}).get("subscriberCount"),
            "videos": ch.get("statistics", {}).get("videoCount"),
        },
        "quota_note": "Free tier: 10,000 units/day, one upload = 1,600 units "
        "(about 6 uploads/day).",
    }


@mcp.tool(
    name="upload_video",
    description="Upload a video file that already exists on the machine running "
    "this server. Costs 1,600 quota units. Defaults to private.",
)
@tool_errors
def upload_video(
    video_path: str,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy_status: str = "private",
    category_id: str = "",
    made_for_kids: bool = False,
    publish_at: str = "",
    playlist_id: str = "",
    thumbnail_path: str = "",
    notify_subscribers: bool = True,
) -> str:
    """Upload from a local path.

    Args:
        video_path: Absolute path to the video file (mp4, mov, mkv, webm...).
        title: Video title, max 100 characters.
        description: Description, max 5000 characters.
        tags: Optional keyword tags.
        privacy_status: public, private or unlisted.
        category_id: YouTube category id, e.g. 27 for Education, 28 for Science
            & Technology, 22 for People & Blogs, 10 for Music, 20 for Gaming.
        made_for_kids: Set true only if the video is directed at children.
        publish_at: RFC 3339 timestamp to schedule a premiere, e.g.
            "2026-12-25T10:00:00Z". Requires privacy_status="private".
        playlist_id: Optional playlist to add the video to after upload.
        thumbnail_path: Optional local image to use as the thumbnail.
        notify_subscribers: Whether subscribers get a notification.
    """
    path = Path(video_path).expanduser()
    if not path.is_absolute():
        raise RuntimeError(f"video_path must be an absolute path, got {video_path!r}")

    video = yt.upload(
        path,
        title=title,
        description=description,
        tags=tags,
        privacy_status=privacy_status,
        category_id=category_id or None,
        made_for_kids=made_for_kids,
        publish_at=publish_at or None,
        notify_subscribers=notify_subscribers,
    )
    result = _upload_result(video)

    if playlist_id:
        try:
            yt.add_to_playlist(result["video_id"], playlist_id)
            result["playlist_id"] = playlist_id
        except Exception as exc:  # noqa: BLE001 - upload already succeeded
            result["playlist_warning"] = str(exc)

    if thumbnail_path:
        try:
            yt.set_thumbnail(result["video_id"], Path(thumbnail_path).expanduser())
            result["thumbnail"] = "set"
        except Exception as exc:  # noqa: BLE001
            result["thumbnail_warning"] = str(exc)

    return result


@mcp.tool(
    name="upload_video_from_url",
    description="Upload a video the server must fetch itself from a public URL "
    "(mp4/mov/webm link, S3 or CDN link, Google Drive direct link). Use this when "
    "the video is not a file on the server. Costs 1,600 quota units.",
)
@tool_errors
def upload_video_from_url(
    video_url: str,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy_status: str = "private",
    category_id: str = "",
    made_for_kids: bool = False,
    publish_at: str = "",
    playlist_id: str = "",
    notify_subscribers: bool = True,
) -> str:
    """Download the video to a temp file, upload it, then delete the temp file."""
    with yt.downloaded(video_url) as path:
        video = yt.upload(
            path,
            title=title,
            description=description,
            tags=tags,
            privacy_status=privacy_status,
            category_id=category_id or None,
            made_for_kids=made_for_kids,
            publish_at=publish_at or None,
            notify_subscribers=notify_subscribers,
        )
    result = _upload_result(video)

    if playlist_id:
        try:
            yt.add_to_playlist(result["video_id"], playlist_id)
            result["playlist_id"] = playlist_id
        except Exception as exc:  # noqa: BLE001
            result["playlist_warning"] = str(exc)

    return result


@mcp.tool(
    name="get_video_status",
    description="Get one video's title, privacy, processing status and view "
    "count. Use it to confirm an upload finished processing.",
)
@tool_errors
def get_video_status(video_id: str) -> str:
    video = yt.get_video(video_id)
    snippet = video.get("snippet", {})
    status = video.get("status", {})
    processing = video.get("processingDetails", {})
    stats = video.get("statistics", {})
    return {
        "ok": True,
        "video_id": video.get("id"),
        "title": snippet.get("title"),
        "privacy_status": status.get("privacyStatus"),
        "upload_status": status.get("uploadStatus"),
        "processing_status": processing.get("processingStatus"),
        "processing_parts": processing.get("processingProgress"),
        "duration": video.get("contentDetails", {}).get("duration"),
        "views": stats.get("viewCount"),
        "likes": stats.get("likeCount"),
        "url": f"https://youtu.be/{video.get('id')}",
    }


@mcp.tool(
    name="list_my_videos",
    description="List the most recent videos on the channel with their privacy "
    "status and ids.",
)
@tool_errors
def list_my_videos(max_results: int = 25) -> str:
    videos = yt.list_my_videos(max_results=max_results)
    return {"ok": True, "count": len(videos), "videos": videos}


@mcp.tool(
    name="update_video",
    description="Change an existing video's title, description, tags, category, "
    "privacy or scheduled publish time. Only the fields you pass are changed.",
)
@tool_errors
def update_video(
    video_id: str,
    title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    privacy_status: str = "",
    category_id: str = "",
    made_for_kids: bool | None = None,
    publish_at: str = "",
) -> str:
    changes: dict[str, Any] = {}
    if title:
        changes["title"] = title[:100]
    if description:
        changes["description"] = description[:5000]
    if tags is not None:
        changes["tags"] = [t.strip()[:30] for t in tags if t.strip()][:30]
    if privacy_status:
        changes["privacyStatus"] = privacy_status
    if category_id:
        changes["categoryId"] = category_id
    if made_for_kids is not None:
        changes["selfDeclaredMadeForKids"] = made_for_kids
    if publish_at:
        changes["publishAt"] = publish_at
    if not changes:
        raise RuntimeError("No changes given. Pass at least one field to update.")

    video = yt.update_video(video_id, changes)
    return {
        "ok": True,
        "video_id": video.get("id"),
        "title": video.get("snippet", {}).get("title"),
        "privacy_status": video.get("status", {}).get("privacyStatus"),
        "updated_fields": sorted(changes),
    }


@mcp.tool(
    name="set_thumbnail",
    description="Set a custom thumbnail on an existing video (PNG or JPG, under "
    "2 MB). The channel must be verified for custom thumbnails.",
)
@tool_errors
def set_thumbnail(video_id: str, image_path: str) -> str:
    yt.set_thumbnail(video_id, Path(image_path).expanduser())
    return {"ok": True, "video_id": video_id, "thumbnail": "set"}


@mcp.tool(
    name="delete_video",
    description="Permanently delete a video from the channel. Irreversible: only "
    "call it when the user has explicitly asked to delete this exact video.",
)
@tool_errors
def delete_video(video_id: str, confirm: bool = False) -> str:
    if not confirm:
        return {
            "ok": False,
            "error": "Deletion is permanent. Call again with confirm=true once the "
            "user has agreed to delete this video.",
        }
    return {"ok": True, **yt.delete_video(video_id)}


@mcp.tool(
    name="list_playlists",
    description="List the channel's playlists with their ids, for grouping "
    "uploads.",
)
@tool_errors
def list_playlists() -> str:
    playlists = yt.list_playlists()
    return {"ok": True, "count": len(playlists), "playlists": playlists}


@mcp.tool(
    name="create_playlist",
    description="Create a new playlist on the channel and return its id.",
)
@tool_errors
def create_playlist(
    title: str, description: str = "", privacy: str = "private"
) -> str:
    playlist = yt.create_playlist(title, description=description, privacy=privacy)
    return {
        "ok": True,
        "playlist_id": playlist.get("id"),
        "title": playlist.get("snippet", {}).get("title"),
        "url": f"https://www.youtube.com/playlist?list={playlist.get('id')}",
    }


@mcp.tool(
    name="add_video_to_playlist",
    description="Add an existing video to an existing playlist.",
)
@tool_errors
def add_video_to_playlist(video_id: str, playlist_id: str) -> str:
    item = yt.add_to_playlist(video_id, playlist_id)
    return {"ok": True, "playlist_item_id": item.get("id"), "video_id": video_id}


@mcp.tool(
    name="youtube_categories",
    description="List the valid YouTube category ids, so you can pick the right "
    "category_id for an upload.",
)
@tool_errors
def youtube_categories() -> str:
    settings = get_settings()
    return {
        "ok": True,
        "default": settings.default_category_id,
        "categories": yt.CATEGORIES,
    }
