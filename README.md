# Roku Remote

A native Linux desktop remote for Roku players and Roku TVs. It talks to devices on your local network with Roku's official [External Control Protocol (ECP)](https://developer.roku.com/docs/developer-program/debugging/external-control-api.md). The interface is GTK 4 and libadwaita, so it fits Fedora, GNOME, and other Linux desktops.

## Features

- Discover Roku devices with SSDP, or add one by IP address
- Remember devices between launches
- Navigate with the directional pad, OK, Back, Home, and Options
- Play, rewind, fast-forward, and instant replay
- Volume up, volume down, and mute
- Power toggle on Roku TVs and players that support TV power control
- List installed channels, search them, and launch one
- Send text to the on-screen keyboard
- Keyboard shortcuts for the main remote keys
- Clear errors when a device is unreachable or **Control by mobile apps** is restricted

## Requirements

- Python 3.10 or newer
- GTK 4
- libadwaita 1.4 or newer
- PyGObject

The computer and the Roku must be on the same local network. ECP uses TCP port 8060. Discovery uses SSDP multicast on UDP port 1900.

On the Roku, open **Settings → System → Advanced system settings → Control by mobile apps** and choose **Enabled**. If that setting is Limited or Disabled, the remote can still read device information, but navigation, channel launch, and similar commands are rejected.

## Install on Fedora

```bash
sudo dnf install python3-gobject gtk4 libadwaita
# Clone this repository, then enter the project directory.
./scripts/install.sh
```

The installer copies the app into `~/.local` and adds a **Roku Remote** launcher. Make sure `~/.local/bin` is on your `PATH`.

To install system-wide:

```bash
sudo PREFIX=/usr/local ./scripts/install.sh
```

## Install on Debian or Ubuntu

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 libadwaita-1-0
# Clone this repository, then enter the project directory.
./scripts/install.sh
```

## Run without installing

```bash
./scripts/roku-remote
```

Connect to a known address:

```bash
./scripts/roku-remote --connect 192.168.1.20
```

## Use the remote

1. Start **Roku Remote**.
2. Wait for the network scan, or choose **Add by IP** and enter the address from the Roku network screen.
3. Pick a saved device from the header menu.
4. Use the on-screen remote, or the keyboard:
   - Arrow keys: move
   - Enter: OK
   - Esc: Back
   - Backspace: delete
   - Home: Home
   - Space: Play/Pause
   - `+` / `-`: volume
   - `M`: mute
5. Search the channel list and choose **Launch**.
6. Type in **Send text** while a Roku keyboard screen is open.

Saved devices are stored in `~/.config/roku-remote/devices.json`.

## Uninstall

```bash
./scripts/uninstall.sh
```

## Development

Run the test suite against the included mock Roku:

```bash
python3 -m unittest discover -s tests -v
```

Start a mock device for UI work:

```bash
PYTHONPATH=src:. python3 -m tests.mock_roku --port 8060 --ssdp-port 19000
./scripts/roku-remote --connect 127.0.0.1:8060
```

The mock can simulate a restricted **Control by mobile apps** setting with `--restricted`.

## License

MIT. See [LICENSE](LICENSE).

This project is not affiliated with Roku, Inc. Roku is a trademark of Roku, Inc.
