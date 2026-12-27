"""YouTube pairing, metadata, and account browsing for the remote backend."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from roku_remote.backend.content_sources import ContentHint
from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import YoutubeStatus, YoutubeTvStatus, YoutubeVideoInfo
from roku_remote.backend.playback_guard import YOUTUBE_APP_ID
from roku_remote.backend.secure_store import read_secret_json, write_secret_json, youtube_dir
from roku_remote.backend.youtube_api import YoutubeMetadataClient, YoutubeVideo
from roku_remote.backend.youtube_lounge import (
    FakeLoungeClient,
    LoungeClient,
    LoungeFinishWatch,
    LoungePlayback,
    PyYtLoungeClient,
    lounge_available,
)
from roku_remote.backend.youtube_oauth import GoogleOAuth

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class YoutubeService:
    def __init__(
        self,
        root: Path | None = None,
        *,
        lounge_factory: Callable[[str], LoungeClient] | None = None,
        metadata: YoutubeMetadataClient | None = None,
        oauth: GoogleOAuth | None = None,
    ) -> None:
        self.root = youtube_dir(root)
        self.lounge_factory = lounge_factory or _default_lounge_factory
        self.metadata = metadata or YoutubeMetadataClient()
        self.oauth = oauth or GoogleOAuth(root)
        self._clients: dict[str, LoungeClient] = {}
        self._watches: dict[str, LoungeFinishWatch] = {}
        self._errors: dict[str, str] = {}
        self._sign_in_url = ""
        self._restore_attempted: set[str] = set()

    def status(self, devices: list[tuple[str, str]]) -> YoutubeStatus:
        tvs = []
        for identity, name in devices:
            playback = self.playback(identity)
            video = self.lookup(playback.video_id) if playback.video_id else None
            tvs.append(
                YoutubeTvStatus(
                    identity=identity,
                    name=name,
                    paired=self.is_paired(identity),
                    connected=playback.connected,
                    video_id=playback.video_id,
                    title="" if video is None else video.title,
                    state=playback.state,
                    autoplay_enabled=playback.autoplay_enabled,
                    screen_name=playback.screen_name,
                    last_error=self._errors.get(identity, ""),
                )
            )
        return YoutubeStatus(
            lounge_available=lounge_available() or self._using_fake_lounge(),
            google_client_configured=self.oauth.client_configured(),
            google_signed_in=self.oauth.signed_in(),
            sign_in_url=self._sign_in_url,
            tvs=tuple(tvs),
        )

    def is_paired(self, identity: str) -> bool:
        return self._pairing_path(identity).exists()

    def lounge_connected(self, identity: str) -> bool:
        return self.playback(identity).connected

    def playback(self, identity: str) -> LoungePlayback:
        client = self._clients.get(identity)
        if client is None:
            return LoungePlayback()
        try:
            return client.playback()
        except Exception:
            return LoungePlayback()

    def pair(self, identity: str, code: str, *, disable_autoplay: bool) -> None:
        client = self._client(identity)
        try:
            state = client.pair(code)
            write_secret_json(self._pairing_path(identity), state)
            client.connect()
            if disable_autoplay:
                client.set_autoplay(False)
            self._errors.pop(identity, None)
            self._restore_attempted.add(identity)
        except RokuError as exc:
            self._errors[identity] = str(exc)
            raise
        except Exception as exc:
            message = "Could not pair YouTube on this TV."
            self._errors[identity] = message
            raise RokuError(message) from exc

    def disconnect(self, identity: str) -> None:
        client = self._clients.pop(identity, None)
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        path = self._pairing_path(identity)
        if path.exists():
            path.unlink()
        self._watches.pop(identity, None)
        self._errors.pop(identity, None)
        self._restore_attempted.discard(identity)

    def forget(self, identity: str) -> None:
        self.disconnect(identity)

    def restore_saved(self, identities: list[str]) -> None:
        for identity in identities:
            if identity in self._restore_attempted or not self.is_paired(identity):
                continue
            self._restore_attempted.add(identity)
            try:
                self._restore(identity)
            except RokuError as exc:
                self._errors[identity] = str(exc)

    def play(self, identity: str) -> None:
        self._require_connected(identity).play()

    def pause(self, identity: str) -> None:
        self._require_connected(identity).pause()

    def next_video(self, identity: str) -> None:
        self._require_connected(identity).next_video()
        self.reset_finish(identity)

    def previous_video(self, identity: str) -> None:
        self._require_connected(identity).previous_video()
        self.reset_finish(identity)

    def play_video(self, identity: str, video_id: str) -> None:
        cleaned = video_id.strip()
        if not VIDEO_ID.match(cleaned):
            raise RokuError("That YouTube video id is not valid.")
        self._require_connected(identity).play_video(cleaned)
        # A video started from this remote is not an autoplay finish.
        self.reset_finish(identity)

    def set_autoplay(self, identity: str, enabled: bool) -> None:
        self._require_connected(identity).set_autoplay(enabled)

    def apply_autoplay(self, identities: list[str], enabled: bool) -> None:
        for identity in identities:
            if not self.lounge_connected(identity):
                continue
            try:
                self.set_autoplay(identity, enabled)
            except RokuError as exc:
                self._errors[identity] = str(exc)

    def observe_finish(self, identity: str) -> str:
        playback = self.playback(identity)
        watch = self._watches.setdefault(identity, LoungeFinishWatch())
        return watch.observe(playback)

    def reset_finish(self, identity: str) -> None:
        watch = self._watches.get(identity)
        if watch is not None:
            watch.reset()

    def lookup(self, video_id: str) -> YoutubeVideo | None:
        if not video_id:
            return None
        token = ""
        if self.oauth.signed_in():
            try:
                token = self.oauth.access_token()
            except Exception:
                token = ""
        if token:
            found = self.metadata.data_api_video(video_id, token)
            if found is not None:
                return found
        return self.metadata.oembed(video_id)

    def content_hint(self, identity: str, channel_id: str, channel_name: str) -> ContentHint | None:
        if not _is_youtube_channel(channel_id, channel_name):
            return None
        playback = self.playback(identity)
        if not playback.connected or not playback.video_id:
            return None
        video = self.lookup(playback.video_id)
        extra = {
            "video_id": playback.video_id,
            "youtube_lounge": "connected",
        }
        position_ms = None if playback.position_s is None else int(playback.position_s * 1000)
        duration_ms = None if playback.duration_s is None else int(playback.duration_s * 1000)
        if video is None:
            return ContentHint(
                title=None,
                source="youtube-lounge",
                video_id=playback.video_id,
                extra=extra,
                playback_state=_roku_state(playback.state),
                position_ms=position_ms,
                duration_ms=duration_ms,
            )
        description = video.description
        if not description and video.channel_title:
            description = f"Channel: {video.channel_title}"
        extra["channel_title"] = video.channel_title
        if video.made_for_kids is not None:
            extra["made_for_kids"] = "true" if video.made_for_kids else "false"
        return ContentHint(
            title=video.title,
            description=description,
            source=video.source or "youtube-lounge",
            video_id=playback.video_id,
            extra=extra,
            playback_state=_roku_state(playback.state),
            position_ms=position_ms,
            duration_ms=duration_ms,
        )

    def install_client_file(self, path: str) -> None:
        self.oauth.install_client_file(Path(path))

    def start_google_sign_in(self) -> str:
        self._sign_in_url = self.oauth.start_sign_in()
        return self._sign_in_url

    def finish_google_sign_in(self) -> bool:
        done = self.oauth.finish_sign_in()
        if done:
            self._sign_in_url = ""
        return done

    def sign_out_google(self) -> None:
        self.oauth.sign_out()
        self._sign_in_url = ""

    def playlists(self) -> tuple[YoutubeVideoInfo, ...]:
        token = self._require_token()
        return tuple(
            YoutubeVideoInfo(video_id=item["id"], title=item["title"], channel_title=item.get("channel", ""), kind="playlist")
            for item in self.metadata.list_playlists(token)
            if item.get("id") and item.get("title")
        )

    def subscriptions(self) -> tuple[YoutubeVideoInfo, ...]:
        token = self._require_token()
        return tuple(
            YoutubeVideoInfo(
                video_id=item["id"],
                title=item["title"],
                channel_title=item.get("channel", ""),
                kind="subscription",
            )
            for item in self.metadata.list_subscriptions(token)
            if item.get("id") and item.get("title")
        )

    def playlist_videos(self, playlist_id: str) -> tuple[YoutubeVideoInfo, ...]:
        token = self._require_token()
        return tuple(_video_info(item) for item in self.metadata.list_playlist_videos(token, playlist_id))

    def liked_videos(self) -> tuple[YoutubeVideoInfo, ...]:
        token = self._require_token()
        playlist_id = self.metadata.liked_playlist_id(token)
        if not playlist_id:
            raise RokuError("Liked videos are not available for this Google account.")
        return self.playlist_videos(playlist_id)

    def close(self) -> None:
        for identity in list(self._clients):
            client = self._clients.pop(identity)
            try:
                client.disconnect()
            except Exception:
                pass

    def _restore(self, identity: str) -> None:
        state = read_secret_json(self._pairing_path(identity))
        if not state:
            raise RokuError("The saved YouTube TV pairing could not be read.")
        client = self._client(identity)
        client.restore(state)
        client.connect()
        refreshed = client.export_state()
        if refreshed:
            write_secret_json(self._pairing_path(identity), refreshed)
        self._errors.pop(identity, None)

    def _client(self, identity: str) -> LoungeClient:
        client = self._clients.get(identity)
        if client is None:
            client = self.lounge_factory(identity)
            self._clients[identity] = client
        return client

    def _require_connected(self, identity: str) -> LoungeClient:
        if not self.lounge_connected(identity):
            if self.is_paired(identity):
                try:
                    self._restore(identity)
                except RokuError:
                    pass
        if not self.lounge_connected(identity):
            raise RokuError("Pair YouTube on this TV with the TV code first.")
        return self._client(identity)

    def _require_token(self) -> str:
        if not self.oauth.signed_in():
            raise RokuError("Sign in with Google to browse YouTube playlists and subscriptions.")
        token = self.oauth.access_token()
        if not token:
            raise RokuError("Google sign-in expired. Sign in again.")
        return token

    def _pairing_path(self, identity: str) -> Path:
        safe = SAFE_NAME.sub("_", identity).strip("._") or "tv"
        return self.root / f"lounge-{safe}.json"

    def _using_fake_lounge(self) -> bool:
        return any(isinstance(client, FakeLoungeClient) for client in self._clients.values()) or (
            self.lounge_factory is not _default_lounge_factory
        )


class YoutubeContentSource:
    source_id = "youtube-lounge"

    def __init__(self, service: YoutubeService, identity_for_client: Callable) -> None:
        self.service = service
        self.identity_for_client = identity_for_client

    def lookup(self, client, active, player, tv_channel, current):
        identity = self.identity_for_client(client)
        if not identity:
            return None
        return self.service.content_hint(identity, active.app_id, active.name)


def _default_lounge_factory(identity: str) -> LoungeClient:
    return PyYtLoungeClient(device_name=f"Roku Remote {identity}")


def _is_youtube_channel(channel_id: str, channel_name: str) -> bool:
    return channel_id == YOUTUBE_APP_ID or "youtube" in (channel_name or "").strip().lower()


def _roku_state(state: str) -> str:
    mapping = {
        "playing": "play",
        "paused": "pause",
        "buffering": "buffer",
        "starting": "startup",
        "stopped": "stop",
        "cued": "open",
        "advertisement": "play",
    }
    return mapping.get((state or "").strip().lower(), state or "unknown")


def _video_info(video: YoutubeVideo) -> YoutubeVideoInfo:
    return YoutubeVideoInfo(
        video_id=video.video_id,
        title=video.title,
        channel_title=video.channel_title,
        description=video.description,
        kind="video",
    )
