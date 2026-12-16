import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from gi.repository import Gio, GLib

from audio_levels import (
    DEFAULT_RECEIVER,
    MAX_VOLUME_PERCENT,
    MONITOR_STREAM_NAME,
    NORMAL_VOLUME,
    pactl_records,
    run_pactl,
)


MAX_RECEIVER_GAIN = 500
RECEIVER_PEAK_LIMIT = 0.5
ROUTING_TTL = GLib.USEC_PER_SEC


def receiver_filter(gain):
    return (
        "aformat=sample_rates=48000:channel_layouts=stereo,"
        f"alimiter=level_in={gain / 100:g}:limit={RECEIVER_PEAK_LIMIT}:level=0:latency=1"
    )

class LocalSoundboards:
    def __init__(self):
        self.path = Path(GLib.get_user_config_dir()) / "voicecontrol" / "local-soundboards.json"
        self.edits_dir = Path(GLib.get_user_data_dir()) / "voicecontrol" / "edited-clips"
        self.boards = {}
        self.receiver_gains = {}
        self.edits = {}
        self.load_failed = False
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError("Invalid local soundboard file")
            board_records = saved
            if saved.get("version") == 1:
                board_records = saved["boards"]
                gains = saved.get("receiver_gains", {})
                if not isinstance(gains, dict):
                    raise ValueError("Invalid receiver gains")
                self.receiver_gains = {
                    filename: gain for filename, gain in gains.items()
                    if type(gain) is int and 100 < gain <= MAX_RECEIVER_GAIN
                }
                edits = saved.get("edits", {})
                if isinstance(edits, dict):
                    self.edits = {name: edit for name, edit in edits.items() if isinstance(edit, dict)}
            if not isinstance(board_records, dict):
                raise ValueError("Invalid local soundboards")
            for board_id, board in board_records.items():
                name, local, files = board["name"], board["local"], board["files"]
                if not isinstance(name, str) or not isinstance(local, bool) or not isinstance(files, list):
                    raise ValueError("Invalid local soundboard")
                if not all(isinstance(path, str) and Path(path).is_absolute() for path in files):
                    raise ValueError("Invalid audio file path")
                self.boards[board_id] = {"name": name, "local": local, "files": files}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            self.boards.clear()
            self.receiver_gains.clear()
            self.edits.clear()
            self.load_failed = True
        self.boards.setdefault("local:clips", {"name": "Local clips", "local": True, "files": []})

    def create(self, name):
        board_id = f"local:{uuid4().hex}"
        self.save_board(board_id, {"name": name, "local": True, "files": []})
        return board_id

    def add(self, board_id, name, paths):
        self.save(self.with_clips(board_id, name, paths), self.receiver_gains)

    def with_clips(self, board_id, name, paths):
        board = self.boards.get(board_id, {"name": name, "local": False, "files": []})
        files = list(dict.fromkeys([*board["files"], *(str(path.resolve()) for path in paths)]))
        return {**self.boards, board_id: {**board, "name": name, "files": files}}

    def remove(self, board_id, path):
        board = self.boards[board_id]
        self.save_board(board_id, {**board, "files": [item for item in board["files"] if item != str(path)]})

    def save_board(self, board_id, board):
        self.save({**self.boards, board_id: board}, self.receiver_gains)

    def set_receiver_gain(self, path, gain):
        if type(gain) is not int or not 100 <= gain <= MAX_RECEIVER_GAIN:
            raise ValueError("Invalid receiver gain")
        gains = {**self.receiver_gains, str(path): gain}
        if gain == 100:
            del gains[str(path)]
        self.save(self.boards, gains)

    def edited_audio(self, path):
        edit = self.edits.get(str(path), {})
        name = edit.get("rendered")
        if isinstance(name, str) and Path(name).name == name and name.endswith(".wav"):
            return self.edits_dir / name
        return None

    def save_edit(self, path, edit, audio, board=None):
        previous = self.edited_audio(path)
        edits = {**self.edits, str(path): {**edit, "rendered": audio.name}}
        boards = self.with_clips(*board, [path]) if board else self.boards
        try:
            self.save(boards, self.receiver_gains, edits)
        except (OSError, GLib.Error, ValueError):
            audio.unlink(missing_ok=True)
            raise
        self.remove_render(previous)

    def remove_clip(self, path):
        previous = self.edited_audio(path)
        name = str(path)
        boards = {
            key: {**board, "files": [item for item in board["files"] if item != name]}
            for key, board in self.boards.items()
        }
        gains = {key: value for key, value in self.receiver_gains.items() if key != name}
        edits = {key: value for key, value in self.edits.items() if key != name}
        self.save(boards, gains, edits)
        self.remove_render(previous)

    def remove_render(self, path):
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def save(self, boards, receiver_gains, edits=None):
        if self.load_failed:
            raise ValueError("Could not read local soundboards")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if edits is None:
            edits = self.edits
        saved = {"version": 1, "boards": boards, "receiver_gains": receiver_gains, "edits": edits}
        data = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode()
        file = Gio.File.new_for_path(str(self.path))
        file.replace_contents(data, None, False, Gio.FileCreateFlags.PRIVATE, None)
        self.boards = boards
        self.receiver_gains = receiver_gains
        self.edits = edits


