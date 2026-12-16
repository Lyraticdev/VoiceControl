from collections import Counter
import json
from pathlib import Path
import shutil

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, GLib, Gtk


NORMAL_VOLUME = 65536
MAX_VOLUME_PERCENT = 200
MONITOR_STREAM_NAME = "Voicemod-Monitoring"
DEFAULT_RECEIVER = "voicemod"


def run_pactl(binary, arguments, callback):
    flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE
    try:
        process = Gio.Subprocess.new([binary, *arguments], flags)
    except GLib.Error:
        callback(None)
        return

    def finished(process, result):
        try:
            _, output, _ = process.communicate_utf8_finish(result)
        except GLib.Error:
            callback(None)
        else:
            callback(output if process.get_successful() else None)

    process.communicate_utf8_async(None, None, finished)


def pactl_records(output):
    try:
        records = json.loads(output) if output is not None else None
    except ValueError:
        return None
    if isinstance(records, list):
        return [record for record in records if isinstance(record, dict)]
    return None


class ClipRouting:
    def __init__(self):
        self.path = Path(GLib.get_user_config_dir()) / "voicecontrol" / "clip-routing.json"
        self.outputs = {"receiver": DEFAULT_RECEIVER, "monitor": None}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(saved, dict):
            for kind, default in self.outputs.items():
                name = saved.get(kind, default)
                if name is None or (isinstance(name, str) and name and not name.startswith("@")):
                    self.outputs[kind] = name

    def save_output(self, kind, name):
        outputs = {**self.outputs, kind: name}
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        file = Gio.File.new_for_path(str(self.path))
        data = (json.dumps(outputs, indent=2) + "\n").encode("utf-8")
        file.replace_contents(data, None, False, Gio.FileCreateFlags.PRIVATE, None)
        self.outputs = outputs


class ClipOutputRow(Adw.ComboRow):
    def __init__(self, title, subtitle, routing, kind, defaults, notify):
        super().__init__(title=title, subtitle=subtitle, use_markup=False)
        self.routing = routing
        self.kind = kind
        self.defaults = defaults
        self.notify_user = notify
        self.names = []
        self.options = {}
        self.selected_handler = self.connect("notify::selected", self.output_changed)
        self.set_outputs({})

    def set_outputs(self, available):
        options = dict(self.defaults)
        for name, label in available.items():
            options.setdefault(name, label)
        selected = self.routing.outputs[self.kind]
        if selected not in options:
            options[selected] = f"{selected} (unavailable)"
        with self.handler_block(self.selected_handler):
            if list(options.items()) != list(self.options.items()):
                self.options = options
                self.names = list(options)
                self.set_model(Gtk.StringList.new(list(options.values())))
            self.set_selected(self.names.index(selected))

    def output_changed(self, _row, _property):
        index = self.get_selected()
        if index >= len(self.names):
            return
        name = self.names[index]
        previous = self.routing.outputs[self.kind]
        if name == previous:
            return
        try:
            self.routing.save_output(self.kind, name)
        except (OSError, GLib.Error):
            with self.handler_block(self.selected_handler):
                self.set_selected(self.names.index(previous))
            self.notify_user("Could not save the clip output.")


