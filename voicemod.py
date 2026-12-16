import json
from uuid import uuid4

import gi

gi.require_version("Soup", "3.0")

from gi.repository import Gio, GLib, Soup


DEFAULT_ENDPOINT = "ws://192.168.124.60:59129/v1"
TIMEOUT_SECONDS = 8
MAX_RETRY_SECONDS = 15
PING_INTERVAL_SECONDS = 10
PONG_TIMEOUT_SECONDS = 25


def parse_endpoint(endpoint):
    url_error = "Enter a valid ws:// or wss:// URL for the Control API."
    try:
        uri = GLib.Uri.parse(endpoint, GLib.UriFlags.NONE)
    except GLib.Error as error:
        raise ValueError(url_error) from error
    if uri.get_scheme() not in ("ws", "wss") or not uri.get_host():
        raise ValueError(url_error)
    return uri


class VoicemodClient:
    def __init__(self, on_state, on_event):
        self.on_state = on_state
        self.on_event = on_event
        self.session = Soup.Session()
        self.endpoint = None
        self.key = None
        self.connection = None
        self.cancellable = None
        self.registration_id = None
        self.timer = None
        self.pong_timer = None
        self.ready = False
        self.retry_delay = 2

    def start(self, endpoint, key):
        self.stop()
        self.endpoint = parse_endpoint(endpoint)
        self.key = key
        self.retry_delay = 2
        self.connect()

    def connect(self):
        message = Soup.Message.new_from_uri("GET", self.endpoint)
        message.add_flags(Soup.MessageFlags.NO_REDIRECT)
        self.cancellable = Gio.Cancellable()
        self.timer = GLib.timeout_add_seconds(TIMEOUT_SECONDS, self.on_timeout)
        self.on_state(False, "Connecting to Voicemod…")
        self.session.websocket_connect_async(
            message,
            None,
            None,
            GLib.PRIORITY_DEFAULT,
            self.cancellable,
            self.on_connected,
            self.cancellable,
        )

    def on_connected(self, session, result, cancellable):
        try:
            connection = session.websocket_connect_finish(result)
        except GLib.Error as error:
            if cancellable is self.cancellable:
                self.retry(f"Could not connect to Voicemod. {error.message}")
            return

        if cancellable is not self.cancellable:
            connection.close(Soup.WebsocketCloseCode.NORMAL)
            return

        self.cancellable = None
        self.connection = connection
        connection.set_max_incoming_payload_size(16 * 1024 * 1024)
        connection.set_keepalive_interval(PING_INTERVAL_SECONDS)
        connection.connect("message", self.on_message)
        connection.connect("closed", self.on_closed)
        connection.connect("pong", self.on_pong)
        self.on_pong(connection)
        self.registration_id = self.send_message("registerClient", {"clientKey": self.key})

    def send_message(self, action, payload):
        request_id = uuid4().hex
        self.connection.send_text(json.dumps({
            "id": request_id,
            "action": action,
            "payload": payload,
        }))
        return request_id

    def send(self, action, payload=None):
        if self.ready and self.connection.get_state() == Soup.WebsocketState.OPEN:
            return self.send_message(action, payload or {})
        return None

    def on_message(self, connection, data_type, data):
        if connection is not self.connection or data_type != Soup.WebsocketDataType.TEXT:
            return
        try:
            reply = json.loads(data.get_data())
        except ValueError:
            return
        if not isinstance(reply, dict):
            return

        action = reply.get("actionType") or reply.get("action") or reply.get("type")
        payload = reply.get("actionObject", reply.get("payload"))
        if not isinstance(action, str):
            return
        if not isinstance(payload, dict):
            payload = {}
        request_id = reply.get("id") or reply.get("actionID") or reply.get("actionId")
        if action == "registerClient" and not self.ready:
            if request_id is None or request_id == self.registration_id:
                self.on_registration(payload)
        elif self.ready and action != "registerClient":
            # The API also documents currentVoice next to actionObject.
            if action == "getVoices" and "currentVoice" not in payload:
                payload["currentVoice"] = reply.get("currentVoice")
            self.on_event(action, payload, request_id)

    def on_registration(self, payload):
        status = payload.get("status")
        code = status.get("code") if isinstance(status, dict) else None
        if code == 401:
            self.stop()
            self.on_state(False, "Voicemod rejected the API key (401).")
            return
        if code != 200:
            self.retry("Voicemod returned an unexpected registration status.")
            return
        self.clear_timer()
        self.ready = True
        self.retry_delay = 2
        self.on_state(True, "Connected to Voicemod")

    def on_closed(self, connection):
        if connection is self.connection:
            self.retry("Voicemod disconnected.")

    def on_pong(self, connection, _data=None):
        if connection is self.connection:
            if self.pong_timer is not None:
                GLib.source_remove(self.pong_timer)
            self.pong_timer = GLib.timeout_add_seconds(PONG_TIMEOUT_SECONDS, self.on_pong_timeout)

    def on_pong_timeout(self):
        self.pong_timer = None
        self.retry("Voicemod stopped responding.")
        return GLib.SOURCE_REMOVE

    def on_timeout(self):
        self.timer = None
        if self.connection is None:
            self.retry("Timed out connecting to Voicemod.")
        else:
            self.retry("Voicemod did not respond to registration.")
        return GLib.SOURCE_REMOVE

    def retry(self, message):
        self.close_connection()
        delay = self.retry_delay
        self.retry_delay = min(delay * 2, MAX_RETRY_SECONDS)
        self.timer = GLib.timeout_add_seconds(delay, self.reconnect)
        self.on_state(False, f"{message} Retrying in {delay} s.")

    def reconnect(self):
        self.timer = None
        self.connect()
        return GLib.SOURCE_REMOVE

    def clear_timer(self):
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None

    def close_connection(self):
        self.clear_timer()
        self.ready = False
        self.registration_id = None
        if self.pong_timer is not None:
            GLib.source_remove(self.pong_timer)
            self.pong_timer = None
        cancellable = self.cancellable
        self.cancellable = None
        if cancellable is not None:
            cancellable.cancel()
        connection = self.connection
        self.connection = None
        if connection is not None and connection.get_state() == Soup.WebsocketState.OPEN:
            connection.close(Soup.WebsocketCloseCode.NORMAL)

    def stop(self):
        self.close_connection()
        self.endpoint = None
        self.key = None
