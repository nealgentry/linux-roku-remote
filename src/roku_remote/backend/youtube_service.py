"""YouTube pairing, metadata, and account browsing for the remote backend."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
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
LOAD_GRACE_S = 8.0
AD_STATES = frozenset({"advertisement", "ad", "adskipped"})


@dataclass
class _PendingStart:
    video_id: str
    previous_id: str
    deadline: float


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
        self._pending_starts: dict[str, _PendingStart] = {}
        self._load_deadlines: dict[str, float] = {}
        self._ad_deadlines: dict[str, float] = {}
        self._active_content: dict[str, str] = {}
        self._blocked_ids: dict[str, str] = {}
        self.clock = time.monotonic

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
        self._clear_child_tracking(identity)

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
        previous = self.playback(identity)
        self._require_connected(identity).play_video(cleaned)
        # A video started from this remote is not an autoplay finish.
        self.reset_finish(identity)
        now = self.clock()
        pending = self._pending_starts.get(identity)
        existing_deadline = self._load_deadlines.get(identity)
        if pending is not None:
            # A repeated Play must not extend the original start deadline.
            pending.video_id = cleaned
        elif existing_deadline is not None:
            # The earlier start is still unresolved. Keep its deadline.
            self._pending_starts[identity] = _PendingStart(
                video_id=cleaned,
                previous_id=previous.content_video_id or previous.video_id,
                deadline=existing_deadline,
            )
        else:
            self._pending_starts[identity] = _PendingStart(
                video_id=cleaned,
                previous_id=previous.content_video_id or previous.video_id,
                deadline=now + LOAD_GRACE_S,
            )
            self._load_deadlines[identity] = self._pending_starts[identity].deadline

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
        pending = self._pending_starts.get(identity)
        if pending is not None and self.clock() < pending.deadline:
            # The ID change that completes an approved start is not the next video.
            self.reset_finish(identity)
            return ""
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
        if playback.connected:
            lounge_state = "connected"
        elif self.is_paired(identity):
            lounge_state = "disconnected"
        else:
            lounge_state = "unpaired"
        shown_id = playback.video_id
        if playback.ad_active or (playback.state or "").strip().lower() in AD_STATES:
            shown_id = playback.content_video_id or shown_id
        if not playback.connected or not shown_id:
            return ContentHint(
                title=None,
                source="youtube-lounge",
                extra={"youtube_lounge": lounge_state, "video_id": shown_id},
                video_id=shown_id,
            )
        video = self.lookup(shown_id)
        extra = {
            "video_id": shown_id,
            "youtube_lounge": lounge_state,
        }
        position_ms = None if playback.position_s is None else int(playback.position_s * 1000)
        duration_ms = None if playback.duration_s is None else int(playback.duration_s * 1000)
        if video is None:
            return ContentHint(
                title=None,
                source="youtube-lounge",
                video_id=shown_id,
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
            video_id=shown_id,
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

    def child_decision(self, identity: str, approved: Callable[[str], bool]) -> str:
        """Return allow, wait, or block for child-mode YouTube playback."""
        playback = self.playback(identity)
        if not playback.connected:
            return "block"
        now = self.clock()
        state = (playback.state or "").strip().lower()
        content_id = playback.content_video_id or ""
        reported_id = playback.video_id or ""
        if self._ad_active(playback):
            return self._ad_decision(identity, playback, approved, now)

        self._ad_deadlines.pop(identity, None)
        if content_id and approved(content_id) and content_id != playback.ad_video_id:
            self._confirm_approved(identity, content_id)
            return "allow"
        if reported_id and approved(reported_id) and reported_id != playback.ad_video_id:
            self._confirm_approved(identity, reported_id)
            return "allow"

        load_deadline = self._load_deadlines.get(identity)
        if load_deadline is not None and now >= load_deadline:
            self._pending_starts.pop(identity, None)
            return "block"

        pending = self._pending_starts.get(identity)
        if pending is not None and now < pending.deadline:
            if (
                reported_id
                and reported_id not in {pending.video_id, pending.previous_id}
                and not approved(reported_id)
                and reported_id != playback.ad_video_id
            ):
                self._pending_starts.pop(identity, None)
                return "block"
            # Lounge can keep reporting the previous ID, including an unapproved one,
            # until the approved start is reflected.
            return "wait"
        if pending is not None and now >= pending.deadline:
            self._pending_starts.pop(identity, None)

        if identity in self._load_deadlines:
            if now < self._load_deadlines[identity]:
                if reported_id and not approved(reported_id) and (
                    pending is None or reported_id != pending.previous_id
                ):
                    return "block"
                return "wait"
            return "block"

        # Opening the YouTube menu is not playback. Wait until a video starts.
        if not reported_id and state not in {"playing", "starting", "buffering"}:
            return "allow"

        if not reported_id and state in {"playing", "starting", "buffering"}:
            self._load_deadlines[identity] = now + LOAD_GRACE_S
            return "wait"

        if reported_id and not approved(reported_id):
            return "block"
        return "block"

    def note_block(self, identity: str) -> None:
        playback = self.playback(identity)
        blocked = playback.video_id or playback.content_video_id
        if blocked:
            self._blocked_ids[identity] = blocked

    def approved_ad_to_resume(self, identity: str, approved: Callable[[str], bool]) -> bool:
        """True when Lounge later identifies the blocked ID as an ad for approved content."""
        playback = self.playback(identity)
        if not playback.connected or not self._ad_active(playback):
            return False
        content_id = playback.content_video_id or ""
        if not content_id or not approved(content_id):
            return False
        blocked = self._blocked_ids.get(identity, "")
        ad_id = playback.ad_video_id or playback.video_id
        return bool(blocked) and blocked in {ad_id, playback.video_id}

    def clear_block(self, identity: str) -> None:
        self._blocked_ids.pop(identity, None)

    def clear_after_home(self, identity: str) -> None:
        """Drop start and load timers after Home, but remember a blocked ID for ad recovery."""
        self._pending_starts.pop(identity, None)
        self._load_deadlines.pop(identity, None)
        self._ad_deadlines.pop(identity, None)
        self._active_content.pop(identity, None)

    def _ad_active(self, playback: LoungePlayback) -> bool:
        state = (playback.state or "").strip().lower()
        return playback.ad_active or state in AD_STATES or (
            bool(playback.ad_video_id) and playback.video_id == playback.ad_video_id
        )

    def _ad_decision(
        self,
        identity: str,
        playback: LoungePlayback,
        approved: Callable[[str], bool],
        now: float,
    ) -> str:
        content_id = playback.content_video_id or ""
        reported_id = playback.video_id or ""
        if not content_id and reported_id and reported_id != playback.ad_video_id and approved(reported_id):
            # The ad state kept the content video ID in the normal now-playing field.
            content_id = reported_id
        if content_id and approved(content_id):
            self._active_content[identity] = content_id
            self._ad_deadlines.pop(identity, None)
            return "allow"
        if content_id and not approved(content_id):
            return "block"
        deadline = self._ad_deadlines.get(identity)
        if deadline is None:
            self._ad_deadlines[identity] = now + LOAD_GRACE_S
            return "wait"
        return "wait" if now < deadline else "block"

    def _confirm_approved(self, identity: str, video_id: str) -> None:
        self._active_content[identity] = video_id
        self._pending_starts.pop(identity, None)
        self._load_deadlines.pop(identity, None)
        self._ad_deadlines.pop(identity, None)
        self._blocked_ids.pop(identity, None)

    def _clear_child_tracking(self, identity: str) -> None:
        self._pending_starts.pop(identity, None)
        self._load_deadlines.pop(identity, None)
        self._ad_deadlines.pop(identity, None)
        self._active_content.pop(identity, None)
        self._blocked_ids.pop(identity, None)

    def approved_videos(self, video_ids: list[str]) -> tuple[YoutubeVideoInfo, ...]:
        items: list[YoutubeVideoInfo] = []
        for video_id in video_ids:
            video = self.lookup(video_id)
            if video is None:
                items.append(YoutubeVideoInfo(video_id=video_id, title=video_id, kind="video"))
            else:
                items.append(_video_info(video))
        return tuple(items)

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