class AudioLevel(Adw.ActionRow):
    def __init__(self, binary, title, description, kind, name, command):
        super().__init__(title=title, subtitle=description)
        self.binary = binary
        self.description = description
        self.kind = kind
        self.name = name
        self.command = command
        self.busy = False
        self.closed = False
        self.debounce = None
        self.requested = None

        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, MAX_VOLUME_PERCENT, 1)
        self.scale.set_size_request(145, -1)
        self.scale.set_valign(Gtk.Align.CENTER)
        self.scale.set_draw_value(True)
        self.scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.scale.set_format_value_func(lambda _scale, value: f"{value:.0f}%")
        self.scale.add_mark(100, Gtk.PositionType.BOTTOM, "100%")
        self.scale.set_sensitive(False)
        self.scale.update_property([Gtk.AccessibleProperty.LABEL], [title])
        self.value_handler = self.scale.connect("value-changed", self.on_value_changed)
        self.add_suffix(self.scale)

    def refresh(self):
        if self.closed or self.busy or self.debounce is not None:
            return
        if self.binary is None:
            self.set_subtitle("Requires pactl")
            return
        self.busy = True
        run_pactl(self.binary, ["--format=json", "list", self.kind], self.on_list)

    def on_list(self, output):
        self.busy = False
        if self.closed or self.debounce is not None:
            return
        devices = pactl_records(output)
        if devices is None:
            self.show_unavailable("Local audio unavailable")
            return

        if self.kind == "sink-inputs":
            matches = [
                device for device in devices
                if device.get("properties", {}).get("media.name") == self.name
            ]
        else:
            matches = [device for device in devices if device.get("name") == self.name]
        if len(matches) != 1:
            message = "Multiple matching streams" if matches else f"{self.description} unavailable"
            self.show_unavailable(message)
            return

        device = matches[0]
        target = str(device["index"]) if self.kind == "sink-inputs" else self.name
        channels = [channel["value"] for channel in device.get("volume", {}).values()]
        if not channels:
            self.show_unavailable("Volume unavailable")
            return
        peak = max(channels)

        if self.requested is not None:
            # Apply one gain to all channels so an existing stereo balance is preserved.
            volume = round(self.requested * NORMAL_VOLUME / 100)
            self.requested = None
            gains = [str(round(volume * channel / peak) if peak else volume) for channel in channels]
            if gains != [str(channel) for channel in channels]:
                self.busy = True
                run_pactl(self.binary, [self.command, target, *gains], self.on_written)
                return

        percent = round(100 * peak / NORMAL_VOLUME)
        with self.scale.handler_block(self.value_handler):
            self.scale.set_range(0, max(MAX_VOLUME_PERCENT, percent))
            self.scale.set_value(percent)
        self.scale.set_sensitive(True)
        self.set_subtitle("Muted in the system mixer" if device.get("mute") else self.description)

    def show_unavailable(self, message):
        self.requested = None
        self.scale.set_sensitive(False)
        self.set_subtitle(message)

    def on_written(self, output):
        self.busy = False
        if self.closed:
            return
        if output is None:
            self.set_subtitle("Could not change this level")
        if self.requested is not None or (output is not None and self.get_mapped()):
            self.refresh()

    def on_value_changed(self, scale):
        if not scale.get_sensitive() or self.closed:
            return
        self.requested = round(scale.get_value())
        if self.debounce is not None:
            GLib.source_remove(self.debounce)
        self.debounce = GLib.timeout_add(120, self.apply_change)

    def apply_change(self):
        self.debounce = None
        self.refresh()
        return GLib.SOURCE_REMOVE

    def stop(self):
        self.closed = True
        self.requested = None
        if self.debounce is not None:
            GLib.source_remove(self.debounce)
            self.debounce = None


class AudioLevels(Adw.PreferencesGroup):
    def __init__(self, routing, notify):
        super().__init__()
        self.binary = shutil.which("pactl")
        self.receiver_output = ClipOutputRow(
            "Send clips to", "Choose the playback device that feeds your chat microphone.",
            routing, "receiver", {DEFAULT_RECEIVER: "Voicemod (default)", None: "Listening output only"},
            notify,
        )
        self.monitor_output = ClipOutputRow(
            "Listen on", "Choose where you hear local clips and previews.",
            routing, "monitor", {None: "System default"}, notify,
        )
        for row in (self.receiver_output, self.monitor_output):
            row.set_sensitive(self.binary is not None)
            self.add(row)
        self.playback = AudioLevel(
            self.binary, "For me", "Voicemod monitoring",
            "sink-inputs", MONITOR_STREAM_NAME, "set-sink-input-volume",
        )
        self.microphone = AudioLevel(
            self.binary, "Mic output", "Voicemod mic fed to other apps",
            "sources", "voicemod_mic", "set-source-volume",
        )
        self.add(self.playback)
        self.add(self.microphone)
        self.loading_outputs = False
        self.closed = False
        self.poll_timer = None
        self.connect("map", self.on_open)
        self.connect("unmap", self.on_close)

    def on_open(self, _group):
        self.refresh()
        self.poll_timer = GLib.timeout_add_seconds(2, self.refresh)

    def refresh(self):
        if self.binary is not None and not self.loading_outputs:
            self.loading_outputs = True
            run_pactl(self.binary, ["--format=json", "list", "sinks"], self.on_outputs)
        self.playback.refresh()
        self.microphone.refresh()
        return GLib.SOURCE_CONTINUE

    def on_outputs(self, output):
        self.loading_outputs = False
        sinks = pactl_records(output)
        if self.closed or sinks is None:
            return
        available = {
            sink["name"]: sink.get("description") or sink["name"]
            for sink in sinks if isinstance(sink.get("name"), str) and sink["name"]
        }
        descriptions = Counter(available.values())
        available = {
            name: f"{label} ({name})" if descriptions[label] > 1 else label
            for name, label in available.items()
        }
        available = dict(sorted(available.items(), key=lambda item: item[1].casefold()))
        self.receiver_output.set_outputs(available)
        self.monitor_output.set_outputs(available)

    def on_close(self, _group):
        if self.poll_timer is not None:
            GLib.source_remove(self.poll_timer)
            self.poll_timer = None

    def stop(self):
        self.closed = True
        self.on_close(self)
        self.playback.stop()
        self.microphone.stop()
