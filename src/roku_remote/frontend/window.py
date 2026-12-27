"""Handheld-friendly remote window. Interface only; all behavior is in RemoteBackend."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk  # noqa: E402

from roku_remote.backend.api import RemoteBackend, default_backend
from roku_remote.backend.errors import RokuError
from roku_remote.backend.models import (
    ChannelInfo,
    DeviceOverview,
    FoundDeviceSummary,
    RemoteSnapshot,
    YoutubeVideoInfo,
)
from roku_remote.frontend.worker import run_in_thread

CSS_PATH = Path(__file__).with_name("style.css")
POLL_MS = 2500
WATCH_MS = 400


class RemoteWindow(Adw.ApplicationWindow):
    def __init__(
        self,
        app: Adw.Application,
        initial_address: str | None = None,
        backend: RemoteBackend | None = None,
    ) -> None:
        super().__init__(application=app, title="Roku Remote")
        self.set_default_size(520, 860)
        self.backend = backend or default_backend()
        self.snapshot = self.backend.snapshot()
        self._icon_cache: dict[str, Gdk.Texture] = {}
        self._updating_devices = False
        self._updating_parent = False
        self._group_ids: set[str] = set()
        self._updating_group = False
        self._updating_youtube = False
        self._youtube_videos: tuple[YoutubeVideoInfo, ...] = ()
        self._load_css()
        self._build_ui()
        self._bind_keys()
        GLib.idle_add(self._startup, initial_address)
        GLib.timeout_add(POLL_MS, self._poll)
        GLib.timeout_add(WATCH_MS, self._watch_playback)
        GLib.timeout_add(1000, self._poll_google_sign_in)

    def _load_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_path(str(CSS_PATH))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label="Roku Remote"))

        self.device_dropdown = Gtk.DropDown.new_from_strings(["No devices"])
        self.device_dropdown.connect("notify::selected", self._on_device_selected)
        header.pack_start(self.device_dropdown)

        scan_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        scan_button.set_tooltip_text("Search this local network for Rokus to add")
        scan_button.connect("clicked", lambda *_: self._scan())
        header.pack_start(scan_button)

        add_button = Gtk.Button.new_from_icon_name("list-add-symbolic")
        add_button.set_tooltip_text("Add a Roku by IP address")
        add_button.connect("clicked", lambda *_: self._prompt_manual_address())
        header.pack_end(add_button)

        parent_button = Gtk.Button.new_from_icon_name("channel-secure-symbolic")
        parent_button.set_tooltip_text("Parental controls")
        parent_button.connect("clicked", lambda *_: self.stack.set_visible_child_name("parent"))
        header.pack_end(parent_button)

        toolbar.add_top_bar(header)
        self.banner = Adw.Banner()
        self.banner.set_revealed(False)
        toolbar.add_top_bar(self.banner)

        self.stack = Adw.ViewStack()
        remote_page = self.stack.add_titled(self._build_remote_page(), "remote", "Remote")
        devices_page = self.stack.add_titled(self._build_devices_page(), "devices", "Devices")
        channels_page = self.stack.add_titled(self._build_channels_page(), "channels", "Channels")
        youtube_page = self.stack.add_titled(self._build_youtube_page(), "youtube", "YouTube")
        parent_page = self.stack.add_titled(self._build_parent_page(), "parent", "Parent")
        remote_page.set_icon_name("media-playback-start-symbolic")
        devices_page.set_icon_name("network-wireless-symbolic")
        channels_page.set_icon_name("view-grid-symbolic")
        youtube_page.set_icon_name("video-display-symbolic")
        parent_page.set_icon_name("channel-secure-symbolic")

        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        toolbar.add_bottom_bar(switcher)
        toolbar.set_content(self.stack)
        self.toast_overlay.set_child(toolbar)
        self.set_content(self.toast_overlay)

    def _build_remote_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        column.add_css_class("remote-shell")

        self.now_title = Gtk.Label(xalign=0)
        self.now_title.add_css_class("title-2")
        self.now_title.set_wrap(True)
        self.now_detail = Gtk.Label(xalign=0)
        self.now_detail.add_css_class("device-subtitle")
        self.now_detail.set_wrap(True)
        self.now_reason = Gtk.Label(xalign=0)
        self.now_reason.add_css_class("dim-label")
        self.now_reason.set_wrap(True)
        column.append(self.now_title)
        column.append(self.now_detail)
        column.append(self.now_reason)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top.set_halign(Gtk.Align.CENTER)
        top.append(self._key_button("Home", "Home"))
        top.append(self._key_button("Back", "Back"))
        top.append(self._key_button("Options", "Info"))
        column.append(top)

        dpad = Gtk.Grid()
        dpad.set_row_spacing(8)
        dpad.set_column_spacing(8)
        dpad.set_halign(Gtk.Align.CENTER)
        dpad.attach(self._dpad_button("▲", "Up"), 1, 0, 1, 1)
        dpad.attach(self._dpad_button("◀", "Left"), 0, 1, 1, 1)
        ok = Gtk.Button(label="OK")
        ok.add_css_class("ok-button")
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: self.send_key("Select"))
        dpad.attach(ok, 1, 1, 1, 1)
        dpad.attach(self._dpad_button("▶", "Right"), 2, 1, 1, 1)
        dpad.attach(self._dpad_button("▼", "Down"), 1, 2, 1, 1)
        column.append(dpad)

        playback = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        playback.set_halign(Gtk.Align.CENTER)
        playback.append(self._key_button("Replay", "InstantReplay"))
        playback.append(self._key_button("Rewind", "Rev"))
        playback.append(self._key_button("Play", "Play"))
        playback.append(self._key_button("Forward", "Fwd"))
        column.append(playback)

        volume = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        volume.set_halign(Gtk.Align.CENTER)
        volume.append(self._key_button("Vol −", "VolumeDown"))
        volume.append(self._key_button("Mute", "VolumeMute"))
        volume.append(self._key_button("Vol +", "VolumeUp"))
        power = Gtk.Button(label="Power")
        power.add_css_class("side-button")
        power.connect("clicked", lambda *_: self._run(self.backend.power_toggle, "Sending power…"))
        volume.append(power)
        column.append(volume)

        extras = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        extras.set_halign(Gtk.Align.CENTER)
        extras.append(self._key_button("Backspace", "Backspace"))
        extras.append(self._key_button("Enter", "Enter"))
        extras.append(self._key_button("Find remote", "FindRemote"))
        column.append(extras)

        text_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.text_entry = Gtk.Entry()
        self.text_entry.set_placeholder_text("Type to send to the Roku")
        self.text_entry.set_hexpand(True)
        self.text_entry.connect("activate", lambda *_: self._send_text())
        send = Gtk.Button(label="Send text")
        send.add_css_class("suggested-action")
        send.connect("clicked", lambda *_: self._send_text())
        text_box.append(self.text_entry)
        text_box.append(send)
        column.append(text_box)

        scrolled.set_child(column)
        return scrolled

    def _build_devices_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.add_css_class("remote-shell")
        title = Gtk.Label(label="TVs on this network", xalign=0)
        title.add_css_class("title-2")
        box.append(title)
        self.scan_status = Gtk.Label(xalign=0)
        self.scan_status.set_wrap(True)
        self.scan_status.add_css_class("dim-label")
        box.append(self.scan_status)
        scan = Gtk.Button(label="Search for devices")
        scan.add_css_class("suggested-action")
        scan.connect("clicked", lambda *_: self._scan())
        box.append(scan)

        found_label = Gtk.Label(label="Found, not yet added", xalign=0)
        found_label.add_css_class("title-4")
        box.append(found_label)
        self.found_list = Gtk.ListBox()
        self.found_list.add_css_class("boxed-list")
        box.append(self.found_list)

        saved_label = Gtk.Label(label="Saved TVs", xalign=0)
        saved_label.add_css_class("title-4")
        box.append(saved_label)
        self.saved_list = Gtk.ListBox()
        self.saved_list.add_css_class("boxed-list")
        box.append(self.saved_list)

        group_label = Gtk.Label(label="Control selected TVs together", xalign=0)
        group_label.add_css_class("title-4")
        box.append(group_label)
        group_note = Gtk.Label(
            label="Check the TVs that should receive the next group command. Parental controls still apply on every TV.",
            xalign=0,
        )
        group_note.set_wrap(True)
        group_note.add_css_class("dim-label")
        box.append(group_note)
        group_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        group_row.set_halign(Gtk.Align.CENTER)
        for label, key in (("Home", "Home"), ("Play", "Play"), ("Mute", "VolumeMute")):
            button = Gtk.Button(label=label)
            button.add_css_class("side-button")
            button.connect("clicked", lambda *_, item=key: self._group_key(item))
            group_row.append(button)
        power = Gtk.Button(label="Power")
        power.add_css_class("side-button")
        power.connect("clicked", lambda *_: self._group_power())
        group_row.append(power)
        box.append(group_row)
        scrolled.set_child(box)
        return scrolled

    def _build_channels_page(self) -> Gtk.Widget:
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        pane.add_css_class("remote-shell")
        self.channel_search = Gtk.SearchEntry()
        self.channel_search.set_placeholder_text("Search channels")
        self.channel_search.connect("search-changed", lambda *_: self._render_channels())
        pane.append(self.channel_search)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        self.channel_list = Gtk.ListBox()
        self.channel_list.add_css_class("boxed-list")
        self.channel_list.connect("row-activated", self._on_channel_activated)
        scrolled.set_child(self.channel_list)
        pane.append(scrolled)
        return pane

    def _build_youtube_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.add_css_class("remote-shell")
        title = Gtk.Label(label="YouTube", xalign=0)
        title.add_css_class("title-2")
        box.append(title)
        self.youtube_status = Gtk.Label(xalign=0)
        self.youtube_status.set_wrap(True)
        box.append(self.youtube_status)
        note = Gtk.Label(
            label=(
                "TV-code pairing uses YouTube's unofficial Lounge connection. "
                "It is not a Google sign-in, and YouTube Kids profiles usually cannot be paired. "
                "Google sign-in uses the official read-only YouTube Data API and needs your own desktop OAuth client."
            ),
            xalign=0,
        )
        note.set_wrap(True)
        note.add_css_class("dim-label")
        box.append(note)

        pair_label = Gtk.Label(label="Pair the selected TV", xalign=0)
        pair_label.add_css_class("title-4")
        box.append(pair_label)
        pair_help = Gtk.Label(
            label="On the TV, open YouTube, then Settings, then Link with TV code. Enter that code here.",
            xalign=0,
        )
        pair_help.set_wrap(True)
        pair_help.add_css_class("dim-label")
        box.append(pair_help)
        self.youtube_code = Gtk.Entry()
        self.youtube_code.set_placeholder_text("TV code from the YouTube app")
        box.append(self.youtube_code)
        pair_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        pair = Gtk.Button(label="Pair TV")
        pair.add_css_class("suggested-action")
        pair.connect("clicked", lambda *_: self._pair_youtube())
        disconnect = Gtk.Button(label="Disconnect")
        disconnect.connect("clicked", lambda *_: self._disconnect_youtube())
        pair_row.append(pair)
        pair_row.append(disconnect)
        box.append(pair_row)
        self.youtube_now = Gtk.Label(xalign=0)
        self.youtube_now.set_wrap(True)
        box.append(self.youtube_now)
        current_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        approve_current = Gtk.Button(label="Approve current video")
        approve_current.connect("clicked", lambda *_: self._approve_current_video())
        remove_current = Gtk.Button(label="Remove current approval")
        remove_current.connect("clicked", lambda *_: self._remove_current_video())
        current_row.append(approve_current)
        current_row.append(remove_current)
        box.append(current_row)
        approved_label = Gtk.Label(label="Approved videos", xalign=0)
        approved_label.add_css_class("title-4")
        box.append(approved_label)
        approved_help = Gtk.Label(
            label="In child mode, only these videos can play. A child can start one from this list.",
            xalign=0,
        )
        approved_help.set_wrap(True)
        approved_help.add_css_class("dim-label")
        box.append(approved_help)
        self.approved_list = Gtk.ListBox()
        self.approved_list.add_css_class("boxed-list")
        box.append(self.approved_list)
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for label, method in (
            ("Play", "youtube_play"),
            ("Pause", "youtube_pause"),
            ("Previous", "youtube_previous"),
            ("Next", "youtube_next"),
        ):
            button = Gtk.Button(label=label)
            button.add_css_class("side-button")
            button.connect("clicked", lambda *_, name=method: self._youtube_control(name))
            controls.append(button)
        box.append(controls)
        self.youtube_autoplay = Gtk.Switch()
        box.append(self._switch_row("Turn YouTube autoplay off", self.youtube_autoplay, self._toggle_youtube_autoplay))
        self.youtube_approved_only = Gtk.Switch()
        box.append(
            self._switch_row(
                "Child mode plays only approved YouTube videos",
                self.youtube_approved_only,
                self._toggle_youtube_approved_only,
            )
        )

        google_label = Gtk.Label(label="Google account", xalign=0)
        google_label.add_css_class("title-4")
        box.append(google_label)
        self.google_client_path = Gtk.Entry()
        self.google_client_path.set_placeholder_text("Path to the Google desktop OAuth client JSON")
        box.append(self.google_client_path)
        google_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        save_client = Gtk.Button(label="Save client file")
        save_client.connect("clicked", lambda *_: self._save_google_client())
        sign_in = Gtk.Button(label="Sign in with Google")
        sign_in.add_css_class("suggested-action")
        sign_in.connect("clicked", lambda *_: self._start_google_sign_in())
        sign_out = Gtk.Button(label="Sign out")
        sign_out.connect("clicked", lambda *_: self._run(self.backend.sign_out_google, "Signing out…"))
        google_row.append(save_client)
        google_row.append(sign_in)
        google_row.append(sign_out)
        box.append(google_row)
        browse = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for label, loader in (
            ("Playlists", self.backend.youtube_playlists),
            ("Subscriptions", self.backend.youtube_subscriptions),
            ("Liked videos", self.backend.youtube_liked_videos),
        ):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda *_, load=loader: self._browse_youtube(load))
            browse.append(button)
        box.append(browse)
        self.youtube_list = Gtk.ListBox()
        self.youtube_list.add_css_class("boxed-list")
        box.append(self.youtube_list)
        scrolled.set_child(box)
        return scrolled

    def _build_parent_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.add_css_class("remote-shell")
        title = Gtk.Label(label="Parental controls", xalign=0)
        title.add_css_class("title-2")
        box.append(title)
        self.parent_status = Gtk.Label(xalign=0)
        self.parent_status.set_wrap(True)
        box.append(self.parent_status)

        self.pin_entry = Gtk.PasswordEntry()
        self.pin_entry.set_property("placeholder-text", "Current or new parent PIN")
        box.append(self.pin_entry)
        self.new_pin_entry = Gtk.PasswordEntry()
        self.new_pin_entry.set_property("placeholder-text", "New PIN, if changing")
        box.append(self.new_pin_entry)
        pin_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        set_pin = Gtk.Button(label="Set PIN")
        set_pin.connect("clicked", lambda *_: self._set_pin())
        unlock = Gtk.Button(label="Unlock")
        unlock.connect("clicked", lambda *_: self._unlock())
        lock = Gtk.Button(label="Lock")
        lock.connect("clicked", lambda *_: self._apply(self.backend.lock_parent()))
        pin_row.append(set_pin)
        pin_row.append(unlock)
        pin_row.append(lock)
        box.append(pin_row)

        self.child_switch = Gtk.Switch()
        self.edu_switch = Gtk.Switch()
        self.youtube_switch = Gtk.Switch()
        box.append(self._switch_row("Child mode", self.child_switch, self._toggle_child_mode))
        box.append(self._switch_row("Educational only", self.edu_switch, self._toggle_educational))
        box.append(
            self._switch_row(
                "Return Home when a YouTube video ends",
                self.youtube_switch,
                self._toggle_youtube_home,
            )
        )

        allowed_label = Gtk.Label(label="Channels children may use", xalign=0)
        allowed_label.add_css_class("title-4")
        box.append(allowed_label)
        self.parent_channel_list = Gtk.ListBox()
        self.parent_channel_list.add_css_class("boxed-list")
        box.append(self.parent_channel_list)

        note = Gtk.Label(
            label=(
                "Child mode can stop playback from this remote, but a child can still "
                "use another remote or the TV controls. Unknown titles are treated as "
                "not confirmed educational. Returning Home after a YouTube video "
                "is on by default. A parent PIN is required to turn it off."
            ),
            xalign=0,
        )
        note.set_wrap(True)
        note.add_css_class("dim-label")
        box.append(note)
        scrolled.set_child(box)
        return scrolled

    def _switch_row(self, label: str, switch: Gtk.Switch, callback) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        text = Gtk.Label(label=label, xalign=0)
        text.set_hexpand(True)
        switch.connect("notify::active", lambda *_: callback())
        row.append(text)
        row.append(switch)
        return row

    def _key_button(self, label: str, key: str) -> Gtk.Button:
        button = Gtk.Button(label=label)
        button.add_css_class("side-button")
        button.connect("clicked", lambda *_: self.send_key(key))
        return button

    def _dpad_button(self, label: str, key: str) -> Gtk.Button:
        button = Gtk.Button(label=label)
        button.add_css_class("dpad-button")
        button.connect("clicked", lambda *_: self.send_key(key))
        return button

    def _bind_keys(self) -> None:
        controller = Gtk.EventControllerKey()
        controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(self, _controller, keyval, _keycode, _state) -> bool:
        focused = self.get_focus()
        if isinstance(focused, Gtk.Editable):
            return False
        mapping = {
            Gdk.KEY_Up: "Up",
            Gdk.KEY_Down: "Down",
            Gdk.KEY_Left: "Left",
            Gdk.KEY_Right: "Right",
            Gdk.KEY_Return: "Select",
            Gdk.KEY_Escape: "Back",
            Gdk.KEY_BackSpace: "Backspace",
            Gdk.KEY_Home: "Home",
            Gdk.KEY_space: "Play",
            Gdk.KEY_plus: "VolumeUp",
            Gdk.KEY_equal: "VolumeUp",
            Gdk.KEY_minus: "VolumeDown",
            Gdk.KEY_m: "VolumeMute",
        }
        key = mapping.get(keyval)
        if key is None:
            return False
        self.send_key(key)
        return True

    def _startup(self, initial_address: str | None) -> bool:
        if initial_address:
            self._run(lambda: self.backend.add_device(initial_address), "Connecting…")
            self._run(self.backend.scan, "Searching this network…")
        elif self.snapshot.devices:
            identity = self.snapshot.selected_identity or self.snapshot.devices[0].identity
            self._run(lambda: self.backend.select_device(identity), "Connecting…")
            self._run(self.backend.scan, "Searching this network…")
        else:
            self._scan()
        return False

    def _scan(self) -> None:
        def done(snapshot: RemoteSnapshot) -> None:
            self._apply(snapshot)
            self.stack.set_visible_child_name("devices")
            if snapshot.scan_message:
                self._toast(snapshot.scan_message)

        self._run(self.backend.scan, "Searching this network…", done=done)

    def _poll(self) -> bool:
        def work():
            return self.backend.poll()

        def done(snapshot: RemoteSnapshot) -> None:
            self._apply(snapshot, quiet=True)

        def failed(_exc: BaseException) -> None:
            return

        run_in_thread(work, done, failed)
        return True

    def _watch_playback(self) -> bool:
        if not self.snapshot.devices:
            return True
        watching_finish = self.snapshot.parental.youtube_home_on_finish
        watching_approval = self.snapshot.parental.child_mode
        if not watching_finish and not watching_approval:
            return True
        if not self.snapshot.youtube_watch_active and not self._any_youtube_overview():
            return True

        def work():
            return self.backend.watch_playback()

        def done(snapshot: RemoteSnapshot) -> None:
            notice = snapshot.notice
            self._apply(snapshot, quiet=True)
            if notice:
                self._toast(notice)

        run_in_thread(work, done, lambda _exc: None)
        return True

    def _any_youtube_overview(self) -> bool:
        for overview in self.snapshot.overviews:
            name = (overview.now_playing.channel_name or "").strip().lower()
            plugin = (overview.now_playing.plugin_name or "").strip().lower()
            if overview.now_playing.channel_id == "837" or name == "youtube" or plugin == "youtube":
                return True
        playing = self.snapshot.now_playing
        return playing.channel_id == "837" or (playing.channel_name or "").strip().lower() == "youtube"

    def _on_device_selected(self, dropdown: Gtk.DropDown, _pspec) -> None:
        if self._updating_devices:
            return
        index = dropdown.get_selected()
        if index >= len(self.snapshot.devices):
            return
        device = self.snapshot.devices[index]
        if device.identity == self.snapshot.selected_identity and self.snapshot.status.connected:
            return
        self._run(lambda: self.backend.select_device(device.identity), f"Switching to {device.name}…")

    def send_key(self, key: str) -> None:
        self._run(lambda: self.backend.send_key(key))

    def _send_text(self) -> None:
        text = self.text_entry.get_text()
        if not text:
            self._show_error("Type the text to send.")
            return

        def work():
            snapshot = self.backend.send_text(text)
            return snapshot

        def done(snapshot: RemoteSnapshot) -> None:
            self.text_entry.set_text("")
            self._apply(snapshot)
            self._toast("Text sent")

        self._run(work, "Sending text…", done=done)

    def _render_channels(self) -> None:
        query = self.channel_search.get_text()
        channels = self.backend.search_channels(query)
        self._fill_channel_list(self.channel_list, channels, parent_mode=False)

    def _fill_channel_list(self, listbox: Gtk.ListBox, channels: tuple[ChannelInfo, ...], parent_mode: bool) -> None:
        while True:
            row = listbox.get_row_at_index(0)
            if row is None:
                break
            listbox.remove(row)
        if not channels:
            empty = Gtk.ListBoxRow()
            empty.set_child(Gtk.Label(label="No channels to show", xalign=0))
            listbox.append(empty)
            return
        allowed = set(self.snapshot.parental.allowed_app_ids)
        unknown_ok = set(self.snapshot.parental.allow_unknown_app_ids)
        for channel in channels:
            row = Gtk.ListBoxRow()
            row.channel = channel  # type: ignore[attr-defined]
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            line.add_css_class("channel-row")
            image = Gtk.Image.new_from_icon_name("application-x-addon-symbolic")
            image.set_pixel_size(36)
            line.append(image)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text.set_hexpand(True)
            text.append(Gtk.Label(label=channel.name, xalign=0))
            subtitle = Gtk.Label(label=f"Channel {channel.app_id}", xalign=0)
            subtitle.add_css_class("dim-label")
            text.append(subtitle)
            line.append(text)
            if parent_mode:
                allow = Gtk.CheckButton(label="Allow")
                allow.set_active(channel.app_id in allowed)
                unknown = Gtk.CheckButton(label="Unknown titles")
                unknown.set_active(channel.app_id in unknown_ok)
                allow.connect("toggled", lambda *_: self._save_parent_channels())
                unknown.connect("toggled", lambda *_: self._save_parent_channels())
                row.allow_check = allow  # type: ignore[attr-defined]
                row.unknown_check = unknown  # type: ignore[attr-defined]
                line.append(allow)
                line.append(unknown)
            else:
                launch = Gtk.Button(label="Launch")
                launch.connect("clicked", lambda *_, item=channel: self._launch(item))
                line.append(launch)
            row.set_child(line)
            listbox.append(row)
            self._load_icon(channel.app_id, image)

    def _on_channel_activated(self, _list, row: Gtk.ListBoxRow) -> None:
        channel = getattr(row, "channel", None)
        if channel is not None:
            self._launch(channel)

    def _launch(self, channel: ChannelInfo) -> None:
        self._run(lambda: self.backend.launch_channel(channel.app_id), f"Launching {channel.name}…")

    def _load_icon(self, app_id: str, image: Gtk.Image) -> None:
        cached = self._icon_cache.get(app_id)
        if cached is not None:
            image.set_from_paintable(cached)
            return

        def work():
            return self.backend.channel_icon(app_id)

        def done(result) -> None:
            data, _content_type = result
            texture = _texture_from_bytes(data)
            if texture is None:
                return
            self._icon_cache[app_id] = texture
            image.set_from_paintable(texture)

        run_in_thread(work, done, lambda _exc: None)

    def _prompt_manual_address(self) -> None:
        dialog = Adw.AlertDialog.new("Add a Roku", "Enter the IP address shown in the Roku network settings.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("connect", "Connect")
        dialog.set_response_appearance("connect", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("connect")
        dialog.set_close_response("cancel")
        entry = Gtk.Entry()
        entry.set_placeholder_text("192.168.1.20")
        dialog.set_extra_child(entry)

        def on_response(_dialog, response: str) -> None:
            if response == "connect":
                self._run(lambda: self.backend.add_device(entry.get_text()), "Connecting…")

        dialog.connect("response", on_response)
        dialog.present(self)

    def _set_pin(self) -> None:
        current = self.pin_entry.get_text()
        new_pin = self.new_pin_entry.get_text() or current
        try:
            if not self.snapshot.parental.pin_set:
                snapshot = self.backend.set_parent_pin(new_pin)
            else:
                snapshot = self.backend.set_parent_pin(new_pin, current_pin=current)
        except RokuError as exc:
            self._show_error(str(exc))
            return
        self.pin_entry.set_text("")
        self.new_pin_entry.set_text("")
        self._apply(snapshot)
        self._toast("Parent PIN saved")

    def _unlock(self) -> None:
        try:
            snapshot = self.backend.unlock_parent(self.pin_entry.get_text())
        except RokuError as exc:
            self._show_error(str(exc))
            return
        self.pin_entry.set_text("")
        self._apply(snapshot)

    def _toggle_child_mode(self) -> None:
        if self._updating_parent:
            return
        if not self.snapshot.parental.parent_unlocked:
            self.child_switch.set_active(self.snapshot.parental.child_mode)
            self._show_error("Unlock parental controls with the parent PIN first.")
            return
        if self.child_switch.get_active() == self.snapshot.parental.child_mode:
            return
        try:
            self._apply(self.backend.set_child_mode(self.child_switch.get_active()))
        except RokuError as exc:
            self._show_error(str(exc))

    def _toggle_youtube_home(self) -> None:
        if self._updating_parent:
            return
        wanted = self.youtube_switch.get_active()
        if wanted == self.snapshot.parental.youtube_home_on_finish:
            return
        if not self.snapshot.parental.parent_unlocked:
            self.youtube_switch.set_active(self.snapshot.parental.youtube_home_on_finish)
            self._show_error("Unlock parental controls with the parent PIN first.")
            return
        try:
            self._apply(self.backend.set_youtube_home_on_finish(wanted))
        except RokuError as exc:
            self.youtube_switch.set_active(self.snapshot.parental.youtube_home_on_finish)
            self._show_error(str(exc))

    def _toggle_educational(self) -> None:
        if self._updating_parent:
            return
        if not self.snapshot.parental.parent_unlocked:
            self.edu_switch.set_active(self.snapshot.parental.educational_only)
            return
        if self.edu_switch.get_active() == self.snapshot.parental.educational_only:
            return
        try:
            self._apply(self.backend.set_educational_only(self.edu_switch.get_active()))
        except RokuError as exc:
            self._show_error(str(exc))

    def _save_parent_channels(self) -> None:
        if not self.snapshot.parental.parent_unlocked:
            return
        allowed: list[str] = []
        unknown: list[str] = []
        index = 0
        while True:
            row = self.parent_channel_list.get_row_at_index(index)
            if row is None:
                break
            channel = getattr(row, "channel", None)
            allow = getattr(row, "allow_check", None)
            unk = getattr(row, "unknown_check", None)
            if channel is not None and allow is not None and allow.get_active():
                allowed.append(channel.app_id)
            if channel is not None and unk is not None and unk.get_active():
                unknown.append(channel.app_id)
            index += 1
        try:
            snapshot = self.backend.set_allowed_channels(allowed)
            snapshot = self.backend.set_allow_unknown(unknown)
            self.snapshot = snapshot
        except RokuError as exc:
            self._show_error(str(exc))

    def _run(self, work, message: str | None = None, done=None) -> None:
        if message:
            self.banner.set_title(message)
            self.banner.set_revealed(True)

        def success(snapshot: RemoteSnapshot) -> None:
            if done is not None:
                done(snapshot)
            else:
                self._apply(snapshot)

        def failed(exc: BaseException) -> None:
            self._show_error(str(exc) if isinstance(exc, RokuError) else str(exc))

        run_in_thread(work, success, failed)

    def _apply(self, snapshot: RemoteSnapshot, quiet: bool = False) -> None:
        self.snapshot = snapshot
        self._refresh_devices()
        playing = snapshot.now_playing
        status = snapshot.status
        if status.connected:
            self.now_title.set_text(playing.title_label())
            bits = [
                playing.channel_name or "Unknown channel",
                playing.playback_state,
                status.name,
                status.power_mode,
            ]
            if playing.position_ms is not None and playing.duration_ms:
                bits.append(f"{_fmt_ms(playing.position_ms)} / {_fmt_ms(playing.duration_ms)}")
            if status.volume is not None:
                mute = " muted" if status.muted else ""
                bits.append(f"Volume {status.volume}{mute}")
            if snapshot.classification is not None:
                bits.append(snapshot.classification.label.replace("_", " "))
            self.now_detail.set_text(" · ".join(bit for bit in bits if bit))
            self.now_reason.set_text(playing.unknown_reason)
        else:
            self.now_title.set_text("Not connected")
            self.now_detail.set_text(snapshot.connection_state)
            self.now_reason.set_text(snapshot.last_error)
        self._render_channels()
        self._render_devices(snapshot)
        self._render_parent(snapshot)
        self._render_youtube(snapshot)
        error = snapshot.last_error
        if error:
            self.banner.set_title(error)
            self.banner.set_revealed(True)
        elif snapshot.connection_state == "reconnecting":
            self.banner.set_title("Reconnecting to the Roku…")
            self.banner.set_revealed(True)
        elif snapshot.notice and not quiet:
            self.banner.set_title(snapshot.notice)
            self.banner.set_revealed(True)
        elif not quiet:
            self.banner.set_revealed(False)
        elif self.banner.get_title() and str(self.banner.get_title()).endswith("…"):
            self.banner.set_revealed(False)

    def _refresh_devices(self) -> None:
        self._updating_devices = True
        labels = [device.label() for device in self.snapshot.devices] or ["No devices"]
        self.device_dropdown.set_model(Gtk.StringList.new(labels))
        for index, device in enumerate(self.snapshot.devices):
            if device.identity == self.snapshot.selected_identity:
                self.device_dropdown.set_selected(index)
                break
        self._updating_devices = False

    def _render_devices(self, snapshot: RemoteSnapshot) -> None:
        self.scan_status.set_text(
            snapshot.scan_message
            or "Search looks only on this computer's local network, using discovery and a direct Roku check."
        )
        self._fill_found_list(snapshot.found_devices)
        self._fill_saved_list(snapshot.overviews)

    def _fill_found_list(self, devices: tuple[FoundDeviceSummary, ...]) -> None:
        self._clear_list(self.found_list)
        if not devices:
            empty = Gtk.ListBoxRow()
            empty.set_child(Gtk.Label(label="No new Rokus waiting to be added", xalign=0))
            self.found_list.append(empty)
            return
        for device in devices:
            row = Gtk.ListBoxRow()
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            line.add_css_class("device-row")
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text.set_hexpand(True)
            text.append(Gtk.Label(label=device.label(), xalign=0))
            detail = device.model_name or "Roku"
            if device.source == "ecp-scan":
                detail += " · found by local address check"
            elif device.source == "ssdp":
                detail += " · found by network discovery"
            subtitle = Gtk.Label(label=detail, xalign=0)
            subtitle.add_css_class("dim-label")
            text.append(subtitle)
            line.append(text)
            add = Gtk.Button(label="Add")
            add.add_css_class("suggested-action")
            add.connect("clicked", lambda *_, item=device: self._add_found(item))
            line.append(add)
            row.set_child(line)
            self.found_list.append(row)

    def _fill_saved_list(self, overviews: tuple[DeviceOverview, ...]) -> None:
        known = {item.identity for item in overviews}
        self._group_ids &= known
        self._clear_list(self.saved_list)
        if not overviews:
            empty = Gtk.ListBoxRow()
            empty.set_child(Gtk.Label(label="No saved TVs yet", xalign=0))
            self.saved_list.append(empty)
            return
        self._updating_group = True
        for overview in overviews:
            row = Gtk.ListBoxRow()
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            line.add_css_class("device-row")
            check = Gtk.CheckButton()
            check.set_active(overview.identity in self._group_ids)
            check.set_tooltip_text("Include this TV in group commands")
            check.connect("toggled", lambda button, item=overview: self._toggle_group(item.identity, button.get_active()))
            line.append(check)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text.set_hexpand(True)
            title = overview.label()
            if overview.selected:
                title += " · controlling"
            text.append(Gtk.Label(label=title, xalign=0))
            playing = overview.now_playing
            if overview.connected:
                detail = f"{playing.channel_name or 'Unknown channel'} · {playing.title_label()} · {playing.playback_state}"
            else:
                detail = overview.last_error or "Not reachable"
            subtitle = Gtk.Label(label=detail, xalign=0)
            subtitle.add_css_class("dim-label")
            subtitle.set_wrap(True)
            text.append(subtitle)
            if overview.last_block_reason:
                blocked = Gtk.Label(label=overview.last_block_reason, xalign=0)
                blocked.add_css_class("dim-label")
                blocked.set_wrap(True)
                text.append(blocked)
            line.append(text)
            control = Gtk.Button(label="Control")
            control.connect("clicked", lambda *_, item=overview: self._control_device(item.identity))
            line.append(control)
            forget = Gtk.Button(label="Forget")
            forget.connect("clicked", lambda *_, item=overview: self._forget_device(item.identity))
            line.append(forget)
            row.set_child(line)
            self.saved_list.append(row)
        self._updating_group = False

    def _clear_list(self, listbox: Gtk.ListBox) -> None:
        while True:
            row = listbox.get_row_at_index(0)
            if row is None:
                break
            listbox.remove(row)

    def _add_found(self, device: FoundDeviceSummary) -> None:
        self._run(lambda: self.backend.add_found_device(device.address), f"Adding {device.name}…")

    def _control_device(self, identity: str) -> None:
        self.stack.set_visible_child_name("remote")
        self._run(lambda: self.backend.select_device(identity), "Switching TVs…")

    def _forget_device(self, identity: str) -> None:
        self._group_ids.discard(identity)
        self._run(lambda: self.backend.forget_device(identity), "Removing TV…")

    def _toggle_group(self, identity: str, active: bool) -> None:
        if self._updating_group:
            return
        if active:
            self._group_ids.add(identity)
        else:
            self._group_ids.discard(identity)

    def _group_key(self, key: str) -> None:
        identities = list(self._group_ids)
        if not identities:
            self._show_error("Check at least one TV for group control.")
            return
        self._run(lambda: self.backend.send_key_to_devices(identities, key), "Sending to selected TVs…")

    def _group_power(self) -> None:
        identities = list(self._group_ids)
        if not identities:
            self._show_error("Check at least one TV for group control.")
            return
        self._run(lambda: self.backend.power_toggle_devices(identities), "Sending power…")

    def _render_parent(self, snapshot: RemoteSnapshot) -> None:
        parental = snapshot.parental
        state = "unlocked" if parental.parent_unlocked else "locked"
        mode = "on" if parental.child_mode else "off"
        pin = "set" if parental.pin_set else "not set"
        self.parent_status.set_text(f"PIN {pin}. Controls {state}. Child mode {mode}.")
        self._updating_parent = True
        self.child_switch.set_active(parental.child_mode)
        self.edu_switch.set_active(parental.educational_only)
        self.youtube_switch.set_active(parental.youtube_home_on_finish)
        self._updating_parent = False

    def _render_youtube(self, snapshot: RemoteSnapshot) -> None:
        youtube = snapshot.youtube
        selected = next((item for item in youtube.tvs if item.identity == snapshot.selected_identity), None)
        bits = []
        if youtube.lounge_available:
            bits.append("TV pairing library is available")
        else:
            bits.append("TV pairing needs pyytlounge; the rest of the remote still works")
        if youtube.google_signed_in:
            bits.append("Google account signed in")
        elif youtube.google_client_configured:
            bits.append("Google client saved; sign-in is still needed")
        else:
            bits.append("Google client file is not saved yet")
        if selected is not None:
            if selected.connected:
                bits.append(f"{selected.name or 'This TV'} is paired")
            elif selected.paired:
                bits.append(f"{selected.name or 'This TV'} is paired but not connected")
            else:
                bits.append(f"{selected.name or 'This TV'} is not paired")
            if selected.last_error:
                bits.append(selected.last_error)
        self.youtube_status.set_text(". ".join(bits) + ".")
        if selected is None:
            self.youtube_now.set_text("Select a saved TV to pair YouTube.")
        elif selected.title:
            self.youtube_now.set_text(f"Now playing: {selected.title}")
        elif selected.video_id:
            self.youtube_now.set_text("YouTube reported a video, but the title is not available yet.")
        elif selected.connected:
            self.youtube_now.set_text("YouTube is connected. No video is reported right now.")
        else:
            self.youtube_now.set_text("Pair this TV to see the current YouTube video.")
        self._updating_youtube = True
        self.youtube_autoplay.set_active(snapshot.parental.youtube_disable_autoplay)
        self.youtube_approved_only.set_active(snapshot.parental.youtube_approved_only)
        self._updating_youtube = False
        self._fill_approved_list(snapshot)
        self._fill_youtube_list(self._youtube_videos, snapshot)

    def _fill_youtube_list(self, items: tuple[YoutubeVideoInfo, ...], snapshot: RemoteSnapshot) -> None:
        self._clear_list(self.youtube_list)
        if not items:
            empty = Gtk.ListBoxRow()
            empty.set_child(Gtk.Label(label="Browse playlists, subscriptions, or liked videos after Google sign-in.", xalign=0))
            self.youtube_list.append(empty)
            return
        approved = set(snapshot.parental.approved_video_ids)
        for item in items:
            row = Gtk.ListBoxRow()
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text.set_hexpand(True)
            text.append(Gtk.Label(label=item.title, xalign=0))
            detail = item.channel_title or item.kind
            subtitle = Gtk.Label(label=detail, xalign=0)
            subtitle.add_css_class("dim-label")
            text.append(subtitle)
            line.append(text)
            if item.kind == "playlist":
                open_button = Gtk.Button(label="Open")
                open_button.connect("clicked", lambda *_, playlist=item: self._open_playlist(playlist.video_id))
                line.append(open_button)
            elif item.kind == "video":
                parent = snapshot.parental.parent_unlocked or not snapshot.parental.pin_set
                if item.video_id in approved:
                    line.append(Gtk.Label(label="Approved"))
                if parent:
                    approve = Gtk.Button(label="Approve")
                    approve.connect("clicked", lambda *_, video=item: self._approve_video(video.video_id))
                    line.append(approve)
                    if item.video_id in approved:
                        remove = Gtk.Button(label="Remove")
                        remove.connect("clicked", lambda *_, video=item: self._remove_video(video.video_id))
                        line.append(remove)
                if parent or item.video_id in approved or not snapshot.parental.child_mode:
                    play = Gtk.Button(label="Play on TV")
                    play.connect("clicked", lambda *_, video=item: self._play_youtube_video(video.video_id))
                    line.append(play)
            row.set_child(line)
            self.youtube_list.append(row)

    def _pair_youtube(self) -> None:
        identity = self.snapshot.selected_identity
        code = self.youtube_code.get_text()
        if not identity:
            self._show_error("Select a saved TV first.")
            return
        self._run(lambda: self.backend.pair_youtube_tv(identity, code), "Pairing YouTube…")

    def _disconnect_youtube(self) -> None:
        identity = self.snapshot.selected_identity
        if not identity:
            self._show_error("Select a saved TV first.")
            return
        self._run(lambda: self.backend.disconnect_youtube_tv(identity), "Disconnecting YouTube…")

    def _youtube_control(self, method: str) -> None:
        identity = self.snapshot.selected_identity or None
        self._run(lambda: getattr(self.backend, method)(identity))

    def _toggle_youtube_autoplay(self) -> None:
        if self._updating_youtube:
            return
        wanted = self.youtube_autoplay.get_active()
        if wanted == self.snapshot.parental.youtube_disable_autoplay:
            return
        try:
            self._apply(self.backend.set_youtube_disable_autoplay(wanted))
        except RokuError as exc:
            self.youtube_autoplay.set_active(self.snapshot.parental.youtube_disable_autoplay)
            self._show_error(str(exc))

    def _toggle_youtube_approved_only(self) -> None:
        if self._updating_youtube:
            return
        wanted = self.youtube_approved_only.get_active()
        if wanted == self.snapshot.parental.youtube_approved_only:
            return
        try:
            self._apply(self.backend.set_youtube_approved_only(wanted))
        except RokuError as exc:
            self.youtube_approved_only.set_active(self.snapshot.parental.youtube_approved_only)
            self._show_error(str(exc))

    def _save_google_client(self) -> None:
        path = self.google_client_path.get_text().strip()
        if not path:
            self._show_error("Enter the path to the Google desktop OAuth client JSON.")
            return
        self._run(lambda: self.backend.install_google_client(path), "Saving Google client…")

    def _start_google_sign_in(self) -> None:
        def work():
            url = self.backend.start_google_sign_in()
            return url, self.backend.snapshot()

        def done(result) -> None:
            url, snapshot = result
            self._apply(snapshot)
            try:
                Gio.AppInfo.launch_default_for_uri(url, None)
            except Exception:
                self._show_error("Open the Google sign-in page in a browser, then return here.")
            self._toast("Finish Google sign-in in the browser")

        self._run(work, "Starting Google sign-in…", done=done)

    def _poll_google_sign_in(self) -> bool:
        if not self.snapshot.youtube.sign_in_url:
            return True

        def work():
            return self.backend.finish_google_sign_in()

        def done(snapshot: RemoteSnapshot) -> None:
            signed_in = snapshot.youtube.google_signed_in
            self._apply(snapshot, quiet=True)
            if signed_in:
                self._toast("Google sign-in complete")

        def failed(_exc: BaseException) -> None:
            return

        run_in_thread(work, done, failed)
        return True

    def _browse_youtube(self, loader) -> None:
        def work():
            items = loader()
            return items, self.backend.snapshot()

        def done(result) -> None:
            items, snapshot = result
            self._youtube_videos = items
            self._apply(snapshot)

        self._run(work, "Loading YouTube…", done=done)

    def _open_playlist(self, playlist_id: str) -> None:
        self._browse_youtube(lambda: self.backend.youtube_playlist_videos(playlist_id))

    def _fill_approved_list(self, snapshot: RemoteSnapshot) -> None:
        self._clear_list(self.approved_list)
        try:
            items = self.backend.approved_youtube_videos()
        except RokuError:
            items = ()
        if not items:
            empty = Gtk.ListBoxRow()
            empty.set_child(Gtk.Label(label="No approved videos yet", xalign=0))
            self.approved_list.append(empty)
            return
        parent = snapshot.parental.parent_unlocked or not snapshot.parental.pin_set
        for item in items:
            row = Gtk.ListBoxRow()
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text.set_hexpand(True)
            text.append(Gtk.Label(label=item.title, xalign=0))
            subtitle = Gtk.Label(label=item.channel_title or item.video_id, xalign=0)
            subtitle.add_css_class("dim-label")
            text.append(subtitle)
            line.append(text)
            play = Gtk.Button(label="Play")
            play.add_css_class("suggested-action")
            play.connect("clicked", lambda *_, video=item: self._play_youtube_video(video.video_id))
            line.append(play)
            if parent:
                remove = Gtk.Button(label="Remove")
                remove.connect("clicked", lambda *_, video=item: self._remove_video(video.video_id))
                line.append(remove)
            row.set_child(line)
            self.approved_list.append(row)

    def _approve_video(self, video_id: str) -> None:
        self._run(lambda: self.backend.approve_youtube_video(video_id), "Saving approval…")

    def _approve_current_video(self) -> None:
        identity = self.snapshot.selected_identity or None
        self._run(lambda: self.backend.approve_current_youtube_video(identity), "Approving current video…")

    def _remove_current_video(self) -> None:
        selected = next((item for item in self.snapshot.youtube.tvs if item.identity == self.snapshot.selected_identity), None)
        if selected is None or not selected.video_id:
            self._show_error("No YouTube video is identified on this TV yet.")
            return
        self._remove_video(selected.video_id)

    def _remove_video(self, video_id: str) -> None:
        self._run(lambda: self.backend.unapprove_youtube_video(video_id), "Removing approval…")

    def _play_youtube_video(self, video_id: str) -> None:
        identity = self.snapshot.selected_identity or None
        self._run(lambda: self.backend.play_youtube_video(video_id, identity), "Starting video…")
        if parental.parent_unlocked:
            self._fill_channel_list(
                self.parent_channel_list,
                self.backend.installed_channels(),
                parent_mode=True,
            )

    def _show_error(self, message: str) -> None:
        self.banner.set_title(message)
        self.banner.set_revealed(True)
        if len(message) <= 72:
            self._toast(message)

    def _toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(3)
        self.toast_overlay.add_toast(toast)


def _fmt_ms(value: int) -> str:
    seconds = max(0, value // 1000)
    return f"{seconds // 60}:{seconds % 60:02d}"


def _texture_from_bytes(data: bytes) -> Gdk.Texture | None:
    try:
        loader = GdkPixbuf.PixbufLoader()
        loader.write(data)
        loader.close()
        pixbuf = loader.get_pixbuf()
        if pixbuf is None:
            return None
        return Gdk.Texture.new_for_pixbuf(pixbuf)
    except GLib.Error:
        return None
