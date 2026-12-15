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
| `http://<fpp>:8099/` | Player page (phone friendly: play/stop, now playing, Jump to live) |
| `http://<fpp>:8099/stream.mp3` | Raw stream (VLC, or any internet-radio player) |
| `http://<fpp>:8099/display` | **FPP's 2D Virtual Display with the sound, in sync** |
| `http://<fpp>:8099/status` | JSON: now playing + listener count |

If you set a **listen key**, add `?key=YOURKEY` to every URL.

In FPP: **Status/Control → Show Listener** shows the service status and the
settings (port, bitrate, listen key, capture source), plus an **Open listener**
button. The player opens in its own tab because FPP's Content-Security-Policy
won't let its UI play audio from another port.

## Virtual Display with sound (`/display`)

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
- **Sync** slider: ±600 ms if it looks off on your device (e.g. Bluetooth
  headphones add 150–250 ms: slide the lights later). It's saved per browser.

Needs FPP's **HTTP Virtual Display** output turned on (Input/Output Setup →
Channel Outputs → Other) and its layout (`config/virtualdisplaymap`). It uses
the same pixel layout, dot sizes and background image as FPP's own 2D Virtual
Display. The drawing code mirrors FPP's `virtualdisplaybody.php`, so a future
FPP change to that feed's format would need a matching change here.

**Load:** while someone has `/display` open, the service relays and stores the
light frames. In a worst-case test (20,000 pixels all changing every frame at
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
