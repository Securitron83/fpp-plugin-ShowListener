# Show Listener (FPP plugin)

Listen to your FPP show's audio in a web browser from wherever you can reach the
FPP. It's like PulseMesh, but with **no outside server and no location check**.
The FPP streams its own audio. This is a personal testing tool.

## How it works

- A small Python service (`fpp-showlistener`) runs on the FPP and listens on its
  own port (default **8099**).
- When someone opens the stream, it starts one GStreamer encoder that captures the
  **monitor of FPP's default PipeWire output** (whatever FPP is playing) and
  encodes it to MP3. Every listener shares that one encoder. It stops again
  15 s after the last listener leaves, so it uses no CPU while idle.
- The capture taps the output *before* FPP's volume control, so turning the yard
  speakers down doesn't change what you hear.
- Needs FPP 10+ (PipeWire media backend, which is the default in both Simple and
  Advanced mode).

| URL | What |
| --- | --- |
| `http://<fpp>:8099/` | Player page (phone friendly: play/stop, now playing, Jump to live, and big **2D** / **3D** buttons to watch the lights) |
| `http://<fpp>:8099/stream.mp3` | Raw stream (VLC, or any internet-radio player) |
| `http://<fpp>:8099/display` | **FPP's Virtual Display (2D or 3D) with the sound, in sync** |
| `http://<fpp>:8099/status` | JSON: now playing + listener count |

If you set a **listen key**, add `?key=YOURKEY` to every URL.

In FPP: **Status/Control → Show Listener** shows the service status and the
settings (port, bitrate, listen key, lights view, capture source), which Virtual
Display outputs are ready, plus **Open listener** and **Open 2D / 3D display**
buttons. The player opens in its own tab because FPP's Content-Security-Policy
won't let its UI play audio from another port.

## Virtual Display with sound (`/display`)

The page shows FPP's **2D** Virtual Display, its **3D** Virtual Display, or
both, with a large **View 2D | 3D** switch at the top when both are set up. The plugin
checks FPP's channel outputs (Input/Output Setup → Channel Outputs → Other):

| FPP has | Listeners get |
| --- | --- |
| HTTP Virtual Display, enabled | 2D view |
| HTTP Virtual Display 3D, enabled | 3D view |
| both | the **Lights view** you chose in the settings, and a 2D/3D switch |
| neither (missing or disabled), no `virtualdisplaymap`, or Lights view = Audio only | **audio only**: `/display` goes to the player, which says why |

Each viewer's choice of 2D or 3D is remembered in their browser.

The browser's audio runs 1–3 s behind the show, while FPP's Virtual Display is
close to real time. On this page, the lights wait for the sound:

- The service holds the only connection to fppd's Virtual Display feed (port
  32328), stamps every frame with the time it arrived, and keeps the last 8 s.
- It also notes when each piece of audio was captured, on the same clock. The
  page works out which moment of the show it's playing right now
  (`audio.currentTime` plus the server's capture time for this connection,
  corrected for the clock difference between phone and FPP) and draws the
  light frames from that same moment.
- When you're not listening, the lights are live. Press play, and they wait for
  the sound to catch up.
- **Audio Sync Adjustment** slider: ±2.6 s if it looks off on your device
  (lights ahead of the music: slide right; behind it: slide left. Bluetooth
  headphones add 150–250 ms). It's saved per browser. The service keeps 11 s
  of light frames so the lights can be held back that far.

**2D** uses the same pixel layout, dot sizes and background image as FPP's own
2D Virtual Display (it mirrors `virtualdisplaybody.php`).

**3D** draws every pixel of the map as a bulb at its xLights 3D position, plus
the house models from `config/virtdisplay.json` (uploaded by xLights with the
3D map; models load from `virtualdisplay_assets`). Drag to spin, pinch or
scroll to zoom, right-drag or two fingers to move (the page says so under the
view); **Reset view** goes back to the start. **Pixel size** sets the bulb
size. **House Ambient Light** is the light on the house model, on the same scale as FPP's 3D page's `ambientLight` (default 0.2, dim so
the lights stand out; 0 hides it). Add `ambientLight=0.5` to the URL to choose
it in a link, and `showGrid=true` to show the xLights gridlines (off by
default). The camera and sliders are remembered per browser. It
uses FPP's own copy of three.js, so viewers need no internet access. fppd's 3D
feed sends every lit pixel in every frame; the service turns that into
changes only, so the 3D view needs about the same bandwidth as 2D.

Both follow fppd's feed formats (`HTTPVirtualDisplay.cpp`,
`HTTPVirtualDisplay3D.cpp`, FPP 10.6), so a future FPP change to them would need
a matching change here.

**Load:** while someone has `/display` open, the service relays and stores the
light frames (one feed per view in use). Turning 3D frames into changes takes
about 4 ms per frame on an x86 core for 16,500 pixels. In a worst-case test (20,000 pixels all changing every frame at
40 fps) that took about 6% of one x86 core, so expect up to ~25–35% of one Pi 4
core in that extreme, and far less for a normal show. Nothing runs while nobody
is watching. Opening FPP's own Virtual Display page at the same time makes fppd
restart its feed for everyone, which can leave a few stale pixels here until
they next change.

## Install

In FPP: **Content Setup → Plugin Manager**, and in the box for a plugin's
`pluginInfo.json` URL, paste:

```
https://raw.githubusercontent.com/Securitron83/fpp-plugin-ShowListener/main/pluginInfo.json
```

then install **Show Listener**. FPP clones this repo and runs
`scripts/fpp_install.sh`, which installs and starts the `fpp-showlistener`
service. Updates come through the Plugin Manager as usual. Needs FPP 10.

Manual install (e.g. if the repo is private again): clone or copy it to
`/home/fpp/media/plugins/fpp-plugin-ShowListener`, then run
`sudo /home/fpp/media/plugins/fpp-plugin-ShowListener/scripts/fpp_install.sh`.

## Listening remotely

- **Tailscale/VPN (recommended):** open `http://<fpp-tailscale-ip>:8099/`. Nothing
  is exposed to the internet.
- **Port forward:** forward one TCP port to the FPP's port 8099. Only the audio
  is exposed, not FPP's UI. **Set a listen key first.** The stream is plain HTTP.

## Notes / limits

- Latency is around 1–3 s, which is normal for browser MP3 streaming.
  **Jump to live** drops the buffer.
- The capture is FPP's own mix, before per-speaker delay and EQ from Advanced
  audio groups. To hear a single group or speaker, put its PipeWire node name in
  **Capture from**.
- Log: `/home/fpp/media/logs/plugin-fpp-plugin-ShowListener.log`
