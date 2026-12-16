from dataclasses import dataclass
import json
import math
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gio, GLib, Gtk


def number(value):
    if type(value) in (int, float) and -math.inf < value < math.inf:
        try:
            return float(value)
        except OverflowError:
            return None
    return None


@dataclass(frozen=True)
class Parameter:
    title: str
    minimum: float
    maximum: float
    value: float
    default: float | None
    normalized: bool
    is_switch: bool
    order: float


def parameter_entries(raw):
    groups = raw if isinstance(raw, list) else [raw]
    for group in groups:
        if not isinstance(group, dict):
            continue
        # Newer versions put the parameter name inside each record.
        name = group.get("name", group.get("Name"))
        if isinstance(name, str):
            yield name, group
        else:
            yield from group.items()


def voice_parameters(payload):
    raw = payload.get("parameters", payload.get("Parameters"))
    parameters = {}
    for name, properties in parameter_entries(raw):
        if not name.strip() or not isinstance(properties, dict):
            continue
        fields = {key.lower(): value for key, value in properties.items()}
        order = number(fields.get("displayorder"))
        controller = fields.get("typecontroller", 0)
        if controller not in (0, 1) or (order is not None and order < 0):
            continue
        minimum = number(fields.get("minvalue"))
        maximum = number(fields.get("maxvalue"))
        value = number(fields.get("value"))
        if None in (minimum, maximum, value) or minimum >= maximum:
            continue
        if number((maximum - minimum) / 100) in (None, 0):
            continue
        default = number(fields.get("default"))
        if default is not None and not minimum <= default <= maximum:
            default = None
        title = fields.get("name")
        if not isinstance(title, str) or not title.strip():
            title = name
        parameters[name] = Parameter(
            title.lstrip("_ ") or name, minimum, maximum, value, default,
            fields.get("displaynormalized") == 1, controller == 1,
            order if order is not None else math.inf,
        )
    return dict(sorted(parameters.items(), key=lambda entry: entry[1].order))


class SavedVoice:
    def __init__(self, notify):
        self.notify = notify
        self.path = Path(GLib.get_user_config_dir()) / "voicecontrol" / "voice.json"
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError("Invalid voice settings")
        except FileNotFoundError:
            saved = {}
        except (OSError, ValueError):
            self.notify("Could not read the saved voice settings.")
            saved = {}

        self.restore = saved.get("restore") is not False
        voice_id = saved.get("voice_id")
        self.voice_id = voice_id if isinstance(voice_id, str) and voice_id else None
        values = saved.get("parameters")
        self.values = {}
        if isinstance(values, dict):
            for name, value in values.items():
                if (valid := number(value)) is not None:
                    self.values[name] = valid

    def save(self, *, restore=None, voice_id=None, values=None):
        restore = self.restore if restore is None else restore
        voice_id = self.voice_id if voice_id is None else voice_id
        values = self.values if values is None else values
        if (restore, voice_id, values) == (self.restore, self.voice_id, self.values):
            return True
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            saved = {"restore": restore, "voice_id": voice_id, "parameters": values}
            data = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode()
            file = Gio.File.new_for_path(str(self.path))
            file.replace_contents(data, None, False, Gio.FileCreateFlags.PRIVATE, None)
        except (OSError, GLib.Error):
            self.notify("Could not save the voice settings.")
            return False
        self.restore, self.voice_id, self.values = restore, voice_id, values
        return True

    def remember(self, voice_id, parameters, edited=None):
        if edited is not None and voice_id == self.voice_id:
            values = {**self.values, edited: parameters[edited].value}
        else:
            values = {name: parameter.value for name, parameter in parameters.items()}
        self.save(voice_id=voice_id, values=values)


