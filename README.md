# VoiceControl

VoiceControl is a Linux desktop app for controlling Voicemod, playing soundboard clips, and saving the last few seconds of audio from your speakers or headphones. Local playlists and clip recording work without a Voicemod connection.

[![Voices tab with the Voicemod voice catalog and voice settings sidebar](Images/image_of_vc.png)](Images/image_of_vc.png)

| Soundboard | Clip settings |
| --- | --- |
| [![Soundboard showing the Clips library and playlist controls](Images/image.png)](Images/image.png) | [![Clip settings showing the audio buffer, save location, and shortcuts](Images/image_of_settings.png)](Images/image_of_settings.png) |

## Features

- Search and switch Voicemod voices, adjust the settings available for each voice, and restore your chosen voice and settings on reconnect.
- Toggle the voice changer, **Hear myself**, and background effects from the main window.
- Play sounds from Voicemod soundboards or create local playlists with WAV, MP3, FLAC, and OGG files.
- Favorite voices, sounds, and soundboards, then filter and sort them in the **Favorites** tab.
- Save the most recent 1–100 seconds of Linux playback as a WAV clip. Trim it, change its volume or speed, add reverb, and preview it before saving.
- Adjust Voicemod monitoring and virtual mic levels in **Settings → Audio**. Set the virtual mic gain for individual local sounds from their right-click menus.

## Install and run

### Run the AppImage

The `VoiceControl-x86_64.AppImage` build is for x86-64 Linux. It bundles Python and GTK. On Fedora, install `libsoup3` for the Voicemod connection and `pulseaudio-utils` and `ffmpeg-free` for local audio and clip editing.

```sh
sudo dnf install libsoup3 pulseaudio-utils ffmpeg-free
chmod +x VoiceControl-x86_64.AppImage
./VoiceControl-x86_64.AppImage
```

If FUSE is unavailable, use `./VoiceControl-x86_64.AppImage --appimage-extract-and-run`. [AppImage FUSE guide](https://docs.appimage.org/user-guide/troubleshooting/fuse.html#fallback-if-fuse-can-t-be-made-working)

### Run from source

VoiceControl uses Python 3 with PyGObject, GTK 4, libadwaita 1.5 or newer, and libsoup 3. The local audio features use a PulseAudio-compatible audio server (such as PipeWire with `pipewire-pulse`) and the `pactl`, `paplay`, and `parec` commands. FFmpeg provides `ffmpeg` and `ffprobe` for clip editing and receiver gain.

On Fedora, install the dependencies with

```sh
sudo dnf install python3 python3-gobject gtk4 libadwaita libsoup3 pulseaudio-utils ffmpeg-free
```

Open a terminal in the project folder and run

```sh
python3 main.py
```

## Connect to Voicemod

1. Start the Voicemod desktop app and make sure its Control API is reachable from your Linux machine. Request a Control API key if you need one. [Voicemod Control API setup guide](https://control-api.voicemod.net/getting-started/)
2. In VoiceControl, open **Connection settings** and check the **WebSocket URL**. If needed, enter the address for your setup, such as `ws://voicemod-host:59129/v1` with your host and port.
3. Enter your **Control API key** and click **Connect**. The status reads **Connected to Voicemod** once the connection is ready.

VoiceControl remembers the WebSocket URL and API key you use to connect and reuses them when you launch the app. It saves the key with owner-only permissions (`0600`) in `~/.config/voicecontrol/api-key` by default. If you set `XDG_CONFIG_HOME`, VoiceControl uses that directory instead of `~/.config`.

If your source checkout has a `Secret.env` with an `API_KEY = "..."` assignment, launch VoiceControl from source once to import it. The AppImage can then reuse the saved key, and you can remove `Secret.env` once the new key file exists.

## How to use

### Voices, soundboards, and favorites

- In **Voices**, search for a preset and click it to select it. Turn on **Voice changer** to apply the effect. Use the **Voice settings** sidebar to adjust the available controls, and enable **Restore voice on connect** under **Settings → Voice** to reuse your saved preset and settings.
- In **Soundboard**, choose a board from the dropdown and click a sound to play it. Use **Stop sounds** to stop playback. To build a local playlist, click **New playlist**, then **Add local audio**.
- Right-click a voice or sound and choose **Add to Favorites**. Use the star next to the soundboard dropdown to favorite a board.

#### Route local clips

1. Open **Settings → Audio**. Set **Send clips to** to the playback device that feeds your virtual microphone. The default uses the `voicemod` output when it is available. Choose **Listening output only** to hear clips without sending a separate copy to chat.
2. In your chat app, select the matching virtual microphone. If the Voicemod setup uses `voicemod` for playback and `voicemod_mic` for recording, select `voicemod_mic` as the microphone.
3. Set **Listen on** to your speakers or headphones, or leave it on **System default**. The clip editor uses the listening output for previews. VoiceControl remembers both output choices.

### Capture and edit clips

1. Open **Settings → Clips**. Make sure **Buffer audio** is on, then set how many seconds to keep and where to save clips. The defaults are 30 seconds and a `VoiceControl Clips` folder inside your Music directory.
2. Play some audio, then click **Save clip** or press **Ctrl+Shift+F9** while VoiceControl is focused. Keep VoiceControl open and buffering when you use the shortcut.
3. To find a recording, choose **Clips** from the **Soundboard** dropdown. Right-click a clip and choose **Edit** to trim it or change its effects. Use **Preview**, then **Save** or **Save a Copy**. To add the newest recording to a playlist, use **Add last clip to board** in **Settings → Clips**.

While VoiceControl is running and buffering, you can also save a clip with `./VoiceControl-x86_64.AppImage --clip` or, from the source checkout, `python3 main.py --clip`. For a system-wide shortcut, assign the command in your desktop keyboard settings using the full path to the AppImage or use **Copy command** in the app when running from source.

### Support me
If this mini project helped you, you can star the repo or [buy me a coffee](https://ko-fi.com/fatal152)