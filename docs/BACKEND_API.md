# Backend interface

The GTK frontend talks only to `roku_remote.backend.api.RemoteBackend`. Device I/O, discovery, reconnection, parental rules, and the content agent stay in the backend so each layer can be tested on its own.

## Snapshot

Every mutating call returns a `RemoteSnapshot`:

- `devices`: saved Rokus
- `found_devices`: Rokus seen on the local network that are not saved yet
- `overviews`: each saved TV, its connection state, and what it is playing
- `selected_identity`: current device
- `status`: name, model, address, power, volume, connection
- `now_playing`: channel, playback, and title information for the selected TV
- `channels`: channels the current mode may show
- `classification`: educational / non-educational / unknown
- `parental`: PIN and child-mode state
- `connection_state`: `connected`, `disconnected`, or `reconnecting`
- `last_error`: user-facing error, if any
- `scan_message`: result of the last local search
- `notice`: short status text, such as a TV returned to Home after YouTube ended
- `youtube_watch_active`: true when a saved TV is in YouTube and should be checked quickly
- `parental.youtube_home_on_finish`: whether finished YouTube videos return the TV to Home
- `parental.youtube_disable_autoplay`: whether paired TVs should keep YouTube autoplay off
- `parental.approved_video_ids`: YouTube videos a parent approved for child mode
- `youtube`: pairing, Google sign-in, and per-TV YouTube status. Tokens are not included.

`now_playing.title` is `None` and `title_known` is false when Roku did not report a program title. Frontends must display that as unknown. They must not invent a title.

## Calls

| Method | Purpose |
| --- | --- |
| `scan()` | Search this computer's local network for Rokus that can be added |
| `add_device(address)` | Connect by IP or `host:port` |
| `add_found_device(address)` | Save a device returned by the last search |
| `select_device(identity)` | Switch TVs |
| `forget_device(identity)` | Remove a saved TV |
| `refresh()` / `poll()` | Heartbeat, now-playing for every saved TV, child-mode checks |
| `watch_playback()` | Fast check of every saved TV for a finished YouTube video |
| `send_key(key)` | ECP keypress on the selected TV |
| `send_key_to_devices(identities, key)` | Send one key to several saved TVs |
| `send_text(text)` | Type into the Roku keyboard |
| `launch_channel(app_id)` | Launch a channel if parental rules allow it |
| `launch_channel_on_devices(identities, app_id)` | Launch a channel on several TVs if parental rules allow it |
| `power_toggle()` | Power where the selected device supports it |
| `power_toggle_devices(identities)` | Power on several saved TVs |
| `channel_icon(app_id)` | Channel artwork bytes |
| `search_channels(query)` | Filter the visible channel list |
| `installed_channels()` | Full channel list for the parent screen |
| `set_parent_pin(new_pin, current_pin=None)` | Create or change the PIN |
| `unlock_parent(pin)` / `lock_parent()` | Parent session |
| `set_child_mode(enabled)` | Turn child mode on or off |
| `set_educational_only(enabled)` | Require educational classification |
| `set_allowed_channels(app_ids)` | Parent-approved channels |
| `set_allow_unknown(app_ids)` | Channels that may play when the title is unknown |
| `set_youtube_home_on_finish(enabled)` | Parent setting: return Home when a YouTube video ends |
| `pair_youtube_tv(identity, code)` | Pair one saved TV with the YouTube TV code |
| `disconnect_youtube_tv(identity)` | Remove that TV's YouTube pairing |
| `youtube_play` / `youtube_pause` / `youtube_next` / `youtube_previous` | Control YouTube on a paired TV |
| `play_youtube_video(video_id, identity=None)` | Start a video on a paired TV if parental rules allow it |
| `set_youtube_disable_autoplay(enabled)` | Parent setting: turn YouTube autoplay off on paired TVs |
| `approve_youtube_video(video_id)` | Parent approval for child mode |
| `approve_current_youtube_video(identity=None)` | Approve the video currently identified on a TV |
| `unapprove_youtube_video(video_id)` | Remove an approval and stop that video if child mode is on |
| `approved_youtube_videos()` | Approved videos a child may start |
| `set_youtube_approved_only(enabled)` | Parent setting: child mode plays only approved YouTube videos |
| `install_google_client(path)` | Save the user's desktop OAuth client file |
| `start_google_sign_in()` / `finish_google_sign_in()` | Read-only Google sign-in |
| `youtube_playlists()` / `youtube_subscriptions()` / `youtube_liked_videos()` | Browse the signed-in account |
| `register_content_source(source)` | Add another title source |

