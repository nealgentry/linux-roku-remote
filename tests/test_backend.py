from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from roku_remote.backend.agent import LocalBagOfWordsClassifier
from roku_remote.backend.api import RemoteBackend
from roku_remote.backend.content_sources import ContentHint
from roku_remote.backend.ecp import ActiveApp, MediaPlayer, TvActiveChannel
from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import NowPlaying
from roku_remote.backend.now_playing import build_now_playing
from roku_remote.backend.parental import ParentalStore
from roku_remote.backend.store import DeviceStore
from tests.mock_roku import MockRoku


class NowPlayingHonestyTests(unittest.TestCase):
    def test_streaming_title_is_unknown(self) -> None:
        playing = build_now_playing(
            ActiveApp(app_id="12", name="Netflix"),
            MediaPlayer(state="play", error=False, position_ms=1000, duration_ms=5000, plugin_name="Netflix"),
            None,
        )
        self.assertFalse(playing.title_known)
        self.assertIsNone(playing.title)
        self.assertEqual(playing.title_label(), "Unknown title")
        self.assertIn("did not report a program title", playing.unknown_reason)
        self.assertEqual(playing.channel_name, "Netflix")
        self.assertEqual(playing.playback_state, "play")

    def test_tuner_title_is_used_when_roku_reports_it(self) -> None:
        playing = build_now_playing(
            ActiveApp(app_id="tvinput.dtv", name="Live TV"),
            MediaPlayer(state="play", error=False),
            TvActiveChannel(
                name="PBS",
                program_title="Nature: Ocean Giants",
                program_description="A science documentary about whales.",
                program_ratings="TV-G",
                active_input=True,
            ),
        )
        self.assertTrue(playing.title_known)
        self.assertEqual(playing.title, "Nature: Ocean Giants")
        self.assertEqual(playing.title_source, "tv-tuner")


class ClassifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.classifier = LocalBagOfWordsClassifier()

    def test_unknown_without_title(self) -> None:
        result = self.classifier.classify(NowPlaying(channel_name="Netflix", title_known=False))
        self.assertEqual(result.label, "unknown")

    def test_educational_title(self) -> None:
        result = self.classifier.classify(
            NowPlaying(
                channel_name="PBS",
                title="Nature science documentary",
                title_known=True,
                description="A lesson about ocean wildlife.",
            )
        )
        self.assertEqual(result.label, "educational")

    def test_non_educational_title(self) -> None:
        result = self.classifier.classify(
            NowPlaying(
                channel_name="YouTube",
                title="Prank gameplay reaction vlog",
                title_known=True,
            )
        )
        self.assertEqual(result.label, "non_educational")


class FakeTitleSource:
    source_id = "test-guide"

    def lookup(self, client, active, player, tv_channel, current):
        if active.app_id == "12":
            return ContentHint(title="Cosmos science lesson", description="A documentary.", source=self.source_id)
        return None


class BackendSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.mock = MockRoku().start()
        self.backend = RemoteBackend(
            device_store=DeviceStore(root / "devices.json"),
            parental_store=ParentalStore(root / "parental.json"),
            timeout=1.5,
            scan_targets=[],
            enable_ssdp=False,
            enable_subnet_scan=False,
        )

    def tearDown(self) -> None:
        self.mock.stop()
        self.tmp.cleanup()

    def test_connect_refresh_and_unknown_title(self) -> None:
        snapshot = self.backend.add_device(self.mock.address)
        self.assertEqual(snapshot.status.name, "Living Room")
        self.assertTrue(snapshot.status.connected)
        names = [channel.name for channel in snapshot.channels]
        self.assertIn("Netflix", names)
        launched = self.backend.launch_channel("12")
        self.assertEqual(launched.now_playing.channel_name, "Netflix")
        self.assertFalse(launched.now_playing.title_known)
        self.assertEqual(launched.now_playing.playback_state, "play")

    def test_switch_between_two_tvs(self) -> None:
        other = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        try:
            first = self.backend.add_device(self.mock.address)
            second = self.backend.add_device(other.address)
            self.assertEqual(second.status.name, "Bedroom")
            self.assertEqual(len(second.devices), 2)
            switched = self.backend.select_device(first.status.identity)
            self.assertEqual(switched.status.name, "Living Room")
        finally:
            other.stop()

    def test_search_lists_unsaved_tvs_without_forgetting_saved_ones(self) -> None:
        other = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        try:
            self.backend.session.scan_targets = [
                ("127.0.0.1", self.mock.port),
                ("127.0.0.1", other.port),
            ]
            self.backend.session.enable_ssdp = False
            saved = self.backend.add_device(self.mock.address)
            self.assertEqual(len(saved.devices), 1)
            snapshot = self.backend.scan()
            self.assertEqual(len(snapshot.devices), 1)
            self.assertEqual(snapshot.devices[0].name, "Living Room")
            found_names = {item.name for item in snapshot.found_devices}
            self.assertEqual(found_names, {"Bedroom"})
            added = self.backend.add_found_device(other.address)
            self.assertEqual(len(added.devices), 2)
            self.assertEqual(added.found_devices, ())
            self.assertIn("No new devices", added.scan_message)
        finally:
            other.stop()

    def test_overview_shows_what_each_saved_tv_is_playing(self) -> None:
        other = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        try:
            self.backend.add_device(self.mock.address)
            self.backend.launch_channel("12")
            self.backend.add_device(other.address)
            self.backend.launch_channel("837")
            snapshot = self.backend.poll()
            by_name = {item.name: item for item in snapshot.overviews}
            self.assertEqual(set(by_name), {"Living Room", "Bedroom"})
            self.assertEqual(by_name["Living Room"].now_playing.channel_name, "Netflix")
            self.assertFalse(by_name["Living Room"].now_playing.title_known)
            self.assertEqual(by_name["Bedroom"].now_playing.channel_name, "YouTube")
            self.assertTrue(by_name["Bedroom"].selected)
        finally:
            other.stop()

    def test_group_command_reaches_selected_tvs_only(self) -> None:
        other = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        third = MockRoku(name="Kitchen", serial="MOCKSERIAL003").start()
        try:
            living = self.backend.add_device(self.mock.address)
            bedroom = self.backend.add_device(other.address)
            kitchen = self.backend.add_device(third.address)
            self.backend.send_key_to_devices(
                [living.status.identity, bedroom.status.identity],
                "Home",
            )
            self.assertIn("keypress:Home", self.mock.keys)
            self.assertIn("keypress:Home", other.keys)
            self.assertNotIn("keypress:Home", third.keys)
            self.assertEqual(kitchen.status.name, "Kitchen")
        finally:
            other.stop()
            third.stop()

    def test_child_mode_is_enforced_on_every_tv_including_group_launch(self) -> None:
        other = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        try:
            living = self.backend.add_device(self.mock.address)
            bedroom = self.backend.add_device(other.address)
            self.backend.launch_channel("12")
            self.backend.select_device(living.status.identity)
            self.backend.launch_channel("12")
            self.backend.set_parent_pin("2468")
            self.backend.set_allowed_channels(["23353"])
            self.backend.set_child_mode(True)
            snapshot = self.backend.poll()
            self.assertEqual(self.mock.active_app_id, "")
            self.assertEqual(other.active_app_id, "")
            self.assertIn("keypress:Home", self.mock.keys)
            self.assertIn("keypress:Home", other.keys)
            self.assertEqual(len(snapshot.overviews), 2)
            self.assertTrue(all(item.connected for item in snapshot.overviews))
            with self.assertRaises(RokuError):
                self.backend.launch_channel_on_devices(
                    [living.status.identity, bedroom.status.identity],
                    "12",
                )
            self.assertEqual(self.mock.launched, ["12"])
            self.assertEqual(other.launched, ["12"])
            self.backend.unlock_parent("2468")
            self.backend.set_allowed_channels(["23353"])
            with self.assertRaises(RokuError):
                self.backend.launch_channel_on_devices(
                    [living.status.identity, bedroom.status.identity],
                    "23353",
                )
            self.assertEqual(self.mock.active_app_id, "")
            self.assertEqual(other.active_app_id, "")
        finally:
            other.stop()

    def test_saved_devices_and_parental_settings_survive_search(self) -> None:
        root = Path(self.tmp.name)
        devices_path = root / "devices.json"
        parental_path = root / "parental.json"
        self.backend.add_device(self.mock.address)
        self.backend.set_parent_pin("1357")
        self.backend.set_allowed_channels(["23353"])
        before_devices = devices_path.read_text(encoding="utf-8")
        before_parental = parental_path.read_text(encoding="utf-8")
        self.backend.session.scan_targets = [("127.0.0.1", self.mock.port)]
        self.backend.session.enable_ssdp = False
        self.backend.scan()
        reloaded_devices = DeviceStore(devices_path)
        reloaded_parental = ParentalStore(parental_path)
        self.assertEqual(len(reloaded_devices.devices), 1)
        self.assertEqual(reloaded_devices.devices[0].serial, "MOCKSERIAL001")
        self.assertTrue(reloaded_parental.settings.pin_set)
        self.assertEqual(reloaded_parental.settings.allowed_app_ids, ["23353"])
        self.assertIn("MOCKSERIAL001", before_devices)
        self.assertIn("pin_hash", before_parental)

    def test_reconnect_after_device_returns(self) -> None:
        self.backend.add_device(self.mock.address)
        port = self.mock.port
        serial = self.mock.serial
        self.mock.stop()
        snapshot = self.backend.poll()
        self.assertFalse(snapshot.status.connected)
        self.assertIn(snapshot.connection_state, {"disconnected", "reconnecting"})
        restored = MockRoku(port=port, serial=serial).start()
        try:
            deadline = time.time() + 4
            connected = False
            while time.time() < deadline:
                snapshot = self.backend.poll()
                if snapshot.status.connected:
                    connected = True
                    break
                time.sleep(0.2)
            self.assertTrue(connected)
        finally:
            restored.stop()

    def test_parental_pin_and_child_mode(self) -> None:
        self.backend.add_device(self.mock.address)
        with self.assertRaises(RokuError):
            self.backend.set_child_mode(True)
        self.backend.set_parent_pin("2468")
        self.backend.lock_parent()
        with self.assertRaises(RokuError):
            self.backend.unlock_parent("0000")
        self.backend.unlock_parent("2468")
        self.backend.set_allowed_channels(["23353"])
        self.backend.set_educational_only(True)
        self.backend.set_child_mode(True)
        visible = [channel.app_id for channel in self.backend.snapshot().channels]
        self.assertEqual(visible, ["23353"])
        with self.assertRaises(RokuError):
            self.backend.launch_channel("12")
        # PBS Kids is allowed, but the mock does not report a title, so child
        # mode stops playback conservatively.
        with self.assertRaises(RokuError):
            self.backend.launch_channel("23353")
        self.assertTrue(self.backend.snapshot().parental.last_block_reason)
        self.assertEqual(self.mock.active_app_id, "")

    def test_educational_tuner_program_allowed(self) -> None:
        self.mock.tuner_active = True
        self.mock.program_title = "Nature science documentary"
        self.mock.program_description = "A lesson about wildlife."
        self.mock.active_app_id = "tvinput.dtv"
        self.mock.active_app_name = "Live TV"
        self.backend.add_device(self.mock.address)
        self.backend.set_parent_pin("1357")
        self.backend.set_allowed_channels(["tvinput.dtv"])
        self.backend.set_child_mode(True)
        snapshot = self.backend.refresh()
        self.assertTrue(snapshot.now_playing.title_known)
        self.assertEqual(snapshot.classification.label, "educational")
        self.assertFalse(snapshot.parental.last_block_reason)
        self.assertEqual(self.mock.active_app_id, "tvinput.dtv")

    def test_content_source_extension_can_supply_title(self) -> None:
        self.backend.register_content_source(FakeTitleSource())
        self.backend.add_device(self.mock.address)
        snapshot = self.backend.launch_channel("12")
        self.assertTrue(snapshot.now_playing.title_known)
        self.assertEqual(snapshot.now_playing.title, "Cosmos science lesson")
        self.assertEqual(snapshot.now_playing.title_source, "test-guide")


class FrontendContractTests(unittest.TestCase):
    def test_frontend_modules_do_not_import_device_layer(self) -> None:
        root = Path(__file__).resolve().parents[1] / "src" / "roku_remote" / "frontend"
        forbidden = (
            "roku_remote.backend.ecp",
            "roku_remote.backend.discovery",
            "roku_remote.backend.network",
            "roku_remote.backend.store",
            "roku_remote.backend.parental",
            "roku_remote.backend.youtube_lounge",
            "roku_remote.backend.youtube_api",
            "roku_remote.backend.youtube_oauth",
            "roku_remote.backend.youtube_service",
            "roku_remote.backend.secure_store",
            "roku_remote.ecp",
            "roku_remote.discovery",
            "roku_remote.store",
        )
        for path in root.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for name in forbidden:
                self.assertNotIn(name, text, f"{path.name} imports {name}")
