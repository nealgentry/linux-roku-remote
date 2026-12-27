from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from roku_remote.backend.api import RemoteBackend
from roku_remote.backend.errors import RokuError
from roku_remote.backend.parental import ParentalStore
from roku_remote.backend.playback_guard import PlayerSample, YoutubeFinishWatch
from roku_remote.backend.store import DeviceStore
from tests.mock_roku import MockRoku


def youtube(**kwargs) -> PlayerSample:
    values = {
        "channel_id": "837",
        "channel_name": "YouTube",
        "plugin_id": "837",
        "plugin_name": "YouTube",
        "state": "play",
        "position_ms": 0,
        "duration_ms": 120_000,
        "is_live": False,
    }
    values.update(kwargs)
    return PlayerSample(**values)


class YoutubeFinishWatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.watch = YoutubeFinishWatch()

    def _play_through(self, positions: list[int], duration: int | None = 120_000) -> None:
        for position in positions:
            reason = self.watch.observe(youtube(state="play", position_ms=position, duration_ms=duration))
            self.assertEqual(reason, "")

    def test_idle_close_from_insignia_observation_does_not_finish(self) -> None:
        reason = self.watch.observe(
            youtube(state="close", position_ms=9400, duration_ms=None)
        )
        self.assertEqual(reason, "")

    def test_pause_does_not_finish(self) -> None:
        self._play_through([1000, 5000, 9000])
        self.assertEqual(self.watch.observe(youtube(state="pause", position_ms=9000)), "")

    def test_buffer_does_not_finish(self) -> None:
        self._play_through([1000, 4000])
        self.assertEqual(self.watch.observe(youtube(state="buffer", position_ms=4000)), "")

    def test_seek_backward_does_not_finish(self) -> None:
        self._play_through([10_000, 20_000, 40_000])
        self.assertEqual(self.watch.observe(youtube(state="play", position_ms=5_000)), "")

    def test_seek_to_start_without_a_stall_does_not_finish(self) -> None:
        self._play_through([10_000, 20_000, 40_000])
        self.assertEqual(self.watch.observe(youtube(state="play", position_ms=500)), "")

    def test_finished_state_after_playback_returns_home(self) -> None:
        self._play_through([1000, 8000, 20_000])
        reason = self.watch.observe(youtube(state="finished", position_ms=120_000))
        self.assertIn("finished", reason.lower())

    def test_close_after_playback_returns_home(self) -> None:
        self._play_through([1000, 8000, 20_000])
        reason = self.watch.observe(youtube(state="close", position_ms=20_000, duration_ms=None))
        self.assertIn("finished", reason.lower())

    def test_stalled_end_then_next_video_returns_home(self) -> None:
        self._play_through([110_000, 118_000, 119_500, 119_500])
        reason = self.watch.observe(youtube(state="play", position_ms=400, duration_ms=90_000))
        self.assertIn("next", reason.lower())

    def test_short_ad_then_longer_video_does_not_finish(self) -> None:
        self._play_through([1000, 8000, 14_000, 14_000], duration=15_000)
        reason = self.watch.observe(youtube(state="play", position_ms=200, duration_ms=180_000))
        self.assertEqual(reason, "")

    def test_pause_near_the_end_does_not_finish(self) -> None:
        self._play_through([110_000, 118_500])
        self.assertEqual(self.watch.observe(youtube(state="pause", position_ms=118_500)), "")


class YoutubeHomeBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.parental_path = root / "parental.json"
        self.mock = MockRoku(name="Living Room", serial="MOCKSERIAL001").start()
        self.backend = RemoteBackend(
            device_store=DeviceStore(root / "devices.json"),
            parental_store=ParentalStore(self.parental_path),
            timeout=1.5,
            scan_targets=[],
            enable_ssdp=False,
            enable_subnet_scan=False,
        )

    def tearDown(self) -> None:
        self.mock.stop()
        self.tmp.cleanup()

    def _youtube(self, mock: MockRoku, state: str, position: int, duration: int | None = 60_000) -> None:
        mock.active_app_id = "837"
        mock.active_app_name = "YouTube"
        mock.playback_state = state
        mock.position_ms = position
        mock.duration_ms = duration
        mock.report_duration = duration is not None

    def test_feature_defaults_on_and_missing_setting_stays_on(self) -> None:
        self.assertTrue(self.backend.snapshot().parental.youtube_home_on_finish)
        self.parental_path.write_text(
            json.dumps({"child_mode": False, "allowed_app_ids": ["23353"]}) + "\n",
            encoding="utf-8",
        )
        reloaded = ParentalStore(self.parental_path)
        self.assertTrue(reloaded.settings.youtube_home_on_finish)
        self.assertEqual(reloaded.settings.allowed_app_ids, ["23353"])

    def test_child_cannot_disable_without_parent_pin(self) -> None:
        self.backend.set_parent_pin("2468")
        self.backend.set_child_mode(True)
        self.backend.lock_parent()
        with self.assertRaises(RokuError):
            self.backend.set_youtube_home_on_finish(False)
        self.assertTrue(self.backend.snapshot().parental.youtube_home_on_finish)

    def test_parent_can_disable_after_unlock(self) -> None:
        self.backend.set_parent_pin("2468")
        self.backend.lock_parent()
        with self.assertRaises(RokuError):
            self.backend.set_youtube_home_on_finish(False)
        self.backend.unlock_parent("2468")
        snapshot = self.backend.set_youtube_home_on_finish(False)
        self.assertFalse(snapshot.parental.youtube_home_on_finish)

    def test_finished_youtube_returns_only_that_tv_home(self) -> None:
        other = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        try:
            self.backend.add_device(self.mock.address)
            self.backend.add_device(other.address)
            self._youtube(self.mock, "play", 1000)
            self._youtube(other, "play", 1000)
            self.backend.watch_playback()
            self._youtube(self.mock, "play", 12_000)
            self._youtube(other, "play", 12_000)
            self.backend.watch_playback()
            self._youtube(self.mock, "close", 12_000, duration=None)
            self._youtube(other, "pause", 12_000)
            snapshot = self.backend.watch_playback()
            self.assertEqual(self.mock.active_app_id, "")
            self.assertIn("keypress:Home", self.mock.keys)
            self.assertEqual(other.active_app_id, "837")
            self.assertNotIn("keypress:Home", other.keys)
            self.assertIn("Home", snapshot.notice)
        finally:
            other.stop()

    def test_idle_youtube_close_does_not_send_home(self) -> None:
        self.backend.add_device(self.mock.address)
        self._youtube(self.mock, "close", 9400, duration=None)
        self.backend.watch_playback()
        self.backend.poll()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertNotIn("keypress:Home", self.mock.keys)

    def test_disabled_feature_leaves_finished_video_alone(self) -> None:
        self.backend.add_device(self.mock.address)
        self.backend.set_parent_pin("1357")
        self.backend.set_youtube_home_on_finish(False)
        self._youtube(self.mock, "play", 1000)
        self.backend.watch_playback()
        self._youtube(self.mock, "finished", 60_000)
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertNotIn("keypress:Home", self.mock.keys)
