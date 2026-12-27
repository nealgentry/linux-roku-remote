"""Local IPv4 networks that discovery is allowed to scan.

Scans stay on networks this computer is attached to. Public addresses are
never probed, and large prefixes are narrowed to the local /24.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import struct
from dataclasses import dataclass
from pathlib import Path

# Home and lab ranges, plus IPv4 link-local. Loopback is local for tests only.
_SCANNABLE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
)
_LOOPBACK = ipaddress.ip_network("127.0.0.0/8")

# A /22 is 1024 addresses. Anything larger is scanned as the local /24.
MIN_SCAN_PREFIX = 22
MAX_SCAN_HOSTS = 1024
SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B


@dataclass(frozen=True)
class LocalNetwork:
    interface: str
    address: str
    prefixlen: int
    cidr: str

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.ip_network(self.cidr, strict=False)


def is_local_scan_host(host: str, *, allow_loopback: bool = True) -> bool:
    """Return True when host is an address discovery may contact."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version != 4:
        return False
    if ip.is_loopback:
        return allow_loopback
    if ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return False
    return any(ip in network for network in _SCANNABLE_NETWORKS)


def prefixlen_from_mask(mask: str) -> int:
    return ipaddress.ip_network(f"0.0.0.0/{mask}", strict=False).prefixlen


def capped_scan_network(address: str, prefixlen: int) -> ipaddress.IPv4Network:
    """Return the local prefix to scan, narrowed when the attached net is large."""
    network = ipaddress.ip_network(f"{address}/{prefixlen}", strict=False)
    if network.prefixlen < MIN_SCAN_PREFIX:
        return ipaddress.ip_network(f"{address}/24", strict=False)
    return network


def hosts_for_network(
    network: ipaddress.IPv4Network | str,
    *,
    skip: set[str] | None = None,
) -> list[str]:
    """Return usable host addresses, excluding this computer and broadcast."""
    net = ipaddress.ip_network(network, strict=False)
    skipped = set(skip or ())
    hosts: list[str] = []
    for host in net.hosts():
        text = str(host)
        if text in skipped:
            continue
        hosts.append(text)
        if len(hosts) >= MAX_SCAN_HOSTS:
            break
    return hosts


def list_local_networks(*, include_loopback: bool = False) -> list[LocalNetwork]:
    """Return IPv4 networks attached to this computer."""
    found: list[LocalNetwork] = []
    seen: set[str] = set()
    for name in _interface_names():
        if name == "lo" and not include_loopback:
            continue
        if name != "lo" and not _interface_usable(name):
            continue
        info = _interface_ipv4(name)
        if info is None:
            continue
        address, mask = info
        if not include_loopback and ipaddress.ip_address(address) in _LOOPBACK:
            continue
        if not is_local_scan_host(address, allow_loopback=include_loopback):
            continue
        try:
            prefixlen = prefixlen_from_mask(mask)
        except ValueError:
            continue
        scan_net = capped_scan_network(address, prefixlen)
        key = f"{name}:{scan_net}"
        if key in seen:
            continue
        seen.add(key)
        found.append(
            LocalNetwork(
                interface=name,
                address=address,
                prefixlen=scan_net.prefixlen,
                cidr=str(scan_net),
            )
        )
    return found


def local_scan_hosts(*, include_loopback: bool = False) -> list[str]:
    """Hosts on this computer's own local networks, excluding its own addresses."""
    networks = list_local_networks(include_loopback=include_loopback)
    own = {item.address for item in networks}
    hosts: list[str] = []
    seen: set[str] = set()
    for item in networks:
        for host in hosts_for_network(item.network, skip=own):
            if host in seen:
                continue
            if not is_local_scan_host(host, allow_loopback=include_loopback):
                continue
            seen.add(host)
            hosts.append(host)
            if len(hosts) >= MAX_SCAN_HOSTS:
                return hosts
    return hosts


def local_ipv4_addresses(*, include_loopback: bool = False) -> list[str]:
    addresses: list[str] = []
    for item in list_local_networks(include_loopback=include_loopback):
        if item.address not in addresses:
            addresses.append(item.address)
    return addresses


def _interface_names() -> list[str]:
    sysfs = Path("/sys/class/net")
    if sysfs.is_dir():
        return sorted(os.listdir(sysfs))
    return []


def _interface_usable(name: str) -> bool:
    try:
        state = Path(f"/sys/class/net/{name}/operstate").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return state in {"up", "unknown"}


def _interface_ipv4(name: str) -> tuple[str, str] | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ifreq = struct.pack("16sH14s", name.encode("utf-8")[:15], socket.AF_INET, b"\x00" * 14)
        try:
            addr_raw = fcntl_ioctl(sock, SIOCGIFADDR, ifreq)
            mask_raw = fcntl_ioctl(sock, SIOCGIFNETMASK, ifreq)
        except OSError:
            return None
        address = socket.inet_ntoa(addr_raw[20:24])
        mask = socket.inet_ntoa(mask_raw[20:24])
        return address, mask
    finally:
        sock.close()


def fcntl_ioctl(sock: socket.socket, request: int, ifreq: bytes) -> bytes:
    import fcntl

    return fcntl.ioctl(sock.fileno(), request, ifreq)
