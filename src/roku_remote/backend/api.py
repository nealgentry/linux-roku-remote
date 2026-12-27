"""Documented backend interface used by the GTK frontend and tests.

The frontend must not import ECP, discovery, parental storage, or the
classifier directly. It calls RemoteBackend and renders RemoteSnapshot.
"""

from __future__ import annotations

from pathlib import Path

from roku_remote.backend.agent import ContentClassifier, load_classifier
from roku_remote.backend.content_sources import ContentInfoSource, ContentSourceRegistry
from roku_remote.backend.ecp import filter_channels
from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import (
    ChannelInfo,
    DeviceStatus,
    DeviceSummary,
    NowPlaying,
    RemoteSnapshot,
)
from roku_remote.backend.now_playing import collect_now_playing
from roku_remote.backend.parental import ParentalController, ParentalStore
from roku_remote.backend.session import DeviceSession
from roku_remote.backend.store import DeviceStore


class RemoteBackend:
    """Functionality layer for the Roku remote.

    All device I/O, reconnection, parental rules, and content checks live here.
    """

    def __init__(
        self,
        *,
        device_store: DeviceStore | None = None,
        parental_store: ParentalStore | None = None,
        classifier: ContentClassifier | None = None,
        timeout: float = 4.0,
    ) -> None:
        self.session = DeviceSession(store=device_store, timeout=timeout)
        self.parental = ParentalController(parental_store)
        self.classifier = classifier or load_classifier()
        self.content_sources = ContentSourceRegistry()
        self._channels: list[tuple[str, str]] = []
        self._now_playing = NowPlaying()
        self._classification = None
        self._last_error = ""
        self._enforce_cooldown_until = 0.0
        self._volume: int | None = None
        self._muted: bool | None = None

    def register_content_source(self, source: ContentInfoSource) -> None:
        """Add an extra source of program titles. Sources must not invent titles."""
        self.content_sources.register(source)

    def snapshot(self) -> RemoteSnapshot:
        devices = tuple(
            DeviceSummary(
                identity=device.identity,
                name=device.name,
                host=device.host,
                port=device.port,
                model_name=device.model_name,
                connected=bool(
                    self.session.connected
                    and self.session.info is not None
                    and self.session.info.identity == device.identity
                ),
            )
            for device in self.session.store.devices
        )
        info = self.session.info
        status = DeviceStatus()
        if info is not None:
            status = DeviceStatus(
                identity=info.identity,
                name=info.name,
                model_name=info.model_name,
                address=info.address,
                power_mode=info.power_mode,
                software_version=info.software_version,
                is_tv=info.is_tv,
                supports_power=info.supports_tv_power_control or info.is_tv,
                supports_volume=info.supports_audio_volume_control or info.is_tv,
                supports_find_remote=info.supports_find_remote,
                volume=self._volume,
                muted=self._muted,
                connected=self.session.connected,
            )
        visible = []
        child = self.parental.settings.child_mode
        for app_id, name in self._channels:
            allowed = self.parental.channel_allowed(app_id)
            if child and not allowed:
                continue
            visible.append(ChannelInfo(app_id=app_id, name=name, allowed_for_child=allowed))
        connection_state = "connected" if self.session.connected else "disconnected"
        if self.session.reconnecting:
            connection_state = "reconnecting"
        selected = ""
        if info is not None:
            selected = info.identity
        elif self.session.store.last_identity:
            selected = self.session.store.last_identity
        return RemoteSnapshot(
            devices=devices,
            selected_identity=selected,
            status=status,
            now_playing=self._now_playing,
            channels=tuple(visible),
            classification=self._classification,
            parental=self.parental.status(),
            connection_state=connection_state,
            last_error=self._last_error or self.session.last_error,
            reconnecting=self.session.reconnecting,
        )

    def scan(self) -> RemoteSnapshot:
        try:
            found = self.session.scan_and_remember()
            if found and not self.session.connected:
                target = self.session.store.last_device() or found[0]
                self.select_device(target.identity)
            self._last_error = ""
        except RokuError as exc:
            self._last_error = str(exc)
        return self.refresh()

    def add_device(self, address: str) -> RemoteSnapshot:
        self.session.add_manual(address)
        return self.refresh()

    def select_device(self, identity: str) -> RemoteSnapshot:
        self.session.select(identity)
        return self.refresh()

    def forget_device(self, identity: str) -> RemoteSnapshot:
        self.session.forget(identity)
        remaining = self.session.store.last_device()
        if remaining is not None:
            try:
                self.session.select(remaining.identity)
            except RokuError as exc:
                self._last_error = str(exc)
        return self.refresh()

    def refresh(self) -> RemoteSnapshot:
        if not self.session.ensure():
            return self.snapshot()
        client = self.session.client
        if client is None:
            return self.snapshot()
        try:
            apps = client.query_apps()
            self._channels = [(app.app_id, app.name) for app in apps]
        except RokuError as exc:
            self._last_error = str(exc)
        self._now_playing = collect_now_playing(client, self.content_sources)
        self._classification = self.classifier.classify(self._now_playing)
        audio = client.query_audio_device()
        self._volume = None if audio is None else audio.volume
        self._muted = None if audio is None else audio.muted
        blocked = self.parental.evaluate(self._now_playing, self._classification)
        if blocked:
            self._last_error = blocked
        self._enforce_child_mode()
        return self.snapshot()

    def poll(self) -> RemoteSnapshot:
        """Heartbeat used by the frontend for reconnection and child-mode checks."""
        return self.refresh()

    def send_key(self, key: str) -> RemoteSnapshot:
        client = self._require_client()
        if self.parental.settings.child_mode and key in {"Home"}:
            client.keypress(key)
            return self.refresh()
        client.keypress(key)
        return self.refresh()

    def send_text(self, text: str) -> RemoteSnapshot:
        if self.parental.settings.child_mode and not self.parental.parent_unlocked:
            raise RokuError("Text input is locked in child mode.")
        client = self._require_client()
        client.send_text(text)
        return self.refresh()

    def launch_channel(self, app_id: str) -> RemoteSnapshot:
        if not self.parental.channel_allowed(app_id):
            raise RokuError("That channel is blocked by parental controls.")
        client = self._require_client()
        client.launch(app_id)
        snapshot = self.refresh()
        reason = snapshot.parental.last_block_reason
        if reason:
            raise RokuError(reason)
        return snapshot

    def channel_icon(self, app_id: str) -> tuple[bytes, str]:
        client = self._require_client()
        return client.query_icon(app_id)

    def power_toggle(self) -> RemoteSnapshot:
        client = self._require_client()
        client.power_toggle(self.session.info)
        return self.refresh()

    def installed_channels(self) -> tuple[ChannelInfo, ...]:
        """Return every installed channel, including ones hidden in child mode."""
        return tuple(
            ChannelInfo(
                app_id=app_id,
                name=name,
                allowed_for_child=self.parental.channel_allowed(app_id),
            )
            for app_id, name in self._channels
        )

    def search_channels(self, query: str) -> tuple[ChannelInfo, ...]:
        snapshot = self.snapshot()
        from roku_remote.backend.ecp import Channel

        filtered = filter_channels(
            [Channel(app_id=item.app_id, name=item.name) for item in snapshot.channels],
            query,
        )
        allowed = {item.app_id: item.allowed_for_child for item in snapshot.channels}
        return tuple(
            ChannelInfo(app_id=item.app_id, name=item.name, allowed_for_child=allowed.get(item.app_id, True))
            for item in filtered
        )

    def set_parent_pin(self, new_pin: str, current_pin: str | None = None) -> RemoteSnapshot:
        self.parental.set_pin(new_pin, current_pin)
        return self.snapshot()

    def unlock_parent(self, pin: str) -> RemoteSnapshot:
        self.parental.unlock(pin)
        return self.snapshot()

    def lock_parent(self) -> RemoteSnapshot:
        self.parental.lock()
        return self.snapshot()

    def set_child_mode(self, enabled: bool) -> RemoteSnapshot:
        self.parental.set_child_mode(enabled)
        return self.refresh()

    def set_educational_only(self, enabled: bool) -> RemoteSnapshot:
        self.parental.set_educational_only(enabled)
        return self.refresh()

    def set_allowed_channels(self, app_ids: list[str]) -> RemoteSnapshot:
        self.parental.set_allowed_channels(app_ids)
        return self.refresh()

    def set_allow_unknown(self, app_ids: list[str]) -> RemoteSnapshot:
        self.parental.set_allow_unknown(app_ids)
        return self.refresh()

    def _require_client(self):
        if not self.session.ensure() or self.session.client is None:
            raise RokuError(self.session.last_error or "Connect to a Roku first.")
        return self.session.client

    def _enforce_child_mode(self) -> None:
        import time

        reason = self.parental.last_block_reason or self.parental.evaluate(
            self._now_playing, self._classification
        )
        if not reason:
            return
        self._last_error = reason
        if time.monotonic() < self._enforce_cooldown_until:
            return
        client = self.session.client
        if client is None:
            return
        try:
            client.keypress("Home")
            self._enforce_cooldown_until = time.monotonic() + 2.0
            self._now_playing = collect_now_playing(client, self.content_sources)
            self._classification = self.classifier.classify(self._now_playing)
        except RokuError as exc:
            self._last_error = f"{reason} ({exc})"


def default_backend(config_root: Path | None = None) -> RemoteBackend:
    if config_root is None:
        return RemoteBackend()
    return RemoteBackend(
        device_store=DeviceStore(config_root / "devices.json"),
        parental_store=ParentalStore(config_root / "parental.json"),
    )
