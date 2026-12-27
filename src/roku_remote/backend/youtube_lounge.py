"""Unofficial YouTube Lounge pairing for one TV.

Pairing uses the TV code from the YouTube app. This is not a Google sign-in.
YouTube Kids clients are not supported by the community Lounge library.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from typing import Protocol

from roku_remote.backend.errors import RokuError
from roku_remote.backend.secure_store import redact

AD_STATES = frozenset({"advertisement", "ad", "adskipped"})
PLAYING_STATES = frozenset({"playing", "paused", "starting", "cued"})
NEAR_END_S = 2.5


@dataclass
class LoungePlayback:
    video_id: str = ""
    state: str = ""
    position_s: float | None = None
    duration_s: float | None = None
    autoplay_enabled: bool | None = None
    connected: bool = False
    screen_name: str = ""
    content_video_id: str = ""
    ad_video_id: str = ""
    ad_active: bool = False


class LoungeClient(Protocol):
    def pair(self, code: str) -> dict: ...
    def restore(self, state: dict) -> None: ...
    def connect(self) -> LoungePlayback: ...
    def playback(self) -> LoungePlayback: ...
    def play(self) -> None: ...
    def pause(self) -> None: ...
    def next_video(self) -> None: ...
    def previous_video(self) -> None: ...
    def play_video(self, video_id: str) -> None: ...
    def set_autoplay(self, enabled: bool) -> None: ...
    def disconnect(self) -> None: ...
    def export_state(self) -> dict: ...


def lounge_available() -> bool:
    try:
        import pyytlounge  # noqa: F401
    except ImportError:
        return False
    return True


def silent_lounge_logger() -> logging.Logger:
    """pyytlounge logs lounge tokens at info. Keep those messages off every handler."""
    logger = logging.getLogger("roku_remote.youtube_lounge")
    logger.setLevel(logging.CRITICAL)
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


class LoungeFinishWatch:
    """Tell a finished Lounge video from pause, ads, and ordinary buffering."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.video_id = ""
        self.saw_playing = False
        self.last_state = ""
        self.last_position_s: float | None = None
        self.last_duration_s: float | None = None
        self.pending_video_id = ""
        self.pending_since = 0.0

    def observe(self, playback: LoungePlayback) -> str:
        if not playback.connected:
            self.reset()
            return ""
        state = (playback.state or "").strip().lower()
        ad_active = playback.ad_active or state in AD_STATES or (
            bool(playback.ad_video_id) and playback.video_id == playback.ad_video_id
        )
        if ad_active:
            self.last_state = state or "advertisement"
            self.pending_video_id = ""
            self.pending_since = 0.0
            return ""

        video_id = playback.content_video_id or playback.video_id or ""
        if (
            self.saw_playing
            and self.video_id
            and video_id
            and video_id != self.video_id
            and state in PLAYING_STATES | {"buffering"}
        ):
            self._begin(video_id, state, playback)
            return "The next YouTube video started."

        if state in {"playing", "starting"}:
            self.saw_playing = True
        if video_id:
            self.video_id = video_id

        reason = ""
        if self.saw_playing and state == "stopped":
            reason = "A YouTube video finished."
        elif self.saw_playing and state == "buffering" and self._near_end(playback):
            # Lounge reports YouTube's ended state as Buffering.
            reason = "A YouTube video finished."

        self.last_state = state
        if playback.position_s is not None:
            self.last_position_s = playback.position_s
        if playback.duration_s is not None:
            self.last_duration_s = playback.duration_s
        if reason:
            self.reset()
        return reason

    def _near_end(self, playback: LoungePlayback) -> bool:
        position = playback.position_s if playback.position_s is not None else self.last_position_s
        duration = playback.duration_s if playback.duration_s is not None else self.last_duration_s
        if position is None or duration is None or duration <= 0:
            return False
        return position >= max(0.0, duration - NEAR_END_S)

    def _begin(self, video_id: str, state: str, playback: LoungePlayback) -> None:
        self.video_id = video_id
        self.saw_playing = state in {"playing", "starting"}
        self.last_state = state
        self.last_position_s = playback.position_s
        self.last_duration_s = playback.duration_s


