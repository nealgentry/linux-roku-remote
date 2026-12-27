"""SSDP discovery for Roku devices that advertise roku:ecp."""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from roku_remote.backend.ecp import DEFAULT_PORT, RokuClient, parse_address
from roku_remote.backend.errors import RokuError

SSDP_ADDRESS = "239.255.255.250"
SSDP_PORT = 1900
SSDP_ST = "roku:ecp"
MSEARCH = "\r\n".join(
    [
        "M-SEARCH * HTTP/1.1",
        f"Host: {SSDP_ADDRESS}:{SSDP_PORT}",
        'Man: "ssdp:discover"',
        f"ST: {SSDP_ST}",
        "MX: 2",
        "",
        "",
    ]
).encode("ascii")


@dataclass(frozen=True)
class DiscoveredDevice:
    host: str
    port: int
    location: str
    usn: str
    serial: str

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


def parse_ssdp_response(payload: str | bytes) -> DiscoveredDevice | None:
    """Parse an SSDP response and return a Roku location when present."""
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    else:
        text = payload
    headers: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    location = headers.get("location", "")
    st = headers.get("st", "")
    usn = headers.get("usn", "")
    if not location:
        return None
    if st and SSDP_ST not in st.lower() and "roku:ecp" not in usn.lower():
        return None
    parsed = urlparse(location)
    host = parsed.hostname
    if not host:
        return None
    port = parsed.port or DEFAULT_PORT
    serial = ""
    marker = "uuid:roku:ecp:"
    lowered = usn.lower()
    if marker in lowered:
        serial = usn[lowered.index(marker) + len(marker) :]
    return DiscoveredDevice(host=host, port=port, location=location, usn=usn, serial=serial)


def discover(
    timeout: float = 2.5,
    *,
    ssdp_port: int = SSDP_PORT,
    ssdp_address: str = SSDP_ADDRESS,
    repeats: int = 2,
) -> list[DiscoveredDevice]:
    """Send SSDP M-SEARCH and collect unique Roku ECP responders."""
    found: dict[str, DiscoveredDevice] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(0.3)
        sock.bind(("", 0))
        message = "\r\n".join(
            [
                "M-SEARCH * HTTP/1.1",
                f"Host: {ssdp_address}:{ssdp_port}",
                'Man: "ssdp:discover"',
                f"ST: {SSDP_ST}",
                "MX: 2",
                "",
                "",
            ]
        ).encode("ascii")
        deadline = time.monotonic() + timeout
        next_send = 0.0
        sent = 0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if sent < repeats and now >= next_send:
                try:
                    sock.sendto(message, (ssdp_address, ssdp_port))
                except OSError:
                    # Multicast can fail on locked-down networks; callers can still add by IP.
                    pass
                sent += 1
                next_send = now + 0.4
            try:
                payload, _addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            device = parse_ssdp_response(payload)
            if device is None:
                continue
            found[device.usn or device.address] = device
    finally:
        sock.close()
    return sorted(found.values(), key=lambda item: item.address)


def probe(address: str, timeout: float = 4.0) -> RokuClient:
    """Connect to a user-supplied address and confirm it speaks ECP."""
    host, port = parse_address(address)
    client = RokuClient(host, port, timeout=timeout)
    try:
        client.query_device_info()
    except RokuError:
        raise
    except Exception as exc:
        raise RokuError(f"Could not query the Roku at {host}:{port}.") from exc
    return client
