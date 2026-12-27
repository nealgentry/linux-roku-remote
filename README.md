# Roku Remote

A native Linux remote for Roku TVs and players. It is meant to run on a desktop or on a small Linux computer inside a handheld Wi-Fi remote. The interface is GTK 4 and libadwaita. Device control uses Roku's official [External Control Protocol (ECP)](https://developer.roku.com/docs/developer-program/debugging/external-control-api.md).

The project is split in two:

- **Backend**: discovery, ECP, reconnection, now-playing, parental rules, and the content agent
- **Frontend**: the GTK interface only

The frontend talks to the backend through the interface in [docs/BACKEND_API.md](docs/BACKEND_API.md).

## Features

- Control Roku TVs over the home Wi-Fi network
- Discover devices, add one by IP, switch between several TVs, and reconnect if a TV drops off the network
- Show device status and playback information
- Show the program title only when Roku, or a registered content source, actually reports one
- Parent PIN, child mode, and a parent-selected channel list
- A small local content agent that, in child mode, stops programs that are not confirmed educational
- Layout sized for a small touchscreen as well as a desktop
- Navigation, playback, volume, mute, power where supported, channel launch, and text input

## What Roku actually reports

ECP can report:

- The active channel name and id (`query/active-app`)
- Playback state, position, duration, and stream format (`query/media-player`)
- Device name, model, and power mode (`query/device-info`)
- Volume and mute on devices that support `query/audio-device`
- For the Roku TV tuner, often the current program title, description, and rating (`query/tv-active-channel`)

ECP usually does **not** report the movie or episode title inside Netflix, YouTube, Prime Video, and similar channels. When the title is missing, the app shows **Unknown title**. It does not guess.

In child mode, unknown content is treated conservatively: playback is stopped unless a parent explicitly allows unknown titles for that channel.

## Parental controls and the content agent

1. Open **Parent**.
2. Set a 4 to 8 digit PIN.
3. Choose the channels children may use.
4. Leave **Educational only** on if the agent should stop non-educational programs.
5. Turn on **Child mode**.

The default agent is a tiny local bag-of-words model in `src/roku_remote/backend/educational_model.json`. It needs no extra packages and can run on a small Linux computer. Replace it by passing another classifier into `RemoteBackend`, or by setting `ROKU_REMOTE_CLASSIFIER=package.module:ClassName`.

The agent can only judge metadata the backend actually has. If the title is unknown, the classification is unknown.

## Limitations

- The remote and the TV must be on the same local network. This first version does not control a Roku over the internet.
- A child can still use the original Roku remote, the TV buttons, or the official Roku phone app. This software can send Home when it sees blocked content, but it cannot lock the TV hardware.
- Child mode hides blocked channels in this app. The Roku home screen on the TV still lists every installed channel.
- Educational classification is only as good as the available title and description.
- **Control by mobile apps** must be Enabled on the Roku for keypress, launch, and several queries.

## Requirements

- Python 3.10 or newer
- GTK 4
- libadwaita 1.4 or newer
- PyGObject

ECP uses TCP port 8060. Discovery uses SSDP multicast on UDP port 1900.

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
2. Scan, or add a TV by IP.
3. Switch TVs from the header menu.
4. Use **Remote** for playback and **Channels** to launch an allowed channel.
5. Open **Parent** to set the PIN and child-mode rules.

Saved devices are stored in `~/.config/roku-remote/devices.json`. Parental settings are stored in `~/.config/roku-remote/parental.json`. The PIN is stored as a salted hash.

## Uninstall

```bash
./scripts/uninstall.sh
```

## Development

Run every test:

```bash
make test
```

Backend tests do not need GTK. Frontend tests launch the window when a display is available.

Start a mock device:

```bash
PYTHONPATH=src:. python3 -m tests.mock_roku --port 8060 --ssdp-port 19000
./scripts/roku-remote --connect 127.0.0.1:8060
```

## License

MIT. See [LICENSE](LICENSE).

This project is not affiliated with Roku, Inc. Roku is a trademark of Roku, Inc.
