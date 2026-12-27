"""Documented backend interface used by the GTK frontend and tests.

The frontend must not import ECP, discovery, parental storage, or the
classifier directly. It calls RemoteBackend and renders RemoteSnapshot.
"""

from __future__ import annotations

import time
from pathlib import Path

from roku_remote.backend.agent import ContentClassifier, load_classifier
from roku_remote.backend.content_sources import ContentInfoSource, ContentSourceRegistry
from roku_remote.backend.ecp import RokuClient, filter_channels
from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import (
    ChannelInfo,
    DeviceOverview,
    DeviceStatus,
    DeviceSummary,
    FoundDeviceSummary,
    NowPlaying,
    RemoteSnapshot,
    YoutubeVideoInfo,
)
from roku_remote.backend.now_playing import collect_now_playing
from roku_remote.backend.parental import ParentalController, ParentalStore
from roku_remote.backend.playback_guard import PlayerSample, YoutubeFinishWatch, is_youtube
from roku_remote.backend.session import DeviceSession
from roku_remote.backend.store import DeviceStore, SavedDevice
from roku_remote.backend.youtube_service import YoutubeContentSource, YoutubeService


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
        scan_targets: list[tuple[str, int]] | None = None,
        enable_ssdp: bool = True,
        enable_subnet_scan: bool = True,
        youtube: YoutubeService | None = None,
    ) -> None:
        self.session = DeviceSession(
            store=device_store,
            timeout=timeout,
            scan_targets=scan_targets,
            enable_ssdp=enable_ssdp,
            enable_subnet_scan=enable_subnet_scan,
        )
        self.parental = ParentalController(parental_store)
        self.classifier = classifier or load_classifier()
        self.content_sources = ContentSourceRegistry()
        config_root = None
        if device_store is not None:
            config_root = device_store.path.parent
        elif parental_store is not None:
            config_root = parental_store.path.parent
        self.youtube = youtube or YoutubeService(config_root)
        self.content_sources.register(YoutubeContentSource(self.youtube, self._identity_for_client))
        self._channels: list[tuple[str, str]] = []
        self._now_playing = NowPlaying()
        self._classification = None
        self._last_error = ""
        self._enforce_cooldown_until = 0.0
        self._device_cooldowns: dict[str, float] = {}
        self._volume: int | None = None
        self._muted: bool | None = None
        self._overviews: dict[str, DeviceOverview] = {}
        self._watches: dict[str, YoutubeFinishWatch] = {}
        self._notice = ""
        self._youtube_watch_active = False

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
                )
                or bool(self._overviews.get(device.identity) and self._overviews[device.identity].connected),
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
        found = tuple(
            FoundDeviceSummary(
                host=item.host,
                port=item.port,
                name=item.name,
                serial=item.serial,
                model_name=item.model_name,
                source=item.source,
                already_saved=self._found_is_saved(item.serial, item.host, item.port),
            )
            for item in self.session.last_found
            if not self._found_is_saved(item.serial, item.host, item.port)
        )
        overviews = tuple(self._overview_for(device, selected) for device in self.session.store.devices)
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
            found_devices=found,
            overviews=overviews,
            scan_message=self.session.last_scan_message,
            notice=self._notice,
            youtube_watch_active=self._youtube_watch_active,
            youtube=self.youtube.status([(device.identity, device.name) for device in self.session.store.devices]),
        )

    def scan(self) -> RemoteSnapshot:
        """Search the local network for Rokus that can be added."""
        try:
            self.session.search()
            if self.session.store.devices and not self.session.connected:
                target = self.session.store.last_device()
                if target is not None:
                    try:
                        self.select_device(target.identity)
                    except RokuError as exc:
                        self._last_error = str(exc)
        except RokuError as exc:
            self._last_error = str(exc)
        snapshot = self.refresh()
        self._refresh_other_overviews()
        return self.snapshot()

    def add_device(self, address: str) -> RemoteSnapshot:
        self.session.add_manual(address)
        self._refresh_scan_message()
        return self.refresh()

    def _refresh_scan_message(self) -> None:
        unsaved = [
            item
            for item in self.session.last_found
            if not self._found_is_saved(item.serial, item.host, item.port)
        ]
        if unsaved:
            noun = "device" if len(unsaved) == 1 else "devices"
            self.session.last_scan_message = f"Found {len(unsaved)} Roku {noun} to add."
        elif self.session.last_found:
            self.session.last_scan_message = "Saved Rokus are up to date. No new devices to add."

    def add_found_device(self, address: str) -> RemoteSnapshot:
        """Save and connect to a device returned by the last local search."""
        return self.add_device(address)

    def select_device(self, identity: str) -> RemoteSnapshot:
        self.session.select(identity)
        return self.refresh()

    def forget_device(self, identity: str) -> RemoteSnapshot:
        self.session.forget(identity)
        self.youtube.forget(identity)
        self._overviews.pop(identity, None)
        self._refresh_scan_message()
        remaining = self.session.store.last_device()
        if remaining is not None:
            try:
                self.session.select(remaining.identity)
            except RokuError as exc:
                self._last_error = str(exc)
        return self.refresh()

    def refresh(self) -> RemoteSnapshot:
        self._notice = ""
        self.youtube.restore_saved([device.identity for device in self.session.store.devices])
        if self.parental.settings.youtube_disable_autoplay:
            for device in self.session.store.devices:
                playback = self.youtube.playback(device.identity)
                if playback.connected and playback.autoplay_enabled is not False:
                    try:
                        self.youtube.set_autoplay(device.identity, False)
                    except RokuError:
                        pass
        if not self.session.ensure():
            self._refresh_other_overviews()
            return self.snapshot()
        client = self.session.client
        if client is None:
            self._refresh_other_overviews()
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
        identity = self.session.info.identity if self.session.info is not None else ""
        if identity and self.session.client is not None:
            self._resume_approved_ad(identity, self.session.client)
            self._now_playing = collect_now_playing(self.session.client, self.content_sources)
            self._classification = self.classifier.classify(self._now_playing)
        blocked = self._evaluate_playback(identity, self._now_playing, self._classification)
        if blocked:
            self._last_error = blocked
        self._enforce_child_mode()
        if self.session.client is not None and self.session.info is not None:
            self._guard_youtube(self.session.info.identity, self.session.client)
            if self._notice:
                self._now_playing = collect_now_playing(self.session.client, self.content_sources)
                self._classification = self.classifier.classify(self._now_playing)
        if self.session.info is not None:
            self._overviews[self.session.info.identity] = DeviceOverview(
                identity=self.session.info.identity,
                name=self.session.info.name,
                host=self.session.info.host,
                port=self.session.info.port,
                model_name=self.session.info.model_name,
                connected=self.session.connected,
                selected=True,
                power_mode=self.session.info.power_mode,
                now_playing=self._now_playing,
                classification=self._classification,
                last_error=self._last_error,
                last_block_reason=self.parental.last_block_reason,
            )
        self._refresh_other_overviews()
        self._youtube_watch_active = self._any_youtube_active()
        return self.snapshot()

    def poll(self) -> RemoteSnapshot:
        """Heartbeat used by the frontend for reconnection and child-mode checks."""
        return self.refresh()

    def watch_playback(self) -> RemoteSnapshot:
        """Check every saved TV for blocked or finished YouTube playback."""
        self._notice = ""
        watching = False
        self.youtube.restore_saved([device.identity for device in self.session.store.devices])
        if not self.parental.settings.youtube_home_on_finish:
            self._watches.clear()
        for device in list(self.session.store.devices):
            try:
                client, current = self._client_for_identity(device.identity)
                if self._resume_approved_ad(current.identity, client):
                    watching = True
                elif self._enforce_youtube_approval(current.identity, client):
                    watching = True
                if self.parental.settings.youtube_home_on_finish and self._guard_youtube(current.identity, client):
                    watching = True
                elif self._youtube_active(client):
                    watching = True
            except RokuError:
                continue
        self._youtube_watch_active = watching
        if self.session.client is not None:
            self._now_playing = collect_now_playing(self.session.client, self.content_sources)
            self._classification = self.classifier.classify(self._now_playing)
        return self.snapshot()

    def send_key(self, key: str) -> RemoteSnapshot:
        client = self._require_client()
        if self.parental.settings.child_mode and key in {"Home"}:
            client.keypress(key)
            return self.refresh()
        if key == "Play" and self.session.info is not None and self.youtube.lounge_connected(self.session.info.identity):
            playback = self.youtube.playback(self.session.info.identity)
            if playback.state == "playing":
                self.youtube.pause(self.session.info.identity)
            else:
                self.youtube.play(self.session.info.identity)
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

    def send_key_to_devices(self, identities: list[str], key: str) -> RemoteSnapshot:
        """Send one control key to several saved TVs. Parental rules still apply."""
        targets = self._require_identities(identities)
        errors: list[str] = []
        for identity in targets:
            try:
                client, device = self._client_for_identity(identity)
                client.keypress(key)
                self._inspect_and_enforce(device, client)
            except RokuError as exc:
                errors.append(f"{identity}: {exc}")
        snapshot = self.refresh()
        if errors:
            self._last_error = "Some TVs did not accept the command. " + " ".join(errors)
            return self.snapshot()
        return snapshot

    def launch_channel_on_devices(self, identities: list[str], app_id: str) -> RemoteSnapshot:
        if not self.parental.channel_allowed(app_id):
            raise RokuError("That channel is blocked by parental controls.")
        targets = self._require_identities(identities)
        errors: list[str] = []
        blocked: list[str] = []
        for identity in targets:
            try:
                client, device = self._client_for_identity(identity)
                client.launch(app_id)
                reason = self._inspect_and_enforce(device, client)
                if reason:
                    blocked.append(f"{device.name or identity}: {reason}")
            except RokuError as exc:
                errors.append(f"{identity}: {exc}")
        snapshot = self.refresh()
        if blocked:
            raise RokuError(blocked[0])
        if errors:
            self._last_error = "Some TVs did not launch the channel. " + " ".join(errors)
            return self.snapshot()
        return snapshot

    def power_toggle_devices(self, identities: list[str]) -> RemoteSnapshot:
        targets = self._require_identities(identities)
        errors: list[str] = []
        for identity in targets:
            try:
                client, device = self._client_for_identity(identity)
                info = client.query_device_info()
                client.power_toggle(info)
                self._inspect_and_enforce(device, client)
            except RokuError as exc:
                errors.append(f"{identity}: {exc}")
        snapshot = self.refresh()
        if errors:
            self._last_error = "Some TVs did not accept power. " + " ".join(errors)
            return self.snapshot()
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

    def set_youtube_home_on_finish(self, enabled: bool) -> RemoteSnapshot:
        self.parental.set_youtube_home_on_finish(enabled)
        if not enabled:
            self._watches.clear()
            self._youtube_watch_active = False
        return self.snapshot()

    def pair_youtube_tv(self, identity: str, code: str) -> RemoteSnapshot:
        self.parental.require_youtube_admin()
        if self.session.store.find(identity) is None:
            raise RokuError("That Roku is not in the saved device list.")
        self.youtube.pair(
            identity,
            code,
            disable_autoplay=self.parental.settings.youtube_disable_autoplay,
        )
        return self.refresh()

    def disconnect_youtube_tv(self, identity: str) -> RemoteSnapshot:
        self.parental.require_youtube_admin()
        self.youtube.disconnect(identity)
        return self.snapshot()

    def youtube_play(self, identity: str | None = None) -> RemoteSnapshot:
        self.youtube.play(self._youtube_identity(identity))
        return self.refresh()

    def youtube_pause(self, identity: str | None = None) -> RemoteSnapshot:
        self.youtube.pause(self._youtube_identity(identity))
        return self.refresh()

    def youtube_next(self, identity: str | None = None) -> RemoteSnapshot:
        self.youtube.next_video(self._youtube_identity(identity))
        return self.refresh()

    def youtube_previous(self, identity: str | None = None) -> RemoteSnapshot:
        self.youtube.previous_video(self._youtube_identity(identity))
        return self.refresh()

    def play_youtube_video(self, video_id: str, identity: str | None = None) -> RemoteSnapshot:
        target = self._youtube_identity(identity)
        cleaned = video_id.strip()
        video = self.youtube.lookup(cleaned)
        if self.youtube.lounge_connected(target):
            lounge_state = "connected"
        elif self.youtube.is_paired(target):
            lounge_state = "disconnected"
        else:
            lounge_state = "unpaired"
        playing = NowPlaying(
            channel_id="837",
            channel_name="YouTube",
            title=None if video is None else video.title,
            title_known=video is not None,
            title_source="" if video is None else video.source,
            description="" if video is None else video.description,
            extra={"video_id": cleaned, "youtube_lounge": lounge_state},
        )
        classification = self.classifier.classify(playing)
        reason = self.parental.block_reason(playing, classification)
        if reason:
            raise RokuError(reason)
        client, _device = self._client_for_identity(target)
        try:
            active = client.query_active_app()
            if active.app_id != "837":
                client.launch("837")
        except RokuError:
            pass
        self.youtube.play_video(target, video_id)
        return self.refresh()

    def set_youtube_disable_autoplay(self, enabled: bool) -> RemoteSnapshot:
        self.parental.set_youtube_disable_autoplay(enabled)
        self.youtube.apply_autoplay(
            [device.identity for device in self.session.store.devices],
            not enabled,
        )
        return self.snapshot()

    def set_youtube_approved_only(self, enabled: bool) -> RemoteSnapshot:
        self.parental.set_youtube_approved_only(enabled)
        return self.refresh()

    def approve_youtube_video(self, video_id: str) -> RemoteSnapshot:
        self.parental.approve_video(video_id)
        return self.refresh()

    def approve_current_youtube_video(self, identity: str | None = None) -> RemoteSnapshot:
        target = self._youtube_identity(identity)
        video_id = self.youtube.playback(target).video_id
        if not video_id:
            raise RokuError("No YouTube video is identified on this TV yet.")
        self.parental.approve_video(video_id)
        return self.refresh()

    def unapprove_youtube_video(self, video_id: str) -> RemoteSnapshot:
        self.parental.unapprove_video(video_id)
        return self.refresh()

    def approved_youtube_videos(self) -> tuple[YoutubeVideoInfo, ...]:
        return self.youtube.approved_videos(list(self.parental.settings.approved_video_ids))

    def install_google_client(self, path: str) -> RemoteSnapshot:
        self.parental.require_youtube_admin()
        self.youtube.install_client_file(path)
        return self.snapshot()

    def start_google_sign_in(self) -> str:
        self.parental.require_youtube_admin()
        return self.youtube.start_google_sign_in()

    def finish_google_sign_in(self) -> RemoteSnapshot:
        self.parental.require_youtube_admin()
        self.youtube.finish_google_sign_in()
        return self.snapshot()

    def sign_out_google(self) -> RemoteSnapshot:
        self.parental.require_youtube_admin()
        self.youtube.sign_out_google()
        return self.snapshot()

    def youtube_playlists(self) -> tuple[YoutubeVideoInfo, ...]:
        self._require_youtube_browse()
        return self.youtube.playlists()

    def youtube_subscriptions(self) -> tuple[YoutubeVideoInfo, ...]:
        self._require_youtube_browse()
        return self.youtube.subscriptions()

    def youtube_liked_videos(self) -> tuple[YoutubeVideoInfo, ...]:
        self._require_youtube_browse()
        return self.youtube.liked_videos()

    def youtube_playlist_videos(self, playlist_id: str) -> tuple[YoutubeVideoInfo, ...]:
        self._require_youtube_browse()
        return self.youtube.playlist_videos(playlist_id)

    def _require_client(self):
        if not self.session.ensure() or self.session.client is None:
            raise RokuError(self.session.last_error or "Connect to a Roku first.")
        return self.session.client

    def _require_identities(self, identities: list[str]) -> list[str]:
        cleaned = []
        seen: set[str] = set()
        for identity in identities:
            text = identity.strip()
            if not text or text in seen:
                continue
            if self.session.store.find(text) is None:
                raise RokuError("One of the selected TVs is not in the saved device list.")
            seen.add(text)
            cleaned.append(text)
        if not cleaned:
            raise RokuError("Select at least one TV.")
        return cleaned

    def _client_for_identity(self, identity: str) -> tuple[RokuClient, SavedDevice]:
        if (
            self.session.connected
            and self.session.client is not None
            and self.session.info is not None
            and self.session.info.identity == identity
        ):
            device = self.session.store.find(identity)
            if device is None:
                raise RokuError("That Roku is not in the saved device list.")
            return self.session.client, device
        return self.session.client_for(identity, timeout=min(self.session.timeout, 2.0))

    def _found_is_saved(self, serial: str, host: str, port: int) -> bool:
        if serial and self.session.store.find(serial) is not None:
            return True
        return self.session.store.find_address(host, port) is not None

    def _overview_for(self, device: SavedDevice, selected: str) -> DeviceOverview:
        cached = self._overviews.get(device.identity)
        if cached is not None:
            return DeviceOverview(
                identity=device.identity,
                name=device.name or cached.name,
                host=device.host,
                port=device.port,
                model_name=device.model_name or cached.model_name,
                connected=cached.connected,
                selected=device.identity == selected,
                power_mode=cached.power_mode,
                now_playing=cached.now_playing,
                classification=cached.classification,
                last_error=cached.last_error,
                last_block_reason=cached.last_block_reason,
            )
        return DeviceOverview(
            identity=device.identity,
            name=device.name,
            host=device.host,
            port=device.port,
            model_name=device.model_name,
            connected=False,
            selected=device.identity == selected,
        )

    def _refresh_other_overviews(self) -> None:
        selected = self.session.info.identity if self.session.info is not None else ""
        for device in list(self.session.store.devices):
            if device.identity == selected and self.session.connected:
                continue
            self._overviews[device.identity] = self._poll_saved_device(device)

    def _poll_saved_device(self, device: SavedDevice) -> DeviceOverview:
        try:
            client, current = self.session.client_for(device.identity, timeout=min(self.session.timeout, 1.5))
            info = client.query_device_info()
            self._resume_approved_ad(current.identity, client)
            playing = collect_now_playing(client, self.content_sources)
            classification = self.classifier.classify(playing)
            reason = self._playback_block_reason(current.identity, playing, classification)
            last_error = reason
            if reason:
                self._enforce_on_client(current.identity, client, reason)
                self.youtube.note_block(current.identity)
                self.youtube.clear_after_home(current.identity)
                playing = collect_now_playing(client, self.content_sources)
                classification = self.classifier.classify(playing)
            if self._guard_youtube(current.identity, client):
                playing = collect_now_playing(client, self.content_sources)
                classification = self.classifier.classify(playing)
            return DeviceOverview(
                identity=info.identity,
                name=info.name,
                host=info.host,
                port=info.port,
                model_name=info.model_name,
                connected=True,
                selected=False,
                power_mode=info.power_mode,
                now_playing=playing,
                classification=classification,
                last_error=last_error,
                last_block_reason=reason,
            )
        except RokuError as exc:
            return DeviceOverview(
                identity=device.identity,
                name=device.name,
                host=device.host,
                port=device.port,
                model_name=device.model_name,
                connected=False,
                selected=False,
                last_error=str(exc),
            )

    def _inspect_and_enforce(self, device: SavedDevice, client: RokuClient) -> str:
        playing = collect_now_playing(client, self.content_sources)
        classification = self.classifier.classify(playing)
        reason = self._playback_block_reason(device.identity, playing, classification)
        if reason:
            self._enforce_on_client(device.identity, client, reason)
            self.youtube.note_block(device.identity)
            self.youtube.clear_after_home(device.identity)
        self._guard_youtube(device.identity, client)
        playing = collect_now_playing(client, self.content_sources)
        classification = self.classifier.classify(playing)
        self._overviews[device.identity] = DeviceOverview(
            identity=device.identity,
            name=device.name,
            host=device.host,
            port=device.port,
            model_name=device.model_name,
            connected=True,
            selected=self.session.info is not None and self.session.info.identity == device.identity,
            now_playing=playing,
            classification=classification,
            last_error=reason,
            last_block_reason=reason,
        )
        return reason

    def _enforce_child_mode(self) -> None:
        identity = self.session.info.identity if self.session.info is not None else ""
        reason = self.parental.last_block_reason or self._playback_block_reason(
            identity, self._now_playing, self._classification
        )
        if not reason:
            return
        self._last_error = reason
        # A recent Home does not excuse blocked playback that is still on screen.
        if time.monotonic() < self._enforce_cooldown_until and not self._now_playing.channel_id:
            return
        client = self.session.client
        if client is None:
            return
        try:
            client.keypress("Home")
            if self.session.info is not None:
                self.youtube.note_block(self.session.info.identity)
                self.youtube.clear_after_home(self.session.info.identity)
            self._enforce_cooldown_until = time.monotonic() + 0.4
            if self.session.info is not None:
                self._device_cooldowns[self.session.info.identity] = self._enforce_cooldown_until
            self._now_playing = collect_now_playing(client, self.content_sources)
            self._classification = self.classifier.classify(self._now_playing)
        except RokuError as exc:
            self._last_error = f"{reason} ({exc})"

    def _any_youtube_active(self) -> bool:
        if is_youtube(
            PlayerSample(
                channel_id=self._now_playing.channel_id,
                channel_name=self._now_playing.channel_name,
                plugin_name=self._now_playing.plugin_name,
            )
        ):
            return True
        for overview in self._overviews.values():
            playing = overview.now_playing
            if is_youtube(
                PlayerSample(
                    channel_id=playing.channel_id,
                    channel_name=playing.channel_name,
                    plugin_name=playing.plugin_name,
                )
            ):
                return True
        return False

    def _youtube_active(self, client: RokuClient) -> bool:
        try:
            active = client.query_active_app()
            player = client.query_media_player()
        except RokuError:
            return False
        return is_youtube(
            PlayerSample(
                channel_id=active.app_id,
                channel_name=active.name,
                plugin_id=player.plugin_id,
                plugin_name=player.plugin_name,
            )
        )

    def _enforce_youtube_approval(self, identity: str, client: RokuClient) -> bool:
        """Return True if YouTube is active. In child mode, send Home unless the video is approved."""
        if not self._youtube_active(client):
            return False
        if not self.parental.settings.child_mode:
            return True
        playing = collect_now_playing(client, self.content_sources)
        classification = self.classifier.classify(playing)
        reason = self._playback_block_reason(identity, playing, classification)
        if not reason:
            self.parental.last_block_reason = ""
        if reason:
            self.parental.last_block_reason = reason
            self._last_error = reason
            self._enforce_on_client(identity, client, reason)
            self.youtube.note_block(identity)
            self.youtube.clear_after_home(identity)
            name = self.session.store.find(identity)
            label = name.name if name is not None and name.name else identity
            self._notice = f"{reason} Returned {label} to Home."
        return True

    def _resume_approved_ad(self, identity: str, client: RokuClient) -> bool:
        """Reopen YouTube when a blocked ID is later identified as an ad for approved content."""
        if not self.parental.settings.child_mode or not self.parental.settings.youtube_approved_only:
            return False
        if not self.youtube.approved_ad_to_resume(identity, self.parental.video_approved):
            return False
        try:
            if not self._youtube_active(client):
                client.launch("837")
            self.youtube.clear_block(identity)
            self.youtube.reset_finish(identity)
            self.parental.last_block_reason = ""
            return True
        except RokuError:
            return False

    def _guard_youtube(self, identity: str, client: RokuClient) -> bool:
        """Return True if this TV is in YouTube. Send Home when a video finished."""
        if not self.parental.settings.youtube_home_on_finish:
            self._watches.pop(identity, None)
            self.youtube.reset_finish(identity)
            return False
        try:
            active = client.query_active_app()
            player = client.query_media_player()
        except RokuError:
            return False
        sample = PlayerSample(
            channel_id=active.app_id,
            channel_name=active.name,
            plugin_id=player.plugin_id,
            plugin_name=player.plugin_name,
            state=player.state,
            position_ms=player.position_ms,
            duration_ms=player.duration_ms,
            is_live=player.is_live,
        )
        if not is_youtube(sample):
            self._watches.pop(identity, None)
            self.youtube.reset_finish(identity)
            return False
        if self.youtube.lounge_connected(identity):
            reason = self.youtube.observe_finish(identity)
            if reason:
                self._send_youtube_home(identity, client, reason)
            return True
        watch = self._watches.setdefault(identity, YoutubeFinishWatch())
        reason = watch.observe(sample)
        if reason:
            self._send_youtube_home(identity, client, reason, watch)
        return True

    def _send_youtube_home(
        self,
        identity: str,
        client: RokuClient,
        reason: str,
        watch: YoutubeFinishWatch | None = None,
    ) -> None:
        try:
            client.keypress("Home")
            self.youtube.note_block(identity)
            self.youtube.clear_after_home(identity)
            if watch is not None:
                watch.reset()
            self.youtube.reset_finish(identity)
            name = self.session.store.find(identity)
            label = name.name if name is not None and name.name else identity
            self._notice = f"{reason} Returned {label} to Home."
        except RokuError as exc:
            self._last_error = str(exc)

    def _evaluate_playback(self, identity: str, playing: NowPlaying, classification) -> str:
        reason = self._playback_block_reason(identity, playing, classification)
        self.parental.last_block_reason = reason
        return reason

    def _playback_block_reason(self, identity: str, playing: NowPlaying, classification) -> str:
        """Child-mode reason, including bounded YouTube loading and ad handling."""
        if not self.parental.settings.child_mode:
            return ""
        app_id = playing.channel_id
        if not app_id:
            return ""
        if app_id not in self.parental.settings.allowed_app_ids:
            return f"{playing.channel_name} is not on the parent-approved channel list."
        youtube = app_id == "837" or "youtube" in (playing.channel_name or "").strip().lower()
        if youtube and self.parental.settings.youtube_approved_only:
            lounge = str(playing.extra.get("youtube_lounge") or "")
            if lounge != "connected" or not identity:
                return "Child mode allows only parent-approved YouTube videos."
            decision = self.youtube.child_decision(identity, self.parental.video_approved)
            if decision == "block":
                return "Child mode allows only parent-approved YouTube videos."
            return ""
        return self.parental.block_reason(playing, classification)

    def _enforce_on_client(self, identity: str, client: RokuClient, reason: str) -> None:
        now = time.monotonic()
        playing = collect_now_playing(client, self.content_sources)
        if now < self._device_cooldowns.get(identity, 0.0) and not playing.channel_id:
            return
        try:
            client.keypress("Home")
            self._device_cooldowns[identity] = now + 0.4
        except RokuError:
            return


    def _identity_for_client(self, client: RokuClient) -> str:
        device = self.session.store.find_address(client.host, client.port)
        if device is not None:
            return device.identity
        if self.session.info is not None and self.session.client is client:
            return self.session.info.identity
        return ""

    def _youtube_identity(self, identity: str | None) -> str:
        if identity:
            if self.session.store.find(identity) is None:
                raise RokuError("That Roku is not in the saved device list.")
            return identity
        if self.session.info is not None:
            return self.session.info.identity
        if self.session.store.last_identity:
            return self.session.store.last_identity
        raise RokuError("Connect to a Roku first.")

    def _require_youtube_browse(self) -> None:
        self.parental.require_youtube_admin()


def default_backend(config_root: Path | None = None) -> RemoteBackend:
    if config_root is None:
        return RemoteBackend()
    return RemoteBackend(
        device_store=DeviceStore(config_root / "devices.json"),
        parental_store=ParentalStore(config_root / "parental.json"),
        youtube=YoutubeService(config_root),
    )