class LocalPlayer:
    def __init__(self, notify, routing):
        self.binary = shutil.which("paplay")
        self.decoder = shutil.which("ffmpeg")
        self.mixer = shutil.which("pactl")
        self.notify = notify
        self.routing = routing
        self.processes = set()
        self.decoders = set()
        self.generation = 0
        self.pending = []
        self.receiver_sink = None
        self.monitor_sink = None
        self.monitor_volume = NORMAL_VOLUME
        self.routing_expires = 0
        self.resolved_outputs = None

    def play(self, path, receiver_gain=100, headphones_only=False):
        if self.binary is None:
            self.notify("Local playback requires paplay.")
            return False
        if not path.is_file():
            self.notify("This local audio file is missing.")
            return False
        if self.mixer is None:
            self.notify("Listening output selection requires pactl.")
            receiver = self.routing.outputs["receiver"]
            if headphones_only or receiver is None:
                return False
            return self.start_receiver(path, receiver, receiver_gain)

        if (self.resolved_outputs == self.routing.outputs
                and GLib.get_monotonic_time() < self.routing_expires):
            self.play_routed(path, receiver_gain, headphones_only)
        else:
            self.pending.append((path, receiver_gain, headphones_only))
            if len(self.pending) == 1:
                generation = self.generation
                run_pactl(
                    self.mixer, ["get-default-sink"],
                    lambda output: self.find_monitor(generation, output),
                )
        return True

    def find_monitor(self, generation, default_output):
        if generation != self.generation:
            return
        run_pactl(
            self.mixer, ["--format=json", "list", "sinks"],
            lambda output: self.find_monitor_stream(generation, default_output, output),
        )

    def find_monitor_stream(self, generation, default_output, sinks_output):
        if generation != self.generation:
            return
        run_pactl(
            self.mixer, ["--format=json", "list", "sink-inputs"],
            lambda output: self.finish_routing(generation, default_output, sinks_output, output),
        )

    def finish_routing(self, generation, default_output, sinks_output, mixer_output):
        if generation != self.generation:
            return
        sinks = {
            sink["name"]: sink.get("index") for sink in pactl_records(sinks_output) or []
            if isinstance(sink.get("name"), str) and sink["name"]
        }
        outputs = self.routing.outputs
        receiver = outputs["receiver"]
        monitor = outputs["monitor"]
        self.receiver_sink = receiver if receiver in sinks else None
        self.monitor_volume = NORMAL_VOLUME
        monitor_stream = next((
            stream for stream in pactl_records(mixer_output) or []
            if stream.get("properties", {}).get("media.name") == MONITOR_STREAM_NAME
        ), None)
        if monitor_stream is not None:
            channels = [channel["value"] for channel in monitor_stream.get("volume", {}).values()]
            if channels:
                max_volume = NORMAL_VOLUME * MAX_VOLUME_PERCENT // 100
                self.monitor_volume = 0 if monitor_stream.get("mute") else min(max(channels), max_volume)

        if monitor is None:
            monitor = (default_output or "").strip()
            if monitor not in sinks or monitor in (receiver, DEFAULT_RECEIVER):
                monitor = self.monitor_stream_sink(monitor_stream, sinks)
            if monitor == DEFAULT_RECEIVER:
                monitor = None
        self.monitor_sink = monitor if monitor in sinks and monitor != receiver else None
        self.resolved_outputs = outputs
        self.routing_expires = GLib.get_monotonic_time() + ROUTING_TTL
        pending, self.pending = self.pending, []
        for path, receiver_gain, headphones_only in pending:
            self.play_routed(path, receiver_gain, headphones_only)

    def monitor_stream_sink(self, stream, sinks):
        if stream is None:
            return None
        index = stream.get("sink")
        if index is not None:
            for name, sink_index in sinks.items():
                if index == sink_index:
                    return name
        target = stream.get("properties", {}).get("target.object")
        return target if isinstance(target, str) else None

    def play_routed(self, path, receiver_gain, headphones_only):
        if not headphones_only and self.receiver_sink is not None:
            self.start_receiver(path, self.receiver_sink, receiver_gain)
        if self.monitor_sink is not None:
            self.start_stream(
                path, self.monitor_sink, "Local soundboard monitoring", self.monitor_volume,
                monitoring=True,
            )
            receiver = self.resolved_outputs["receiver"]
            if not headphones_only and self.receiver_sink is None and receiver not in (None, DEFAULT_RECEIVER):
                self.notify("The selected clip output is unavailable. Check Settings → Audio.")
        else:
            self.notify("Choose an available listening output in Settings → Audio.")

    def start_receiver(self, path, sink, gain):
        if gain <= 100:
            return self.start_stream(path, sink, "Local soundboard")
        if self.decoder is None:
            self.notify("Receiver gain requires FFmpeg.")
            return self.start_stream(path, sink, "Local soundboard")

        command = [
            self.decoder, "-nostdin", "-loglevel", "error", "-i", str(path), "-map", "0:a:0",
            "-af", receiver_filter(min(gain, MAX_RECEIVER_GAIN)), "-f", "s16le", "pipe:1",
        ]
        try:
            decoder = Gio.Subprocess.new(
                command, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE
            )
        except GLib.Error:
            self.notify("Could not start the receiver gain filter.")
            return False
        stream = decoder.get_stdout_pipe()
        try:
            started = self.start_stream(
                path, sink, "Local soundboard receiver gain", NORMAL_VOLUME, stream
            )
        finally:
            stream.close(None)
        if started:
            self.decoders.add(decoder)
            decoder.wait_check_async(None, self.decoder_finished)
        else:
            decoder.force_exit()
        return started

    def start_stream(self, path, sink, name, volume=None, stream=None, *, monitoring=False):
        command = [
            self.binary, f"--device={sink}", "--client-name=VoiceControl",
            f"--stream-name={name}", "--latency-msec=50", "--property=node.dont-fallback=true",
            "--property=node.dont-reconnect=true",
        ]
        if volume is not None:
            command.append(f"--volume={volume}")
        if stream is None:
            command.append(str(path))
        else:
            command.extend(["--raw", "--format=s16le", "--rate=48000", "--channels=2"])
        flags = Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE
        try:
            if stream is None:
                process = Gio.Subprocess.new(command, flags)
            else:
                launcher = Gio.SubprocessLauncher.new(flags)
                try:
                    launcher.take_stdin_fd(os.dup(stream.get_fd()))
                    process = launcher.spawnv(command)
                finally:
                    launcher.close()
        except (GLib.Error, OSError):
            self.notify("Could not start local playback.")
            return False
        self.processes.add(process)
        process.wait_check_async(None, self.finished, monitoring)
        return True

    def decoder_finished(self, process, result):
        active = process in self.decoders
        self.decoders.discard(process)
        try:
            process.wait_check_finish(result)
        except GLib.Error:
            if active:
                self.notify("Could not apply receiver gain to this clip.")

    def finished(self, process, result, monitoring):
        active = process in self.processes
        self.processes.discard(process)
        try:
            process.wait_check_finish(result)
        except GLib.Error:
            if active:
                message = (
                    "Could not play through the selected listening output." if monitoring
                    else "Could not send the clip to the selected output."
                )
                self.notify(message)

    def stop(self):
        self.generation += 1
        self.pending.clear()
        self.routing_expires = 0
        active = self.processes | self.decoders
        self.processes.clear()
        self.decoders.clear()
        for process in active:
            process.force_exit()
