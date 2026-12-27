"""Shared backend data transferred to any frontend."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DeviceSummary:
    identity: str
    name: str
    host: str
    port: int
    model_name: str = ""
    connected: bool = False

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def label(self) -> str:
        title = self.name or self.model_name or self.host
        return f"{title} ({self.host})"


@dataclass(frozen=True)
class FoundDeviceSummary:
    """A Roku seen on the local network that is not yet saved."""

    host: str
    port: int
    name: str
    serial: str = ""
    model_name: str = ""
    source: str = ""
    already_saved: bool = False

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def identity(self) -> str:
        return self.serial or self.address

    def label(self) -> str:
        title = self.name or self.model_name or self.host
        return f"{title} ({self.host})"


@dataclass(frozen=True)
class ChannelInfo:
    app_id: str
    name: str
    allowed_for_child: bool = True


@dataclass(frozen=True)
class NowPlaying:
    """What the backend can honestly say is on the TV.

    `title` is None when Roku did not report a program title. Streaming
    channels usually omit the title. Frontends must show that as unknown.
    """

    channel_id: str = ""
    channel_name: str = "Unknown"
    title: str | None = None
    title_known: bool = False
    title_source: str = "unknown"
    description: str = ""
    rating: str = ""
    playback_state: str = "unknown"
    position_ms: int | None = None
    duration_ms: int | None = None
    is_live: bool = False
    plugin_name: str = ""
    video_resolution: str = ""
    screensaver: str = ""
    unknown_reason: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    def title_label(self) -> str:
        if self.title_known and self.title:
            return self.title
        return "Unknown title"


@dataclass(frozen=True)
class DeviceStatus:
    identity: str = ""
    name: str = ""
    model_name: str = ""
    address: str = ""
    power_mode: str = ""
    software_version: str = ""
    is_tv: bool = False
    supports_power: bool = False
    supports_volume: bool = False
    supports_find_remote: bool = False
    volume: int | None = None
    muted: bool | None = None
    connected: bool = False


@dataclass(frozen=True)
class Classification:
    label: str
    confidence: float
    reason: str
    model_id: str

    @property
    def educational(self) -> bool:
        return self.label == "educational"

    @property
    def unknown(self) -> bool:
        return self.label == "unknown"


@dataclass(frozen=True)
class ParentalStatus:
    pin_set: bool = False
    parent_unlocked: bool = False
    child_mode: bool = False
    educational_only: bool = True
    allowed_app_ids: tuple[str, ...] = ()
    allow_unknown_app_ids: tuple[str, ...] = ()
    last_block_reason: str = ""
    youtube_home_on_finish: bool = True
    youtube_disable_autoplay: bool = True
    youtube_approved_only: bool = False
    approved_video_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class YoutubeTvStatus:
    identity: str
    name: str = ""
    paired: bool = False
    connected: bool = False
    video_id: str = ""
    title: str = ""
    state: str = ""
    autoplay_enabled: bool | None = None
    screen_name: str = ""
    last_error: str = ""


@dataclass(frozen=True)
class YoutubeVideoInfo:
    video_id: str
    title: str
    channel_title: str = ""
    description: str = ""
    kind: str = "video"


@dataclass(frozen=True)
class YoutubeStatus:
    lounge_available: bool = False
    google_client_configured: bool = False
    google_signed_in: bool = False
    sign_in_url: str = ""
    tvs: tuple[YoutubeTvStatus, ...] = ()


@dataclass(frozen=True)
class DeviceOverview:
    """Saved TV plus what the backend can honestly say it is playing."""

    identity: str
    name: str
    host: str
    port: int
    model_name: str = ""
    connected: bool = False
    selected: bool = False
    power_mode: str = ""
    now_playing: NowPlaying = field(default_factory=NowPlaying)
    classification: Classification | None = None
    last_error: str = ""
    last_block_reason: str = ""

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def label(self) -> str:
        title = self.name or self.model_name or self.host
        return f"{title} ({self.host})"


@dataclass(frozen=True)
class RemoteSnapshot:
    devices: tuple[DeviceSummary, ...] = ()
    selected_identity: str = ""
    status: DeviceStatus = field(default_factory=DeviceStatus)
    now_playing: NowPlaying = field(default_factory=NowPlaying)
    channels: tuple[ChannelInfo, ...] = ()
    classification: Classification | None = None
    parental: ParentalStatus = field(default_factory=ParentalStatus)
    connection_state: str = "disconnected"
    last_error: str = ""
    reconnecting: bool = False
    found_devices: tuple[FoundDeviceSummary, ...] = ()
    overviews: tuple[DeviceOverview, ...] = ()
    scan_message: str = ""
    notice: str = ""
    youtube_watch_active: bool = False
    youtube: YoutubeStatus = field(default_factory=YoutubeStatus)
