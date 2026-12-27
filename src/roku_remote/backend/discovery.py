"""Find Roku devices on the user's own local network.

SSDP multicast is tried first. Some home networks drop multicast while TCP
8060 still works, so discovery also probes ECP on the local subnets this
computer is attached to. Every candidate is confirmed with device-info.
"""

from __future__ import annotations

import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from urllib.parse import urlparse

from roku_remote.backend.ecp import DEFAULT_PORT, RokuClient, parse_address
from roku_remote.backend.errors import RokuError
from roku_remote.backend.network import (
    is_local_scan_host,
    local_ipv4_addresses,
    local_scan_hosts,
)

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

PROBE_WORKERS = 64
DEFAULT_PROBE_TIMEOUT = 0.35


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


@dataclass(frozen=True)
class FoundDevice:
    host: str
    port: int
    name: str
    serial: str
    model_name: str
    source: str

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def identity(self) -> str:
        return self.serial or self.address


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
    st = headers.get("st", "") or headers.get("nt", "")
    usn = headers.get("usn", "")
    if not location:
        return None
    marked_roku = SSDP_ST in st.lower() or "roku:ecp" in usn.lower() or "roku" in usn.lower()
    if st and not marked_roku:
        return None
    if not marked_roku:
        parsed_guess = urlparse(location)
        if (parsed_guess.port or DEFAULT_PORT) != DEFAULT_PORT:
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
    sockets = _ssdp_sockets(ssdp_address)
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
    try:
        deadline = time.monotonic() + timeout
        next_send = 0.0
        sent = 0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if sent < repeats and now >= next_send:
                for sock, bind_ip in sockets:
                    try:
                        if bind_ip and ssdp_address == SSDP_ADDRESS:
                            sock.setsockopt(
                                socket.IPPROTO_IP,
                                socket.IP_MULTICAST_IF,
                                socket.inet_aton(bind_ip),
                            )
                        sock.sendto(message, (ssdp_address, ssdp_port))
                    except OSError:
                        # Multicast can fail on locked-down networks; subnet scan still runs.
                        pass
                sent += 1
                next_send = now + 0.4
            readable = False
            for sock, _bind_ip in sockets:
                try:
                    payload, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    continue
                readable = True
                device = parse_ssdp_response(payload)
                if device is None:
                    continue
                found[device.usn or device.address] = device
            if not readable:
                time.sleep(0.05)
    finally:
        for sock, _bind_ip in sockets:
            try:
                sock.close()
            except OSError:
                pass
    return sorted(found.values(), key=lambda item: item.address)


def search_devices(
    *,
    ssdp: bool = True,
    subnet: bool = True,
    ssdp_timeout: float = 2.0,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    port: int = DEFAULT_PORT,
    targets: list[tuple[str, int]] | None = None,
    extra_hosts: list[tuple[str, int]] | None = None,
    ssdp_port: int = SSDP_PORT,
    ssdp_address: str = SSDP_ADDRESS,
    allow_loopback: bool | None = None,
) -> list[FoundDevice]:
    """Find Rokus that can be added, limited to the local network.

    `targets` is for tests and points at explicit host/port pairs. Production
    scans derive hosts from this computer's own private or link-local networks.
    """
    if allow_loopback is None:
        allow_loopback = targets is not None
    candidates: dict[tuple[str, int], str] = {}

    if ssdp:
        try:
            for item in discover(timeout=ssdp_timeout, ssdp_port=ssdp_port, ssdp_address=ssdp_address):
                if not _candidate_allowed(item.host, allow_loopback=allow_loopback, explicit=targets is not None):
                    continue
                candidates[(item.host, item.port)] = "ssdp"
        except OSError:
            pass

    probe_targets: list[tuple[str, int]] = []
    if targets is not None:
        probe_targets.extend(targets)
    elif subnet:
        for host in local_scan_hosts(include_loopback=False):
            probe_targets.append((host, port))
    if extra_hosts:
        probe_targets.extend(extra_hosts)

    for host, item_port in probe_targets:
        if not _candidate_allowed(host, allow_loopback=allow_loopback or targets is not None, explicit=targets is not None):
            continue
        candidates.setdefault((host, item_port), "ecp-scan")

    found: dict[str, FoundDevice] = {}
    if candidates:
        workers = min(PROBE_WORKERS, max(1, len(candidates)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_confirm_device, host, item_port, probe_timeout, source): (host, item_port)
                for (host, item_port), source in candidates.items()
            }
            for future in as_completed(futures):
                device = future.result()
                if device is None:
                    continue
                found[device.identity] = device
    return sorted(found.values(), key=lambda item: (item.name.lower(), item.address))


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


def _candidate_allowed(host: str, *, allow_loopback: bool, explicit: bool) -> bool:
    if explicit:
        # Test hooks may pass loopback mocks. Still refuse public addresses.
        return is_local_scan_host(host, allow_loopback=True) or host in {"localhost"}
    return is_local_scan_host(host, allow_loopback=allow_loopback)


def _confirm_device(host: str, port: int, timeout: float, source: str) -> FoundDevice | None:
    if not _port_open(host, port, timeout):
        return None
    client = RokuClient(host, port, timeout=max(timeout, 0.8))
    try:
        info = client.query_device_info()
    except RokuError:
        return None
    except Exception:
        return None
    if not (info.serial_number or info.model_name or info.name):
        return None
    raw = info.raw
    looks_like_roku = bool(
        info.serial_number
        or raw.get("device-id")
        or "roku" in (raw.get("vendor-name") or "").lower()
        or info.model_name
    )
    if not looks_like_roku:
        return None
    return FoundDevice(
        host=info.host,
        port=info.port,
        name=info.name,
        serial=info.serial_number,
        model_name=info.model_name,
        source=source,
    )


def _port_open(host: str, port: int, timeout: float) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _ssdp_sockets(ssdp_address: str) -> list[tuple[socket.socket, str]]:
    sockets: list[tuple[socket.socket, str]] = []
    bind_addresses = [""]
    if ssdp_address == SSDP_ADDRESS:
        local = local_ipv4_addresses(include_loopback=False)
        if local:
            bind_addresses = local
    for bind_ip in bind_addresses:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.settimeout(0.2)
            sock.bind((bind_ip, 0))
            if ssdp_address == SSDP_ADDRESS:
                _join_ssdp_group(sock, bind_ip)
            sockets.append((sock, bind_ip))
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
    if not sockets:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.2)
        sock.bind(("", 0))
        sockets.append((sock, ""))
    return sockets


def _join_ssdp_group(sock: socket.socket, bind_ip: str) -> None:
    try:
        if bind_ip:
            membership = struct.pack("4s4s", socket.inet_aton(SSDP_ADDRESS), socket.inet_aton(bind_ip))
        else:
            membership = struct.pack("4s4s", socket.inet_aton(SSDP_ADDRESS), socket.inet_aton("0.0.0.0"))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
    except OSError:
        pass
