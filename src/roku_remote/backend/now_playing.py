"""Assemble an honest now-playing snapshot from Roku ECP queries."""

from __future__ import annotations

from roku_remote.backend.content_sources import ContentSourceRegistry
from roku_remote.backend.ecp import ActiveApp, MediaPlayer, RokuClient, TvActiveChannel
from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import NowPlaying

STREAMING_UNKNOWN_REASON = (
    "Roku did not report a program title. The External Control Protocol "
    "usually exposes the channel name and playback state, not the movie or episode."
)
HOME_REASON = "The Roku home screen is showing. No program title is available."
TUNER_UNKNOWN_REASON = (
    "The TV tuner is active, but Roku did not include a program title for this channel."
)


def collect_now_playing(
    client: RokuClient,
    registry: ContentSourceRegistry | None = None,
) -> NowPlaying:
    active = _safe_active(client)
    player = _safe_player(client)
    tv_channel = _safe_tv_channel(client)
    playing = build_now_playing(active, player, tv_channel)
    if registry is not None:
        playing = registry.enrich(client, active, player, tv_channel, playing)
    return playing


def build_now_playing(
    active: ActiveApp,
    player: MediaPlayer | None,
    tv_channel: TvActiveChannel | None,
) -> NowPlaying:
    channel_id = active.app_id
    channel_name = active.name or "Unknown"
    playback_state = player.state if player is not None else "unknown"
    position_ms = player.position_ms if player is not None else None
    duration_ms = player.duration_ms if player is not None else None
    is_live = player.is_live if player is not None else False
    plugin_name = player.plugin_name if player is not None else ""
    video_resolution = player.video_resolution if player is not None else ""

    title = None
    title_source = "unknown"
    description = ""
    rating = ""
    unknown_reason = STREAMING_UNKNOWN_REASON

    on_home = not channel_id and channel_name.lower() in {"roku", "roku home", ""}
    tuner_active = bool(
        tv_channel
        and (
            tv_channel.active_input
            or channel_id in {"tvinput.dtv", "tvinput.hdmi1"}
            or "tuner" in channel_name.lower()
            or channel_name.lower() in {"live tv", "antenna tv"}
        )
    )

    if tv_channel and tv_channel.program_title and (tuner_active or tv_channel.active_input):
        title = tv_channel.program_title
        title_source = "tv-tuner"
        description = tv_channel.program_description
        rating = tv_channel.program_ratings
        unknown_reason = ""
        if tv_channel.name and (not channel_id or tuner_active):
            channel_name = tv_channel.name
            channel_id = channel_id or "tvinput.dtv"
    elif tuner_active:
        unknown_reason = TUNER_UNKNOWN_REASON
        if tv_channel and tv_channel.name:
            channel_name = tv_channel.name
    elif on_home:
        unknown_reason = HOME_REASON
        playback_state = playback_state if playback_state not in {"", "none"} else "idle"

    return NowPlaying(
        channel_id=channel_id,
        channel_name=channel_name,
        title=title,
        title_known=bool(title),
        title_source=title_source if title else "unknown",
        description=description,
        rating=rating,
        playback_state=playback_state or "unknown",
        position_ms=position_ms,
        duration_ms=duration_ms,
        is_live=is_live,
        plugin_name=plugin_name,
        video_resolution=video_resolution,
        screensaver=active.screensaver,
        unknown_reason="" if title else unknown_reason,
    )


def _safe_active(client: RokuClient) -> ActiveApp:
    try:
        return client.query_active_app()
    except RokuError:
        return ActiveApp(app_id="", name="Unknown")


def _safe_player(client: RokuClient) -> MediaPlayer | None:
    try:
        return client.query_media_player()
    except RokuError:
        return None


def _safe_tv_channel(client: RokuClient) -> TvActiveChannel | None:
    try:
        return client.query_tv_active_channel()
    except RokuError:
        return None
