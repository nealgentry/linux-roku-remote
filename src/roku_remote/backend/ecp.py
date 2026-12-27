"""Roku External Control Protocol (ECP) client.

ECP is the official LAN API documented by Roku:
https://developer.roku.com/docs/developer-program/debugging/external-control-api.md
"""

from __future__ import annotations

import socket
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import quote

from roku_remote.backend.errors import RokuError, RokuRestrictedError, RokuUnreachableError

DEFAULT_PORT = 8060
DEFAULT_TIMEOUT = 4.0
USER_AGENT = "RokuRemote/1.0 (Linux; ECP)"

# Keys documented by Roku ECP. Volume and power apply when the device supports them.
NAV_KEYS = ("Home", "Back", "Up", "Down", "Left", "Right", "Select", "Info", "Backspace", "Enter", "Search")
PLAYBACK_KEYS = ("Play", "Rev", "Fwd", "InstantReplay")
VOLUME_KEYS = ("VolumeUp", "VolumeDown", "VolumeMute")
POWER_KEYS = ("Power", "PowerOn", "PowerOff")
TV_KEYS = ("ChannelUp", "ChannelDown")

RESTRICTED_STATUSES = {401, 403}


@dataclass(frozen=True)
class DeviceInfo:
    host: str
    port: int
    name: str
    model_name: str
    model_number: str
    serial_number: str
    software_version: str
    power_mode: str
    is_tv: bool
    supports_tv_power_control: bool
    supports_audio_volume_control: bool
    supports_find_remote: bool
    raw: dict[str, str] = field(default_factory=dict, compare=False)

    @property
    def address(self) -> str:
        return format_address(self.host, self.port)

    @property
    def identity(self) -> str:
        return self.serial_number or self.address

    @property
    def powered_on(self) -> bool:
        mode = self.power_mode.lower()
        return mode in {"", "poweron", "displayon", "on"}


@dataclass(frozen=True)
class Channel:
    app_id: str
    name: str
    version: str = ""
    channel_type: str = ""


@dataclass(frozen=True)
class ActiveApp:
    app_id: str
    name: str
    screensaver: str = ""


@dataclass(frozen=True)
class MediaPlayer:
    state: str
    error: bool
    position_ms: int | None = None
    duration_ms: int | None = None
    plugin_id: str = ""
    plugin_name: str = ""
    is_live: bool = False
    audio_format: str = ""
    video_format: str = ""
    video_resolution: str = ""
    captions: str = ""


@dataclass(frozen=True)
class TvActiveChannel:
    number: str = ""
    name: str = ""
    channel_type: str = ""
    program_title: str = ""
    program_description: str = ""
    program_ratings: str = ""
    active_input: bool = False
    signal_state: str = ""


@dataclass(frozen=True)
class AudioDevice:
    volume: int | None = None
    muted: bool | None = None


def filter_channels(channels: list[Channel], query: str) -> list[Channel]:
    needle = query.strip().lower()
    if not needle:
        return list(channels)
    return [
        channel
        for channel in channels
        if needle in channel.name.lower() or needle in channel.app_id.lower()
    ]


def format_address(host: str, port: int = DEFAULT_PORT) -> str:
    host = host.strip()
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def parse_address(value: str, default_port: int = DEFAULT_PORT) -> tuple[str, int]:
    """Parse a host, host:port, or http URL into (host, port)."""
    text = value.strip()
    if not text:
        raise RokuError("Enter the Roku IP address.")
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        host = parsed.hostname
        port = parsed.port or default_port
        if not host:
            raise RokuError(f"Could not parse Roku address: {value}")
        return host, port
    if text.startswith("["):
        # [ipv6]:port
        end = text.find("]")
        if end == -1:
            raise RokuError(f"Could not parse Roku address: {value}")
        host = text[1:end]
        rest = text[end + 1 :]
        if rest.startswith(":"):
            return host, _parse_port(rest[1:])
        return host, default_port
    if text.count(":") == 1:
        host, port_text = text.split(":", 1)
        if not host:
            raise RokuError("Enter the Roku IP address.")
        return host, _parse_port(port_text)
    return text, default_port


def _parse_port(text: str) -> int:
    try:
        port = int(text)
    except ValueError as exc:
        raise RokuError(f"Invalid port: {text}") from exc
    if not 1 <= port <= 65535:
        raise RokuError(f"Invalid port: {text}")
    return port


def encode_literal_key(character: str) -> str:
    """Return the ECP key name for a single character of typed text."""
    if len(character) != 1:
        raise RokuError("Text input sends one character at a time.")
    return "Lit_" + quote(character, safe="")


