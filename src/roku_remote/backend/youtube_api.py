"""YouTube metadata from public oEmbed and the official Data API."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from roku_remote.backend.errors import RokuError
from roku_remote.backend.secure_store import redact

OEMBED_URL = "https://www.youtube.com/oembed"
DATA_API = "https://www.googleapis.com/youtube/v3"
READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"


@dataclass(frozen=True)
class YoutubeVideo:
    video_id: str
    title: str
    description: str = ""
    channel_title: str = ""
    made_for_kids: bool | None = None
    source: str = ""


class YoutubeMetadataClient:
    def __init__(self, opener=None) -> None:
        self._opener = opener or urllib.request.urlopen
        self._cache: dict[str, YoutubeVideo] = {}

    def oembed(self, video_id: str) -> YoutubeVideo | None:
        if not video_id:
            return None
        cached = self._cache.get(f"oembed:{video_id}")
        if cached is not None:
            return cached
        query = urllib.parse.urlencode(
            {"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"}
        )
        try:
            payload = self._get_json(f"{OEMBED_URL}?{query}")
        except RokuError:
            return None
        title = str(payload.get("title") or "").strip()
        if not title:
            return None
        video = YoutubeVideo(
            video_id=video_id,
            title=title,
            channel_title=str(payload.get("author_name") or "").strip(),
            description="",
            source="youtube-oembed",
        )
        self._cache[f"oembed:{video_id}"] = video
        return video

    def data_api_video(self, video_id: str, access_token: str) -> YoutubeVideo | None:
        if not video_id or not access_token:
            return None
        cached = self._cache.get(f"api:{video_id}")
        if cached is not None:
            return cached
        query = urllib.parse.urlencode(
            {
                "part": "snippet,status,contentDetails,topicDetails",
                "id": video_id,
            }
        )
        try:
            payload = self._get_json(
                f"{DATA_API}/videos?{query}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except RokuError:
            return None
        items = payload.get("items") or []
        if not items:
            return None
        item = items[0]
        snippet = item.get("snippet") or {}
        status = item.get("status") or {}
        title = str(snippet.get("title") or "").strip()
        if not title:
            return None
        made = status.get("madeForKids")
        video = YoutubeVideo(
            video_id=video_id,
            title=title,
            description=str(snippet.get("description") or ""),
            channel_title=str(snippet.get("channelTitle") or ""),
            made_for_kids=bool(made) if made is not None else None,
            source="youtube-data-api",
        )
        self._cache[f"api:{video_id}"] = video
        return video

    def list_playlists(self, access_token: str) -> list[dict[str, str]]:
        return self._list_mine(access_token, "playlists", "snippet", mine=True)

    def list_subscriptions(self, access_token: str) -> list[dict[str, str]]:
        return self._list_mine(access_token, "subscriptions", "snippet", mine=True)

    def list_playlist_videos(self, access_token: str, playlist_id: str) -> list[YoutubeVideo]:
        query = urllib.parse.urlencode(
            {"part": "snippet,contentDetails", "playlistId": playlist_id, "maxResults": "25"}
        )
        payload = self._get_json(
            f"{DATA_API}/playlistItems?{query}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        videos: list[YoutubeVideo] = []
        for item in payload.get("items") or []:
            snippet = item.get("snippet") or {}
            details = item.get("contentDetails") or {}
            video_id = str(details.get("videoId") or snippet.get("resourceId", {}).get("videoId") or "")
            title = str(snippet.get("title") or "").strip()
            if not video_id or not title or title == "Deleted video":
                continue
            videos.append(
                YoutubeVideo(
                    video_id=video_id,
                    title=title,
                    description=str(snippet.get("description") or ""),
                    channel_title=str(snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle") or ""),
                    source="youtube-data-api",
                )
            )
        return videos

    def liked_playlist_id(self, access_token: str) -> str:
        query = urllib.parse.urlencode({"part": "contentDetails", "mine": "true"})
        payload = self._get_json(
            f"{DATA_API}/channels?{query}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        items = payload.get("items") or []
        if not items:
            return ""
        related = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {})
        likes = str(related.get("likes") or "")
        if likes in {"", "HL", "WL"}:
            return ""
        return likes

    def _list_mine(self, access_token: str, resource: str, part: str, mine: bool) -> list[dict[str, str]]:
        query = urllib.parse.urlencode({"part": part, "mine": "true" if mine else "false", "maxResults": "25"})
        payload = self._get_json(
            f"{DATA_API}/{resource}?{query}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        rows: list[dict[str, str]] = []
        for item in payload.get("items") or []:
            snippet = item.get("snippet") or {}
            rows.append(
                {
                    "id": str(item.get("id") or ""),
                    "title": str(snippet.get("title") or ""),
                    "channel": str(snippet.get("channelTitle") or ""),
                }
            )
        return rows

    def _get_json(self, url: str, headers: dict[str, str] | None = None) -> dict:
        request = urllib.request.Request(url, headers=headers or {})
        try:
            with self._opener(request, timeout=8) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RokuError(redact(f"YouTube request failed with HTTP {exc.code}.")) from exc
        except Exception as exc:
            raise RokuError("Could not reach YouTube for video information.") from exc
        if not isinstance(payload, dict):
            raise RokuError("YouTube returned data that could not be read.")
        return payload
