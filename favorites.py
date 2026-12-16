import json
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Gdk, Gio, GLib, Gtk


TYPE_LABELS = {"voice": "Voice", "sound": "Sound", "soundboard": "Soundboard"}


class Favorites:
    def __init__(self):
        self.path = Path(GLib.get_user_config_dir()) / "voicecontrol" / "favorites.json"
        self.entries = {}
        self.load_failed = False
        try:
            entries = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(entries, list):
                raise ValueError("Expected a favorites list")
            for entry in entries:
                kind, item_id, title = entry["kind"], entry["id"], entry["title"]
                if kind not in TYPE_LABELS or not isinstance(item_id, str) or not item_id:
                    raise ValueError("Invalid favorite")
                if not isinstance(title, str):
                    raise ValueError("Invalid favorite title")
                self.entries[kind, item_id] = title
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            self.entries.clear()
            self.load_failed = True

    def toggle(self, key, title):
        if self.load_failed:
            raise ValueError("Could not read your saved Favorites.")
        entries = self.entries.copy()
        added = key not in entries
        if added:
            entries[key] = title
        else:
            del entries[key]
        records = [
            {"kind": kind, "id": item_id, "title": name}
            for (kind, item_id), name in entries.items()
        ]
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        file = Gio.File.new_for_path(str(self.path))
        data = (json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        file.replace_contents(data, None, False, Gio.FileCreateFlags.PRIVATE, None)
        self.entries = entries
        return added


class FavoriteMenu(Gtk.Popover):
    def __init__(self, toggle):
        super().__init__(has_arrow=False)
        self.toggle = toggle
        self.tile = None
        self.remove = None
        self.adjust_gain = None
        self.edit = None
        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.edit_button = Gtk.Button(label="Edit")
        self.edit_button.add_css_class("flat")
        self.edit_button.connect("clicked", self.on_edit)
        actions.append(self.edit_button)
        self.button = Gtk.Button()
        self.button.add_css_class("flat")
        self.button.connect("clicked", self.on_activate)
        actions.append(self.button)
        self.gain_button = Gtk.Button(label="Receiver gain…")
        self.gain_button.add_css_class("flat")
        self.gain_button.connect("clicked", self.on_adjust_gain)
        actions.append(self.gain_button)
        self.remove_button = Gtk.Button(label="Remove from this board")
        self.remove_button.add_css_class("flat")
        self.remove_button.connect("clicked", self.on_remove)
        actions.append(self.remove_button)
        self.set_child(actions)
        self.connect("closed", self.on_closed)

    def open_for(self, anchor, tile, x, y, remove=None, adjust_gain=None, edit=None):
        self.dismiss()
        self.tile = tile
        self.remove = remove
        self.adjust_gain = adjust_gain
        self.edit = edit
        self.button.set_label("Remove from Favorites" if tile.favorite else "Add to Favorites")
        self.remove_button.set_visible(remove is not None)
        self.gain_button.set_visible(adjust_gain is not None)
        self.edit_button.set_visible(edit is not None)
        self.set_parent(anchor)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        self.set_pointing_to(rect)
        self.popup()

    def on_activate(self, _button):
        tile = self.tile
        self.dismiss()
        if tile is not None:
            self.toggle(tile)

    def on_remove(self, _button):
        remove = self.remove
        self.dismiss()
        if remove is not None:
            remove()

    def on_adjust_gain(self, _button):
        adjust_gain = self.adjust_gain
        self.dismiss()
        if adjust_gain is not None:
            adjust_gain()

    def on_edit(self, _button):
        edit = self.edit
        self.dismiss()
        if edit is not None:
            edit()

    def on_closed(self, _popover):
        if self.get_parent() is not None:
            self.unparent()
        self.tile = None
        self.remove = None
        self.adjust_gain = None
        self.edit = None

    def dismiss(self):
        if self.get_parent() is not None:
            self.popdown()
            self.on_closed(self)
