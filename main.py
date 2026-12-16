import ast
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from artwork import Artwork, ArtworkLoader, image_url
from audio_levels import AudioLevels, ClipRouting
from catalog_grid import CatalogGrid, Tile, install_grid_style
from clip_editor import ClipEditor, recorded_clips
from clip_panel import ClipPanel
from favorites import TYPE_LABELS, FavoriteMenu, Favorites
from local_soundboard import MAX_RECEIVER_GAIN, LocalPlayer, LocalSoundboards
from voice_settings import VoiceSettings
from voicemod import DEFAULT_ENDPOINT, VoicemodClient, parse_endpoint


TOGGLES = {
    "toggleVoiceChanger": ("Voice changer", "getVoiceChangerStatus"),
    "toggleHearMyVoice": ("Hear myself", "getHearMyselfStatus"),
    "toggleBackground": ("Background effects", "getBackgroundEffectStatus"),
}
TOGGLE_EVENTS = {
    "voiceChangerEnabledEvent": ("toggleVoiceChanger", True),
    "voiceChangerDisabledEvent": ("toggleVoiceChanger", False),
    "hearMySelfEnabledEvent": ("toggleHearMyVoice", True),
    "hearMySelfDisabledEvent": ("toggleHearMyVoice", False),
}
CLIPS_BOARD_ID = "local:clip-library"


def records(items):
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield {key.lower(): value for key, value in item.items()}


def legacy_api_key():
    path = Path(__file__).with_name("Secret.env")
    try:
        statements = ast.parse(path.read_bytes()).body
    except (OSError, SyntaxError, ValueError):
        return ""
    for statement in reversed(statements):
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "API_KEY"
            for target in statement.targets
        ):
            value = statement.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value.strip()
            break
    return ""


def write_private_setting(path, value, flags=Gio.FileCreateFlags.NONE):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = Gio.File.new_for_path(str(path))
    data = (value + "\n").encode("utf-8")
    file.replace_contents(data, None, False, flags | Gio.FileCreateFlags.PRIVATE, None)