Search does not erase saved devices or parental settings. A saved TV that answers at a new local address is updated in place. New devices stay in `found_devices` until the frontend adds them.

Discovery sends SSDP on the local interfaces, then checks TCP 8060 on the private or link-local networks this computer is attached to. Public addresses are not scanned. Large attached prefixes are narrowed to the local `/24`.

Child mode is enforced on every saved TV during `poll()`, including after a group command.

`youtube_home_on_finish` defaults to on, including when an older `parental.json` does not contain the key. Changing it requires the parent PIN. `watch_playback()` checks each saved TV on its own and sends Home only to the TV whose YouTube video finished.

When a TV is paired and the Lounge connection is up, Home-on-finish uses the YouTube video ID and playback state, including a video change after playback. If the TV is not paired or Lounge disconnects, the Roku media-player check remains the fallback for returning Home after a video ends.

In child mode, `youtube_approved_only` defaults to on. YouTube playback is allowed only when Lounge is connected and the video being watched is on the parent approval list. Educational classification and unknown-title allowances do not override that rule. The YouTube menu may stay open with no video ID. A start from the approved list, including from Home, may wait up to 8 seconds for the approved ID even if Lounge still reports the previous ID. Repeated Play commands and later pauses do not extend that deadline. A known unapproved video ID is stopped promptly. Ads are recognized from Lounge `adPlaying` and ad-state events and judged by the content video ID. If an ad ID arrives first as a normal now-playing update, playback may stop and then resume when the ad event identifies approved content. An ad with no content video ID is stopped after 8 seconds. `watch_playback()` enforces this on every saved TV, including when Home-on-finish is off. Adult use stays unrestricted while child mode is off.

YouTube credentials live under the config directory in `youtube/`, with directory mode `0700` and file mode `0600`. The backend does not put tokens in snapshots or error text. Pairing, disconnecting, approving videos, Google sign-in, and autoplay changes require the parent PIN when child mode is on or a PIN is set.

Roku `query/media-player` can report `play`, `pause`, `buffer`, `stop`, and `finished`. It does not label ads, and YouTube often omits duration. One Insignia Roku TV on Roku OS 16.0.4 reported `state="close"` with plugin YouTube and position 9400 ms while YouTube was open and apparently idle. The guard ignores that idle `close` until it has seen playback. It does not treat pause, buffer, or an ordinary seek as the end of a video.

## Content sources

Roku ECP usually reports the active channel and playback state. It reports a program title mainly for the Roku TV tuner (`query/tv-active-channel`). Extra sources implement:

```python
class ContentInfoSource:
    source_id: str
    def lookup(self, client, active, player, tv_channel, current) -> ContentHint | None:
        ...
```

A source must return `None` when it does not know the title.

## Classifier

The default agent is `LocalBagOfWordsClassifier`, loaded from `educational_model.json`. Replace it by passing another object with `classify(now_playing)` into `RemoteBackend`, or by setting `ROKU_REMOTE_CLASSIFIER=package.module:ClassName`.

## Testing

Backend tests construct `RemoteBackend` with temporary stores and talk to `tests.mock_roku.MockRoku`. They do not import GTK. Discovery tests use explicit loopback targets because mocks listen on random ports.

Frontend tests check that GTK modules import only the backend API, then launch the window against the mock.
