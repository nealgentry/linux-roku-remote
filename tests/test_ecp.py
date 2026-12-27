from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from roku_remote.discovery import discover, parse_ssdp_response, probe
from roku_remote.ecp import Channel, RokuClient, encode_literal_key, filter_channels, parse_address
from roku_remote.errors import RokuRestrictedError, RokuUnreachableError
from roku_remote.store import DeviceStore, SavedDevice
from tests.mock_roku import MockRoku


class AddressTests(unittest.TestCase):
    def test_parse_host_and_port(self) -> None:
        self.assertEqual(parse_address("192.168.1.20"), ("192.168.1.20", 8060))
        self.assertEqual(parse_address("192.168.1.20:8061"), ("192.168.1.20", 8061))
        self.assertEqual(parse_address("http://10.0.0.8:8060/"), ("10.0.0.8", 8060))

    def test_channel_filter(self) -> None:
        channels = [
            Channel(app_id="12", name="Netflix"),
            Channel(app_id="837", name="YouTube"),
        ]
        self.assertEqual([item.name for item in filter_channels(channels, "you")], ["YouTube"])
        self.assertEqual([item.app_id for item in filter_channels(channels, "12")], ["12"])
        self.assertEqual(len(filter_channels(channels, "")), 2)

    def test_literal_encoding(self) -> None:
        self.assertEqual(encode_literal_key("a"), "Lit_a")
        self.assertEqual(encode_literal_key(" "), "Lit_%20")
        self.assertEqual(encode_literal_key("/"), "Lit_%2F")
        self.assertTrue(encode_literal_key("€").startswith("Lit_%"))


class SsdpParseTests(unittest.TestCase):
    def test_parse_roku_response(self) -> None:
        payload = "\r\n".join(
            [
                "HTTP/1.1 200 OK",
                "CACHE-CONTROL: max-age=3600",
                "ST: roku:ecp",
                "LOCATION: http://192.168.1.134:8060/",
                "USN: uuid:roku:ecp:P0A070000007",
                "",
            ]
        )
        device = parse_ssdp_response(payload)
        self.assertIsNotNone(device)
        assert device is not None
        self.assertEqual(device.host, "192.168.1.134")
        self.assertEqual(device.port, 8060)
        self.assertEqual(device.serial, "P0A070000007")

    def test_ignore_unrelated_ssdp(self) -> None:
        payload = "HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\nLocation: http://192.168.1.1:80/\r\n"
        self.assertIsNone(parse_ssdp_response(payload))


class MockRokuClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = MockRoku().start()
        self.client = RokuClient("127.0.0.1", self.mock.port, timeout=2.0)

    def tearDown(self) -> None:
        self.mock.stop()

    def test_device_info_and_apps(self) -> None:
        info = self.client.query_device_info()
        self.assertEqual(info.name, "Living Room")
        self.assertEqual(info.serial_number, "MOCKSERIAL001")
        self.assertTrue(info.supports_audio_volume_control)
        apps = self.client.query_apps()
        names = [app.name for app in apps]
        self.assertEqual(names, ["Netflix", "PBS Kids", "Prime Video", "YouTube"])
        active = self.client.query_active_app()
        self.assertEqual(active.name, "Roku")

    def test_navigation_playback_volume_and_text(self) -> None:
        for key in ("Home", "Left", "Select", "Play", "VolumeUp", "VolumeMute"):
            self.client.keypress(key)
        self.client.send_text("Hi!")
        self.client.keydown("Down")
        self.client.keyup("Down")
        self.assertIn("keypress:Home", self.mock.keys)
        self.assertIn("keypress:Play", self.mock.keys)
        self.assertIn("keydown:Down", self.mock.keys)
        self.assertIn("keyup:Down", self.mock.keys)
        self.assertEqual(self.mock.typed, "Hi!")
        self.assertEqual(self.mock.volume, 21)
        self.assertTrue(self.mock.muted)

    def test_launch_channel(self) -> None:
        self.client.launch("12")
        self.assertEqual(self.mock.launched, ["12"])
        active = self.client.query_active_app()
        self.assertEqual(active.app_id, "12")
        self.assertEqual(active.name, "Netflix")

    def test_power_toggle(self) -> None:
        info = self.client.query_device_info()
        self.client.power_toggle(info)
        self.assertEqual(self.mock.power_mode, "DisplayOff")
        info = self.client.query_device_info()
        self.client.power_toggle(info)
        self.assertEqual(self.mock.power_mode, "PowerOn")

    def test_icon_download(self) -> None:
        data, content_type = self.client.query_icon("12")
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertIn("image", content_type)

    def test_probe_manual_address(self) -> None:
        client = probe(self.mock.address, timeout=2.0)
        self.assertEqual(client.query_device_info().name, "Living Room")


class RestrictedControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = MockRoku(restricted=True).start()
        self.client = RokuClient("127.0.0.1", self.mock.port, timeout=2.0)

    def tearDown(self) -> None:
        self.mock.stop()

    def test_device_info_still_works(self) -> None:
        info = self.client.query_device_info()
        self.assertEqual(info.model_name, "Roku Ultra")

    def test_keypress_reports_mobile_app_setting(self) -> None:
        with self.assertRaises(RokuRestrictedError) as caught:
            self.client.keypress("Home")
        self.assertIn("Control by mobile apps", str(caught.exception))
        self.assertTrue(caught.exception.restricted)

    def test_apps_query_reports_restriction(self) -> None:
        with self.assertRaises(RokuRestrictedError):
            self.client.query_apps()


class UnreachableTests(unittest.TestCase):
    def test_closed_port(self) -> None:
        client = RokuClient("127.0.0.1", 1, timeout=0.4)
        with self.assertRaises(RokuUnreachableError):
            client.query_device_info()


class DiscoveryTests(unittest.TestCase):
    def test_ssdp_finds_mock(self) -> None:
        mock = MockRoku(ssdp_port=0).start()
        try:
            found = discover(timeout=1.2, ssdp_port=mock._ssdp_port or 0, ssdp_address="127.0.0.1", repeats=3)
            addresses = {item.address for item in found}
            self.assertIn(mock.address, addresses)
            serials = {item.serial for item in found}
            self.assertIn("MOCKSERIAL001", serials)
        finally:
            mock.stop()


class StoreTests(unittest.TestCase):
    def test_remember_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            store = DeviceStore(path)
            store.remember(SavedDevice(host="192.168.0.10", name="Den", serial="ABC"))
            store.remember(SavedDevice(host="192.168.0.11", name="Bedroom", serial="DEF"))
            reloaded = DeviceStore(path)
            self.assertEqual(len(reloaded.devices), 2)
            last = reloaded.last_device()
            self.assertIsNotNone(last)
            assert last is not None
            self.assertEqual(last.name, "Bedroom")
            reloaded.forget("DEF")
            self.assertEqual(len(DeviceStore(path).devices), 1)


if __name__ == "__main__":
    unittest.main()
