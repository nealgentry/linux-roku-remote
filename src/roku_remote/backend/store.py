"""Remember Roku devices between launches."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class SavedDevice:
    host: str
    port: int = 8060
    name: str = ""
    serial: str = ""
    model_name: str = ""

    @property
    def identity(self) -> str:
        return self.serial or f"{self.host}:{self.port}"

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def label(self) -> str:
        title = self.name or self.model_name or self.host
        return f"{title} ({self.host})"


class DeviceStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_store_path()
        self.devices: list[SavedDevice] = []
        self.last_identity: str = ""
        self.load()

    def load(self) -> None:
        self.devices = []
        self.last_identity = ""
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.last_identity = str(payload.get("last_identity") or "")
        for item in payload.get("devices") or []:
            try:
                self.devices.append(
                    SavedDevice(
                        host=str(item["host"]),
                        port=int(item.get("port") or 8060),
                        name=str(item.get("name") or ""),
                        serial=str(item.get("serial") or ""),
                        model_name=str(item.get("model_name") or ""),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "last_identity": self.last_identity,
            "devices": [asdict(device) for device in self.devices],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def remember(self, device: SavedDevice, *, select: bool = True) -> SavedDevice:
        existing = self.find(device.identity) or self.find_address(device.host, device.port)
        if existing is None:
            self.devices.append(device)
            stored = device
        else:
            existing.host = device.host
            existing.port = device.port
            existing.name = device.name or existing.name
            existing.serial = device.serial or existing.serial
            existing.model_name = device.model_name or existing.model_name
            stored = existing
        if select:
            self.last_identity = stored.identity
        self.save()
        return stored

    def forget(self, identity: str) -> None:
        self.devices = [device for device in self.devices if device.identity != identity]
        if self.last_identity == identity:
            self.last_identity = self.devices[0].identity if self.devices else ""
        self.save()

    def find(self, identity: str) -> SavedDevice | None:
        for device in self.devices:
            if device.identity == identity:
                return device
        return None

    def find_address(self, host: str, port: int) -> SavedDevice | None:
        for device in self.devices:
            if device.host == host and device.port == port:
                return device
        return None

    def last_device(self) -> SavedDevice | None:
        if self.last_identity:
            found = self.find(self.last_identity)
            if found is not None:
                return found
        return self.devices[0] if self.devices else None


def config_dir() -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home:
        base = Path(config_home)
    else:
        base = Path.home() / ".config"
    return base / "roku-remote"


def default_store_path() -> Path:
    return config_dir() / "devices.json"