class PyYtLoungeClient:
    """Synchronous wrapper around the async pyytlounge client."""

    def __init__(self, device_name: str = "Roku Remote") -> None:
        if not lounge_available():
            raise RokuError(
                "YouTube TV pairing needs the pyytlounge package. "
                "The rest of the remote still works without it."
            )
        self.device_name = device_name
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="youtube-lounge", daemon=True)
        self._thread.start()
        self._api = None
        self._playback = LoungePlayback()
        self._lock = threading.Lock()
        self._listener = _PlaybackListener(self)
        self._subscribed = False

    def pair(self, code: str) -> dict:
        cleaned = "".join(ch for ch in code if ch.isdigit()) or code.strip()
        if len(cleaned) < 6:
            raise RokuError("Enter the TV code shown in the YouTube app.")
        api = self._ensure_api()
        try:
            linked = self._run(api.pair(cleaned))
        except Exception as exc:
            raise RokuError(_safe_lounge_error(exc, "Could not pair with that TV code.")) from exc
        if not linked:
            raise RokuError("That TV code was not accepted. Open YouTube settings and get a new code.")
        return dict(api.store_auth_state())

    def restore(self, state: dict) -> None:
        api = self._ensure_api()
        api.load_auth_state(state)
        try:
            self._run(api.refresh_auth())
        except Exception as exc:
            raise RokuError(_safe_lounge_error(exc, "Could not restore the YouTube TV pairing.")) from exc

    def connect(self) -> LoungePlayback:
        api = self._ensure_api()
        try:
            connected = self._run(api.connect())
        except Exception as exc:
            raise RokuError(_safe_lounge_error(exc, "Could not connect to YouTube on this TV.")) from exc
        if not connected:
            raise RokuError("YouTube on this TV did not accept the pairing.")
        try:
            self._run(api.get_now_playing())
        except Exception:
            pass
        self._start_subscribe()
        screen_name = ""
        try:
            screen_name = api.screen_name or ""
        except Exception:
            screen_name = ""
        with self._lock:
            self._playback.connected = True
            self._playback.screen_name = screen_name
            return _copy_playback(self._playback)

    def playback(self) -> LoungePlayback:
        api = self._api
        connected = False
        if api is not None:
            try:
                connected = bool(api.connected())
            except Exception:
                connected = False
        with self._lock:
            self._playback.connected = connected and self._playback.connected
            if not connected:
                self._playback.connected = False
            return _copy_playback(self._playback)

    def play(self) -> None:
        self._command("play")

    def pause(self) -> None:
        self._command("pause")

    def next_video(self) -> None:
        self._command("next")

    def previous_video(self) -> None:
        self._command("previous")

    def play_video(self, video_id: str) -> None:
        api = self._ensure_api()
        try:
            self._run(api.play_video(video_id))
        except Exception as exc:
            raise RokuError(_safe_lounge_error(exc, "Could not start that video on the TV.")) from exc

    def set_autoplay(self, enabled: bool) -> None:
        api = self._ensure_api()
        try:
            self._run(api.set_auto_play_mode(enabled))
        except Exception as exc:
            raise RokuError(_safe_lounge_error(exc, "Could not change YouTube autoplay.")) from exc

    def disconnect(self) -> None:
        api = self._api
        if api is None:
            return
        try:
            if api.connected():
                self._run(api.disconnect())
        except Exception:
            pass
        try:
            self._run(api.close())
        except Exception:
            pass
        self._api = None
        self._subscribed = False
        with self._lock:
            self._playback = LoungePlayback()

    def export_state(self) -> dict:
        api = self._ensure_api()
        return dict(api.store_auth_state())

    def _command(self, name: str) -> None:
        api = self._ensure_api()
        try:
            self._run(getattr(api, name)())
        except Exception as exc:
            raise RokuError(_safe_lounge_error(exc, "The YouTube TV did not accept that command.")) from exc

    def _ensure_api(self):
        if self._api is None:
            from pyytlounge import YtLoungeApi

            self._api = YtLoungeApi(self.device_name, self._listener, silent_lounge_logger())
            self._run(self._api.__aenter__())
        return self._api

    def _start_subscribe(self) -> None:
        api = self._api
        if api is None or self._subscribed:
            return
        self._subscribed = True

        async def runner() -> None:
            try:
                await api.subscribe()
            except Exception:
                with self._lock:
                    self._playback.connected = False
            finally:
                self._subscribed = False

        asyncio.run_coroutine_threadsafe(runner(), self._loop)

    def _run(self, coro):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=25)

    def update_playback(self, **changes) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._playback, key, value)


def _event_listener_base():
    try:
        from pyytlounge import EventListener

        return EventListener
    except ImportError:
        return object


