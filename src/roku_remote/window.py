"""Main remote window."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, GdkPixbuf, GLib, Gtk, Pango  # noqa: E402

from roku_remote.discovery import discover, probe
from roku_remote.ecp import Channel, DeviceInfo, RokuClient, filter_channels, parse_address
from roku_remote.errors import RokuError
from roku_remote.store import DeviceStore, SavedDevice
from roku_remote.worker import run_in_thread

CSS_PATH = Path(__file__).with_name("style.css")


class RemoteWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, initial_address: str | None = None) -> None:
        super().__init__(application=app, title="Roku Remote")
        self.set_default_size(960, 740)
        self.store = DeviceStore()
        self.client: RokuClient | None = None
        self.info: DeviceInfo | None = None
        self.channels: list[Channel] = []
        self._busy = 0
        self._scan_generation = 0
        self._icon_cache: dict[str, Gdk.Texture] = {}
        self._load_css()
        self._build_ui()
        self._bind_keys()
        GLib.idle_add(self._startup, initial_address)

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
        self.device_dropdown.set_tooltip_text("Choose a Roku")
        self.device_dropdown.connect("notify::selected", self._on_device_selected)
        header.pack_start(self.device_dropdown)

        scan_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        scan_button.set_tooltip_text("Scan the local network")
        scan_button.connect("clicked", lambda *_: self.scan())
        header.pack_start(scan_button)

        add_button = Gtk.Button.new_from_icon_name("list-add-symbolic")
        add_button.set_tooltip_text("Add a Roku by IP address")
        add_button.connect("clicked", lambda *_: self._prompt_manual_address())
        header.pack_end(add_button)

        forget_button = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        forget_button.set_tooltip_text("Forget the selected Roku")
        forget_button.connect("clicked", lambda *_: self._forget_current())
        header.pack_end(forget_button)

        toolbar.add_top_bar(header)

        self.banner = Adw.Banner()
        self.banner.set_revealed(False)
        toolbar.add_top_bar(self.banner)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.add_named(self._build_empty_page(), "empty")
        self.stack.add_named(self._build_remote_page(), "remote")
        toolbar.set_content(self.stack)

        self.toast_overlay.set_child(toolbar)
        self.set_content(self.toast_overlay)
        self._refresh_device_dropdown()

    def _build_empty_page(self) -> Gtk.Widget:
        page = Adw.StatusPage()
        page.set_icon_name("video-display-symbolic")
        page.set_title("No Roku connected")
        page.set_description(
            "Scan the local network or add a Roku by IP address. "
            "The TV and this computer need to be on the same network."
        )
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_halign(Gtk.Align.CENTER)
        scan = Gtk.Button(label="Scan for Rokus")
        scan.add_css_class("suggested-action")
        scan.add_css_class("pill")
        scan.connect("clicked", lambda *_: self.scan())
        add = Gtk.Button(label="Add by IP")
        add.add_css_class("pill")
        add.connect("clicked", lambda *_: self._prompt_manual_address())
        box.append(scan)
        box.append(add)
        page.set_child(box)
        return page

    def _build_remote_page(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.add_css_class("remote-shell")

        self.device_heading = Gtk.Label(xalign=0)
        self.device_heading.add_css_class("title-2")
        self.device_detail = Gtk.Label(xalign=0)
        self.device_detail.add_css_class("device-subtitle")
        heading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        heading_box.append(self.device_heading)
        heading_box.append(self.device_detail)
        heading_box.set_margin_bottom(12)
        outer.append(heading_box)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_wide_handle(True)
        paned.set_shrink_start_child(False)
        paned.set_shrink_end_child(False)
        paned.set_start_child(self._build_remote_controls())
        paned.set_end_child(self._build_channel_pane())
        paned.set_position(420)
        outer.append(paned)
        return outer

    def _build_remote_controls(self) -> Gtk.Widget:
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        column.add_css_class("remote-column")
        column.set_margin_end(12)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top.set_halign(Gtk.Align.CENTER)
        top.append(self._key_button("Home", "Home", "go-home-symbolic"))
        top.append(self._key_button("Back", "Back", "go-previous-symbolic"))
        top.append(self._key_button("Options", "Info", "view-more-symbolic"))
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
        playback.append(self._key_button("Replay", "InstantReplay", "media-skip-backward-symbolic"))
        playback.append(self._key_button("Rewind", "Rev", "media-seek-backward-symbolic"))
        playback.append(self._key_button("Play", "Play", "media-playback-start-symbolic"))
        playback.append(self._key_button("Forward", "Fwd", "media-seek-forward-symbolic"))
        column.append(playback)

        volume = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        volume.set_halign(Gtk.Align.CENTER)
        volume.append(self._key_button("Vol −", "VolumeDown", "audio-volume-low-symbolic"))
        volume.append(self._key_button("Mute", "VolumeMute", "audio-volume-muted-symbolic"))
        volume.append(self._key_button("Vol +", "VolumeUp", "audio-volume-high-symbolic"))
        self.power_button = self._action_button("Power", "system-shutdown-symbolic", self._toggle_power)
        volume.append(self.power_button)
        column.append(volume)

        extras = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        extras.set_halign(Gtk.Align.CENTER)
        extras.append(self._key_button("Backspace", "Backspace"))
        extras.append(self._key_button("Enter", "Enter"))
        self.find_remote_button = self._key_button("Find remote", "FindRemote")
        extras.append(self.find_remote_button)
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

        hint = Gtk.Label(
            label="Arrows, Enter, Esc, Space, +/−, M",
            xalign=0,
        )
        hint.add_css_class("dim-label")
        hint.set_wrap(True)
        hint.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        column.append(hint)
        return column

    def _build_channel_pane(self) -> Gtk.Widget:
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        pane.set_margin_start(8)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="Channels", xalign=0)
        title.add_css_class("title-3")
        title.set_hexpand(True)
        refresh = Gtk.Button(label="Refresh")
        refresh.connect("clicked", lambda *_: self.refresh_channels())
        header.append(title)
        header.append(refresh)
        pane.append(header)

        self.channel_search = Gtk.SearchEntry()
        self.channel_search.set_placeholder_text("Search installed channels")
        self.channel_search.connect("search-changed", lambda *_: self._render_channels())
        pane.append(self.channel_search)

        self.active_label = Gtk.Label(label="On screen: —", xalign=0)
        self.active_label.add_css_class("dim-label")
        pane.append(self.active_label)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.channel_list = Gtk.ListBox()
        self.channel_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.channel_list.add_css_class("boxed-list")
        self.channel_list.connect("row-activated", self._on_channel_activated)
        scrolled.set_child(self.channel_list)
        pane.append(scrolled)
        return pane

    def _key_button(self, label: str, key: str, icon: str | None = None) -> Gtk.Button:
        button = Gtk.Button()
        if icon:
            content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            content.append(Gtk.Image.new_from_icon_name(icon))
            content.append(Gtk.Label(label=label))
            button.set_child(content)
        else:
            button.set_label(label)
        button.add_css_class("side-button")
        button.connect("clicked", lambda *_: self.send_key(key))
        return button

    def _dpad_button(self, label: str, key: str) -> Gtk.Button:
        button = Gtk.Button(label=label)
        button.add_css_class("dpad-button")
        button.connect("clicked", lambda *_: self.send_key(key))
        return button

    def _action_button(self, label: str, icon: str, callback) -> Gtk.Button:
        button = Gtk.Button()
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        content.append(Gtk.Image.new_from_icon_name(icon))
        content.append(Gtk.Label(label=label))
        button.set_child(content)
        button.add_css_class("side-button")
        button.connect("clicked", lambda *_: callback())
        return button

    def _bind_keys(self) -> None:
        controller = Gtk.EventControllerKey()
        controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(self, _controller, keyval, _keycode, _state) -> bool:
        if self.client is None:
            return False
        focused = self.get_focus()
        if isinstance(focused, Gtk.Editable):
            return False
        mapping = {
            Gdk.KEY_Up: "Up",
            Gdk.KEY_Down: "Down",
            Gdk.KEY_Left: "Left",
            Gdk.KEY_Right: "Right",
            Gdk.KEY_Return: "Select",
            Gdk.KEY_KP_Enter: "Select",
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
            self.connect_to_address(initial_address)
        elif self.store.last_device() is not None:
            last = self.store.last_device()
            assert last is not None
            self.connect_to_address(last.address, quiet=True)
            self.scan(select_first=False)
        else:
            self.scan()
        return False

    def _refresh_device_dropdown(self) -> None:
        labels = [device.label() for device in self.store.devices] or ["No devices"]
        model = Gtk.StringList.new(labels)
        self.device_dropdown.set_model(model)
        current = self.store.last_device()
        if current is not None:
            for index, device in enumerate(self.store.devices):
                if device.identity == current.identity:
                    self.device_dropdown.set_selected(index)
                    break

    def _on_device_selected(self, dropdown: Gtk.DropDown, _pspec) -> None:
        index = dropdown.get_selected()
        if index == Gtk.INVALID_LIST_POSITION or index >= len(self.store.devices):
            return
        device = self.store.devices[index]
        if self.client and self.info and self.info.identity == device.identity:
            return
        if self.client and self.client.host == device.host and self.client.port == device.port:
            return
        self.connect_to_address(device.address)

    def scan(self, select_first: bool = True) -> None:
        self._scan_generation += 1
        generation = self._scan_generation
        self._set_busy(True, "Scanning the local network…")

        def work():
            return discover(timeout=2.8)

        def done(found) -> None:
            if generation != self._scan_generation:
                return
            self._set_busy(False)
            if not found:
                if self.client is None:
                    self._show_error(
                        "No Roku devices responded. Confirm the TV is on, both devices share a network, "
                        "and this computer allows local multicast. You can also add the Roku by IP address."
                    )
                else:
                    self._toast("No additional Rokus found")
                return
            self._resolve_discovered(found, select_first=select_first and self.client is None)

        def failed(exc: BaseException) -> None:
            if generation != self._scan_generation:
                return
            self._set_busy(False)
            self._show_error(f"Network scan failed: {exc}")

        run_in_thread(work, done, failed)

    def _resolve_discovered(self, found, select_first: bool) -> None:
        remaining = {"count": len(found)}

        def one_done(info: DeviceInfo | None, fallback_host: str, fallback_port: int, serial: str) -> None:
            remaining["count"] -= 1
            if info is not None:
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
            else:
                self.store.remember(
                    SavedDevice(host=fallback_host, port=fallback_port, serial=serial, name=fallback_host),
                    select=False,
                )
            if remaining["count"] == 0:
                self._refresh_device_dropdown()
                if select_first and self.store.devices:
                    target = self.store.last_device() or self.store.devices[0]
                    self.connect_to_address(target.address)

        for item in found:
            def work(device=item):
                client = RokuClient(device.host, device.port)
                return client.query_device_info()

            def success(info, device=item):
                one_done(info, device.host, device.port, device.serial)

            def failure(_exc, device=item):
                one_done(None, device.host, device.port, device.serial)

            run_in_thread(work, success, failure)

    def connect_to_address(self, address: str, quiet: bool = False) -> None:
        try:
            host, port = parse_address(address)
        except RokuError as exc:
            self._show_error(str(exc))
            return
        self._set_busy(True, f"Connecting to {host}:{port}…")

        def work():
            client = probe(f"{host}:{port}")
            info = client.query_device_info()
            try:
                apps = client.query_apps()
                apps_error = None
            except RokuError as exc:
                apps = []
                apps_error = exc
            try:
                active = client.query_active_app()
            except RokuError:
                active = None
            return client, info, apps, apps_error, active

        def done(result) -> None:
            client, info, apps, apps_error, active = result
            self._set_busy(False)
            self.client = client
            self.info = info
            self.channels = apps
            self.store.remember(
                SavedDevice(
                    host=info.host,
                    port=info.port,
                    name=info.name,
                    serial=info.serial_number,
                    model_name=info.model_name,
                )
            )
            self._refresh_device_dropdown()
            self._show_connected(info, active)
            self._render_channels()
            if apps_error is not None:
                self._show_error(str(apps_error))
            elif not quiet:
                self._toast(f"Connected to {info.name}")

        def failed(exc: BaseException) -> None:
            self._set_busy(False)
            self._show_error(str(exc) if isinstance(exc, RokuError) else f"Could not connect: {exc}")
            if self.client is None:
                self.stack.set_visible_child_name("empty")

        run_in_thread(work, done, failed)

    def _show_connected(self, info: DeviceInfo, active) -> None:
        self.stack.set_visible_child_name("remote")
        self.device_heading.set_text(info.name)
        bits = [info.model_name or "Roku", info.address]
        if info.power_mode:
            bits.append(info.power_mode)
        self.device_detail.set_text(" · ".join(bit for bit in bits if bit))
        if active is not None:
            self.active_label.set_text(f"On screen: {active.name}")
        self.power_button.set_sensitive(info.supports_tv_power_control or info.is_tv)
        self.find_remote_button.set_visible(info.supports_find_remote)
        self.banner.set_revealed(False)

    def refresh_channels(self) -> None:
        if self.client is None:
            return
        client = self.client
        self._set_busy(True, "Loading channels…")

        def work():
            apps = client.query_apps()
            active = client.query_active_app()
            return apps, active

        def done(result) -> None:
            apps, active = result
            self._set_busy(False)
            self.channels = apps
            self.active_label.set_text(f"On screen: {active.name}")
            self._render_channels()

        def failed(exc: BaseException) -> None:
            self._set_busy(False)
            self._show_error(str(exc) if isinstance(exc, RokuError) else str(exc))

        run_in_thread(work, done, failed)

    def _render_channels(self) -> None:
        while True:
            row = self.channel_list.get_row_at_index(0)
            if row is None:
                break
            self.channel_list.remove(row)
        shown = 0
        for channel in filter_channels(self.channels, self.channel_search.get_text()):
            self.channel_list.append(self._channel_row(channel))
            shown += 1
        if shown == 0:
            empty = Gtk.ListBoxRow()
            empty.set_activatable(False)
            label = Gtk.Label(label="No channels to show", xalign=0)
            label.set_margin_top(10)
            label.set_margin_bottom(10)
            label.set_margin_start(10)
            empty.set_child(label)
            self.channel_list.append(empty)

    def _channel_row(self, channel: Channel) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.channel = channel  # type: ignore[attr-defined]
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.add_css_class("channel-row")
        image = Gtk.Image.new_from_icon_name("application-x-addon-symbolic")
        image.set_pixel_size(36)
        box.append(image)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        name = Gtk.Label(label=channel.name, xalign=0)
        subtitle = Gtk.Label(label=f"Channel {channel.app_id}", xalign=0)
        subtitle.add_css_class("dim-label")
        text.append(name)
        text.append(subtitle)
        box.append(text)
        launch = Gtk.Button(label="Launch")
        launch.connect("clicked", lambda *_: self.launch_channel(channel))
        box.append(launch)
        row.set_child(box)
        self._load_channel_icon(channel.app_id, image)
        return row

    def _load_channel_icon(self, app_id: str, image: Gtk.Image) -> None:
        cached = self._icon_cache.get(app_id)
        if cached is not None:
            image.set_from_paintable(cached)
            return
        if self.client is None:
            return
        client = self.client

        def work():
            return client.query_icon(app_id)

        def done(result) -> None:
            data, _content_type = result
            texture = _texture_from_bytes(data)
            if texture is None:
                return
            self._icon_cache[app_id] = texture
            image.set_from_paintable(texture)

        def failed(_exc: BaseException) -> None:
            return

        run_in_thread(work, done, failed)

    def _on_channel_activated(self, _list, row: Gtk.ListBoxRow) -> None:
        channel = getattr(row, "channel", None)
        if channel is not None:
            self.launch_channel(channel)

    def launch_channel(self, channel: Channel) -> None:
        if self.client is None:
            return
        client = self.client
        self._set_busy(True, f"Launching {channel.name}…")

        def work():
            client.launch(channel.app_id)
            return client.query_active_app()

        def done(active) -> None:
            self._set_busy(False)
            self.active_label.set_text(f"On screen: {active.name}")
            self._toast(f"Launched {channel.name}")

        def failed(exc: BaseException) -> None:
            self._set_busy(False)
            self._show_error(str(exc) if isinstance(exc, RokuError) else str(exc))

        run_in_thread(work, done, failed)

    def send_key(self, key: str) -> None:
        if self.client is None:
            self._show_error("Connect to a Roku first.")
            return
        client = self.client

        def work():
            client.keypress(key)
            return key

        def done(_key) -> None:
            self.banner.set_revealed(False)

        def failed(exc: BaseException) -> None:
            self._show_error(str(exc) if isinstance(exc, RokuError) else str(exc))

        run_in_thread(work, done, failed)

    def _send_text(self) -> None:
        if self.client is None:
            self._show_error("Connect to a Roku first.")
            return
        text = self.text_entry.get_text()
        if not text:
            self._show_error("Type the text to send.")
            return
        client = self.client
        self._set_busy(True, "Sending text…")

        def work():
            client.send_text(text)
            return text

        def done(sent: str) -> None:
            self._set_busy(False)
            self.text_entry.set_text("")
            self._toast(f"Sent {len(sent)} character{'s' if len(sent) != 1 else ''}")

        def failed(exc: BaseException) -> None:
            self._set_busy(False)
            self._show_error(str(exc) if isinstance(exc, RokuError) else str(exc))

        run_in_thread(work, done, failed)

    def _toggle_power(self) -> None:
        if self.client is None:
            self._show_error("Connect to a Roku first.")
            return
        client = self.client
        info = self.info
        self._set_busy(True, "Sending power command…")

        def work():
            client.power_toggle(info)
            return client.query_device_info()

        def done(updated: DeviceInfo) -> None:
            self._set_busy(False)
            self.info = updated
            self._show_connected(updated, None)
            self._toast("Power command sent")

        def failed(exc: BaseException) -> None:
            self._set_busy(False)
            self._show_error(str(exc) if isinstance(exc, RokuError) else str(exc))

        run_in_thread(work, done, failed)

    def _prompt_manual_address(self) -> None:
        dialog = Adw.AlertDialog.new("Add a Roku", "Enter the IP address shown in the Roku network settings.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("connect", "Connect")
        dialog.set_response_appearance("connect", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("connect")
        dialog.set_close_response("cancel")
        entry = Gtk.Entry()
        entry.set_placeholder_text("192.168.1.20")
        entry.set_activates_default(True)
        dialog.set_extra_child(entry)

        def on_response(_dialog, response: str) -> None:
            if response == "connect":
                self.connect_to_address(entry.get_text())

        dialog.connect("response", on_response)
        dialog.present(self)
        entry.grab_focus()

    def _forget_current(self) -> None:
        current = self.store.last_device()
        if current is None:
            self._toast("No saved Roku to forget")
            return
        self.store.forget(current.identity)
        self.client = None
        self.info = None
        self.channels = []
        self._refresh_device_dropdown()
        remaining = self.store.last_device()
        if remaining is None:
            self.stack.set_visible_child_name("empty")
            self._toast("Forgot saved Roku")
        else:
            self.connect_to_address(remaining.address)

    def _set_busy(self, busy: bool, message: str | None = None) -> None:
        if busy:
            self._busy += 1
            if message:
                self.banner.set_title(message)
                self.banner.set_revealed(True)
        else:
            self._busy = max(0, self._busy - 1)
            if self._busy == 0 and self.banner.get_title() and not self.banner.get_title().startswith("Could") and "rejected" not in (self.banner.get_title() or ""):
                # Keep error banners visible; clear progress banners.
                title = self.banner.get_title() or ""
                if title.endswith("…"):
                    self.banner.set_revealed(False)

    def _show_error(self, message: str) -> None:
        self.banner.set_title(message)
        self.banner.set_revealed(True)
        if len(message) <= 72:
            self._toast(message)

    def _toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(4)
        self.toast_overlay.add_toast(toast)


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