class VoiceControlWindow(Adw.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="VoiceControl")
        self.set_default_size(900, 730)
        self.client = VoicemodClient(self.connection_changed, self.handle_event)
        config_dir = Path(GLib.get_user_config_dir()) / "voicecontrol"
        self.endpoint_file = config_dir / "websocket-url"
        self.api_key_file = config_dir / "api-key"
        self.saved_endpoint = self.load_endpoint()
        self.saved_api_key = ""
        self.artwork_loader = ArtworkLoader(self.client)
        self.favorites = Favorites()
        self.favorite_menu = FavoriteMenu(self.toggle_favorite)
        self.local_soundboards = LocalSoundboards()
        self.clip_routing = ClipRouting()
        self.local_player = LocalPlayer(self.show_toast, self.clip_routing)
        self.local_clip_paths = {}
        self.recording_paths = []
        self.clip_monitor = None
        self.clip_folder = None
        self.clip_refresh_timer = None
        self.clip_editor = None
        self.remote_boards = []
        self.remote_clip_started = False
        self.last_clip_local = False
        self.audio_picker = None
        self.voice_tiles = {}
        self.sound_tiles = {}
        self.board_tiles = {}
        self.board_sound_tiles = []
        self.current_voice = None
        self.switches = {}
        self.toggle_timers = {}
        self.sound_timer = None
        self.grouped_sounds = False
        self.soundboards = []
        self.selected_board_id = None
        self.displayed_board_id = None

        self.toasts = Adw.ToastOverlay()
        layout = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        layout.append(header)
        self.audio_levels = AudioLevels(self.clip_routing, self.show_toast)
        settings_button = Gtk.Button(icon_name="emblem-system-symbolic", tooltip_text="Settings")
        settings_button.connect("clicked", lambda _button: self.settings.present(self))
        header.pack_end(settings_button)
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
            margin_top=14,
            margin_bottom=14,
            margin_start=18,
            margin_end=18,
        )
        layout.append(content)
        self.toasts.set_child(layout)
        self.set_content(self.toasts)
        self.connect("close-request", self.on_close)

        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.status.add_css_class("dim-label")
        content.append(self.status)
        content.append(self.build_connection_settings())
        content.append(self.build_toggles())

        self.pages = Gtk.Stack(vexpand=True)
        header.set_title_widget(Gtk.StackSwitcher(stack=self.pages))
        self.pages.connect("notify::visible-child", self.dismiss_menus)
        content.append(self.pages)
        self.pages.add_titled(self.build_soundboard(), "soundboard", "Soundboard")
        self.pages.add_titled(self.build_voices(), "voices", "Voices")
        self.pages.add_titled(self.build_favorites(), "favorites", "Favorites")
        self.clips = ClipPanel(
            application, self.show_toast, self.choose_clip_board, self.clips_changed
        )
        self.settings = self.build_settings()
        self.watch_clips_folder()
        self.recording_paths = recorded_clips(self.clips.folder)
        self.pages.set_visible_child_name("soundboard")
        if self.favorites.load_failed:
            self.show_toast("Could not read your saved Favorites.")
        if self.local_soundboards.load_failed:
            self.show_toast("Could not read your local soundboards.")

        self.restore_connection()

    def build_soundboard(self):
        soundboard = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        toolbar = Gtk.Box(spacing=12)
        self.board_picker = Gtk.DropDown.new_from_strings([])
        self.board_picker.set_enable_search(True)
        self.board_picker.set_halign(Gtk.Align.START)
        self.board_picker.update_property([Gtk.AccessibleProperty.LABEL], ["Soundboard"])
        self.board_handler = self.board_picker.connect("notify::selected", self.show_soundboard)
        board_controls = Gtk.Box(spacing=4)
        board_controls.append(self.board_picker)
        secondary_click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        secondary_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        secondary_click.connect("pressed", self.open_board_menu)
        board_controls.add_controller(secondary_click)
        self.board_star = Gtk.Button(icon_name="non-starred-symbolic", visible=False)
        self.board_star.add_css_class("flat")
        self.board_star.connect("clicked", self.toggle_current_board)
        board_controls.append(self.board_star)
        toolbar.append(board_controls)
        toolbar.append(Gtk.Box(hexpand=True))
        new_playlist = Gtk.Button(label="New playlist")
        new_playlist.connect("clicked", self.create_playlist)
        toolbar.append(new_playlist)
        self.add_audio = Gtk.Button(label="Add local audio")
        self.add_audio.connect("clicked", self.choose_audio_files)
        toolbar.append(self.add_audio)
        self.stop_sounds = Gtk.Button(label="Stop sounds", halign=Gtk.Align.END)
        self.stop_sounds.connect("clicked", self.stop_playback)
        toolbar.append(self.stop_sounds)
        soundboard.append(toolbar)
        self.sounds = self.new_grid()
        soundboard.append(self.sounds)
        return soundboard

    def build_voices(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        toolbar = Gtk.Box(spacing=12)
        self.voice_search = Gtk.SearchEntry(placeholder_text="Search available voices", hexpand=True)
        self.voice_search.update_property([Gtk.AccessibleProperty.LABEL], ["Search available voices"])
        self.voice_search.connect("search-changed", self.filter_voices)
        toolbar.append(self.voice_search)
        toolbar.append(Gtk.LinkButton(
            uri="https://tuna.voicemod.net/voices/", label="Community voices"
        ))
        sidebar_button = Gtk.ToggleButton(child=Adw.ButtonContent(
            icon_name="sidebar-show-right-symbolic", label="Voice settings"
        ))
        toolbar.append(sidebar_button)
        page.append(toolbar)

        split = Adw.OverlaySplitView(
            sidebar_position=Gtk.PackType.END, min_sidebar_width=264, max_sidebar_width=320,
            sidebar_width_fraction=0.32, show_sidebar=True, vexpand=True,
        )
        self.voices = self.new_grid()
        split.set_content(self.voices)
        self.voice_settings = VoiceSettings(
            self.client.send, self.show_toast, lambda: split.set_show_sidebar(False)
        )
        split.set_sidebar(self.voice_settings)
        split.bind_property(
            "show-sidebar", sidebar_button, "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760sp"))
        narrow.add_setter(split, "collapsed", True)
        self.add_breakpoint(narrow)
        page.append(split)
        return page

    def build_settings(self):
        settings = Adw.PreferencesDialog(title="Settings", search_enabled=False)
        audio = Adw.PreferencesPage(name="audio", title="Audio", icon_name="audio-volume-high-symbolic")
        audio.add(self.audio_levels)
        settings.add(audio)
        voice = Adw.PreferencesPage(name="voice", title="Voice", icon_name="audio-input-microphone-symbolic")
        group = Adw.PreferencesGroup()
        restore = Adw.SwitchRow(
            title="Restore voice on connect",
            subtitle="Apply your saved preset and its settings when VoiceControl connects to Voicemod.",
            active=self.voice_settings.saved.restore,
        )
        restore.connect("notify::active", self.set_restore_voice)
        group.add(restore)
        voice.add(group)
        settings.add(voice)
        clips = Adw.PreferencesPage(name="clips", title="Clips", icon_name="folder-music-symbolic")
        clips.add(self.clips)
        settings.add(clips)
        return settings

    def set_restore_voice(self, row, _property):
        saved = self.voice_settings.saved
        if not saved.save(restore=row.get_active()):
            row.set_active(saved.restore)

    def build_favorites(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        toolbar = Gtk.Box(spacing=12)
        for label, choices in (
            ("Filter", ["All favorites", "Voices", "Sounds", "Soundboards"]),
            ("Sort", ["Recently added", "Name (A–Z)", "Voices first", "Sounds first", "Soundboards first"]),
        ):
            toolbar.append(Gtk.Label(label=label))
            picker = Gtk.DropDown.new_from_strings(choices)
            picker.update_property([Gtk.AccessibleProperty.LABEL], [f"{label} favorites"])
            picker.connect("notify::selected", self.refresh_favorites)
            toolbar.append(picker)
            if label == "Filter":
                self.favorite_filter = picker
            else:
                self.favorite_sort = picker
        page.append(toolbar)
        self.favorite_grid = self.new_grid(show_type=True)
        page.append(self.favorite_grid)
        return page

    def new_grid(self, show_type=False):
        return CatalogGrid(
            self.artwork_loader, self.activate_tile, self.open_tile_menu, show_type
        )

    def new_tile(self, kind, item_id, title, enabled, artwork=None, inline_bitmap=None):
        tile = Tile(kind, item_id, title, enabled, artwork, inline_bitmap)
        tile.favorite = tile.key in self.favorites.entries
        return tile

    def dismiss_menus(self, _stack, _property):
        self.favorite_menu.dismiss()

    def show_toast(self, message):
        toast = Adw.Toast.new(message)
        dialog = self.get_visible_dialog()
        if isinstance(dialog, Adw.PreferencesDialog):
            dialog.add_toast(toast)
        else:
            self.toasts.add_toast(toast)

    def build_connection_settings(self):
        self.connection_settings = Gtk.Expander(label="Connection settings")
        form = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=10,
        )
        self.connection_settings.set_child(form)

        self.endpoint = Gtk.Entry(text=self.saved_endpoint or DEFAULT_ENDPOINT)
        endpoint_label = Gtk.Label(label="_WebSocket URL", use_underline=True, xalign=0)
        endpoint_label.set_mnemonic_widget(self.endpoint)
        form.append(endpoint_label)
        form.append(self.endpoint)

        self.key = Gtk.PasswordEntry()
        key_label = Gtk.Label(label="_Control API key", use_underline=True, xalign=0)
        key_label.set_mnemonic_widget(self.key)
        form.append(key_label)
        form.append(self.key)

        actions = Gtk.Box(spacing=8)
        self.connect_button = Gtk.Button(label="Connect")
        self.connect_button.add_css_class("suggested-action")
        self.connect_button.connect("clicked", self.connect_to_voicemod)
        self.endpoint.connect("activate", self.connect_to_voicemod)
        self.key.connect("activate", self.connect_to_voicemod)
        actions.append(self.connect_button)
        self.disconnect_button = Gtk.Button(label="Disconnect")
        self.disconnect_button.connect("clicked", self.disconnect_from_voicemod)
        actions.append(self.disconnect_button)
        form.append(actions)
        return self.connection_settings

    def build_toggles(self):
        controls = Adw.PreferencesGroup()
        for action, (title, _) in TOGGLES.items():
            row = Adw.ActionRow(title=title)
            switch = Gtk.Switch(valign=Gtk.Align.CENTER)
            switch.update_property([Gtk.AccessibleProperty.LABEL], [title])
            handler = switch.connect("state-set", self.toggle, action)
            self.switches[action] = (row, switch, handler)
            row.add_suffix(switch)
            row.set_activatable_widget(switch)
            controls.add(row)
        return controls

    def restore_connection(self):
        try:
            self.saved_api_key = self.api_key_file.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            self.key.set_text(legacy_api_key())
        except (OSError, ValueError):
            self.show_toast("Could not read the saved Control API key.")
        else:
            self.key.set_text(self.saved_api_key)
        self.connect_to_voicemod()

    def connect_to_voicemod(self, _widget=None):
        key = self.key.get_text().strip()
        if not key:
            self.client.stop()
            self.connection_changed(False, "Enter your Control API key to connect.")
            return
        endpoint = self.endpoint.get_text().strip()
        try:
            self.client.start(endpoint, key)
        except ValueError as error:
            self.connection_changed(False, str(error))
            self.endpoint.grab_focus()
        else:
            self.save_endpoint(endpoint)
            self.save_api_key(key)

    def load_endpoint(self):
        try:
            endpoint = self.endpoint_file.read_text(encoding="utf-8").strip()
            parse_endpoint(endpoint)
        except (OSError, ValueError):
            return None
        return endpoint

    def save_endpoint(self, endpoint):
        if endpoint == self.saved_endpoint:
            return
        try:
            write_private_setting(self.endpoint_file, endpoint)
        except (OSError, GLib.Error):
            self.show_toast("Could not save the WebSocket URL.")
        else:
            self.saved_endpoint = endpoint

    def save_api_key(self, key):
        if key == self.saved_api_key:
            return
        try:
            write_private_setting(self.api_key_file, key, Gio.FileCreateFlags.REPLACE_DESTINATION)
        except (OSError, GLib.Error):
            self.show_toast("Could not save the Control API key.")
        else:
            self.saved_api_key = key

    def disconnect_from_voicemod(self, _button):
        self.client.stop()
        self.connection_changed(False, "Disconnected")

    def connection_changed(self, connected, message):
        self.favorite_menu.dismiss()
        self.status.set_text(message)
        connecting = self.client.endpoint is not None
        self.connect_button.set_label("Reconnect" if connecting else "Connect")
        self.disconnect_button.set_sensitive(connecting)
        self.clear_sound_timer()
        self.voice_tiles.clear()
        self.remote_boards.clear()
        self.remote_clip_started = False
        self.current_voice = None
        self.voice_settings.reset(connected)
        self.grouped_sounds = False
        for action, (_, query) in TOGGLES.items():
            self.update_toggle(action, None, "Waiting for status" if connected else "")
            if connected:
                self.client.send(query)

        self.voices.set_items([], "Loading voices…" if connected else "Connect to load voices.")
        self.artwork_loader.reset()
        self.rebuild_soundboards()
        if connected:
            self.client.send("getVoices")
            self.voice_settings.start_session()
            self.client.send("getAllSoundboard")
            self.sound_timer = GLib.timeout_add_seconds(5, self.request_flat_sounds)
        elif not connecting:
            self.connection_settings.set_expanded(True)

    def handle_event(self, action, payload, request_id):
        if action == "getBitmap":
            self.artwork_loader.receive_bitmap(payload, request_id)
        elif action in TOGGLE_EVENTS:
            self.update_toggle(*TOGGLE_EVENTS[action])
        elif action in self.switches and isinstance(payload.get("value"), bool):
            self.update_toggle(action, payload["value"])
        elif action == "getVoices" and isinstance(payload.get("voices"), list):
            self.load_voices(payload)
        elif action in ("voiceChangedEvent", "getCurrentVoice", "setCurrentVoiceParameter"):
            voice_id = payload.get("voiceID") or payload.get("voiceId")
            if not isinstance(voice_id, str) or not voice_id:
                return
            if action == "setCurrentVoiceParameter":
                self.voice_settings.receive_edit(voice_id, payload, request_id)
            elif action == "voiceChangedEvent" or self.voice_settings.receive_voice(
                voice_id, self.voice_title(voice_id), payload, request_id
            ):
                changed = voice_id != self.current_voice
                self.set_current_voice(voice_id)
                if changed:
                    self.client.send("getBackgroundEffectStatus")
        elif action == "getAllSoundboard" and isinstance(payload.get("soundboards"), list):
            self.load_soundboards(payload["soundboards"])
        elif action == "getMemes" and isinstance(payload.get("listOfMemes"), list):
            if self.grouped_sounds:
                self.client.send("getAllSoundboard")
            else:
                self.clear_sound_timer()
                self.remote_boards = [{
                    "id": "legacy:voicemod-sounds", "name": "Voicemod sounds",
                    "sounds": payload["listOfMemes"],
                }]
                self.rebuild_soundboards()

    def update_toggle(self, action, value, message=""):
        timer = self.toggle_timers.pop(action, None)
        if timer is not None:
            GLib.source_remove(timer)
        row, switch, handler = self.switches[action]
        with switch.handler_block(handler):
            switch.set_active(value is True)
            switch.set_state(value is True)
        switch.set_sensitive(value is not None)
        row.set_subtitle(message)

    def toggle(self, switch, value, action):
        if switch.get_sensitive() and value != switch.get_state():
            if self.client.send(action):
                switch.set_sensitive(False)
                self.toggle_timers[action] = GLib.timeout_add_seconds(
                    3, self.refresh_toggle, action
                )
        return True

    def refresh_toggle(self, action):
        self.toggle_timers.pop(action, None)
        self.update_toggle(action, None, "Waiting for status")
        self.client.send(TOGGLES[action][1])
        return GLib.SOURCE_REMOVE

    def load_voices(self, payload):
        self.voice_tiles.clear()
        for voice in records(payload["voices"]):
            voice_id = voice.get("id")
            if not isinstance(voice_id, str) or not voice_id:
                continue
            title = voice.get("friendlyname") or voice_id
            enabled = voice.get("enabled") is not False
            artwork = Artwork(
                "voiceID", voice_id, voice.get("bitmapchecksum"), image_url(voice.get("imageurl"))
            )
            self.voice_tiles[voice_id] = self.new_tile("voice", voice_id, title, enabled, artwork)
        current = payload.get("currentVoice")
        current = self.current_voice or current
        if isinstance(current, str) and current:
            self.set_current_voice(current)
        self.filter_voices()
        self.refresh_favorites()

    def filter_voices(self, _entry=None):
        query = self.voice_search.get_text().strip().casefold()
        tiles = [tile for tile in self.voice_tiles.values() if query in tile.title.casefold()]
        self.voices.set_items(tiles, "No matching voices." if query else "No voices available.")

    def set_current_voice(self, voice_id):
        previous = self.voice_tiles.get(self.current_voice)
        current = self.voice_tiles.get(voice_id)
        if previous is not None and previous is not current:
            previous.active = False
        self.current_voice = voice_id
        if current is not None:
            current.active = True
        self.voice_settings.note_voice(voice_id, self.voice_title(voice_id))

    def voice_title(self, voice_id):
        tile = self.voice_tiles.get(voice_id)
        return tile.title if tile is not None else voice_id

    def select_voice(self, voice_id):
        self.voice_settings.select(voice_id, self.voice_title(voice_id))

    def load_soundboards(self, boards):
        self.clear_sound_timer()
        self.grouped_sounds = True
        self.remote_boards = list(records(boards))
        self.rebuild_soundboards()

    def rebuild_soundboards(self):
        remote_ids = {board.get("id") for board in self.remote_boards}
        local_only = [
            {"id": board_id, "name": board["name"], "iscustom": True, "local_only": True}
            for board_id, board in self.local_soundboards.boards.items()
            if board_id not in remote_ids and (board["local"] or board["files"])
        ]
        ordered_boards = sorted(
            [
                *self.remote_boards,
                {"id": CLIPS_BOARD_ID, "name": "Clips", "iscustom": True, "local_only": True},
                *local_only,
            ],
            key=lambda board: board.get("iscustom") is not True,
        )
        self.board_tiles.clear()
        self.sound_tiles.clear()
        self.local_clip_paths.clear()
        self.board_sound_tiles = []
        for board in ordered_boards:
            board_id = board.get("id")
            if isinstance(board_id, str) and board_id:
                self.board_tiles[board_id] = self.new_tile(
                    "soundboard", board_id, board.get("name") or "Unnamed soundboard", True
                )
            tiles = self.make_sound_tiles(board.get("sounds"), board.get("enabled") is not False)
            local = self.local_soundboards.boards.get(board_id)
            paths = self.recording_paths if board_id == CLIPS_BOARD_ID else []
            if local is not None:
                paths = [*paths, *(Path(filename) for filename in local["files"])]
            for path in dict.fromkeys(paths):
                clip_id = f"local-file:{path}"
                self.local_clip_paths[clip_id] = path
                title = self.local_soundboards.edits.get(str(path), {}).get("title") or path.stem
                tiles.append(self.new_tile("sound", clip_id, title, path.is_file()))
            self.board_sound_tiles.append(tiles)
            for tile in tiles:
                existing = self.sound_tiles.get(tile.item_id)
                if existing is None or (tile.enabled and not existing.enabled):
                    self.sound_tiles[tile.item_id] = tile
        self.update_board_picker(ordered_boards)
        self.show_soundboard()
        self.refresh_favorites()
        self.stop_sounds.set_sensitive(self.client.ready or bool(self.local_clip_paths))

    def update_board_picker(self, boards):
        self.soundboards = boards
        selected = next(
            (index for index, board in enumerate(boards) if board.get("id") == self.selected_board_id),
            0,
        )
        names = Gtk.StringList.new([board.get("name") or "Unnamed soundboard" for board in boards])
        with self.board_picker.handler_block(self.board_handler):
            self.board_picker.set_model(names)
            if boards:
                self.board_picker.set_selected(selected)
        self.board_picker.set_visible(bool(boards))
        self.update_board_star()

    def show_soundboard(self, _picker=None, _property=None):
        self.favorite_menu.dismiss()
        index = self.board_picker.get_selected()
        self.update_board_star()
        tile = self.selected_board_tile()
        self.add_audio.set_sensitive(tile is not None and tile.item_id != CLIPS_BOARD_ID)
        if index >= len(self.soundboards):
            self.sounds.set_items([], "No soundboards available.")
            return
        board = self.soundboards[index]
        board_id = board.get("id")
        reset_scroll = self.displayed_board_id != board_id
        self.displayed_board_id = board_id
        if _picker is not None:
            self.selected_board_id = board_id
        if board_id == CLIPS_BOARD_ID:
            empty = "Record a clip to see it here."
        else:
            empty = "No audio in this playlist yet." if board.get("local_only") else "No sounds available."
        self.sounds.set_items(self.board_sound_tiles[index], empty, reset_scroll)

    def watch_clips_folder(self):
        folder = self.clips.folder
        if self.clip_monitor is not None and self.clip_folder == folder:
            return
        if self.clip_monitor is not None:
            self.clip_monitor.cancel()
            self.clip_monitor = None
        self.clip_folder = folder
        if folder.is_dir():
            file = Gio.File.new_for_path(str(folder))
            try:
                self.clip_monitor = file.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
            except GLib.Error:
                return
            self.clip_monitor.connect("changed", self.on_clip_folder_event)

    def on_clip_folder_event(self, _monitor, _file, _other, _event):
        if self.clip_refresh_timer is None:
            self.clip_refresh_timer = GLib.timeout_add(150, self.refresh_clip_files)

    def refresh_clip_files(self):
        self.clip_refresh_timer = None
        paths = recorded_clips(self.clips.folder)
        if paths != self.recording_paths:
            self.recording_paths = paths
            self.rebuild_soundboards()
        return GLib.SOURCE_REMOVE

    def clips_changed(self):
        self.watch_clips_folder()
        if self.clip_refresh_timer is not None:
            GLib.source_remove(self.clip_refresh_timer)
        self.refresh_clip_files()

    def create_playlist(self, _button):
        dialog = Adw.AlertDialog.new("New local playlist", None)
        entry = Gtk.Entry(placeholder_text="Playlist name", activates_default=True)
        entry.update_property([Gtk.AccessibleProperty.LABEL], ["Playlist name"])
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("create", "Create")
        dialog.set_default_response("create")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_enabled("create", False)
        entry.connect("changed", lambda field: dialog.set_response_enabled("create", bool(field.get_text().strip())))
        dialog.connect("response::create", self.playlist_created, entry)
        dialog.present(self)
        entry.grab_focus()

    def playlist_created(self, _dialog, _response, entry):
        name = entry.get_text().strip()
        if not name:
            return
        try:
            self.selected_board_id = self.local_soundboards.create(name)
        except (OSError, GLib.Error, ValueError):
            self.show_toast("Could not save the playlist.")
            return
        self.rebuild_soundboards()

    def choose_audio_files(self, _button):
        board = self.selected_board_tile()
        if board is None:
            return
        dialog = Gtk.FileChooserNative.new(
            "Add audio to soundboard", self, Gtk.FileChooserAction.OPEN, "Add", "Cancel"
        )
        dialog.set_select_multiple(True)
        audio_filter = Gtk.FileFilter(name="Audio files")
        for suffix in ("wav", "mp3", "flac", "ogg"):
            audio_filter.add_suffix(suffix)
        dialog.add_filter(audio_filter)
        dialog.connect("response", self.audio_files_chosen, board)
        self.audio_picker = dialog
        dialog.show()

    def audio_files_chosen(self, dialog, response, board):
        if response == Gtk.ResponseType.ACCEPT:
            files = dialog.get_files()
            paths = []
            for file in files:
                if path := file.get_path():
                    paths.append(Path(path))
            self.add_local_clips(board, paths)
        self.audio_picker = None
        dialog.destroy()

    def choose_clip_board(self, path):
        boards = [self.board_tiles[board["id"]] for board in self.soundboards
                  if board.get("id") in self.board_tiles and board["id"] != CLIPS_BOARD_ID]
        if path is None or not boards:
            return
        dialog = Adw.AlertDialog.new("Add clip to board", path.name)
        picker = Gtk.DropDown.new_from_strings([board.title for board in boards])
        picker.update_property([Gtk.AccessibleProperty.LABEL], ["Destination board"])
        current = self.selected_board_tile()
        if current in boards:
            picker.set_selected(boards.index(current))
        dialog.set_extra_child(picker)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("add", "Add")
        dialog.set_default_response("add")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect(
            "response::add", lambda _dialog, _response: self.add_local_clips(
                boards[picker.get_selected()], [path]
            )
        )
        dialog.present(self)

    def add_local_clips(self, board, paths):
        paths = [path for path in paths if path.is_file()]
        if not paths:
            self.show_toast("Choose an audio file on this computer.")
            return
        try:
            self.local_soundboards.add(board.item_id, board.title, paths)
        except (OSError, GLib.Error, ValueError):
            self.show_toast("Could not save clips to the board.")
            return
        self.selected_board_id = board.item_id
        self.rebuild_soundboards()
        self.pages.set_visible_child_name("soundboard")
        self.show_toast(f"Added audio to {board.title}")

    def open_tile_menu(self, anchor, tile, x, y):
        path = self.local_clip_paths.get(tile.item_id) if tile.kind == "sound" else None
        board = self.selected_board_tile()
        remove = None
        if (path is not None and anchor is self.sounds.view and board is not None
                and board.item_id != CLIPS_BOARD_ID):
            remove = lambda: self.remove_local_clip(board.item_id, path)
        adjust_gain = (lambda: self.show_receiver_gain(path)) if path is not None else None
        edit = (lambda: self.edit_clip(path)) if path in self.recording_paths else None
        self.favorite_menu.open_for(
            anchor, tile, x, y, remove=remove, adjust_gain=adjust_gain, edit=edit
        )

    def edit_clip(self, path):
        if self.clip_editor is not None:
            return
        boards = [
            (tile.item_id, tile.title) for tile in self.board_tiles.values()
            if tile.item_id != CLIPS_BOARD_ID
        ]
        self.clip_editor = ClipEditor(
            path, self.local_soundboards, boards, self.clip_routing, self.on_clip_edited,
        )
        self.clip_editor.connect("closed", self.on_clip_editor_closed)
        self.clip_editor.present(self)

    def on_clip_editor_closed(self, _dialog):
        self.clip_editor = None

    def on_clip_edited(self, action, path, message):
        if action == "delete":
            key = ("sound", f"local-file:{path}")
            if key in self.favorites.entries:
                try:
                    self.favorites.toggle(key, self.favorites.entries[key])
                except (OSError, GLib.Error, ValueError):
                    message += " Could not update Favorites."
            if self.clips.latest_clip and self.clips.latest_clip.resolve() == path:
                self.clips.latest_clip = None
                self.clips.add_clip_button.set_sensitive(False)
        self.recording_paths = recorded_clips(self.clips.folder)
        self.rebuild_soundboards()
        self.show_toast(message)

    def show_receiver_gain(self, path):
        dialog = Adw.AlertDialog.new(
            "Receiver gain", "Set the gain for the copy of this clip sent to your chat output."
        )
        controls = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        gain = Gtk.SpinButton.new_with_range(100, MAX_RECEIVER_GAIN, 1)
        gain.set_numeric(True)
        gain.set_value(self.local_soundboards.receiver_gains.get(str(path), 100))
        gain.update_property([Gtk.AccessibleProperty.LABEL], ["Receiver gain percent"])
        controls.append(gain)
        controls.append(Gtk.Label(label="%"))
        dialog.set_extra_child(controls)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_default_response("save")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response::save", self.save_receiver_gain, path, gain)
        dialog.present(self)

    def save_receiver_gain(self, _dialog, _response, path, gain):
        gain.update()
        try:
            self.local_soundboards.set_receiver_gain(path, gain.get_value_as_int())
        except (OSError, GLib.Error, ValueError):
            self.show_toast("Could not save the receiver gain.")

    def remove_local_clip(self, board_id, path):
        try:
            self.local_soundboards.remove(board_id, path)
        except (OSError, GLib.Error, ValueError):
            self.show_toast("Could not remove the clip from this board.")
            return
        self.rebuild_soundboards()

    def make_sound_tiles(self, sounds, board_enabled=True):
        tiles = []
        for sound in records(sounds):
            sound_id = sound.get("filename") or sound.get("id")
            if not isinstance(sound_id, str) or not sound_id:
                continue
            enabled = board_enabled and sound.get("enabled") is not False
            artwork = Artwork(
                "memeId", sound_id, sound.get("bitmapchecksum"), image_url(sound.get("imageurl"))
            )
            tiles.append(self.new_tile(
                "sound", sound_id, sound.get("name") or sound_id, enabled, artwork, sound.get("image")
            ))
        return tiles

    def selected_board_tile(self):
        index = self.board_picker.get_selected()
        if index < len(self.soundboards):
            return self.board_tiles.get(self.soundboards[index].get("id"))
        return None

    def update_board_star(self):
        tile = self.selected_board_tile()
        self.board_star.set_visible(tile is not None)
        if tile is not None:
            self.board_star.set_icon_name("starred-symbolic" if tile.favorite else "non-starred-symbolic")
            self.board_star.set_tooltip_text(
                "Remove soundboard from Favorites" if tile.favorite else "Add soundboard to Favorites"
            )

    def open_board_menu(self, gesture, _presses, x, y):
        tile = self.selected_board_tile()
        if tile is not None:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.favorite_menu.open_for(gesture.get_widget(), tile, x, y)

    def toggle_current_board(self, _button):
        tile = self.selected_board_tile()
        if tile is not None:
            self.toggle_favorite(tile)

    def lookup_tile(self, kind, item_id):
        catalogs = {"voice": self.voice_tiles, "sound": self.sound_tiles, "soundboard": self.board_tiles}
        return catalogs[kind].get(item_id)

    def toggle_favorite(self, tile):
        try:
            added = self.favorites.toggle(tile.key, tile.title)
        except (OSError, GLib.Error, ValueError):
            self.show_toast("Could not save Favorites.")
            return

        tile.favorite = added
        live_tile = self.lookup_tile(*tile.key)
        if live_tile is not None:
            live_tile.favorite = added
        if tile.kind == "sound":
            for tiles in self.board_sound_tiles:
                for sound in tiles:
                    if sound.item_id == tile.item_id:
                        sound.favorite = added
        self.update_board_star()
        self.refresh_favorites()

    def refresh_favorites(self, _picker=None, _property=None):
        kinds = tuple(TYPE_LABELS)
        filter_index = self.favorite_filter.get_selected()
        kind_filter = (None, *kinds)[filter_index]
        tiles = []
        for (kind, item_id), title in reversed(self.favorites.entries.items()):
            if kind_filter is None or kind == kind_filter:
                tile = self.lookup_tile(kind, item_id)
                tiles.append(tile or self.new_tile(kind, item_id, title, False))

        sort_index = self.favorite_sort.get_selected()
        if sort_index == 1:
            tiles.sort(key=lambda tile: tile.title.casefold())
        elif sort_index >= 2:
            first = kinds[sort_index - 2]
            tiles.sort(key=lambda tile: (tile.kind != first, kinds.index(tile.kind), tile.title.casefold()))
        empty_message = (
            "No favorites match this filter." if self.favorites.entries
            else "Right-click a voice, sound, or soundboard to add it to Favorites."
        )
        self.favorite_grid.set_items(tiles, empty_message, reset_scroll=False)

    def activate_tile(self, tile):
        if tile.kind == "voice":
            self.select_voice(tile.item_id)
        elif tile.kind == "sound":
            self.play_sound(tile.item_id)
        elif tile.kind == "soundboard":
            for index, board in enumerate(self.soundboards):
                if board.get("id") == tile.item_id:
                    self.board_picker.set_selected(index)
                    self.pages.set_visible_child_name("soundboard")
                    break

    def request_flat_sounds(self):
        self.sound_timer = None
        self.client.send("getMemes")
        return GLib.SOURCE_REMOVE

    def clear_sound_timer(self):
        if self.sound_timer is not None:
            GLib.source_remove(self.sound_timer)
            self.sound_timer = None

    def play_sound(self, sound_id):
        if sound_id.startswith("local-file:"):
            path = self.local_clip_paths.get(sound_id)
            self.last_clip_local = True
            if path is not None:
                gain = self.local_soundboards.receiver_gains.get(str(path), 100)
                self.local_player.play(self.local_soundboards.edited_audio(path) or path, gain)
        elif self.client.send("playMeme", {"FileName": sound_id, "IsKeyDown": True}):
            self.remote_clip_started = True
            self.last_clip_local = False

    def stop_playback(self, _button):
        self.local_player.stop()
        index = self.board_picker.get_selected()
        remote_board = index < len(self.soundboards) and not self.soundboards[index].get("local_only")
        if self.remote_clip_started or (remote_board and not self.last_clip_local):
            self.client.send("stopAllMemeSounds")
            self.remote_clip_started = False

    def on_close(self, _window):
        if self.clip_editor is not None and self.clip_editor.trashing:
            return True
        self.client.stop()
        self.local_player.stop()
        if self.clip_editor is not None:
            self.clip_editor.force_close()
        if self.clip_monitor is not None:
            self.clip_monitor.cancel()
        if self.clip_refresh_timer is not None:
            GLib.source_remove(self.clip_refresh_timer)
        if self.audio_picker is not None:
            self.audio_picker.destroy()
        self.favorite_menu.dismiss()
        self.clips.close()
        self.audio_levels.stop()
        self.voice_settings.cancel_requests()
        self.artwork_loader.reset()
        self.clear_sound_timer()
        for timer in self.toggle_timers.values():
            GLib.source_remove(timer)
        self.toggle_timers.clear()
        return False


class VoiceControl(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id="io.github.voicecontrol", flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE
        )
        self.add_main_option(
            "clip", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
            "Save a clip in the running VoiceControl app", None,
        )
        clip = Gio.SimpleAction.new("clip", None)
        clip.connect("activate", self.save_clip)
        self.add_action(clip)

    def do_startup(self):
        Adw.Application.do_startup(self)
        install_grid_style()

    def do_activate(self):
        window = self.get_active_window() or VoiceControlWindow(self)
        window.present()

    def do_command_line(self, command_line):
        if command_line.get_options_dict().contains("clip"):
            window = self.get_active_window()
            error = window.clips.save_clip() if window else "Open VoiceControl before saving a clip."
            if error:
                command_line.printerr_literal(f"{error}\n")
                return 1
        else:
            self.activate()
        return 0

    def save_clip(self, _action, _parameter):
        window = self.get_active_window()
        if window is not None:
            window.clips.request_clip()


if __name__ == "__main__":
    sys.exit(VoiceControl().run(sys.argv))
