# Roku Remote

A native Linux remote for Roku TVs and players. It is meant to run on a desktop or on a small Linux computer inside a handheld Wi-Fi remote. The interface is GTK 4 and libadwaita. Device control uses Roku's official [External Control Protocol (ECP)](https://developer.roku.com/docs/developer-program/debugging/external-control-api.md).

The project is split in two:

- **Backend**: discovery, ECP, reconnection, now-playing, parental rules, and the content agent
- **Frontend**: the GTK interface only

The frontend talks to the backend through the interface in [docs/BACKEND_API.md](docs/BACKEND_API.md).

## Features

- Control Roku TVs over the home Wi-Fi network
- Search this local network for Rokus that can be added, including TVs that answer on port 8060 when SSDP discovery is silent
- Keep saved TVs, show what each one is playing, switch between them, and optionally send one command to several selected TVs
- Add a TV by IP, and reconnect if a TV drops off the network
- Show device status and playback information
- Show the program title only when Roku, or a registered content source, actually reports one
- Parent PIN, child mode, and a parent-selected channel list
- Return a TV to Home when a YouTube video finishes, so the next video does not autoplay. This is on by default and applies to every saved TV
- Pair each saved TV with the YouTube TV code, show the current video when a title can be looked up, control playback, start a chosen video, and turn autoplay off
- Sign in with Google using the official read-only YouTube Data API so a parent can browse playlists, subscriptions, and liked videos, approve videos for children, and start an approved video on a paired TV
- In child mode, YouTube plays only videos a parent has explicitly approved. Educational classification is not enough. Unapproved, unidentified, unpaired, or disconnected YouTube playback returns the TV to Home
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

If a TV is paired with YouTube, the remote can learn the current video ID. With only TV-code pairing, it looks up a public title through YouTube oEmbed when that title is available. With Google sign-in, it uses the official Data API for the title, description, channel, and Made for Kids flag.

In child mode, YouTube is limited to parent-approved video IDs. A known educational title, an unknown-title allowance, or a missing title does not let an unapproved video keep playing. If the TV is not paired or the YouTube connection is lost, child mode returns that TV to Home. Opening the YouTube menu does not send Home by itself. After a child starts an approved video, or playback begins before the video ID arrives, the remote waits up to 8 seconds for that ID. Lounge may still report the previous video ID during that start, including an unapproved one. Pressing Play again does not extend the deadline. Pausing or losing the video ID does not restart the load timer. A known unapproved video is stopped promptly. An ad is recognized from the Lounge ad events, which name both the ad and the content video. If an ad ID arrives before that ad event, child mode may stop playback and then reopen YouTube once the ad event shows the approved content video. An ad that never identifies its content video is stopped after 8 seconds.

## Parental controls and the content agent

1. Open **Parent**.
2. Set a 4 to 8 digit PIN.
3. Choose the channels children may use.
4. Leave **Educational only** on if the agent should stop non-educational programs.
5. Turn on **Child mode**.
6. Leave **Return Home when a YouTube video ends** on, or unlock with the PIN to change it.
7. In child mode, connecting or disconnecting YouTube, approving or removing videos, browsing the Google account, and changing autoplay or the approved-only restriction require the parent PIN.
8. Open **YouTube** to approve the current video, remove an approval, or let a child start a video from the approved list. Removing the video that is playing stops it.

The default agent is a tiny local bag-of-words model in `src/roku_remote/backend/educational_model.json`. It needs no extra packages and can run on a small Linux computer. Replace it by passing another classifier into `RemoteBackend`, or by setting `ROKU_REMOTE_CLASSIFIER=package.module:ClassName`.

The agent can only judge metadata the backend actually has. If the title is unknown, the classification is unknown.

## Limitations

