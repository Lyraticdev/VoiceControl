import math
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from uuid import uuid4

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, GLib, Gtk

from local_soundboard import LocalPlayer


def recorded_clips(folder):
    try:
        files = [
            path for path in folder.resolve().iterdir()
            if not path.name.startswith(".") and path.suffix.lower() == ".wav"
            and not path.is_symlink() and path.is_file()
        ]
    except OSError:
        return []
    return sorted(files, key=lambda path: path.name.casefold(), reverse=True)


def render_command(binary, source, destination, edit):
    filters = [
        f"atrim=start={edit['start']:.6f}:end={edit['end']:.6f}",
        "asetpts=PTS-STARTPTS",
    ]
    if edit["speed"] != 100:
        filters.append(f"atempo={edit['speed'] / 100:g}")
    if edit["reverb"]:
        filters.append("aecho=0.8:0.8:45|80|120:0.24|0.14|0.08")
    filters.extend([
        "aformat=sample_rates=48000:channel_layouts=stereo",
        f"volume={edit['volume'] / 100:g}",
    ])
    if edit["volume"] > 100 or edit["reverb"]:
        filters.append("alimiter=limit=0.95:level=0:latency=1")
    return [
        binary, "-nostdin", "-loglevel", "error", "-y", "-i", str(source), "-map", "0:a:0",
        "-map_metadata", "-1", "-af", ",".join(filters), "-c:a", "pcm_s16le", str(destination),
    ]


def copy_destination(folder, title):
    path = folder / f"{title}.wav"
    if not path.exists():
        return path
    path = folder / f"{title} copy.wav"
    number = 2
    while path.exists():
        path = folder / f"{title} copy {number}.wav"
        number += 1
    return path


