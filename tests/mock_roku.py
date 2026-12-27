"""A local mock Roku that speaks enough ECP and SSDP for tests and UI demos."""

from __future__ import annotations

import argparse
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse
from xml.sax.saxutils import escape

SSDP_ST = "roku:ecp"


DEVICE_INFO_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<device-info>
  <udn>mock-udn</udn>
  <serial-number>{serial}</serial-number>
  <device-id>{serial}</device-id>
  <vendor-name>Roku</vendor-name>
  <model-number>MOCK1</model-number>
  <model-name>{model}</model-name>
  <user-device-name>{name}</user-device-name>
  <software-version>14.1.0</software-version>
  <power-mode>{power}</power-mode>
  <is-tv>{is_tv}</is-tv>
  <supports-tv-power-control>{power_control}</supports-tv-power-control>
  <supports-audio-volume-control>{volume_control}</supports-audio-volume-control>
  <supports-find-remote>true</supports-find-remote>
</device-info>
"""

def _solid_png(width: int = 64, height: int = 64, rgb: tuple[int, int, int] = (109, 61, 242)) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


CHANNEL_ICON = _solid_png()


class MockRoku:
    def __init__(
        self,
        *,
        name: str = "Living Room",
        serial: str = "MOCKSERIAL001",
        model: str = "Roku Ultra",
        restricted: bool = False,
        is_tv: bool = True,
        host: str = "127.0.0.1",
        port: int = 0,
        ssdp_port: int | None = None,
    ) -> None:
        self.name = name
        self.serial = serial
        self.model = model
        self.restricted = restricted
        self.is_tv = is_tv
        self.host = host
        self.power_mode = "PowerOn"
        self.active_app_id = ""
        self.active_app_name = "Roku"
        self.typed = ""
        self.keys: list[str] = []
        self.launched: list[str] = []
        self.volume = 20
        self.muted = False
        self.apps = [
            {"id": "12", "name": "Netflix", "type": "appl", "version": "1.0"},
            {"id": "837", "name": "YouTube", "type": "appl", "version": "2.0"},
            {"id": "13", "name": "Prime Video", "type": "appl", "version": "3.0"},
            {"id": "23353", "name": "PBS Kids", "type": "appl", "version": "1.0"},
        ]
        self.playback_state = "pause"
        self.position_ms = 1000
        self.duration_ms: int | None = 5000
        self.report_duration = True
        self.is_live = False
        self.program_title = ""
        self.program_description = ""
        self.program_ratings = ""
        self.tuner_active = False
        self._httpd = ThreadingHTTPServer((host, port), self._handler())
        self._httpd.mock = self  # type: ignore[attr-defined]
        self.port = int(self._httpd.server_address[1])
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._ssdp_port = ssdp_port
        self._ssdp_sock: socket.socket | None = None
        self._ssdp_thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def start(self) -> "MockRoku":
        self._http_thread.start()
        if self._ssdp_port is not None:
            self._start_ssdp()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._ssdp_sock is not None:
            try:
                self._ssdp_sock.close()
            except OSError:
                pass

    def _start_ssdp(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self._ssdp_port or 0))
        sock.settimeout(0.3)
        self._ssdp_sock = sock
        self._ssdp_port = int(sock.getsockname()[1])
        self._ssdp_thread = threading.Thread(target=self._ssdp_loop, daemon=True)
        self._ssdp_thread.start()

    def _ssdp_loop(self) -> None:
        assert self._ssdp_sock is not None
        while not self._stop.is_set():
            try:
                payload, addr = self._ssdp_sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            text = payload.decode("utf-8", errors="replace").lower()
            if "m-search" not in text:
                continue
            if "roku:ecp" not in text and "ssdp:all" not in text:
                continue
            response = "\r\n".join(
                [
                    "HTTP/1.1 200 OK",
                    "Cache-Control: max-age=3600",
                    f"ST: {SSDP_ST}",
                    f"Location: http://{self.host}:{self.port}/",
                    f"USN: uuid:roku:ecp:{self.serial}",
                    "",
                    "",
                ]
            ).encode("ascii")
            try:
                self._ssdp_sock.sendto(response, addr)
            except OSError:
                break

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                if path == "/query/device-info":
                    self._xml(mock.device_info_xml())
                    return
                if path == "/query/apps":
                    if mock.restricted:
                        self._status(403, b"Forbidden")
                        return
                    self._xml(mock.apps_xml())
                    return
                if path == "/query/active-app":
                    self._xml(mock.active_app_xml())
                    return
                if path == "/query/media-player":
                    self._xml(mock.media_player_xml())
                    return
                if path == "/query/tv-active-channel":
                    if mock.restricted:
                        self._status(403, b"Forbidden")
                        return
                    self._xml(mock.tv_channel_xml())
                    return
                if path == "/query/audio-device":
                    if mock.restricted:
                        self._status(403, b"Forbidden")
                        return
                    muted = "true" if mock.muted else "false"
                    self._xml(
                        f"<audio-device><global><muted>{muted}</muted>"
                        f"<volume>{mock.volume}</volume></global></audio-device>"
                    )
                    return
                if path.startswith("/query/icon/"):
                    if mock.restricted:
                        self._status(403, b"Forbidden")
                        return
                    self._bytes(CHANNEL_ICON, "image/png")
                    return
                self._status(404, b"Not found")

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if path.startswith("/keypress/") or path.startswith("/keydown/") or path.startswith("/keyup/"):
                    if mock.restricted:
                        self._status(403, b"Forbidden")
                        return
                    key = unquote(path.split("/", 2)[2])
                    mock.handle_key(path.split("/", 2)[1], key)
                    self._status(200, b"")
                    return
                if path.startswith("/launch/"):
                    if mock.restricted:
                        self._status(403, b"Forbidden")
                        return
                    app_id = unquote(path.split("/", 2)[2])
                    mock.launch(app_id)
                    self._status(200, b"")
                    return
                self._status(404, b"Not found")

            def _xml(self, body: str) -> None:
                data = body.encode("utf-8")
                self._bytes(data, "text/xml; charset=utf-8")

            def _bytes(self, data: bytes, content_type: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _status(self, code: int, data: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)

        return Handler

    def device_info_xml(self) -> str:
        flag = "true" if self.is_tv else "false"
        return DEVICE_INFO_XML.format(
            serial=escape(self.serial),
            model=escape(self.model),
            name=escape(self.name),
            power=escape(self.power_mode),
            is_tv=flag,
            power_control=flag,
            volume_control=flag,
        )

    def apps_xml(self) -> str:
        parts = ['<?xml version="1.0" encoding="UTF-8" ?>', "<apps>"]
        for app in self.apps:
            parts.append(
                f'<app id="{escape(app["id"])}" type="{escape(app["type"])}" '
                f'version="{escape(app["version"])}">{escape(app["name"])}</app>'
            )
        parts.append("</apps>")
        return "".join(parts)

    def active_app_xml(self) -> str:
        if self.active_app_id:
            return (
                "<active-app>"
                f'<app id="{escape(self.active_app_id)}">{escape(self.active_app_name)}</app>'
                "</active-app>"
            )
        return "<active-app><app>Roku</app></active-app>"

    def media_player_xml(self) -> str:
        plugin = ""
        if self.active_app_id:
            plugin = (
                f'<plugin id="{escape(self.active_app_id)}" name="{escape(self.active_app_name)}" '
                'bandwidth="1000 bps"/>'
            )
        duration = ""
        if self.report_duration and self.duration_ms is not None:
            duration = f"<duration>{int(self.duration_ms)} ms</duration>"
        live = "true" if self.is_live else "false"
        return (
            f'<player error="false" state="{escape(self.playback_state)}">'
            f"{plugin}<position>{int(self.position_ms)} ms</position>{duration}"
            f"<is_live>{live}</is_live></player>"
        )

    def tv_channel_xml(self) -> str:
        title = f"<program-title>{escape(self.program_title)}</program-title>" if self.program_title else ""
        description = (
            f"<program-description>{escape(self.program_description)}</program-description>"
            if self.program_description
            else ""
        )
        ratings = f"<program-ratings>{escape(self.program_ratings)}</program-ratings>" if self.program_ratings else ""
        active = "true" if self.tuner_active else "false"
        return (
            "<tv-channel><channel><number>1.1</number><name>PBS</name>"
            f"<active-input>{active}</active-input>{title}{description}{ratings}"
            "</channel></tv-channel>"
        )

    def handle_key(self, action: str, key: str) -> None:
        self.keys.append(f"{action}:{key}")
        if action != "keypress":
            return
        if key.startswith("Lit_"):
            self.typed += key[4:]
            return
        if key == "Backspace" and self.typed:
            self.typed = self.typed[:-1]
            return
        if key == "PowerOff":
            self.power_mode = "DisplayOff"
            return
        if key in {"PowerOn", "Power"} and self.power_mode != "PowerOn":
            self.power_mode = "PowerOn"
            return
        if key == "Power" and self.power_mode == "PowerOn":
            self.power_mode = "DisplayOff"
            return
        if key == "VolumeUp":
            self.volume = min(100, self.volume + 1)
            self.muted = False
            return
        if key == "VolumeDown":
            self.volume = max(0, self.volume - 1)
            return
        if key == "VolumeMute":
            self.muted = not self.muted
            return
        if key == "Home":
            self.active_app_id = ""
            self.active_app_name = "Roku"
            self.tuner_active = False
            self.playback_state = "close"
            return
        if key == "Play":
            self.playback_state = "play" if self.playback_state != "play" else "pause"

    def launch(self, app_id: str) -> None:
        self.launched.append(app_id)
        for app in self.apps:
            if app["id"] == app_id:
                self.active_app_id = app_id
                self.active_app_name = app["name"]
                self.playback_state = "play"
                self.tuner_active = False
                return
        self.active_app_id = app_id
        self.active_app_name = app_id
        self.playback_state = "play"


def serve_forever() -> None:
    parser = argparse.ArgumentParser(description="Run a mock Roku ECP device")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8060)
    parser.add_argument("--ssdp-port", type=int, default=1900)
    parser.add_argument("--restricted", action="store_true")
    parser.add_argument("--name", default="Living Room")
    args = parser.parse_args()
    mock = MockRoku(
        host=args.host,
        port=args.port,
        ssdp_port=args.ssdp_port,
        restricted=args.restricted,
        name=args.name,
    ).start()
    print(f"Mock Roku listening on http://{mock.address}/", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        mock.stop()


if __name__ == "__main__":
    serve_forever()