def _local(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _child_text(element: ET.Element, name: str, default: str = "") -> str:
    for child in element:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return default


def _child_bool(element: ET.Element, name: str) -> bool:
    return _child_text(element, name).lower() == "true"


def _parse_xml(payload: bytes) -> ET.Element:
    try:
        return ET.fromstring(payload)
    except ET.ParseError as exc:
        raise RokuError("The Roku returned data that could not be read.") from exc


def _ms_value(text: str) -> int | None:
    text = text.strip().lower().replace("ms", "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


class RokuClient:
    """HTTP client for one Roku device."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if "://" in host or host.startswith("[") or host.count(":") == 1:
            parsed_host, parsed_port = parse_address(host, default_port=port)
        else:
            parsed_host, parsed_port = host.strip(), port
        if not parsed_host:
            raise RokuError("Enter the Roku IP address.")
        self.host = parsed_host
        self.port = parsed_port
        self.timeout = timeout

    @property
    def base_url(self) -> str:
        return f"http://{format_address(self.host, self.port)}"

    def query_device_info(self) -> DeviceInfo:
        root = _parse_xml(self._get("/query/device-info"))
        raw = {_local(child.tag): (child.text or "").strip() for child in root}
        name = raw.get("user-device-name") or raw.get("friendly-device-name") or raw.get("model-name") or self.host
        is_tv = raw.get("is-tv", "").lower() == "true" or "tv" in raw.get("model-name", "").lower()
        return DeviceInfo(
            host=self.host,
            port=self.port,
            name=name,
            model_name=raw.get("model-name", ""),
            model_number=raw.get("model-number", ""),
            serial_number=raw.get("serial-number", "") or raw.get("device-id", ""),
            software_version=raw.get("software-version", ""),
            power_mode=raw.get("power-mode", ""),
            is_tv=is_tv,
            supports_tv_power_control=_truthy(raw.get("supports-tv-power-control")) or is_tv,
            supports_audio_volume_control=_truthy(raw.get("supports-audio-volume-control")) or is_tv,
            supports_find_remote=_truthy(raw.get("supports-find-remote")),
            raw=raw,
        )

    def query_apps(self) -> list[Channel]:
        root = _parse_xml(self._get("/query/apps"))
        channels: list[Channel] = []
        for child in root:
            if _local(child.tag) != "app":
                continue
            app_id = child.attrib.get("id", "").strip()
            name = (child.text or "").strip() or app_id
            if not app_id:
                continue
            channels.append(
                Channel(
                    app_id=app_id,
                    name=name,
                    version=child.attrib.get("version", ""),
                    channel_type=child.attrib.get("type", ""),
                )
            )
        channels.sort(key=lambda item: item.name.lower())
        return channels

    def query_active_app(self) -> ActiveApp:
        root = _parse_xml(self._get("/query/active-app"))
        app = None
        screensaver = ""
        for child in root:
            tag = _local(child.tag)
            if tag == "app" and app is None:
                app = child
            elif tag == "screensaver":
                screensaver = (child.text or "").strip()
        if app is None:
            return ActiveApp(app_id="", name="Roku", screensaver=screensaver)
        return ActiveApp(
            app_id=app.attrib.get("id", "").strip(),
            name=(app.text or "").strip() or "Roku",
            screensaver=screensaver,
        )

    def query_icon(self, app_id: str) -> tuple[bytes, str]:
        body, content_type = self._request("GET", f"/query/icon/{quote(app_id, safe='')}", expect_xml=False)
        return body, content_type or "image/jpeg"

    def query_media_player(self) -> MediaPlayer:
        root = _parse_xml(self._get("/query/media-player"))
        position = None
        duration = None
        plugin_id = ""
        plugin_name = ""
        is_live = False
        audio_format = ""
        video_format = ""
        video_resolution = ""
        captions = ""
        for child in root:
            tag = _local(child.tag)
            if tag == "position":
                position = _ms_value(child.text or "")
            elif tag in {"duration", "runtime"} and duration is None:
                duration = _ms_value(child.text or "")
            elif tag == "plugin":
                plugin_id = child.attrib.get("id", "").strip()
                plugin_name = child.attrib.get("name", "").strip()
            elif tag == "is_live":
                is_live = (child.text or "").strip().lower() == "true"
            elif tag == "format":
                audio_format = child.attrib.get("audio", "").strip()
                video_format = child.attrib.get("video", "").strip()
                video_resolution = child.attrib.get("video_res", "").strip()
                captions = child.attrib.get("captions", "").strip()
        return MediaPlayer(
            state=root.attrib.get("state", "none"),
            error=root.attrib.get("error", "false").lower() == "true",
            position_ms=position,
            duration_ms=duration,
            plugin_id=plugin_id,
            plugin_name=plugin_name,
            is_live=is_live,
            audio_format=audio_format,
            video_format=video_format,
            video_resolution=video_resolution,
            captions=captions,
        )

    def query_tv_active_channel(self) -> TvActiveChannel | None:
        """Return tuner program info when the Roku TV exposes it.

        Streaming channels do not populate this query. A missing or empty
        program title means the title is unknown, not that nothing is playing.
        """
        try:
            root = _parse_xml(self._get("/query/tv-active-channel"))
        except RokuError:
            return None
        channel = None
        for child in root:
            if _local(child.tag) == "channel":
                channel = child
                break
        if channel is None:
            if _local(root.tag) == "channel":
                channel = root
            else:
                return None
        return TvActiveChannel(
            number=_child_text(channel, "number"),
            name=_child_text(channel, "name"),
            channel_type=_child_text(channel, "type"),
            program_title=_child_text(channel, "program-title"),
            program_description=_child_text(channel, "program-description"),
            program_ratings=_child_text(channel, "program-ratings"),
            active_input=_child_bool(channel, "active-input"),
            signal_state=_child_text(channel, "signal-state"),
        )

    def query_audio_device(self) -> AudioDevice | None:
        try:
            root = _parse_xml(self._get("/query/audio-device"))
        except RokuError:
            return None
        global_el = None
        for child in root:
            if _local(child.tag) == "global":
                global_el = child
                break
        target = global_el if global_el is not None else root
        volume_text = _child_text(target, "volume")
        muted_text = _child_text(target, "muted")
        volume = None
        if volume_text:
            try:
                volume = int(volume_text)
            except ValueError:
                volume = None
        muted = None
        if muted_text:
            muted = muted_text.lower() == "true"
        return AudioDevice(volume=volume, muted=muted)

    def keypress(self, key: str) -> None:
        self._post(f"/keypress/{_encode_key(key)}")

    def keydown(self, key: str) -> None:
        self._post(f"/keydown/{_encode_key(key)}")

    def keyup(self, key: str) -> None:
        self._post(f"/keyup/{_encode_key(key)}")

    def send_text(self, text: str) -> None:
        for character in text:
            self.keypress(encode_literal_key(character))

    def launch(self, app_id: str) -> None:
        if not app_id:
            raise RokuError("Choose a channel to launch.")
        self._post(f"/launch/{quote(app_id, safe='.')}")

    def power_toggle(self, info: DeviceInfo | None = None) -> None:
        """Toggle power when the device exposes TV power control."""
        if info is None:
            info = self.query_device_info()
        if info.powered_on:
            self._press_first_supported(("PowerOff", "Power"))
        else:
            self._press_first_supported(("PowerOn", "Power"))

    def _press_first_supported(self, keys: Iterable[str]) -> None:
        last_error: RokuError | None = None
        for key in keys:
            try:
                self.keypress(key)
                return
            except RokuRestrictedError:
                raise
            except RokuError as exc:
                last_error = exc
        if last_error is not None:
            raise RokuError(
                "This Roku did not accept a power command. Power control is available on Roku TVs "
                "and on players that have TV power control enabled."
            ) from last_error

    def _get(self, path: str) -> bytes:
        body, _content_type = self._request("GET", path, expect_xml=True)
        return body

    def _post(self, path: str) -> bytes:
        body, _content_type = self._request("POST", path, expect_xml=False)
        return body

    def _request(self, method: str, path: str, *, expect_xml: bool) -> tuple[bytes, str]:
        url = self.base_url + path
        data = b"" if method == "POST" else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("User-Agent", USER_AGENT)
        request.add_header("Accept", "*/*")
        if method == "POST":
            request.add_header("Content-Length", "0")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                content_type = response.headers.get("Content-Type", "")
                return body, content_type
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:
                body = b""
            raise _http_error(exc.code, path, body) from exc
        except urllib.error.URLError as exc:
            raise RokuUnreachableError(format_address(self.host, self.port), _reason(exc.reason)) from exc
        except TimeoutError as exc:
            raise RokuUnreachableError(format_address(self.host, self.port), "timed out") from exc
        except socket.timeout as exc:
            raise RokuUnreachableError(format_address(self.host, self.port), "timed out") from exc
        except OSError as exc:
            raise RokuUnreachableError(format_address(self.host, self.port), str(exc)) from exc


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"true", "1", "yes"}


def _encode_key(key: str) -> str:
    if key.startswith("Lit_"):
        # The character after Lit_ is already percent-encoded by encode_literal_key.
        return "Lit_" + key[4:]
    return quote(key, safe="")


def _http_error(status: int, path: str, body: bytes) -> RokuError:
    snippet = body.decode("utf-8", errors="replace").strip()
    restricted_path = path.startswith(
        (
            "/keypress/",
            "/keydown/",
            "/keyup/",
            "/launch/",
            "/query/icon/",
            "/query/apps",
            "/query/tv-active-channel",
            "/query/tv-channels",
            "/query/audio-device",
        )
    )
    if status in RESTRICTED_STATUSES or (status in {400, 405} and restricted_path):
        return RokuRestrictedError(status)
    if status == 404:
        return RokuError("The Roku did not recognize that command or channel.", status=status)
    detail = f" HTTP {status}"
    if snippet:
        detail += f": {snippet[:180]}"
    return RokuError(f"The Roku returned an error.{detail}", status=status)


def _reason(reason: object) -> str:
    text = str(reason).strip()
    return text or "network error"