class ClipEditor(Adw.Dialog):
    def __init__(self, path, library, boards, routing, on_change):
        super().__init__(content_width=560, content_height=560)
        self.path = path
        self.library = library
        self.boards = boards
        self.on_change = on_change
        self.ffmpeg = shutil.which("ffmpeg")
        self.ffprobe = shutil.which("ffprobe")
        self.player = LocalPlayer(self.set_message, routing)
        self.duration = None
        self.preview_path = None
        self.job = None
        self.trashing = False
        self.closed = False
        self.connect("closed", self.on_closed)

        stored = library.edits.get(str(path), {})
        layout = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar(title_widget=Adw.WindowTitle(title="Edit clip", subtitle=path.name))
        layout.append(header)
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12,
            margin_top=12, margin_bottom=12, margin_start=16, margin_end=16,
        )
        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(content)
        layout.append(scroller)

        settings = Adw.PreferencesGroup()
        content.append(settings)
        self.title_entry = Adw.EntryRow(title="Name", text=stored.get("title") or path.stem)
        settings.add(self.title_entry)
        self.start = self.add_spin(settings, "Start", "s", 0, 0, 0.01, 0, digits=3)
        self.end = self.add_spin(settings, "End", "s", 0, 0, 0.01, 0, digits=3)
        self.volume = self.add_spin(settings, "Clip volume", "%", 0, 200, 1, stored.get("volume", 100))
        self.speed = self.add_spin(settings, "Speed", "%", 50, 100, 1, stored.get("speed", 100))
        reverb = Adw.ActionRow(title="Reverb")
        self.reverb = Gtk.Switch(active=bool(stored.get("reverb")), valign=Gtk.Align.CENTER)
        self.reverb.update_property([Gtk.AccessibleProperty.LABEL], ["Reverb"])
        reverb.add_suffix(self.reverb)
        reverb.set_activatable_widget(self.reverb)
        settings.add(reverb)

        board_row = Adw.ActionRow(title="Add to soundboard")
        self.board_picker = Gtk.DropDown.new_from_strings(["None", *(name for _, name in boards)])
        self.board_picker.set_valign(Gtk.Align.CENTER)
        self.board_picker.update_property([Gtk.AccessibleProperty.LABEL], ["Destination soundboard"])
        board_row.add_suffix(self.board_picker)
        settings.add(board_row)

        controls = Gtk.Box(spacing=8)
        self.preview_button = Gtk.Button(label="Preview")
        self.preview_button.connect("clicked", self.render, "preview")
        controls.append(self.preview_button)
        self.stop_button = Gtk.Button(label="Stop preview", sensitive=False)
        self.stop_button.connect("clicked", self.stop_preview)
        controls.append(self.stop_button)
        self.message = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        self.message.add_css_class("dim-label")
        controls.append(self.message)
        content.append(controls)

        actions = Gtk.Box(
            spacing=8, margin_start=16, margin_end=16, margin_top=8, margin_bottom=16,
        )
        self.delete_button = Gtk.Button(label="Delete")
        self.delete_button.add_css_class("destructive-action")
        self.delete_button.connect("clicked", self.confirm_delete)
        actions.append(self.delete_button)
        actions.append(Gtk.Box(hexpand=True))
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda _button: self.close())
        actions.append(cancel)
        self.copy_button = Gtk.Button(label="Save a Copy")
        self.copy_button.connect("clicked", self.render, "copy")
        actions.append(self.copy_button)
        self.save_button = Gtk.Button(label="Save")
        self.save_button.add_css_class("suggested-action")
        self.save_button.connect("clicked", self.render, "save")
        actions.append(self.save_button)
        layout.append(actions)
        self.set_child(layout)
        self.probe(stored)

    def add_spin(self, group, label, unit, lower, upper, step, value, digits=0):
        row = Adw.ActionRow(title=label)
        spin = Gtk.SpinButton.new_with_range(lower, upper, step)
        spin.set_numeric(True)
        spin.set_digits(digits)
        spin.set_value(value if isinstance(value, (int, float)) and math.isfinite(value) else upper)
        spin.set_valign(Gtk.Align.CENTER)
        spin.update_property([Gtk.AccessibleProperty.LABEL], [f"{label} ({unit})"])
        row.add_suffix(spin)
        row.add_suffix(Gtk.Label(label=unit))
        group.add(row)
        return spin

    def set_message(self, text):
        if not self.closed:
            self.message.set_text(text)

    def update_buttons(self):
        ready = self.duration is not None and self.ffmpeg is not None and not self.job and not self.trashing
        for button in (self.preview_button, self.copy_button, self.save_button):
            button.set_sensitive(ready)
        self.delete_button.set_sensitive(not self.job and not self.trashing)

    def probe(self, stored):
        if self.ffprobe is None or self.ffmpeg is None:
            self.set_message("Editing requires FFmpeg and ffprobe.")
            self.update_buttons()
            return
        try:
            self.job = Gio.Subprocess.new([
                self.ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(self.path),
            ], Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error:
            self.set_message("Could not read the clip duration.")
            self.update_buttons()
            return
        self.set_message("Reading clip…")
        self.update_buttons()
        self.job.communicate_utf8_async(None, None, self.probe_finished, stored)

    def probe_finished(self, process, result, stored):
        self.job = None
        try:
            _, output, _ = process.communicate_utf8_finish(result)
            duration = float(output)
        except (GLib.Error, TypeError, ValueError):
            duration = 0
        if self.closed:
            return
        if not math.isfinite(duration) or duration <= 0:
            self.set_message("Could not read the clip duration.")
        else:
            self.duration = duration
            for spin, key, default in ((self.start, "start", 0), (self.end, "end", duration)):
                spin.set_range(0, duration)
                value = stored.get(key, default)
                spin.set_value(value if isinstance(value, (int, float)) and math.isfinite(value) else default)
            self.set_message("")
        self.update_buttons()

    def edits(self):
        title = self.title_entry.get_text().strip()
        if title.lower().endswith(".wav"):
            title = title[:-4].strip()
        if not title or title in (".", "..") or "/" in title or "\x00" in title:
            raise ValueError("Enter a valid clip name.")
        for spin in (self.start, self.end, self.volume, self.speed):
            spin.update()
        start, end = self.start.get_value(), self.end.get_value()
        if end <= start:
            raise ValueError("End must come after start.")
        return {
            "title": title, "start": start, "end": end,
            "volume": self.volume.get_value_as_int(), "speed": self.speed.get_value_as_int(),
            "reverb": self.reverb.get_active(),
        }

    def render(self, _button, mode):
        if self.job is not None or self.duration is None or self.trashing:
            return
        try:
            edit = self.edits()
        except ValueError as error:
            self.set_message(str(error))
            return
        self.stop_preview()
        index = self.board_picker.get_selected()
        board = self.boards[index - 1] if 0 < index <= len(self.boards) else None
        temporary = None
        try:
            folder = None if mode == "preview" else self.path.parent
            if mode == "save":
                folder = self.library.edits_dir
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=folder, prefix=".voicecontrol-", suffix=".wav", delete=False) as file:
                temporary = Path(file.name)
            self.job = Gio.Subprocess.new(
                render_command(self.ffmpeg, self.path, temporary, edit),
                Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except (OSError, GLib.Error):
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            self.set_message("Could not prepare the edited clip.")
            return
        self.set_message("Preparing preview…" if mode == "preview" else "Saving…")
        self.update_buttons()
        self.job.wait_check_async(None, self.render_finished, (mode, edit, board, temporary))

    def render_finished(self, process, result, context):
        self.job = None
        mode, edit, board, temporary = context
        try:
            process.wait_check_finish(result)
            if self.closed:
                return
            if mode == "preview":
                self.preview_path = temporary
                if self.player.play(temporary, headphones_only=True):
                    self.stop_button.set_sensitive(True)
                    self.set_message("Previewing on your listening output")
                return
            if mode == "save":
                audio = temporary.replace(self.library.edits_dir / f"{uuid4().hex}.wav")
                self.library.save_edit(self.path, edit, audio, board)
                self.on_change("save", self.path, f"Saved {edit['title']}")
            else:
                destination = copy_destination(self.path.parent, edit["title"])
                source_file = Gio.File.new_for_path(str(temporary))
                target_file = Gio.File.new_for_path(str(destination))
                source_file.move(target_file, Gio.FileCopyFlags.NONE, None, None)
                message = f"Saved {destination.name}"
                if board:
                    try:
                        self.library.add(*board, [destination])
                    except (OSError, GLib.Error, ValueError):
                        message += ". Could not add the copy to the soundboard."
                self.on_change("copy", destination, message)
            self.close()
        except (OSError, GLib.Error, ValueError):
            self.set_message("Could not render the clip." if mode == "preview" else "Could not save the clip.")
        finally:
            if temporary != self.preview_path:
                temporary.unlink(missing_ok=True)
            if not self.closed:
                self.update_buttons()

    def stop_preview(self, _button=None):
        self.player.stop()
        if self.preview_path is not None:
            self.preview_path.unlink(missing_ok=True)
            self.preview_path = None
        self.stop_button.set_sensitive(False)
        self.set_message("")

    def confirm_delete(self, _button):
        dialog = Adw.AlertDialog.new(
            "Delete clip?",
            f"{self.path.name}\nThe recording will go to Trash or the Deleted clips folder.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response::delete", self.trash_clip)
        dialog.present(self)

    def trash_clip(self, _dialog, _response):
        self.stop_preview()
        self.trashing = True
        self.set_can_close(False)
        self.set_message("Moving to Trash…")
        self.update_buttons()
        file = Gio.File.new_for_path(str(self.path))
        file.trash_async(GLib.PRIORITY_DEFAULT, None, self.trash_finished)

    def trash_finished(self, file, result):
        self.trashing = False
        self.set_can_close(True)
        try:
            file.trash_finish(result)
            message = "Moved clip to Trash."
        except GLib.Error as error:
            if not error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_SUPPORTED):
                self.set_message("Could not move the clip to Trash.")
                self.update_buttons()
                return
            try:
                folder = self.path.parent / "Deleted clips"
                folder.mkdir(mode=0o700, exist_ok=True)
                destination = copy_destination(folder, self.path.stem)
                file.move(Gio.File.new_for_path(str(destination)), Gio.FileCopyFlags.NONE, None, None)
            except (OSError, GLib.Error):
                self.set_message("Could not move the clip to Deleted clips.")
                self.update_buttons()
                return
            message = "Moved clip to Deleted clips."
        try:
            self.library.remove_clip(self.path)
        except (OSError, GLib.Error, ValueError):
            message += " Could not update its soundboard links."
        self.on_change("delete", self.path, message)
        self.close()

    def on_closed(self, _dialog):
        self.closed = True
        if self.job is not None:
            self.job.force_exit()
        self.stop_preview()
