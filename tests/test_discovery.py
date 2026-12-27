from __future__ import annotations

import unittest

from roku_remote.backend.discovery import discover, search_devices
from roku_remote.backend.network import (
    capped_scan_network,
    hosts_for_network,
    is_local_scan_host,
    list_local_networks,
    local_scan_hosts,
)
from tests.mock_roku import MockRoku


class LocalNetworkLimitTests(unittest.TestCase):
    def test_public_addresses_are_not_scanned(self) -> None:
        self.assertFalse(is_local_scan_host("8.8.8.8"))
        self.assertFalse(is_local_scan_host("1.1.1.1"))
        self.assertTrue(is_local_scan_host("192.168.1.20"))
        self.assertTrue(is_local_scan_host("10.0.0.8"))
        self.assertTrue(is_local_scan_host("172.16.4.9"))
        self.assertTrue(is_local_scan_host("127.0.0.1"))

    def test_large_private_prefix_is_capped_to_local_slash_24(self) -> None:
        network = capped_scan_network("10.4.5.6", 16)
        self.assertEqual(str(network), "10.4.5.0/24")
        hosts = hosts_for_network(network, skip={"10.4.5.6"})
        self.assertIn("10.4.5.1", hosts)
        self.assertNotIn("10.4.5.6", hosts)
        self.assertNotIn("10.4.6.1", hosts)
        self.assertLessEqual(len(hosts), 254)

    def test_attached_networks_stay_local(self) -> None:
        networks = list_local_networks()
        for item in networks:
            self.assertTrue(is_local_scan_host(item.address, allow_loopback=False), item)
            self.assertGreaterEqual(item.prefixlen, 22)
        for host in local_scan_hosts():
            self.assertTrue(is_local_scan_host(host, allow_loopback=False), host)
            self.assertFalse(host.startswith("127."))


class LocalSearchTests(unittest.TestCase):
    def test_ssdp_still_finds_mock(self) -> None:
        mock = MockRoku(ssdp_port=0).start()
        try:
            found = discover(timeout=1.2, ssdp_port=mock._ssdp_port or 0, ssdp_address="127.0.0.1", repeats=3)
            self.assertIn(mock.address, {item.address for item in found})
        finally:
            mock.stop()

    def test_ecp_scan_finds_roku_that_ignores_ssdp(self) -> None:
        mock = MockRoku(name="Insignia Roku TV", serial="INSIGNIA001", model="Roku TV").start()
        try:
            silent = discover(timeout=0.6, ssdp_port=1900, ssdp_address="127.0.0.1", repeats=1)
            self.assertNotIn(mock.address, {item.address for item in silent})
            found = search_devices(
                ssdp=False,
                subnet=True,
                targets=[("127.0.0.1", mock.port)],
                probe_timeout=0.4,
            )
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].name, "Insignia Roku TV")
            self.assertEqual(found[0].serial, "INSIGNIA001")
            self.assertEqual(found[0].source, "ecp-scan")
        finally:
            mock.stop()

    def test_search_finds_two_mocks_and_skips_public_targets(self) -> None:
        first = MockRoku(name="Living Room", serial="MOCKSERIAL001").start()
        second = MockRoku(name="Bedroom", serial="MOCKSERIAL002").start()
        try:
            found = search_devices(
                ssdp=False,
                targets=[
                    ("127.0.0.1", first.port),
                    ("127.0.0.1", second.port),
                    ("8.8.8.8", 8060),
                ],
                probe_timeout=0.4,
            )
            serials = {item.serial for item in found}
            self.assertEqual(serials, {"MOCKSERIAL001", "MOCKSERIAL002"})
        finally:
            first.stop()
            second.stop()

    def test_closed_local_port_is_not_reported(self) -> None:
        found = search_devices(
            ssdp=False,
            targets=[("127.0.0.1", 1)],
            probe_timeout=0.2,
        )
        self.assertEqual(found, [])
