import json
from pathlib import Path
import shlex
import sys
from threading import Thread

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from clip_capture import BYTES_PER_SECOND, MAX_SECONDS, ClipCapture, write_clip


DEFAULT_SHORTCUT = "<Control><Shift>F9"


class ClipPanel(Adw.PreferencesGroup):
    def __init__(self, application, notify, add_to_board, on_clips_changed):
        super().__init__()
        self.application = application
        self.notify = notify
        self.on_clips_changed = on_clips_changed
        self.settings_file = Path(GLib.get_user_config_dir()) / "voicecontrol" / "clips.json"
        self.saving = False
        self.closed = False
        self.latest_clip = None
        self.folder_dialog = None
        self.shortcut_dialog = None

        try:
            saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        music = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_MUSIC)
        default_folder = (Path(music) if music else Path.home() / "Music") / "VoiceControl Clips"
        folder = saved.get("folder")
        self.folder = Path(folder) if isinstance(folder, str) and Path(folder).is_absolute() else default_folder
        seconds = saved.get("seconds")
        if type(seconds) is not int or not 1 <= seconds <= MAX_SECONDS:
            seconds = 30
        shortcut = saved.get("shortcut")
        self.shortcut = DEFAULT_SHORTCUT
        if isinstance(shortcut, str) and Gtk.accelerator_parse(shortcut)[0]:
            self.shortcut = shortcut

        self.capture = ClipCapture(seconds, self.update_status)
        self.buffer_row = Adw.ActionRow(title="Buffer audio")
        self.capture_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.capture_switch.update_property([Gtk.AccessibleProperty.LABEL], ["Buffer audio"])
        self.capture_switch.set_sensitive(self.capture.binary is not None)
        self.capture_switch.connect("notify::active", self.toggle_buffer)
        self.buffer_row.add_suffix(self.capture_switch)
        self.buffer_row.set_activatable_widget(self.capture_switch)
        self.add(self.buffer_row)

        clip_row = Adw.ActionRow(title="Save recent audio")
        self.add_clip_button = Gtk.Button(
            label="Add last clip to board", sensitive=False, valign=Gtk.Align.CENTER
        )
        self.add_clip_button.connect("clicked", lambda _button: add_to_board(self.latest_clip))
        clip_row.add_suffix(self.add_clip_button)
        self.clip_button = Gtk.Button(label="Save clip", valign=Gtk.Align.CENTER)
        self.clip_button.add_css_class("suggested-action")
        self.clip_button.connect("clicked", self.request_clip)
        clip_row.add_suffix(self.clip_button)
        self.add(clip_row)

        self.add(Adw.ActionRow(title="Audio source", subtitle="Linux speakers or headphones"))

        duration_row = Adw.ActionRow(title="Keep the last")
        self.seconds = Gtk.SpinButton.new_with_range(1, MAX_SECONDS, 1)
        self.seconds.set_value(seconds)
        self.seconds.set_numeric(True)
        self.seconds.set_valign(Gtk.Align.CENTER)
        self.seconds.update_property([Gtk.AccessibleProperty.LABEL], ["Clip length in seconds"])
        self.seconds.connect("value-changed", self.resize_buffer)
        duration_row.add_suffix(self.seconds)
        duration_row.add_suffix(Gtk.Label(label="seconds"))
        self.add(duration_row)

        self.folder_row = Adw.ActionRow(title="Save to", subtitle=str(self.folder), use_markup=False)
        self.add(self.folder_row)
        self.add_row_button(self.folder_row, "Choose folder", self.choose_folder)
        self.add_row_button(self.folder_row, "Open folder", self.open_folder)

        self.shortcut_row = Adw.ActionRow(title="In-app shortcut")
        self.add(self.shortcut_row)
        self.add_row_button(self.shortcut_row, "Change shortcut", self.change_shortcut)
        self.install_shortcut()

        global_row = Adw.ActionRow(
            title="System-wide shortcut",
            subtitle="Assign the clip command in your desktop keyboard settings.",
        )
        self.add(global_row)
        self.add_row_button(global_row, "Copy command", self.copy_global_command)

        self.capture_switch.set_active(self.capture.binary is not None)
        self.update_status()

    def add_row_button(self, row, label, callback):
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        button.connect("clicked", callback)
        row.add_suffix(button)

    def save_settings(self):
        settings = {
            "seconds": self.seconds.get_value_as_int(),
            "folder": str(self.folder),
            "shortcut": self.shortcut,
        }
        try:
            self.settings_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            file = Gio.File.new_for_path(str(self.settings_file))
            data = (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode()
            file.replace_contents(data, None, False, Gio.FileCreateFlags.PRIVATE, None)
        except (OSError, GLib.Error):
            self.notify("Could not save clip settings.")

    def resize_buffer(self, spin):
        self.capture.audio.resize(spin.get_value_as_int())
        self.update_status()
        self.save_settings()

    def toggle_buffer(self, switch, _property):
        if switch.get_active():
            self.capture.start()
        else:
            self.capture.stop()
            self.update_status()

    def update_status(self):
        if self.capture.binary is None:
            message = "Audio clipping requires parec."
        elif not self.capture.enabled:
            message = "Audio buffer off"
        elif self.capture.retry_timer is not None:
            message = "Playback unavailable. Reconnecting…"
        else:
            buffered = self.capture.audio.size // BYTES_PER_SECOND
            message = f"Buffering · {buffered} of {self.seconds.get_value_as_int()} s ready"
        if self.buffer_row.get_subtitle() != message:
            self.buffer_row.set_subtitle(message)
        self.clip_button.set_sensitive(self.capture.audio.size > 0 and not self.saving)

    def choose_folder(self, _button):
        dialog = Gtk.FileChooserNative.new(
            "Choose clips folder", self.get_root(), Gtk.FileChooserAction.SELECT_FOLDER,
            "Choose", "Cancel",
        )
        if self.folder.is_dir():
            dialog.set_current_folder(Gio.File.new_for_path(str(self.folder)))
        dialog.connect("response", self.folder_chosen)
        self.folder_dialog = dialog
        dialog.show()

    def folder_chosen(self, dialog, response):
        if response == Gtk.ResponseType.ACCEPT:
            folder = dialog.get_file().get_path()
            if folder:
                self.folder = Path(folder)
                self.folder_row.set_subtitle(folder)
                self.save_settings()
                self.on_clips_changed()
            else:
                self.notify("Choose a local folder for clips.")
        self.folder_dialog = None
        dialog.destroy()

    def open_folder(self, _button):
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            Gio.AppInfo.launch_default_for_uri(self.folder.as_uri(), None)
        except (OSError, GLib.Error):
            self.notify("Could not open the clips folder.")

    def install_shortcut(self):
        _, key, modifiers = Gtk.accelerator_parse(self.shortcut)
        self.shortcut_row.set_subtitle(Gtk.accelerator_get_label(key, modifiers))
        self.application.set_accels_for_action("app.clip", [self.shortcut])

    def change_shortcut(self, _button):
        dialog = Gtk.Window(title="Clip shortcut", transient_for=self.get_root(), modal=True)
        prompt = Gtk.Label(
            label="Press a key combination, or Esc to cancel.",
            wrap=True, margin_top=22, margin_bottom=22, margin_start=24, margin_end=24,
        )
        dialog.set_child(prompt)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.set_shortcut, dialog, prompt)
        dialog.add_controller(keys)
        dialog.connect("close-request", self.shortcut_closed)
        self.shortcut_dialog = dialog
        dialog.present()

    def set_shortcut(self, _keys, key, _keycode, state, dialog, prompt):
        modifiers = state & Gtk.accelerator_get_default_mod_mask()
        if key == Gdk.KEY_Escape and not modifiers:
            dialog.close()
        elif Gtk.accelerator_valid(key, modifiers) and (
            modifiers & ~Gdk.ModifierType.SHIFT_MASK or Gdk.KEY_F1 <= key <= Gdk.KEY_F35
        ):
            self.shortcut = Gtk.accelerator_name(key, modifiers)
            self.install_shortcut()
            self.save_settings()
            dialog.close()
        else:
            prompt.set_text("Use a modifier with a key, or a function key.")
        return True

    def shortcut_closed(self, _dialog):
        self.shortcut_dialog = None
        return False

    def copy_global_command(self, _button):
        entry = Path(__file__).resolve().with_name("main.py")
        self.get_clipboard().set(shlex.join([sys.executable, str(entry), "--clip"]))
        self.notify("Clip command copied.")

    def request_clip(self, _button=None):
        if error := self.save_clip():
            self.notify(error)

    def save_clip(self):
        if self.saving:
            return "A clip is already being saved."
        audio = self.capture.audio.snapshot()
        if not audio:
            if self.capture.binary is None:
                return "Audio clipping requires parec."
            if self.capture.enabled:
                return "Wait for audio to reach the clip buffer."
            return "Enable the audio buffer and wait for audio before clipping."
        self.saving = True
        self.clip_button.set_label("Saving…")
        self.update_status()
        Thread(target=self.write_clip, args=(self.folder, audio), name="save-audio-clip").start()
        return None

    def write_clip(self, folder, audio):
        try:
            path = write_clip(folder, audio)
        except (OSError, ValueError):
            GLib.idle_add(self.clip_finished, None, "Could not save the clip.")
        else:
            GLib.idle_add(self.clip_finished, path, f"Saved {path.name}")

    def clip_finished(self, path, message):
        if not self.closed:
            self.saving = False
            if path is not None:
                self.latest_clip = path
                self.add_clip_button.set_sensitive(True)
                self.on_clips_changed()
            self.clip_button.set_label("Save clip")
            self.update_status()
            self.notify(message)
        return GLib.SOURCE_REMOVE

    def close(self):
        self.closed = True
        self.capture.stop()
        if self.folder_dialog is not None:
            self.folder_dialog.destroy()
            self.folder_dialog = None
        if self.shortcut_dialog is not None:
            self.shortcut_dialog.close()
