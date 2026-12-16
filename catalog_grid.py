import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Graphene", "1.0")

from gi.repository import Gdk, Gio, GObject, Graphene, Gtk, Pango

from favorites import TYPE_LABELS


TYPE_ICONS = {
    "voice": "audio-input-microphone-symbolic",
    "sound": "audio-x-generic-symbolic",
    "soundboard": "folder-music-symbolic",
}


GRID_CSS = b"""
gridview.voicecontrol-grid {
    background: transparent;
}

gridview.voicecontrol-grid > child {
    padding: 4px;
    border-radius: 14px;
}

.voicecontrol-tile {
    background-color: alpha(@view_fg_color, 0.045);
    border-radius: 12px;
    padding: 9px 6px;
}

gridview.voicecontrol-grid > child:hover .voicecontrol-tile {
    background-color: alpha(@view_fg_color, 0.10);
}

.voicecontrol-tile.active-voice {
    box-shadow: inset 0 0 0 1px @accent_bg_color;
    background-color: alpha(@accent_bg_color, 0.14);
}

.voicecontrol-tile.unavailable {
    opacity: 0.55;
}

.voicecontrol-artwork {
    background-color: alpha(@view_fg_color, 0.08);
    border-radius: 10px;
}

.voicecontrol-favorite {
    background-color: @view_bg_color;
    color: @accent_color;
    border-radius: 10px;
    padding: 3px;
}
"""


def install_grid_style():
    provider = Gtk.CssProvider()
    provider.load_from_data(GRID_CSS)
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


class Tile(GObject.Object):
    active = GObject.Property(type=bool, default=False)
    favorite = GObject.Property(type=bool, default=False)

    def __init__(self, kind, item_id, title, enabled, artwork=None, inline_bitmap=None):
        super().__init__()
        self.kind = kind
        self.item_id = item_id
        self.title = title
        self.enabled = enabled
        self.artwork = artwork
        self.inline_bitmap = inline_bitmap

    @property
    def key(self):
        return self.kind, self.item_id


class TileView(Gtk.Box):
    def __init__(self, artwork_loader, activate, context, show_type):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        self.add_css_class("voicecontrol-tile")
        self.loader = artwork_loader
        self.activate_tile = activate
        self.context = context
        self.tile = None
        self.tile_handlers = []

        artwork = Gtk.Overlay(halign=Gtk.Align.CENTER)
        artwork.add_css_class("voicecontrol-artwork")
        frame = Gtk.Box(width_request=72, height_request=72)
        self.fallback = Gtk.Image(pixel_size=29, hexpand=True)
        self.fallback.add_css_class("dim-label")
        frame.append(self.fallback)
        artwork.set_child(frame)

        self.picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
        self.picture.set_can_target(False)
        self.picture.connect("notify::paintable", self.update_fallback)
        artwork.add_overlay(self.picture)
        artwork.set_clip_overlay(self.picture, True)
        self.star = Gtk.Image(
            icon_name="starred-symbolic", halign=Gtk.Align.END, valign=Gtk.Align.START,
            can_target=False, margin_top=3, margin_end=3,
        )
        self.star.add_css_class("voicecontrol-favorite")
        artwork.add_overlay(self.star)
        self.append(artwork)

        self.title = Gtk.Label(
            ellipsize=Pango.EllipsizeMode.END, width_chars=11, max_width_chars=17
        )
        self.title.add_css_class("caption")
        self.append(self.title)
        self.kind = Gtk.Label(visible=show_type)
        self.kind.add_css_class("caption")
        self.kind.add_css_class("dim-label")
        self.append(self.kind)
        self.connect("map", self.watch_artwork)
        self.connect("unmap", self.unwatch_artwork)
        primary_click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        primary_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        primary_click.connect("released", self.on_click)
        self.add_controller(primary_click)
        secondary_click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        secondary_click.connect("pressed", self.on_context)
        self.add_controller(secondary_click)

    def bind(self, tile):
        self.tile = tile
        self.title.set_text(tile.title)
        self.kind.set_text(TYPE_LABELS[tile.kind])
        self.fallback.set_from_icon_name(TYPE_ICONS[tile.kind])
        if tile.enabled:
            self.remove_css_class("unavailable")
        else:
            self.add_css_class("unavailable")
        self.tile_handlers = [
            tile.connect("notify::active", self.update_state),
            tile.connect("notify::favorite", self.update_state),
        ]
        self.update_state(tile)
        if self.get_mapped():
            self.watch_artwork()

    def unbind(self):
        self.unwatch_artwork()
        for handler in self.tile_handlers:
            self.tile.disconnect(handler)
        self.tile_handlers.clear()
        self.tile = None

    def update_state(self, tile, _property=None):
        title = tile.title
        if tile.active:
            self.add_css_class("active-voice")
            title += " · Active"
        else:
            self.remove_css_class("active-voice")
        self.star.set_visible(tile.favorite)
        if tile.favorite:
            title += " · Favorite"
        if not tile.enabled:
            title += " · Unavailable"
        self.set_tooltip_text(title)
        self.update_property([Gtk.AccessibleProperty.LABEL], [title])

    def update_fallback(self, picture, _property):
        self.fallback.set_visible(picture.get_paintable() is None)

    def watch_artwork(self, _view=None):
        if self.tile is not None and self.tile.artwork is not None:
            self.loader.watch(self.tile.artwork, self.picture, self.tile.inline_bitmap)

    def unwatch_artwork(self, _view=None):
        if self.tile is not None and self.tile.artwork is not None:
            self.loader.unwatch(self.tile.artwork, self.picture)

    def on_click(self, gesture, _n_press, x, y):
        tile = self.tile
        if tile is not None and tile.kind == "sound" and tile.enabled:
            # GridView ignores consecutive clicks in the same multi-click sequence.
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            if self.contains(x, y):
                self.activate_tile(tile)

    def on_context(self, gesture, _n_press, x, y):
        if self.tile is not None:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.context(self, self.tile, x, y)


class CatalogGrid(Gtk.Stack):
    def __init__(self, artwork_loader, activate, context, show_type=False):
        super().__init__(vexpand=True)
        self.artwork_loader = artwork_loader
        self.activate_tile = activate
        self.tile_context = context
        self.show_type = show_type
        self.items = Gio.ListStore.new(Tile)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.setup_item)
        factory.connect("bind", self.bind_item)
        factory.connect("unbind", self.unbind_item)
        self.view = Gtk.GridView(
            model=Gtk.NoSelection.new(self.items),
            factory=factory,
            single_click_activate=True,
            min_columns=1,
            max_columns=12,
        )
        self.view.add_css_class("voicecontrol-grid")
        self.view.connect("activate", self.on_activate)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.scroller.set_child(self.view)
        self.add_named(self.scroller, "grid")

        self.empty = Gtk.Label(wrap=True, valign=Gtk.Align.START, margin_top=22)
        self.empty.add_css_class("dim-label")
        self.add_named(self.empty, "empty")

    def set_items(self, items, empty_message, reset_scroll=True):
        self.items.splice(0, self.items.get_n_items(), items)
        self.empty.set_text(empty_message)
        self.set_visible_child_name("grid" if items else "empty")
        if reset_scroll:
            self.scroller.get_vadjustment().set_value(0)

    def setup_item(self, _factory, list_item):
        list_item.set_child(
            TileView(self.artwork_loader, self.activate_tile, self.open_context, self.show_type)
        )

    def bind_item(self, _factory, list_item):
        tile = list_item.get_item()
        list_item.get_child().bind(tile)
        list_item.set_activatable(tile.enabled)

    def unbind_item(self, _factory, list_item):
        list_item.get_child().unbind()

    def on_activate(self, _view, position):
        tile = self.items.get_item(position)
        if tile is not None and tile.enabled:
            self.activate_tile(tile)

    def open_context(self, tile_view, tile, x, y):
        point = Graphene.Point()
        point.init(x, y)
        ok, position = tile_view.compute_point(self.view, point)
        if ok:
            self.tile_context(self.view, tile, position.x, position.y)
