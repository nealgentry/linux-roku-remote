"""Extension points for content information beyond stock Roku ECP.

Roku's External Control Protocol reports the active channel and playback
state. It reports a program title only in limited cases, mainly the Roku TV
tuner via query/tv-active-channel. Streaming apps usually do not expose the
title of the movie or episode.

Additional sources can be registered here. A source must return None when it
does not know the title. It must not invent a title.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from roku_remote.backend.ecp import ActiveApp, MediaPlayer, RokuClient, TvActiveChannel
from roku_remote.backend.models import NowPlaying


@dataclass(frozen=True)
class ContentHint:
    title: str | None = None
    description: str = ""
    rating: str = ""
    source: str = ""
    video_id: str = ""
    extra: dict[str, str] = field(default_factory=dict)
    playback_state: str = ""
    position_ms: int | None = None
    duration_ms: int | None = None


class ContentInfoSource(Protocol):
    """Optional extra source of program information."""

    source_id: str

    def lookup(
        self,
        client: RokuClient,
        active: ActiveApp,
        player: MediaPlayer | None,
        tv_channel: TvActiveChannel | None,
        current: NowPlaying,
    ) -> ContentHint | None:
        """Return a hint, or None if this source has nothing reliable."""


class ContentSourceRegistry:
    def __init__(self) -> None:
        self._sources: list[ContentInfoSource] = []

    def register(self, source: ContentInfoSource) -> None:
        self._sources.append(source)

    def sources(self) -> tuple[ContentInfoSource, ...]:
        return tuple(self._sources)

    def enrich(
        self,
        client: RokuClient,
        active: ActiveApp,
        player: MediaPlayer | None,
        tv_channel: TvActiveChannel | None,
        current: NowPlaying,
    ) -> NowPlaying:
        playing = current
        for source in self._sources:
            hint = source.lookup(client, active, player, tv_channel, playing)
            if hint is None:
                continue
            extra = dict(playing.extra)
            extra.update(hint.extra)
            if hint.video_id:
                extra["video_id"] = hint.video_id
            title = hint.title or playing.title
            title_known = bool(title) if hint.title else playing.title_known
            playing = NowPlaying(
                channel_id=playing.channel_id,
                channel_name=playing.channel_name,
                title=title if title_known else playing.title,
                title_known=title_known,
                title_source=(hint.source or source.source_id) if hint.title else playing.title_source,
                description=hint.description or playing.description,
                rating=hint.rating or playing.rating,
                playback_state=hint.playback_state or playing.playback_state,
                position_ms=playing.position_ms if hint.position_ms is None else hint.position_ms,
                duration_ms=playing.duration_ms if hint.duration_ms is None else hint.duration_ms,
                is_live=playing.is_live,
                plugin_name=playing.plugin_name,
                video_resolution=playing.video_resolution,
                screensaver=playing.screensaver,
                unknown_reason="" if title_known else playing.unknown_reason,
                extra=extra,
            )
        return playing
