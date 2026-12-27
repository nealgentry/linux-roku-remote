from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path

from roku_remote.backend.api import RemoteBackend
from roku_remote.backend.errors import RokuError
from roku_remote.backend.parental import ParentalStore
from roku_remote.backend.store import DeviceStore
from roku_remote.backend.youtube_api import YoutubeVideo
from roku_remote.backend.youtube_lounge import FakeLoungeClient, LoungeFinishWatch, LoungePlayback
from roku_remote.backend.youtube_oauth import GoogleOAuth
from roku_remote.backend.youtube_service import YoutubeService
from tests.mock_roku import MockRoku


class FakeMetadata:
    def __init__(self) -> None:
        self.videos = {
            "edu1234567": YoutubeVideo(
                video_id="edu1234567",
                title="Nature science documentary",
                description="A lesson about ocean wildlife.",
                channel_title="Science Lab",
                source="youtube-oembed",
            ),
            "fun1234567": YoutubeVideo(
                video_id="fun1234567",
                title="Prank gameplay reaction vlog",
                description="A loud challenge video.",
                channel_title="Prank Channel",
                made_for_kids=False,
                source="youtube-data-api",
            ),
        }
        self.oembed_calls: list[str] = []
        self.api_calls: list[str] = []

    def oembed(self, video_id: str) -> YoutubeVideo | None:
        self.oembed_calls.append(video_id)
        video = self.videos.get(video_id)
        if video is None:
            return None
        return YoutubeVideo(
            video_id=video.video_id,
            title=video.title,
            channel_title=video.channel_title,
            source="youtube-oembed",
        )

    def data_api_video(self, video_id: str, access_token: str) -> YoutubeVideo | None:
        self.api_calls.append(video_id)
        if not access_token:
            return None
        return self.videos.get(video_id)

    def list_playlists(self, access_token: str) -> list[dict[str, str]]:
        return [{"id": "PLedu", "title": "Science lessons", "channel": "Parent"}]

    def list_subscriptions(self, access_token: str) -> list[dict[str, str]]:
        return [{"id": "UCscience", "title": "Science Lab", "channel": "Science Lab"}]

    def list_playlist_videos(self, access_token: str, playlist_id: str) -> list[YoutubeVideo]:
        return [self.videos["edu1234567"], self.videos["fun1234567"]]

    def liked_playlist_id(self, access_token: str) -> str:
        return "LLparent"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class DelayedLounge(FakeLoungeClient):
    """Real Lounge reports a newly started video after the play command returns."""

    def play_video(self, video_id: str) -> None:
        self.commands.append(f"play_video:{video_id}")
        self.pending = video_id


class LoungeFinishWatchTests(unittest.TestCase):
    def test_pause_does_not_finish(self) -> None:
        watch = LoungeFinishWatch()
        self.assertEqual(watch.observe(LoungePlayback(video_id="edu1234567", state="playing", connected=True, position_s=10, duration_s=120)), "")
        self.assertEqual(watch.observe(LoungePlayback(video_id="edu1234567", state="paused", connected=True, position_s=10, duration_s=120)), "")

    def test_ended_buffering_near_the_end_finishes(self) -> None:
        watch = LoungeFinishWatch()
        watch.observe(LoungePlayback(video_id="edu1234567", state="playing", connected=True, position_s=40, duration_s=120))
        reason = watch.observe(
            LoungePlayback(video_id="edu1234567", state="buffering", connected=True, position_s=119, duration_s=120)
        )
        self.assertIn("finished", reason.lower())

    def test_video_change_after_playback_finishes(self) -> None:
        watch = LoungeFinishWatch()
        watch.observe(LoungePlayback(video_id="edu1234567", state="playing", connected=True, position_s=40, duration_s=120))
        reason = watch.observe(LoungePlayback(video_id="fun1234567", state="playing", connected=True, position_s=1, duration_s=90))
        self.assertIn("next", reason.lower())

    def test_ad_does_not_finish(self) -> None:
        watch = LoungeFinishWatch()
        watch.observe(LoungePlayback(video_id="edu1234567", state="playing", connected=True, position_s=10, duration_s=120))
        self.assertEqual(
            watch.observe(LoungePlayback(video_id="ad9999999", state="advertisement", connected=True)),
            "",
        )


class YoutubeBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mock = MockRoku().start()
        self.lounges: dict[str, FakeLoungeClient] = {}
        self.metadata = FakeMetadata()
        self.oauth = GoogleOAuth(self.root, token_post=self._token_post)
        self.youtube = YoutubeService(
            self.root,
            lounge_factory=self._lounge,
            metadata=self.metadata,
            oauth=self.oauth,
        )
        self.backend = RemoteBackend(
            device_store=DeviceStore(self.root / "devices.json"),
            parental_store=ParentalStore(self.root / "parental.json"),
            timeout=1.5,
            scan_targets=[],
            enable_ssdp=False,
            enable_subnet_scan=False,
            youtube=self.youtube,
        )

    def tearDown(self) -> None:
        self.youtube.close()
        self.mock.stop()
        self.tmp.cleanup()

    def _lounge(self, identity: str) -> FakeLoungeClient:
        client = FakeLoungeClient()
        self.lounges[identity] = client
        return client

    def _token_post(self, url: str, body: dict[str, str]) -> dict:
        self.assertNotIn("token-test", url)
        return {
            "access_token": "access-test",
            "refresh_token": "refresh-google",
            "expires_in": 3600,
            "token_type": "Bearer",
        }

    def _youtube_on_tv(self) -> str:
        snapshot = self.backend.add_device(self.mock.address)
        self.mock.active_app_id = "837"
        self.mock.active_app_name = "YouTube"
        self.mock.playback_state = "play"
        self.mock.position_ms = 5000
        return snapshot.status.identity

    def test_app_works_when_youtube_is_not_connected(self) -> None:
        snapshot = self.backend.add_device(self.mock.address)
        self.assertTrue(snapshot.status.connected)
        launched = self.backend.launch_channel("12")
        self.assertEqual(launched.now_playing.channel_name, "Netflix")
        self.assertFalse(launched.youtube.tvs[0].paired)

    def test_pair_stores_credentials_privately_and_shows_oembed_title(self) -> None:
        identity = self._youtube_on_tv()
        lounge = None
        snapshot = self.backend.pair_youtube_tv(identity, "1234 5678 9012")
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        snapshot = self.backend.refresh()
        self.assertTrue(snapshot.now_playing.title_known)
        self.assertEqual(snapshot.now_playing.title, "Nature science documentary")
        self.assertEqual(snapshot.now_playing.title_source, "youtube-oembed")
        self.assertEqual(snapshot.now_playing.extra.get("video_id"), "edu1234567")
        self.assertIn("edu1234567", self.metadata.oembed_calls)
        self.assertEqual(self.metadata.api_calls, [])
        pairing = next((self.root / "youtube").glob("lounge-*.json"))
        mode = stat.S_IMODE(pairing.stat().st_mode)
        self.assertEqual(mode, 0o600)
        payload = json.loads(pairing.read_text(encoding="utf-8"))
        self.assertEqual(payload["loungeIdToken"], "token-test")
        self.assertNotIn("token-test", snapshot.last_error)
        self.assertNotIn("token-test", snapshot.youtube.tvs[0].last_error)
        self.assertIn("autoplay:False", lounge.commands)

    def test_unknown_youtube_video_stays_blocked_in_child_mode(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        self.lounges[identity].video_id = "missing99999"
        self.lounges[identity].state = "playing"
        self.backend.set_parent_pin("2468")
        self.backend.set_allowed_channels(["837"])
        snapshot = self.backend.set_child_mode(True)
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertTrue(snapshot.parental.last_block_reason)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_approved_video_can_play_in_child_mode(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        lounge = self.lounges[identity]
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        self.backend.set_parent_pin("2468")
        self.backend.set_allowed_channels(["837"])
        self.backend.approve_youtube_video("fun1234567")
        self.backend.set_child_mode(True)
        snapshot = self.backend.poll()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertFalse(snapshot.parental.last_block_reason)
        self.assertEqual(snapshot.now_playing.title, "Prank gameplay reaction vlog")

    def test_child_cannot_pair_approve_or_change_autoplay_without_pin(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.set_parent_pin("2468")
        self.backend.set_child_mode(True)
        self.backend.lock_parent()
        with self.assertRaises(RokuError):
            self.backend.pair_youtube_tv(identity, "123456789012")
        with self.assertRaises(RokuError):
            self.backend.approve_youtube_video("edu1234567")
        with self.assertRaises(RokuError):
            self.backend.set_youtube_disable_autoplay(False)
        with self.assertRaises(RokuError):
            self.backend.disconnect_youtube_tv(identity)
        self.assertFalse(self.backend.snapshot().youtube.tvs[0].paired)

    def test_lounge_video_end_returns_home_and_disconnect_falls_back_to_roku(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        lounge.position_s = 20
        lounge.duration_s = 60
        self.backend.watch_playback()
        lounge.state = "stopped"
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("Home", snapshot.notice)

        self.mock.active_app_id = "837"
        self.mock.active_app_name = "YouTube"
        self.mock.playback_state = "play"
        self.mock.position_ms = 1000
        self.mock.keys.clear()
        lounge.connected = False
        self.backend.watch_playback()
        self.mock.playback_state = "play"
        self.mock.position_ms = 12_000
        self.backend.watch_playback()
        self.mock.playback_state = "close"
        self.mock.position_ms = 12_000
        self.mock.duration_ms = None
        self.mock.report_duration = False
        self.backend.watch_playback()
        self.assertIn("keypress:Home", self.mock.keys)

    def test_google_sign_in_uses_data_api_and_can_start_a_video(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        client = self.root / "desktop-client.json"
        client.write_text(
            json.dumps(
                {
                    "installed": {
                        "client_id": "client-id.apps.googleusercontent.com",
                        "client_secret": "client-secret-value",
                        "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                        "token_uri": "https://oauth2.googleapis.com/token",
                    }
                }
            ),
            encoding="utf-8",
        )
        self.backend.install_google_client(str(client))
        stored = self.root / "youtube" / "client_secret.json"
        self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
        url = self.backend.start_google_sign_in()
        self.assertIn("youtube.readonly", url)
        self.assertIn("code_challenge", url)
        self.assertNotIn("client-secret-value", url)
        self.oauth.accept_test_code("auth-code")
        snapshot = self.backend.finish_google_sign_in()
        self.assertTrue(snapshot.youtube.google_signed_in)
        token_path = self.root / "youtube" / "oauth-token.json"
        self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)
        playlists = self.backend.youtube_playlists()
        self.assertEqual(playlists[0].title, "Science lessons")
        videos = self.backend.youtube_playlist_videos("PLedu")
        self.assertEqual({item.video_id for item in videos}, {"edu1234567", "fun1234567"})
        liked = self.backend.youtube_liked_videos()
        self.assertTrue(liked)
        self.lounges[identity].video_id = "fun1234567"
        self.lounges[identity].state = "playing"
        snapshot = self.backend.refresh()
        self.assertEqual(snapshot.now_playing.title_source, "youtube-data-api")
        self.assertIn("fun1234567", self.metadata.api_calls)
        played = self.backend.play_youtube_video("edu1234567", identity)
        self.assertIn("play_video:edu1234567", self.lounges[identity].commands)
        self.assertEqual(played.now_playing.extra.get("video_id"), "edu1234567")
        blob = json.dumps(snapshot.parental.approved_video_ids)
        self.assertNotIn("access-test", blob)
        self.assertNotIn("refresh-google", played.last_error)

    def test_child_cannot_start_or_browse_without_parent(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        self.backend.set_parent_pin("1357")
        self.backend.set_allowed_channels(["837"])
        self.backend.set_child_mode(True)
        self.backend.lock_parent()
        with self.assertRaises(RokuError):
            self.backend.play_youtube_video("edu1234567", identity)
        with self.assertRaises(RokuError):
            self.backend.youtube_playlists()
        with self.assertRaises(RokuError):
            self.backend.unapprove_youtube_video("edu1234567")
        with self.assertRaises(RokuError):
            self.backend.set_youtube_approved_only(False)

    def test_parental_settings_from_1_3_are_preserved(self) -> None:
        path = self.root / "parental.json"
        path.write_text(
            json.dumps(
                {
                    "child_mode": False,
                    "educational_only": True,
                    "allowed_app_ids": ["23353"],
                    "allow_unknown_app_ids": ["837"],
                    "youtube_home_on_finish": False,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        reloaded = ParentalStore(path)
        self.assertEqual(reloaded.settings.allowed_app_ids, ["23353"])
        self.assertEqual(reloaded.settings.allow_unknown_app_ids, ["837"])
        self.assertFalse(reloaded.settings.youtube_home_on_finish)
        self.assertTrue(reloaded.settings.youtube_disable_autoplay)
        self.assertTrue(reloaded.settings.youtube_approved_only)
        self.assertEqual(reloaded.settings.approved_video_ids, [])

    def test_educational_youtube_video_still_needs_approval(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        self.lounges[identity].video_id = "edu1234567"
        self.lounges[identity].state = "playing"
        self.backend.set_parent_pin("2468")
        self.backend.set_allowed_channels(["837"])
        self.backend.set_allow_unknown(["837"])
        snapshot = self.backend.set_child_mode(True)
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_unpaired_or_disconnected_youtube_fails_closed(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.set_parent_pin("2468")
        self.backend.set_allowed_channels(["837"])
        self.backend.set_allow_unknown(["837"])
        snapshot = self.backend.set_child_mode(True)
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

        self.backend.unlock_parent("2468")
        self.backend.pair_youtube_tv(identity, "123456789012")
        self.mock.active_app_id = "837"
        self.mock.active_app_name = "YouTube"
        self.lounges[identity].video_id = "fun1234567"
        self.lounges[identity].state = "playing"
        self.backend.approve_youtube_video("fun1234567")
        self.assertEqual(self.mock.active_app_id, "837")
        self.backend.lock_parent()
        self.lounges[identity].connected = False
        self.mock.keys.clear()
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)

    def test_tv_or_next_video_change_is_blocked_until_approved(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        lounge = self.lounges[identity]
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        self.backend.set_parent_pin("2468")
        self.backend.set_allowed_channels(["837"])
        self.backend.approve_youtube_video("fun1234567")
        self.backend.set_child_mode(True)
        self.backend.lock_parent()
        self.assertEqual(self.backend.poll().now_playing.extra.get("video_id"), "fun1234567")
        lounge.video_id = "edu1234567"
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_child_can_start_an_approved_video_and_revoke_stops_it(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        self.backend.set_parent_pin("1357")
        self.backend.set_allowed_channels(["837"])
        self.backend.approve_youtube_video("edu1234567")
        self.backend.set_child_mode(True)
        self.backend.lock_parent()
        listed = self.backend.approved_youtube_videos()
        self.assertEqual(listed[0].video_id, "edu1234567")
        self.assertEqual(listed[0].title, "Nature science documentary")
        self.mock.active_app_id = "837"
        self.mock.active_app_name = "YouTube"
        played = self.backend.play_youtube_video("edu1234567", identity)
        self.assertIn("play_video:edu1234567", self.lounges[identity].commands)
        self.assertEqual(played.now_playing.extra.get("video_id"), "edu1234567")
        self.assertEqual(self.mock.active_app_id, "837")
        self.backend.unlock_parent("1357")
        self.backend.unapprove_youtube_video("edu1234567")
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)

    def test_adult_use_stays_unrestricted_and_finish_still_returns_home(self) -> None:
        identity = self._youtube_on_tv()
        self.backend.pair_youtube_tv(identity, "123456789012")
        lounge = self.lounges[identity]
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        lounge.position_s = 20
        lounge.duration_s = 60
        snapshot = self.backend.refresh()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertEqual(snapshot.now_playing.title, "Prank gameplay reaction vlog")
        self.assertFalse(snapshot.parental.child_mode)
        self.backend.watch_playback()
        lounge.state = "stopped"
        finished = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("Home", finished.notice)

    def test_existing_approvals_survive_upgrade(self) -> None:
        path = self.root / "parental.json"
        path.write_text(
            json.dumps(
                {
                    "child_mode": False,
                    "allowed_app_ids": ["837"],
                    "youtube_approved_only": False,
                    "approved_video_ids": ["edu1234567"],
                    "youtube_home_on_finish": True,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        reloaded = ParentalStore(path)
        self.assertEqual(reloaded.settings.approved_video_ids, ["edu1234567"])
        self.assertTrue(reloaded.settings.youtube_approved_only)
        self.assertEqual(reloaded.settings.allowed_app_ids, ["837"])
        again = ParentalStore(path)
        again.settings.youtube_approved_only = False
        again.settings.youtube_policy_version = 2
        again.save()
        kept = ParentalStore(path)
        self.assertFalse(kept.settings.youtube_approved_only)
        self.assertEqual(kept.settings.approved_video_ids, ["edu1234567"])

    def _child_ready(self, lounge_cls=FakeLoungeClient) -> str:
        identity = self._youtube_on_tv()

        def factory(device_id: str):
            if device_id not in self.lounges:
                self.lounges[device_id] = lounge_cls()
            return self.lounges[device_id]

        self.youtube.lounge_factory = factory
        self.backend.pair_youtube_tv(identity, "123456789012")
        self.backend.set_parent_pin("1357")
        self.backend.set_allowed_channels(["837"])
        self.backend.approve_youtube_video("edu1234567")
        self.backend.set_child_mode(True)
        self.backend.lock_parent()
        return identity

    def test_delayed_video_id_does_not_stop_an_approved_start(self) -> None:
        identity = self._child_ready(DelayedLounge)
        lounge = self.lounges[identity]
        lounge.video_id = ""
        lounge.state = "stopped"
        self.mock.keys.clear()
        played = self.backend.play_youtube_video("edu1234567", identity)
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertNotIn("keypress:Home", self.mock.keys)
        self.assertFalse(played.parental.last_block_reason)
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertFalse(snapshot.parental.last_block_reason)

    def test_delayed_start_still_stops_a_known_unapproved_video(self) -> None:
        identity = self._child_ready(DelayedLounge)
        lounge = self.lounges[identity]
        lounge.video_id = ""
        lounge.state = "stopped"
        self.backend.play_youtube_video("edu1234567", identity)
        self.assertEqual(self.mock.active_app_id, "837")
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_loading_without_a_video_id_is_bounded(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = ""
        lounge.state = "playing"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.youtube._load_deadlines[identity] = 0
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_ad_reported_under_its_own_id_keeps_an_approved_video(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        self.backend.poll()
        self.assertEqual(self.mock.active_app_id, "837")
        lounge.content_video_id = "edu1234567"
        lounge.ad_video_id = "adAdAdAdAd1"
        lounge.video_id = "adAdAdAdAd1"
        lounge.ad_active = True
        lounge.state = "playing"
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertNotIn("keypress:Home", self.mock.keys)
        self.assertFalse(snapshot.parental.last_block_reason)
        lounge.ad_active = False
        lounge.ad_video_id = ""
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        resumed = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertFalse(resumed.parental.last_block_reason)

    def test_unflagged_id_change_after_an_approved_video_stops_promptly(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        self.backend.poll()
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_youtube_menu_does_not_return_home_before_playback(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = ""
        lounge.state = "stopped"
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertNotIn("keypress:Home", self.mock.keys)
        self.assertFalse(snapshot.parental.last_block_reason)

    def _use_clock(self) -> "FakeClock":
        clock = FakeClock()
        self.youtube.clock = clock
        return clock

    def test_approved_start_survives_a_stale_unapproved_id_from_home(self) -> None:
        identity = self._child_ready(DelayedLounge)
        lounge = self.lounges[identity]
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        self.mock.active_app_id = "837"
        self.mock.active_app_name = "YouTube"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.mock.keys.clear()
        played = self.backend.play_youtube_video("edu1234567", identity)
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertNotIn("keypress:Home", self.mock.keys)
        self.assertFalse(played.parental.last_block_reason)
        self.assertEqual(lounge.video_id, "fun1234567")
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertFalse(snapshot.parental.last_block_reason)

    def test_pause_does_not_reset_an_unidentified_load_deadline(self) -> None:
        clock = self._use_clock()
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = ""
        lounge.state = "playing"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        lounge.state = "paused"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        lounge.state = ""
        self.backend.watch_playback()
        clock.advance(8.1)
        lounge.state = "playing"
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_repeated_play_does_not_extend_the_start_deadline(self) -> None:
        clock = self._use_clock()
        identity = self._child_ready(DelayedLounge)
        lounge = self.lounges[identity]
        lounge.video_id = ""
        lounge.state = "stopped"
        self.backend.play_youtube_video("edu1234567", identity)
        first = self.youtube._pending_starts[identity].deadline
        clock.advance(3)
        self.backend.play_youtube_video("edu1234567", identity)
        self.assertEqual(self.youtube._pending_starts[identity].deadline, first)
        clock.advance(5.1)
        lounge.state = "playing"
        self.mock.keys.clear()
        self.backend.play_youtube_video("edu1234567", identity)
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_successive_unapproved_ids_do_not_start_new_grace_periods(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        self.backend.poll()
        lounge.video_id = "fun1234567"
        self.mock.keys.clear()
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.mock.active_app_id = "837"
        self.mock.active_app_name = "YouTube"
        lounge.video_id = "other999999"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)

    def test_ad_without_a_content_id_is_bounded(self) -> None:
        clock = self._use_clock()
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        self.backend.poll()
        lounge.video_id = "adAdAdAdAd1"
        lounge.content_video_id = ""
        lounge.ad_video_id = "adAdAdAdAd1"
        lounge.ad_active = True
        lounge.state = "advertisement"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        clock.advance(8.1)
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())

    def test_ad_flag_after_its_video_id_restores_an_approved_video(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = "edu1234567"
        lounge.state = "playing"
        self.backend.poll()
        lounge.video_id = "adAdAdAdAd1"
        lounge.state = "playing"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        lounge.content_video_id = "edu1234567"
        lounge.ad_video_id = "adAdAdAdAd1"
        lounge.ad_active = True
        lounge.state = "advertisement"
        self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        lounge.ad_active = False
        lounge.ad_video_id = ""
        lounge.video_id = "edu1234567"
        lounge.content_video_id = "edu1234567"
        lounge.state = "playing"
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "837")
        self.assertFalse(snapshot.parental.last_block_reason)

    def test_unapproved_video_without_a_prior_approved_video_stops_immediately(self) -> None:
        identity = self._child_ready()
        lounge = self.lounges[identity]
        lounge.video_id = "fun1234567"
        lounge.state = "playing"
        self.mock.keys.clear()
        snapshot = self.backend.watch_playback()
        self.assertEqual(self.mock.active_app_id, "")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("approved", snapshot.parental.last_block_reason.lower())


class YoutubeMissingDependencyTests(unittest.TestCase):
    def test_missing_lounge_library_does_not_break_refresh(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        mock = MockRoku().start()
        try:
            root = Path(tmp.name)

            def factory(identity: str):
                raise RokuError("YouTube TV pairing needs the pyytlounge package.")

            youtube = YoutubeService(root, lounge_factory=factory, metadata=FakeMetadata())
            backend = RemoteBackend(
                device_store=DeviceStore(root / "devices.json"),
                parental_store=ParentalStore(root / "parental.json"),
                timeout=1.5,
                scan_targets=[],
                enable_ssdp=False,
                enable_subnet_scan=False,
                youtube=youtube,
            )
            snapshot = backend.add_device(mock.address)
            self.assertTrue(snapshot.status.connected)
            with self.assertRaises(RokuError):
                backend.pair_youtube_tv(snapshot.status.identity, "123456789012")
            again = backend.refresh()
            self.assertTrue(again.status.connected)
        finally:
            mock.stop()
            tmp.cleanup()
