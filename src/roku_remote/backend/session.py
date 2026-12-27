"""Connection, reconnection, and switching between Roku devices."""

from __future__ import annotations

import time

from roku_remote.backend.discovery import discover, probe
from roku_remote.backend.ecp import DeviceInfo, RokuClient, parse_address
from roku_remote.backend.errors import RokuError, RokuUnreachableError
from roku_remote.backend.store import DeviceStore, SavedDevice


class DeviceSession:
    def __init__(self, store: DeviceStore | None = None, timeout: float = 4.0) -> None:
        self.store = store or DeviceStore()
        self.timeout = timeout
        self.client: RokuClient | None = None
        self.info: DeviceInfo | None = None
        self.connected = False
        self.reconnecting = False
        self.last_error = ""
        self._next_retry = 0.0
        self._retry_delay = 1.0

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

    def scan_and_remember(self) -> list[SavedDevice]:
        found = discover(timeout=2.8)
        remembered: list[SavedDevice] = []
        for item in found:
            try:
                info = RokuClient(item.host, item.port, timeout=self.timeout).query_device_info()
                saved = self.store.remember(
                    SavedDevice(
                        host=info.host,
                        port=info.port,
                        name=info.name,
                        serial=info.serial_number,
                        model_name=info.model_name,
                    ),
                    select=False,
                )
            except RokuError:
                saved = self.store.remember(
                    SavedDevice(host=item.host, port=item.port, serial=item.serial, name=item.host),
                    select=False,
                )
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
        for item in discover(timeout=2.0):
            if item.serial != device.serial:
                continue
            try:
                return self.connect_address(item.address)
            except RokuUnreachableError:
                continue
        return None