class ParameterRow(Gtk.Box):
    def __init__(self, name, parameter, edit):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.parameter = parameter
        title = parameter.title
        heading = Gtk.Box(spacing=4)
        label = Gtk.Label(label=title, xalign=0, wrap=True, hexpand=True)
        heading.append(label)
        reset = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text=f"Reset {title}")
        reset.add_css_class("flat")
        reset.set_visible(parameter.default is not None)
        reset.connect("clicked", lambda _button: self.show_value(parameter.default))
        self.append(heading)

        if parameter.is_switch:
            self.control = Gtk.Switch(valign=Gtk.Align.CENTER)
            self.handler = self.control.connect(
                "notify::active", lambda switch, _prop: edit(
                    name, parameter.maximum if switch.get_active() else parameter.minimum
                )
            )
            heading.append(reset)
            heading.append(self.control)
        else:
            self.control = self.build_scale(parameter)
            self.control.set_hexpand(True)
            self.handler = self.control.connect(
                "value-changed", lambda scale: edit(name, scale.get_value())
            )
            adjustment = Gtk.Box(spacing=4)
            adjustment.append(self.control)
            adjustment.append(reset)
            self.append(adjustment)
        self.control.update_property([Gtk.AccessibleProperty.LABEL], [title])
        self.set_value(parameter.value)

    def build_scale(self, parameter):
        span = parameter.maximum - parameter.minimum
        scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, parameter.minimum, parameter.maximum, span / 100
        )
        scale.set_digits(-1)
        scale.set_draw_value(True)
        scale.set_value_pos(Gtk.PositionType.RIGHT)
        if parameter.normalized:
            scale.set_format_value_func(
                lambda _scale, value: f"{100 * ((value - parameter.minimum) / span):.0f}%"
            )
        else:
            scale.set_format_value_func(lambda _scale, value: f"{value:.5g}")
        return scale

    def show_value(self, value):
        if self.parameter.is_switch:
            self.control.set_active(value >= self.parameter.maximum)
        else:
            self.control.set_value(value)

    def set_value(self, value):
        with self.control.handler_block(self.handler):
            self.show_value(value)


