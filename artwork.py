import base64
from collections import OrderedDict
from dataclasses import dataclass

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Soup", "3.0")

from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Soup


MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_CACHED_IMAGES = 256
MAX_REQUESTS = 6
THUMBNAIL_SIZE = 160


def image_url(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        uri = GLib.Uri.parse(value, GLib.UriFlags.NONE)
    except GLib.Error:
        return None
    if (
        uri.get_scheme() == "https"
        and uri.get_host() == "content-storage.voicemod.net"
        and uri.get_port() in (-1, 443)
        and uri.get_userinfo() is None
    ):
        return value
    return None


def decode_image(data):
    if not 0 < data.get_size() <= MAX_IMAGE_BYTES:
        return None
    try:
        stream = Gio.MemoryInputStream.new_from_bytes(data)
        pixbuf = GdkPixbuf.Pixbuf.new_from_stream_at_scale(
            stream, THUMBNAIL_SIZE, THUMBNAIL_SIZE, True, None
        )
    except GLib.Error:
        return None
    return Gdk.Texture.new_for_pixbuf(pixbuf) if pixbuf else None


def decode_bitmap(encoded):
    if not isinstance(encoded, str) or len(encoded) > 3 * MAX_IMAGE_BYTES // 2:
        return None
    if encoded.startswith("data:image/"):
        encoded = encoded.partition(",")[2]
    try:
        data = GLib.Bytes.new(base64.b64decode(encoded, validate=True))
    except ValueError:
        return None
    return decode_image(data)


@dataclass(frozen=True)
class Artwork:
    id_field: str
    item_id: str
    checksum: str | None = None
    url: str | None = None


@dataclass
class PendingArtwork:
    request_id: str | None = None
    timer: int | None = None
    cancellable: Gio.Cancellable | None = None


class ArtworkLoader:
    def __init__(self, client):
        self.client = client
        self.http = Soup.Session(timeout=5)
        self.cache = OrderedDict()
        self.watched = {}
        self.pending = {}
        self.idle = None

    def watch(self, artwork, picture, inline_bitmap):
        self.watched.setdefault(artwork, set()).add(picture)
        if artwork in self.cache:
            self.cache.move_to_end(artwork)
            picture.set_paintable(self.cache[artwork])
        elif inline_bitmap and (texture := decode_bitmap(inline_bitmap)) is not None:
            self.complete(artwork, texture)
        else:
            self.schedule()

    def unwatch(self, artwork, picture):
        pictures = self.watched.get(artwork)
        if pictures is not None:
            pictures.discard(picture)
            if not pictures:
                del self.watched[artwork]
                if len(self.cache) > MAX_CACHED_IMAGES:
                    self.cache.pop(artwork, None)
        picture.set_paintable(None)

    def schedule(self):
        if self.idle is None:
            self.idle = GLib.idle_add(self.load_visible)

    def load_visible(self):
        self.idle = None
        # Try tiles with a known image URL or checksum before speculative bitmap requests.
        for artwork in sorted(self.watched, key=lambda item: not (item.url or item.checksum)):
            if len(self.pending) >= MAX_REQUESTS or not self.client.ready:
                break
            if artwork in self.cache or artwork in self.pending:
                continue
            if artwork.url:
                self.fetch_image(artwork)
            else:
                self.request_bitmap(artwork)
        return GLib.SOURCE_REMOVE

    def fetch_image(self, artwork):
        message = Soup.Message.new("GET", artwork.url)
        message.add_flags(Soup.MessageFlags.NO_REDIRECT)
        request = PendingArtwork(cancellable=Gio.Cancellable())
        self.pending[artwork] = request
        message.connect("got-headers", self.check_image_headers, request.cancellable)
        self.http.send_and_read_async(
            message, GLib.PRIORITY_DEFAULT, request.cancellable,
            self.image_downloaded, (artwork, request, message),
        )

    def check_image_headers(self, message, cancellable):
        if message.get_response_headers().get_content_length() > MAX_IMAGE_BYTES:
            cancellable.cancel()

    def image_downloaded(self, session, result, context):
        artwork, request, message = context
        try:
            data = session.send_and_read_finish(result)
        except GLib.Error:
            data = None
        if self.pending.get(artwork) is not request:
            return
        if data is not None and message.get_status() == Soup.Status.OK:
            texture = decode_image(data)
            if texture is not None:
                self.complete(artwork, texture)
                return
        del self.pending[artwork]
        if artwork not in self.watched:
            self.schedule()
            return
        if self.request_bitmap(artwork):
            return
        self.complete(artwork, None)

    def request_bitmap(self, artwork):
        request_id = self.client.send("getBitmap", {artwork.id_field: artwork.item_id})
        if not request_id:
            return False
        timer = GLib.timeout_add_seconds(4, self.bitmap_timed_out, artwork)
        self.pending[artwork] = PendingArtwork(request_id=request_id, timer=timer)
        return True

    def receive_bitmap(self, payload, request_id):
        for artwork, request in self.pending.items():
            if request.request_id is None:
                continue
            if request_id:
                matches = request.request_id == request_id
            else:
                matches = payload.get(artwork.id_field) == artwork.item_id
            if matches:
                self.complete(artwork, self.extract_bitmap(payload, artwork.id_field))
                return

    def extract_bitmap(self, payload, id_field):
        result = payload.get("result", payload)
        if not isinstance(result, dict):
            return None
        fields = ("image", "default") if id_field == "memeId" else ("transparent", "default")
        for field in fields:
            texture = decode_bitmap(result.get(field))
            if texture is not None:
                return texture
        return None

    def bitmap_timed_out(self, artwork):
        self.pending.pop(artwork)
        self.complete(artwork, None)
        return GLib.SOURCE_REMOVE

    def complete(self, artwork, texture):
        request = self.pending.pop(artwork, None)
        if request is not None and request.timer is not None:
            GLib.source_remove(request.timer)
        self.cache[artwork] = texture
        self.cache.move_to_end(artwork)
        if len(self.cache) > MAX_CACHED_IMAGES:
            oldest = next((item for item in self.cache if item not in self.watched), None)
            if oldest is not None:
                del self.cache[oldest]
        for picture in self.watched.get(artwork, ()):
            picture.set_paintable(texture)
        self.schedule()

    def reset(self):
        if self.idle is not None:
            GLib.source_remove(self.idle)
            self.idle = None
        pending = list(self.pending.values())
        self.pending.clear()
        for request in pending:
            if request.timer is not None:
                GLib.source_remove(request.timer)
            if request.cancellable is not None:
                request.cancellable.cancel()
        for pictures in self.watched.values():
            for picture in pictures:
                picture.set_paintable(None)
        self.watched.clear()
        self.cache.clear()
