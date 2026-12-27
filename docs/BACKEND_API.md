# Backend interface

The GTK frontend talks only to `roku_remote.backend.api.RemoteBackend`. Device I/O, reconnection, parental rules, and the content agent stay in the backend so each layer can be tested on its own.

## Snapshot

Every mutating call returns a `RemoteSnapshot`:

- `devices`: saved Rokus
- `selected_identity`: current device
- `status`: name, model, address, power, volume, connection
- `now_playing`: channel, playback, and title information
- `channels`: channels the current mode may show
- `classification`: educational / non-educational / unknown
- `parental`: PIN and child-mode state
- `connection_state`: `connected`, `disconnected`, or `reconnecting`
- `last_error`: user-facing error, if any

`now_playing.title` is `None` and `title_known` is false when Roku did not report a program title. Frontends must display that as unknown. They must not invent a title.

## Calls

| Method | Purpose |
| --- | --- |
| `scan()` | Discover Rokus and remember them |
| `add_device(address)` | Connect by IP or `host:port` |
| `select_device(identity)` | Switch TVs |
| `forget_device(identity)` | Remove a saved TV |
| `refresh()` / `poll()` | Heartbeat, now-playing, child-mode checks |
| `send_key(key)` | ECP keypress |
| `send_text(text)` | Type into the Roku keyboard |
| `launch_channel(app_id)` | Launch a channel if parental rules allow it |
| `power_toggle()` | Power where the device supports it |
| `channel_icon(app_id)` | Channel artwork bytes |
| `search_channels(query)` | Filter the visible channel list |
| `installed_channels()` | Full channel list for the parent screen |
| `set_parent_pin(new_pin, current_pin=None)` | Create or change the PIN |
| `unlock_parent(pin)` / `lock_parent()` | Parent session |
| `set_child_mode(enabled)` | Turn child mode on or off |
| `set_educational_only(enabled)` | Require educational classification |
| `set_allowed_channels(app_ids)` | Parent-approved channels |
| `set_allow_unknown(app_ids)` | Channels that may play when the title is unknown |
| `register_content_source(source)` | Add another title source |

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

Backend tests construct `RemoteBackend` with temporary stores and talk to `tests.mock_roku.MockRoku`. They do not import GTK.

Frontend tests check that GTK modules import only the backend API, then launch the window against the mock.