class VoiceSettings(Gtk.Box):
    def __init__(self, send, notify, close):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.send = send
        self.notify = notify
        self.saved = SavedVoice(notify)
        self.connected = False
        self.voice_id = None
        self.selection = None
        self.restore_on_read = False
        self.read_request = None
        self.write_request = None
        self.timeout = None
        self.debounce = None
        self.edits = {}
        self.rows = {}

        heading = Gtk.Box(spacing=4, margin_start=12, margin_end=8)
        title = Gtk.Label(label="Voice settings", xalign=0, hexpand=True)
        title.add_css_class("heading")
        heading.append(title)
        self.reload = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh voice settings")
        self.reload.add_css_class("flat")
        self.reload.connect("clicked", lambda _button: self.refresh())
        heading.append(self.reload)
        dismiss = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Hide voice settings")
        dismiss.add_css_class("flat")
        dismiss.connect("clicked", lambda _button: close())
        heading.append(dismiss)
        self.append(heading)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_start=12, margin_end=12)
        self.title = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.title.add_css_class("title-3")
        panel.append(self.title)
        self.status = Gtk.Label(xalign=0, wrap=True)
        self.status.add_css_class("dim-label")
        panel.append(self.status)
        self.controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_bottom=10)
        panel.append(self.controls)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        scroll.set_child(panel)
        self.append(scroll)
        self.reset(False)

    def cancel_timeout(self):
        if self.timeout is not None:
            GLib.source_remove(self.timeout)
            self.timeout = None

    def cancel_requests(self):
        self.cancel_timeout()
        if self.debounce is not None:
            GLib.source_remove(self.debounce)
            self.debounce = None
        self.read_request = None
        self.write_request = None
        self.edits.clear()

    def reset(self, connected):
        self.connected = connected
        self.voice_id = None
        self.selection = None
        self.restore_on_read = False
        self.set_title("")
        self.cancel_requests()
        self.clear_rows()
        self.status.set_text("Loading voice settings…" if connected else "Connect to Voicemod to edit voices.")
        self.reload.set_sensitive(connected)

    def clear_rows(self):
        for row in self.rows.values():
            self.controls.remove(row)
        self.rows.clear()
        self.status.set_visible(True)

    def set_title(self, title):
        self.title.set_text(title)
        self.title.set_visible(bool(title))

    def note_voice(self, voice_id, title):
        if self.selection is not None and voice_id != self.selection[0]:
            return
        self.set_title(title)
        if self.voice_id != voice_id:
            waiting_for_voice = (
                self.selection is None and self.voice_id is None and self.read_request is not None
            )
            self.voice_id = voice_id
            if not waiting_for_voice:
                self.refresh()

    def start_session(self):
        self.restore_on_read = self.saved.restore and self.saved.voice_id is not None
        self.refresh()

    def select(self, voice_id, title, *, restoring=False):
        if not self.send("loadVoice", {"voiceID": voice_id}):
            return
        self.restore_on_read = False
        self.selection = (voice_id, restoring)
        self.voice_id = None
        self.set_title(title)
        self.refresh()

    def refresh(self):
        self.cancel_requests()
        self.clear_rows()
        self.read_request = self.send("getCurrentVoice")
        self.reload.set_sensitive(False)
        if self.read_request is None:
            self.status.set_text("Connect to Voicemod to edit voices.")
        else:
            self.status.set_text("Loading voice settings…")
            self.timeout = GLib.timeout_add_seconds(4, self.on_timeout)

    def receive_voice(self, voice_id, title, payload, request_id):
        if self.read_request is None or (request_id is not None and request_id != self.read_request):
            return False
        if request_id is None and self.voice_id not in (None, voice_id):
            return False
        if self.selection is not None and voice_id != self.selection[0]:
            return False
        self.cancel_requests()
        restoring = self.restore_on_read or (self.selection is not None and self.selection[1])
        selected_here = self.selection is not None and not restoring
        self.restore_on_read = False
        self.selection = None
        self.voice_id = voice_id
        self.set_title(title)
        if restoring and voice_id != self.saved.voice_id:
            self.select(self.saved.voice_id, "", restoring=True)
            return True

        parameters = voice_parameters(payload)
        for name, parameter in parameters.items():
            row = ParameterRow(name, parameter, self.queue_edit)
            self.rows[name] = row
            self.controls.append(row)
        self.status.set_text("This voice has no editable settings.")
        self.status.set_visible(not self.rows)
        if restoring:
            self.restore_parameters(parameters)
        elif selected_here or self.saved.voice_id is None:
            self.saved.remember(voice_id, parameters)
        self.reload.set_sensitive(self.write_request is None)
        return True

    def restore_parameters(self, parameters):
        for name, parameter in parameters.items():
            saved = self.saved.values.get(name)
            if (saved is not None and parameter.minimum <= saved <= parameter.maximum
                    and not math.isclose(parameter.value, saved, abs_tol=1e-6)):
                self.rows[name].set_value(saved)
                self.edits[name] = (saved, False)
        self.send_edits()

    def queue_edit(self, name, value):
        self.edits[name] = (value, True)
        self.reload.set_sensitive(False)
        if self.debounce is not None:
            GLib.source_remove(self.debounce)
        self.debounce = GLib.timeout_add(150, self.send_edits)

    def send_edits(self):
        self.debounce = None
        if self.write_request is None and self.edits:
            name = next(iter(self.edits))
            value, remember = self.edits.pop(name)
            request_id = self.send("setCurrentVoiceParameter", {
                "parameterName": name,
                "parameterValue": {"value": value},
            })
            if request_id is not None:
                self.write_request = (request_id, name, value, remember)
                self.timeout = GLib.timeout_add_seconds(4, self.on_timeout)
            else:
                self.reset(False)
        return GLib.SOURCE_REMOVE

    def receive_edit(self, voice_id, payload, request_id):
        if self.write_request is None or voice_id != self.voice_id:
            return
        pending_id, name, value, remember = self.write_request
        if request_id is not None and request_id != pending_id:
            return
        parameters = voice_parameters(payload)
        updated = parameters.get(name)
        if request_id is None and (updated is None or not math.isclose(updated.value, value, abs_tol=1e-6)):
            return
        self.cancel_timeout()
        self.write_request = None
        if updated is None:
            self.notify("Voicemod didn’t return the edited voice setting.")
            self.refresh()
            return
        if remember:
            self.saved.remember(voice_id, parameters, name)
        for key, parameter in parameters.items():
            if key in self.rows and key not in self.edits:
                self.rows[key].set_value(parameter.value)
        if self.debounce is None:
            self.send_edits()
        self.reload.set_sensitive(self.write_request is None and not self.edits)

    def on_timeout(self):
        self.timeout = None
        if self.write_request is not None:
            self.notify("Voicemod didn’t confirm the voice setting change.")
            self.refresh()
        elif self.selection is not None:
            _, restoring = self.selection
            self.selection = None
            self.notify("Could not restore the saved voice." if restoring else "Voicemod didn’t load the selected voice.")
            self.refresh()
        else:
            self.read_request = None
            self.restore_on_read = False
            self.status.set_text("Voicemod didn’t send voice settings. Refresh to try again.")
            self.reload.set_sensitive(self.connected)
        return GLib.SOURCE_REMOVE
