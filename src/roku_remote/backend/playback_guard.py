"""Detect a finished YouTube video from Roku media-player samples.

Roku does not say that autoplay is about to start. YouTube is an NDK channel,
so duration is often missing, ads are not labeled, and some TVs report
state="close" even while YouTube is open and idle. The guard therefore
requires evidence that a video actually played before it asks for Home.
"""

from __future__ import annotations

from dataclasses import dataclass

YOUTUBE_APP_ID = "837"
END_STATES = frozenset({"finished", "stop", "close", "none"})
PLAY_STATES = frozenset({"play", "pause", "buffer", "startup", "open"})
START_MS = 3000
STALL_MS = 250
SHORT_PLAY_MS = 30_000
AD_DURATION_MS = 120_000
NEAR_END_MS = 2500


@dataclass(frozen=True)
class PlayerSample:
    channel_id: str = ""
    channel_name: str = ""
    plugin_id: str = ""
    plugin_name: str = ""
    state: str = ""
    position_ms: int | None = None
    duration_ms: int | None = None
    is_live: bool = False


def is_youtube(sample: PlayerSample) -> bool:
    names = {sample.channel_name.strip().lower(), sample.plugin_name.strip().lower()}
    ids = {sample.channel_id.strip(), sample.plugin_id.strip()}
    return YOUTUBE_APP_ID in ids or "youtube" in names


class YoutubeFinishWatch:
    """Per-TV history used to tell a finished video from pause, seek, buffer, and ads."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.armed = False
        self.saw_progress = False
        self.stalled = False
        self.last_state = ""
        self.last_position_ms: int | None = None
        self.last_duration_ms: int | None = None
        self.max_position_ms = 0
        self.played_ms = 0

    def observe(self, sample: PlayerSample) -> str:
        """Return a Home reason, or an empty string if playback should continue."""
        if not is_youtube(sample):
            self.reset()
            return ""

        state = (sample.state or "").strip().lower()
        position = sample.position_ms
        duration = sample.duration_ms

        if state in PLAY_STATES:
            self.armed = True

        if state in {"pause", "buffer", "startup", "open"}:
            self._remember(state, position, duration)
            return ""

        if state == "play":
            reason = self._play_transition(sample, position, duration)
            self._track_play(position, duration)
            self._remember(state, position, duration)
            return reason

        if state in END_STATES:
            reason = ""
            if self.armed and (self.saw_progress or self.last_state in PLAY_STATES):
                reason = "A YouTube video finished."
            self._remember(state, position, duration)
            if reason:
                self.reset()
            return reason

        self._remember(state, position, duration)
        return ""

    def _play_transition(self, sample: PlayerSample, position: int | None, duration: int | None) -> str:
        if sample.is_live or not self.armed or position is None or self.last_position_ms is None:
            return ""
        if position > START_MS or self.last_position_ms <= START_MS:
            return ""
        if self._looks_like_ad_transition(duration):
            self._begin_new_item()
            return ""
        # A jump back to the start counts as the next video only after the
        # previous position had stopped advancing. A seek does not stall first.
        if self.stalled and self.last_position_ms > START_MS:
            if self.last_duration_ms is None and self.max_position_ms < SHORT_PLAY_MS:
                self._begin_new_item()
                return ""
            if self._near_end(self.last_position_ms, self.last_duration_ms) or self.saw_progress:
                return "The next YouTube video started."
        return ""

    def _looks_like_ad_transition(self, duration: int | None) -> bool:
        previous = self.last_duration_ms
        if previous is None or duration is None:
            return False
        if previous <= AD_DURATION_MS and duration > max(previous * 2, AD_DURATION_MS):
            return True
        return False

    def _near_end(self, position: int, duration: int | None) -> bool:
        if duration is not None and duration > 0:
            return position >= max(0, duration - NEAR_END_MS)
        return self.max_position_ms > START_MS and position >= self.max_position_ms - 1500

    def _track_play(self, position: int | None, duration: int | None) -> None:
        if position is None:
            return
        if self.last_state == "play" and self.last_position_ms is not None:
            delta = position - self.last_position_ms
            if abs(delta) <= STALL_MS:
                self.stalled = True
            elif delta > STALL_MS:
                self.saw_progress = True
                self.played_ms += delta
                self.stalled = False
            else:
                # Position moved backward. That is a seek unless a later stall
                # already marked the end of the previous item.
                self.stalled = False
        if position > self.max_position_ms:
            self.max_position_ms = position
        if duration is not None:
            self.last_duration_ms = duration

    def _begin_new_item(self) -> None:
        self.saw_progress = False
        self.stalled = False
        self.max_position_ms = 0
        self.played_ms = 0
        self.last_duration_ms = None

    def _remember(self, state: str, position: int | None, duration: int | None) -> None:
        self.last_state = state
        if position is not None:
            self.last_position_ms = position
            if position > self.max_position_ms:
                self.max_position_ms = position
        if duration is not None:
            self.last_duration_ms = duration