- The remote and the TV must be on the same local network. This app does not control a Roku over the internet.
- Search stays on networks this computer is attached to. It does not scan the public internet. If a home network uses a prefix larger than `/22`, search checks the local `/24` around this computer, plus any already saved addresses.
- Some routers drop SSDP multicast even when the TV answers on port 8060. Search then falls back to a local address check. Guest networks, client isolation, or a TV on another VLAN can still hide a device.
- A child can still use the original Roku remote, the TV buttons, or the official Roku phone app. This software can send Home when it sees blocked content, but it cannot lock the TV hardware.
- Child mode hides blocked channels in this app. The Roku home screen on the TV still lists every installed channel.
- Educational classification is only as good as the available title and description.
- **Control by mobile apps** must be Enabled on the Roku for keypress, launch, and several queries.
- YouTube finish detection uses `query/active-app` and `query/media-player` when a TV is not paired, or when the YouTube pairing disconnects. Roku does not report the video title, does not label ads, and YouTube often omits duration. The app treats `finished`, `stop`, and a `close` that follows real playback as the end of a video. Pause, buffering, and seeking are left alone. A seek back to the start after the position has already stalled at the end can look like the next video. If YouTube jumps straight into the next video without an end state or a stalled position, Home may be late or missed. An idle YouTube screen that reports `close` is ignored until a video has actually played. The check runs about every 0.4 seconds while a saved TV is in YouTube, so a short autoplay countdown can still start before Home arrives.
- YouTube TV-code pairing uses the unofficial Lounge protocol through the community `pyytlounge` library. Google can change that protocol. Pairing is not a Google account sign-in. YouTube Kids profiles usually cannot be paired. Lounge reports a video ID, not a title.
- Child-mode YouTube approval is checked about every 0.4 seconds while a saved TV is in YouTube. A video started from the TV, another remote, next/previous, a playlist, or autoplay can appear briefly before Home arrives. The check cannot lock the TV hardware.
- 1.5.0 turns the child-mode approved-only YouTube restriction on, including for settings saved by 1.4.0. A parent can turn that restriction off with the PIN. Existing approved video IDs are kept.
- The YouTube Data API cannot see what is playing on the TV. Watch history and Watch Later are not available through that API.

## Requirements

- Python 3.10 or newer
- GTK 4
- libadwaita 1.4 or newer
- PyGObject
- `pyytlounge` 3.6 or newer, only for YouTube TV-code pairing. The rest of the remote runs without it.

ECP uses TCP port 8060. Discovery uses SSDP multicast on UDP port 1900, then a local-only check of port 8060 when needed.

## Install on Fedora

```bash
sudo dnf install python3-gobject gtk4 libadwaita python3-pip
# Clone this repository, then enter the project directory.
./scripts/install.sh
```

The installer tries to install `pyytlounge` for the current user. If that install fails, the remote still installs and the Roku controls keep working.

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

1. Start **Roku Remote**. It searches this local network for Rokus that can be added.
2. Open **Devices** to add a found TV, or add one by IP.
3. See what each saved TV is playing, switch with **Control**, or check several TVs and send Home, Play, Mute, or Power together.
4. Use **Remote** for playback and **Channels** to launch an allowed channel.
5. Open **Parent** to set the PIN and child-mode rules. Child mode is enforced on every saved TV. The YouTube Home setting is on unless a parent turns it off.
6. In child mode, open **YouTube** and start a video from **Approved videos**. A parent unlocks with the PIN to approve the current video or remove an approval.

Saved devices are stored in `~/.config/roku-remote/devices.json`. Parental settings are stored in `~/.config/roku-remote/parental.json`. The PIN is stored as a salted hash. YouTube pairing and Google tokens are stored in `~/.config/roku-remote/youtube/` with owner-only permissions. They are not stored in this repository.

## Connect YouTube

The remote works without YouTube. Connect either piece, or both.

### Pair a TV with the YouTube TV code

1. Install `pyytlounge` if the installer could not: `python3 -m pip install --user 'pyytlounge>=3.6,<4'`.
2. On the TV, open YouTube. Open **Settings**, then the option to link with a TV code. YouTube may label this **Link with TV code** or show the code under **Settings**.
3. In Roku Remote, select that TV, open **YouTube**, enter the TV code, and choose **Pair TV**.
4. Repeat for each saved TV. Each TV keeps its own pairing.
5. Leave **Turn YouTube autoplay off** on unless a parent wants autoplay. Changing it in child mode needs the parent PIN.

After pairing, the YouTube page can play, pause, and move to the previous or next video. If pairing drops, Home-on-finish goes back to the Roku playback check.

### Sign in with Google

This app does not include a Google OAuth client. Create your own:

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create or select a project.
3. Enable **YouTube Data API v3**.
4. Configure the OAuth consent screen. For a personal desktop app, External or Internal is fine if Google offers those choices. Add your Google account as a test user if the app is in testing.
5. Create an OAuth client of type **Desktop app**.
6. Download the client JSON.
7. In Roku Remote, open **YouTube**, enter the path to that JSON file, and choose **Save client file**.
8. Choose **Sign in with Google**, finish the browser consent for read-only YouTube access, and return to the remote.
9. Browse playlists, subscriptions, or liked videos. A parent can approve a video and play it on the paired TV.

The sign-in asks only for `https://www.googleapis.com/auth/youtube.readonly`. The client file and tokens stay in `~/.config/roku-remote/youtube/`. Do not commit them.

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

This project is not affiliated with Roku, Inc., Google, or YouTube. Roku is a trademark of Roku, Inc. YouTube is a trademark of Google LLC.