class _PlaybackListener(_event_listener_base()):
    def __init__(self, owner: PyYtLoungeClient) -> None:
        self.owner = owner
        super().__init__()

    async def now_playing_changed(self, event) -> None:
        state = getattr(event.state, "name", str(event.state)).lower()
        video_id = event.video_id or ""
        changes = {
            "video_id": video_id,
            "state": state,
            "position_s": event.current_time,
            "duration_s": event.duration,
            "connected": True,
        }
        current = self.owner.playback()
        if video_id and current.ad_video_id and video_id == current.ad_video_id:
            changes["ad_active"] = True
            changes["state"] = "advertisement"
        elif state not in AD_STATES and video_id:
            changes["content_video_id"] = video_id
            changes["ad_active"] = False
        self.owner.update_playback(**changes)

    async def playback_state_changed(self, event) -> None:
        state = getattr(event.state, "name", str(event.state)).lower()
        self.owner.update_playback(
            state=state,
            position_s=event.current_time,
            duration_s=event.duration,
            connected=True,
        )

    async def autoplay_changed(self, event) -> None:
        self.owner.update_playback(autoplay_enabled=bool(event.enabled))

    async def disconnected(self, _event) -> None:
        self.owner.update_playback(connected=False)

    async def ad_state_changed(self, event) -> None:
        state = getattr(getattr(event, "ad_state", None), "name", "").lower()
        active = state not in {"", "stopped", "ended"}
        current = self.owner.playback()
        changes = {"ad_active": active}
        if active:
            changes["state"] = "advertisement"
        elif current.state == "advertisement":
            changes["state"] = "playing" if current.content_video_id else current.state
        self.owner.update_playback(**changes)

    async def ad_playing_changed(self, event) -> None:
        content_id = getattr(event, "content_video_id", "") or ""
        ad_id = getattr(event, "ad_video_id", "") or ""
        changes = {
            "state": "advertisement",
            "ad_active": True,
            "ad_video_id": ad_id,
            "connected": True,
        }
        if content_id:
            changes["content_video_id"] = content_id
        if ad_id:
            changes["video_id"] = ad_id
        self.owner.update_playback(**changes)


def _copy_playback(item: LoungePlayback) -> LoungePlayback:
    return LoungePlayback(
        video_id=item.video_id,
        state=item.state,
        position_s=item.position_s,
        duration_s=item.duration_s,
        autoplay_enabled=item.autoplay_enabled,
        connected=item.connected,
        screen_name=item.screen_name,
        content_video_id=item.content_video_id,
        ad_video_id=item.ad_video_id,
        ad_active=item.ad_active,
    )


def _safe_lounge_error(exc: Exception, fallback: str) -> str:
    name = type(exc).__name__
    text = str(exc)
    if "NotSupported" in name or "Kids" in text or "Kids" in name:
        return "This YouTube TV session is not supported. YouTube Kids profiles usually cannot be paired."
    return redact(fallback)


@dataclass
class FakeLoungeClient:
    """Test double for Lounge pairing and playback."""

    paired_code: str = "123456789012"
    video_id: str = ""
    state: str = "paused"
    connected: bool = False
    autoplay_enabled: bool = True
    commands: list[str] = field(default_factory=list)
    screen_name: str = "Living Room YouTube"
    fail_pair: bool = False
    kids: bool = False
    position_s: float = 12.0
    duration_s: float = 120.0
    content_video_id: str = ""
    ad_video_id: str = ""
    ad_active: bool = False

    def pair(self, code: str) -> dict:
        digits = "".join(ch for ch in code if ch.isdigit())
        if self.fail_pair or digits != self.paired_code:
            raise RokuError("That TV code was not accepted. Open YouTube settings and get a new code.")
        self.commands.append("pair")
        return {
            "screenId": "screen-test",
            "loungeIdToken": "token-test",
            "refreshToken": "refresh-test",
            "deviceId": "device-test",
            "version": 0,
        }

    def restore(self, state: dict) -> None:
        if not state.get("screenId"):
            raise RokuError("Could not restore the YouTube TV pairing.")
        self.commands.append("restore")

    def connect(self) -> LoungePlayback:
        if self.kids:
            raise RokuError("This YouTube TV session is not supported. YouTube Kids profiles usually cannot be paired.")
        self.connected = True
        self.commands.append("connect")
        return self.playback()

    def playback(self) -> LoungePlayback:
        return LoungePlayback(
            video_id=self.video_id,
            state=self.state,
            position_s=self.position_s,
            duration_s=self.duration_s,
            autoplay_enabled=self.autoplay_enabled,
            connected=self.connected,
            screen_name=self.screen_name,
            content_video_id=self._content_id(),
            ad_video_id=self.ad_video_id,
            ad_active=self.ad_active or self.state == "advertisement",
        )

    def _content_id(self) -> str:
        if self.ad_active or self.state == "advertisement":
            return self.content_video_id
        return self.video_id or self.content_video_id

    def play(self) -> None:
        self.state = "playing"
        self.commands.append("play")

    def pause(self) -> None:
        self.state = "paused"
        self.commands.append("pause")

    def next_video(self) -> None:
        self.commands.append("next")

    def previous_video(self) -> None:
        self.commands.append("previous")

    def play_video(self, video_id: str) -> None:
        self.video_id = video_id
        self.content_video_id = video_id
        self.state = "playing"
        self.ad_active = False
        self.commands.append(f"play_video:{video_id}")

    def set_autoplay(self, enabled: bool) -> None:
        self.autoplay_enabled = enabled
        self.commands.append(f"autoplay:{enabled}")

    def disconnect(self) -> None:
        self.connected = False
        self.commands.append("disconnect")

    def export_state(self) -> dict:
        return {
            "screenId": "screen-test",
            "loungeIdToken": "token-test",
            "refreshToken": "refresh-test",
            "deviceId": "device-test",
            "version": 0,
        }
