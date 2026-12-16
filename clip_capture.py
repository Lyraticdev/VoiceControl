from collections import deque
from datetime import datetime
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
import wave

from gi.repository import Gio, GLib


SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
FRAME_BYTES = CHANNELS * SAMPLE_WIDTH
BYTES_PER_SECOND = SAMPLE_RATE * FRAME_BYTES
MAX_SECONDS = 100  # A stereo WAV stays within Voicemod's 20 MB import limit.


class RollingAudio:
    def __init__(self, seconds):
        self.chunks = deque()
        self.size = 0
        self.partial = b""
        self.resize(seconds)

    def resize(self, seconds):
        self.limit = seconds * BYTES_PER_SECOND
        self.trim()

    def append(self, data):
        data = self.partial + data
        aligned = len(data) - len(data) % FRAME_BYTES
        self.partial = data[aligned:]
        if aligned:
            self.chunks.append(data[:aligned])
            self.size += aligned
            self.trim()

    def trim(self):
        while self.size > self.limit:
            excess = self.size - self.limit
            first = self.chunks.popleft()
            removed = min(excess, len(first))
            self.size -= removed
            if removed < len(first):
                self.chunks.appendleft(first[removed:])

    def clear(self):
        self.chunks.clear()
        self.size = 0
        self.partial = b""

    def snapshot(self):
        return b"".join(self.chunks)


class ClipCapture:
    def __init__(self, seconds, on_update):
        self.binary = shutil.which("parec")
        self.audio = RollingAudio(seconds)
        self.on_update = on_update
        self.enabled = False
        self.process = None
        self.cancellable = None
        self.retry_timer = None

    def start(self):
        self.stop()
        self.enabled = True
        self.open_stream()

    def open_stream(self):
        command = [
            self.binary, "--device=@DEFAULT_MONITOR@",
            "--client-name=VoiceControl", "--stream-name=Clip buffer",
            "--property=stream.capture.sink=true",
            "--property=node.dont-reconnect=true",
            "--raw", "--format=s16le", f"--rate={SAMPLE_RATE}",
            f"--channels={CHANNELS}", "--latency-msec=50",
        ]
        try:
            self.process = Gio.Subprocess.new(
                command, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE
            )
        except GLib.Error:
            self.retry()
            return

        self.cancellable = Gio.Cancellable()
        self.read_stream(self.process.get_stdout_pipe(), self.process)
        self.on_update()

    def read_stream(self, stream, process):
        stream.read_bytes_async(
            32_768, GLib.PRIORITY_DEFAULT, self.cancellable, self.on_audio, process
        )

    def on_audio(self, stream, result, process):
        try:
            data = stream.read_bytes_finish(result)
        except GLib.Error:
            data = None
        if process is not self.process:
            return
        if data is None or not data.get_size():
            self.retry()
            return
        self.audio.append(data.get_data())
        self.on_update()
        self.read_stream(stream, process)

    def close_stream(self):
        process, self.process = self.process, None
        if self.cancellable is not None:
            self.cancellable.cancel()
            self.cancellable = None
        if process is not None:
            process.force_exit()
        self.audio.clear()

    def retry(self):
        self.close_stream()
        self.retry_timer = GLib.timeout_add_seconds(2, self.retry_stream)
        self.on_update()

    def retry_stream(self):
        self.retry_timer = None
        self.open_stream()
        return GLib.SOURCE_REMOVE

    def stop(self):
        self.enabled = False
        if self.retry_timer is not None:
            GLib.source_remove(self.retry_timer)
            self.retry_timer = None
        self.close_stream()


def write_clip(folder, audio):
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"Clip {datetime.now():%Y-%m-%d %H-%M-%S-%f}.wav"
    destination = folder / filename
    temporary = None
    try:
        with NamedTemporaryFile(dir=folder, prefix=".voicecontrol-", delete=False) as output:
            temporary = Path(output.name)
            with wave.open(output, "wb") as wav:
                wav.setparams((CHANNELS, SAMPLE_WIDTH, SAMPLE_RATE, 0, "NONE", "not compressed"))
                wav.writeframes(audio)
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination
