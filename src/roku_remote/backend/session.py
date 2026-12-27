"""Connection, reconnection, and switching between Roku devices."""

from __future__ import annotations

import time

from roku_remote.backend.discovery import FoundDevice, probe, search_devices
from roku_remote.backend.ecp import DeviceInfo, RokuClient, parse_address
from roku_remote.backend.errors import RokuError, RokuUnreachableError
from roku_remote.backend.store import DeviceStore, SavedDevice


class DeviceSession:
    def __init__(
        self,
        store: DeviceStore | None = None,
        timeout: float = 4.0,
        *,
        scan_targets: list[tuple[str, int]] | None = None,
        enable_ssdp: bool = True,
        enable_subnet_scan: bool = True,
    ) -> None:
        self.store = store or DeviceStore()
        self.timeout = timeout
        self.scan_targets = scan_targets
        self.enable_ssdp = enable_ssdp
        self.enable_subnet_scan = enable_subnet_scan
        self.client: RokuClient | None = None
        self.info: DeviceInfo | None = None
        self.connected = False
        self.reconnecting = False
        self.last_error = ""
        self.last_found: list[FoundDevice] = []
        self.last_scan_message = ""
        self._next_retry = 0.0
        self._retry_delay = 1.0
        self._last_subnet_rediscover = 0.0

    def connect_address(self, address: str) -> DeviceInfo:
        client = probe(address, timeout=self.timeout)
        info = client.query_device_info()
        self._adopt(client, info)
        return info

    def connect_saved(self, identity: str) -> DeviceInfo:
        device = self.store.find(identity)
        if device is None:
            raise RokuError("That Roku is not in the saved device list.")
        try:
            return self.connect_address(device.address)
        except RokuError:
            recovered = self._rediscover(device)
            if recovered is None:
                raise
            return recovered

    def select(self, identity: str) -> DeviceInfo:
        return self.connect_saved(identity)

    def ensure(self) -> bool:
        """Keep the current device reachable. Return True if connected."""
        if self.client is not None:
            try:
                self.info = self.client.query_device_info()
                self.connected = True
                self.reconnecting = False
                self.last_error = ""
                self._retry_delay = 1.0
                self._remember_info(self.info)
                return True
            except RokuError as exc:
                self.connected = False
                self.last_error = str(exc)
        return self.reconnect()

    def reconnect(self) -> bool:
        now = time.monotonic()
        if now < self._next_retry:
            self.reconnecting = True
            return False
        self.reconnecting = True
        device = None
        if self.info is not None:
            device = self.store.find(self.info.identity) or self.store.find_address(self.info.host, self.info.port)
        if device is None:
            device = self.store.last_device()
        if device is None:
            self.reconnecting = False
            return False
        try:
            self.connect_address(device.address)
            return True
        except RokuError as exc:
            recovered = None
            try:
                recovered = self._rediscover(device)
            except RokuError:
                recovered = None
            if recovered is not None:
                return True
            self.connected = False
            self.last_error = str(exc)
            self._next_retry = now + self._retry_delay
            self._retry_delay = min(self._retry_delay * 2, 15.0)
            return False

    def search(self) -> list[FoundDevice]:
        """Search the local network and refresh saved addresses. Does not add new TVs."""
        extra = [(device.host, device.port) for device in self.store.devices]
        found = search_devices(
            ssdp=self.enable_ssdp,
            subnet=self.enable_subnet_scan,
            targets=self.scan_targets,
            extra_hosts=extra,
            probe_timeout=min(self.timeout, 0.45),
        )
        self.last_found = found
        for item in found:
            saved = None
            if item.serial:
                saved = self.store.find(item.serial)
            if saved is None:
                saved = self.store.find_address(item.host, item.port)
            if saved is None:
                continue
            self.store.remember(
                SavedDevice(
                    host=item.host,
                    port=item.port,
                    name=item.name or saved.name,
                    serial=item.serial or saved.serial,
                    model_name=item.model_name or saved.model_name,
                ),
                select=False,
            )
        unsaved = [item for item in found if not self._is_saved(item)]
        if unsaved:
            self.last_scan_message = f"Found {len(unsaved)} Roku device{'s' if len(unsaved) != 1 else ''} to add."
        elif found:
            self.last_scan_message = "Saved Rokus are up to date. No new devices to add."
        else:
            self.last_scan_message = (
                "No Roku devices answered on this local network. "
                "You can still add a TV by IP address."
            )
        return found

    def scan_and_remember(self) -> list[SavedDevice]:
        """Compatibility helper: search, then return saved devices that answered."""
        found = self.search()
        remembered: list[SavedDevice] = []
        for item in found:
            saved = self.store.find(item.serial) if item.serial else None
            if saved is None:
                saved = self.store.find_address(item.host, item.port)
            if saved is not None:
                remembered.append(saved)
        return remembered

    def add_manual(self, address: str) -> DeviceInfo:
        host, port = parse_address(address)
        return self.connect_address(f"{host}:{port}")

    def forget(self, identity: str) -> None:
        self.store.forget(identity)
        if self.info is not None and self.info.identity == identity:
            self.client = None
            self.info = None
            self.connected = False

    def client_for(self, identity: str, timeout: float | None = None) -> tuple[RokuClient, SavedDevice]:
        device = self.store.find(identity)
        if device is None:
            raise RokuError("That Roku is not in the saved device list.")
        client = RokuClient(device.host, device.port, timeout=timeout or self.timeout)
        try:
            info = client.query_device_info()
        except RokuError:
            recovered = self._rediscover(device)
            if recovered is None:
                raise
            device = self.store.find(identity) or device
            client = RokuClient(device.host, device.port, timeout=timeout or self.timeout)
            info = client.query_device_info()
        self.store.remember(
            SavedDevice(
                host=info.host,
                port=info.port,
                name=info.name,
                serial=info.serial_number,
                model_name=info.model_name,
            ),
            select=False,
        )
        return client, self.store.find(info.identity) or device

    def _is_saved(self, item: FoundDevice) -> bool:
        if item.serial and self.store.find(item.serial) is not None:
            return True
        return self.store.find_address(item.host, item.port) is not None

    def _adopt(self, client: RokuClient, info: DeviceInfo) -> None:
        self.client = client
        self.info = info
        self.connected = True
        self.reconnecting = False
        self.last_error = ""
        self._retry_delay = 1.0
        self._remember_info(info)

    def _remember_info(self, info: DeviceInfo) -> None:
        self.store.remember(
            SavedDevice(
                host=info.host,
                port=info.port,
                name=info.name,
                serial=info.serial_number,
                model_name=info.model_name,
            )
        )

    def _rediscover(self, device: SavedDevice) -> DeviceInfo | None:
        if not device.serial:
            return None
        now = time.monotonic()
        # Subnet search is reliable but slower; do not repeat it on every heartbeat.
        use_subnet = self.enable_subnet_scan and (now - self._last_subnet_rediscover) >= 20.0
        if use_subnet:
            self._last_subnet_rediscover = now
        found = search_devices(
            ssdp=self.enable_ssdp,
            subnet=use_subnet,
            targets=self.scan_targets,
            extra_hosts=[(device.host, device.port)],
            ssdp_timeout=1.2,
            probe_timeout=min(self.timeout, 0.45),
        )
        for item in found:
            if item.serial != device.serial:
                continue
            try:
                return self.connect_address(item.address)
            except RokuUnreachableError:
                continue
        return None
