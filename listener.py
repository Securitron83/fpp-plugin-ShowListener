#!/usr/bin/env python3
"""Show Listener: streams FPP's show audio to a web browser as MP3.

No outside server. This daemon runs on the FPP itself, captures whatever
FPP is sending to its default PipeWire audio output (the "monitor" of that
output, so FPP's volume slider doesn't change what you hear here), encodes
it to MP3 with GStreamer, and serves it on its own port:

    http://<fpp>:<port>/             listener page (works on a phone)
    http://<fpp>:<port>/stream.mp3   the audio itself (VLC, etc. can play it)
    http://<fpp>:<port>/status       now-playing info, JSON

It uses its own port so that, if you forward one port for remote testing,
only the audio is exposed and not FPP's admin UI.

Settings come from FPP's plugin config file. When that file changes this
process exits and systemd restarts it with the new settings.
"""

import collections
import hmac
import secrets
import json
import logging
import logging.handlers
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN = "fpp-plugin-ShowListener"
HERE = os.path.dirname(os.path.abspath(__file__))
MEDIADIR = os.environ.get("MEDIADIR", "/home/fpp/media")
CONFIG_FILE = os.path.join(MEDIADIR, "config", "plugin." + PLUGIN)
LOGDIR = os.environ.get("LOGDIR", os.path.join(MEDIADIR, "logs"))
PW_RUNTIME = "/run/pipewire-fpp"
FPPD_HOST = "127.0.0.1"  # fppd on this FPP: its status API and Virtual Display feeds
FPPD_STATUS = "http://127.0.0.1/api/fppd/status"  # FPP's documented API (proxied to fppd)
FPP_WWW = os.environ.get("FPP_WWW", "/opt/fpp/www")
ASSETS_DIR = os.path.join(MEDIADIR, "virtualdisplay_assets")
FPPD_MAX_CHANNELS = 8388608
VIEWS = ("2d", "3d")

DEFAULTS = {
    "port": "8099",
    "bitrate": "128",
    "listenKey": "",
    "captureTarget": "",  # blank = FPP's default output
    "idleStopSeconds": "15",
    "defaultView": "2d",  # 2d, 3d or none (audio only)
}

CHUNK = 4096              # bytes read from the encoder at a time
BURST_BYTES = 8 * 1024    # sent to a new listener at once so playback starts fast
CLIENT_QUEUE_CHUNKS = 64  # ~16s at 128 kbps; a listener this far behind is dropped
STALL_SECONDS = 10        # no encoder output this long -> restart the encoder
STALL_BACKOFF_MAX = 300   # ...waiting longer each time it doesn't help, up to this
FILL_AFTER = 0.6          # no encoder output this long -> send listeners silence
FILL_BEHIND = 0.4         # ...or the stream this many seconds behind real time
FORMAT_WAIT = 5           # until the encoder has shown its MP3 format, wait this long before silence
MP3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)  # MPEG-1
MP3_BITRATES_LSF = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)  # MPEG-2, 2.5
MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
ENCODER_LATENCY = 0.05    # rough capture -> encoder-output delay, seconds
CLOCK_WINDOW = 15         # seconds of samples used to map stream bytes to wall time

log = logging.getLogger("showlistener")


def setup_logging():
    os.makedirs(LOGDIR, exist_ok=True)
    handler = logging.handlers.WatchedFileHandler(os.path.join(LOGDIR, "plugin-" + PLUGIN + ".log"))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.addHandler(logging.StreamHandler(sys.stderr))
    log.setLevel(logging.INFO)


def read_config():
    """FPP plugin config: lines of  key = "value" ."""
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE) as f:
            for line in f:
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] == '"':
                    v = v[1:-1]
                if k:
                    cfg[k] = v
    except FileNotFoundError:
        pass
    return cfg


def int_setting(cfg, key, lo, hi):
    try:
        return max(lo, min(hi, int(cfg.get(key, DEFAULTS[key]))))
    except ValueError:
        return int(DEFAULTS[key])


def mp3_header(buf, i=0):
    """(bitrate in kbps, sample rate, samples per frame, frame bytes) of the
    Layer III frame header at buf[i], or None if there isn't one."""
    if i + 4 > len(buf) or buf[i] != 0xFF or (buf[i + 1] & 0xE6) != 0xE2:
        return None
    version = (buf[i + 1] >> 3) & 3  # 3 = MPEG-1, 2 = MPEG-2, 0 = MPEG-2.5
    b2 = buf[i + 2]
    if version == 1 or b2 >> 4 in (0, 15) or (b2 >> 2) & 3 == 3:
        return None
    kbps = (MP3_BITRATES if version == 3 else MP3_BITRATES_LSF)[b2 >> 4]
    rate = MP3_RATES[version][(b2 >> 2) & 3]
    samples = 1152 if version == 3 else 576
    return kbps, rate, samples, samples * 125 * kbps // rate + ((b2 >> 1) & 1)


def pw_env():
    env = dict(os.environ)
    env["PIPEWIRE_RUNTIME_DIR"] = PW_RUNTIME
    env["XDG_RUNTIME_DIR"] = PW_RUNTIME
    env["PIPEWIRE_REMOTE"] = os.path.join(PW_RUNTIME, "pipewire-0")
    return env


class Encoder:
    """One shared GStreamer process, started on the first listener and
    stopped a while after the last one leaves, fanned out to every client."""

    def __init__(self, cfg):
        self.bitrate = int_setting(cfg, "bitrate", 32, 320)
        self.byterate = self.bitrate * 1000 / 8.0  # CBR: exact at any sample rate
        # The stream is cut into whole MP3 frames so silence can be spliced in
        # without a decoder noticing. LAME picks the sample rate (it lowers it
        # at low bitrates), so frame sizes come from the encoder's own headers.
        self.pos = 0                                # bytes sent to listeners (all encoder runs)
        self.clock = collections.deque()            # (time, estimated capture time of byte 0)
        self.anchor = 0.0                           # monotonic time at which byte 0 was due
        self.pending = bytearray()                  # partial frame from the encoder
        self.aligned = False                        # pending starts on a frame header
        self.header = self._default_header()        # for silence; from the encoder once it talks
        self.format = None                          # (sample rate, samples) seen from the encoder
        self.pad = 0.0                              # silence: fraction of a byte still owed
        self.filled = False                         # silence sent since the last real audio
        self.last_real = 0.0
        self.stall_wait = STALL_SECONDS
        self.restarts = 0
        self.sessions = {}                          # sid -> (queue, first byte position)
        self.target = cfg.get("captureTarget", "").strip()
        self.idle_stop = int_setting(cfg, "idleStopSeconds", 0, 3600)
        self.lock = threading.Lock()
        self.clients = set()
        self.proc = None
        self.burst = collections.deque()            # the latest whole frames
        self.burst_bytes = 0
        self.last_data = 0.0
        self.last_client_left = 0.0
        self.last_start = 0.0
        self.error = ""
        threading.Thread(target=self._watchdog, daemon=True).start()
        threading.Thread(target=self._filler, daemon=True).start()

    def _default_header(self):
        """A guess for before the encoder has produced anything: 48 kHz joint
        stereo, no CRC (what LAME uses at 128 kbps)."""
        if self.bitrate not in MP3_BITRATES:
            return None
        return bytes((0xFF, 0xFB, (MP3_BITRATES.index(self.bitrate) << 4) | 0x04, 0x44))

    def _silence(self, budget):
        """As many silent frames as fit in budget bytes, like the encoder's own."""
        kbps, rate, samples, size = mp3_header(self.header)
        exact = samples * 125.0 * kbps / rate
        frames = []
        while budget >= exact:
            # At 44.1 kHz a frame isn't a whole number of bytes: pad some by
            # one, as an encoder does, so silence lasts as long as its bytes say.
            self.pad += exact - size
            extra = self.pad >= 1
            self.pad -= extra
            h = bytearray(self.header)
            h[2] |= extra << 1
            frames.append(bytes(h) + bytes(size + extra - 4))
            budget -= exact
        return frames

    def _set_format(self, buf):
        """Take the stream's format from a real frame (lock held)."""
        _, rate, samples, _ = mp3_header(buf)
        old = mp3_header(self.header)[1:3] if self.header else None
        h = bytearray(buf[:4])
        h[1] |= 1      # silence carries no CRC
        h[2] &= ~2     # and pads only when it has to
        self.header = bytes(h)
        self.format = (rate, samples)
        self.pad = 0.0
        if old != self.format:
            log.info("encoder output is %d kbps at %d Hz", self.bitrate, rate)
            if self.burst:
                # Silence already went out in another format. Players choke on
                # a change mid-stream, so have them reconnect for a clean one.
                self.burst.clear()
                self.burst_bytes = 0
                for q in list(self.clients):
                    q.dead = True
                self.clients.clear()
                self.last_client_left = time.monotonic()  # they'll be right back: keep encoding

    def _emit(self, frames, real):
        """Send whole frames to every listener. Call with the lock held."""
        now = time.monotonic()
        data = b"".join(frames)
        self.burst.extend(frames)
        self.burst_bytes += len(data)
        self.pos += len(data)
        if real:
            self.last_data = self.last_real = now
            self.error = ""
            if self.filled:
                # The mapping from bytes to capture time moved while silence
                # was standing in for the audio: measure it afresh.
                self.clock.clear()
                self.filled = False
            wall = time.time()
            # Bytes leave the encoder no earlier than ENCODER_LATENCY after
            # they were captured, and sometimes later (pipe buffering), so
            # the smallest recent estimate is the best one.
            self.clock.append((wall, wall - self.pos / self.byterate - ENCODER_LATENCY))
            while self.clock and self.clock[0][0] < wall - CLOCK_WINDOW:
                self.clock.popleft()
        # The stream must keep up with real time. Audio that arrives in a rush
        # (a backlog after a stall) moves the reference forward, so silence
        # is never added on top of it.
        self.anchor = min(self.anchor, now - self.pos / self.byterate)
        while self.burst_bytes > BURST_BYTES:
            self.burst_bytes -= len(self.burst.popleft())
        for q in list(self.clients):
            try:
                q.put_nowait(data)
            except queue.Full:
                # Too far behind (stalled connection): cut it loose.
                self.clients.discard(q)
                q.dead = True

    def _filler(self):
        """When the capture stops delivering, or delivers slower than real
        time (PipeWire's graph stalls or crawls while a USB sound card fails
        to start, for one), top the stream up with silent frames so players
        keep playing instead of running dry and giving up."""
        while True:
            time.sleep(0.1)
            with self.lock:
                if not self.clients or not self.header:
                    continue
                now = time.monotonic()
                due = (now - self.anchor) * self.byterate - self.pos
                if self.format is None and now - self.last_start < FORMAT_WAIT:
                    continue  # the first real frame says what silence must look like
                if now - max(self.last_real, self.last_start) < FILL_AFTER:
                    # Audio is arriving: step in only if it's falling behind,
                    # and leave it a little slack (capture and system clocks
                    # differ slightly, so this also absorbs drift now and then).
                    if due < FILL_BEHIND * self.byterate:
                        continue
                    due -= 0.1 * self.byterate
                frames = self._silence(min(due, 2 * self.byterate))
                if frames:
                    self.filled = True
                    self._emit(frames, False)

    def pipeline(self):
        props = "props,stream.capture.sink=true,node.name=showlistener_capture,node.description=Show_Listener"
        src = ["pipewiresrc", "stream-properties=" + props]
        if self.target:
            src.append("target-object=" + self.target)
        return (["gst-launch-1.0", "-q"] + src + [
            "!", "queue", "max-size-time=1000000000", "leaky=downstream",
            "!", "audioconvert", "!", "audioresample",
            "!", "audio/x-raw,rate=48000,channels=2",
            "!", "lamemp3enc", "target=bitrate", "bitrate=%d" % self.bitrate, "cbr=true",
            "!", "fdsink", "fd=1", "sync=false",
        ])

    def _start(self):
        cmd = self.pipeline()
        log.info("starting encoder: %s", " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=pw_env(), bufsize=0)
        now = time.monotonic()
        self.last_data = self.last_start = now
        self.pending = bytearray()
        self.aligned = False
        if not self.clients:
            self.anchor = now - self.pos / self.byterate
        # Listeners stay connected: each run's output is cut into whole frames
        # and appended to the same stream, with silence covering the gap.
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._stderr, args=(self.proc,), daemon=True).start()

    def _stop(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            log.info("stopping encoder")
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()

    def _stderr(self, p):
        for line in p.stderr:
            msg = line.decode(errors="replace").strip()
            if msg:
                self.error = msg
                log.warning("gstreamer: %s", msg)

    def _reader(self, p):
        while True:
            data = p.stdout.read(CHUNK)
            if not data:
                break
            with self.lock:
                if p is not self.proc:
                    break
                self.last_data = time.monotonic()
                self.pending += data
                frames = self._take_frames()
                if frames:
                    self._emit(frames, True)
        rc = p.wait()
        if p is self.proc:
            log.warning("encoder exited (code %s)", rc)

    def _take_frames(self):
        """Whole frames from the start of pending (lock held). Anything that
        doesn't line up with a frame header is skipped until one does."""
        buf, out, i = self.pending, [], 0
        while len(buf) - i >= 4:
            h = mp3_header(buf, i)
            ok = h is not None and h[0] == self.bitrate
            if ok and self.aligned:
                ok = h[1:3] == self.format
            elif ok:
                # Audio data can look like a header: believe it only if
                # another one of the same kind follows right after the frame.
                if len(buf) - i < h[3] + 4:
                    break
                nxt = mp3_header(buf, i + h[3])
                ok = nxt is not None and nxt[:3] == h[:3]
                if ok:
                    self._set_format(buf[i:i + 4])
                    self.aligned = True
            if not ok:
                self.aligned = False
                i += 1
                continue
            if len(buf) - i < h[3]:
                break
            out.append(bytes(buf[i:i + h[3]]))
            i += h[3]
        del buf[:i]
        return out

    def _watchdog(self):
        while True:
            time.sleep(1)
            with self.lock:
                now = time.monotonic()
                running = self.proc is not None and self.proc.poll() is None
                if self.clients:
                    if not running:
                        if now - self.last_start >= 3:  # don't spin if GStreamer fails at once
                            self._start()
                    elif now - self.last_start > 60 and now - self.last_real < 2:
                        self.stall_wait = STALL_SECONDS  # this run is healthy: reset the backoff
                    if running and now - max(self.last_data, self.last_start) > self.stall_wait:
                        # Restarting rarely helps when PipeWire itself is stuck
                        # (and makes it retry a failing card), so wait longer
                        # each time; listeners hear silence meanwhile.
                        self.restarts += 1
                        log.warning("no audio from the capture for %ds, restarting the encoder"
                                    " (next try after %ds)", self.stall_wait,
                                    min(self.stall_wait * 2, STALL_BACKOFF_MAX))
                        self.stall_wait = min(self.stall_wait * 2, STALL_BACKOFF_MAX)
                        self._stop()
                        self._start()
                elif self.proc is not None and now - self.last_client_left >= self.idle_stop:
                    self._stop()

    def add_client(self, sid=None):
        q = queue.Queue(maxsize=CLIENT_QUEUE_CHUNKS)
        q.dead = False
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            first = self.pos
            if self.burst:
                q.put_nowait(b"".join(self.burst))
                first = self.pos - self.burst_bytes
            self.clients.add(q)
            if sid:
                q.sid = sid
                self.sessions[sid] = (q, first)
            log.info("listener connected (%d now)", len(self.clients))
        return q

    def remove_client(self, q):
        with self.lock:
            self.clients.discard(q)
            sid = getattr(q, "sid", None)
            if sid and self.sessions.get(sid, (None,))[0] is q:
                del self.sessions[sid]
            self.last_client_left = time.monotonic()
            log.info("listener left (%d now)", len(self.clients))

    def sync(self, sid):
        """When (server wall time) the first byte this listener received was
        captured. The page adds audio.currentTime to it to know which moment
        of the show it is playing right now."""
        with self.lock:
            sess = self.sessions.get(sid)
            if not sess or sess[0].dead or not self.clock:
                return None
            base = min(c[1] for c in self.clock)
            return base + sess[1] / self.byterate

    def info(self):
        with self.lock:
            return {
                "listeners": len(self.clients),
                "encoderRunning": self.proc is not None and self.proc.poll() is None,
                "bitrate": self.bitrate,
                "captureTarget": self.target or "FPP default output",
                "lastError": self.error,
            }

    def shutdown(self):
        with self.lock:
            self._stop()


B64 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz+/"


def vd_key(x, y):
    """Location key exactly as fppd spells it in its frames."""
    if x >= 4096 or y >= 4096:
        return (B64[(x >> 12) & 63] + B64[(x >> 6) & 63] + B64[x & 63] +
                B64[(y >> 12) & 63] + B64[(y >> 6) & 63] + B64[y & 63])
    return B64[(x >> 6) & 63] + B64[x & 63] + B64[(y >> 6) & 63] + B64[y & 63]


def vd_outputs():
    """FPP's HTTP Virtual Display outputs (2D and 3D), from co-other.json.
    A view is usable only if its output exists and is enabled."""
    out = {
        "2d": {"configured": False, "enabled": False, "port": 32328, "pixelSize": 1},
        "3d": {"configured": False, "enabled": False, "port": 32329, "pixelSize": None},
    }
    try:
        with open(os.path.join(MEDIADIR, "config", "co-other.json")) as f:
            j = json.load(f)
    except (OSError, ValueError):
        return out
    for o in j.get("channelOutputs", []) or []:
        if not isinstance(o, dict):
            continue
        v = {"HTTPVirtualDisplay": "2d", "HTTPVirtualDisplay3D": "3d"}.get(o.get("type"))
        if not v or out[v]["configured"]:
            continue
        try:
            enabled = int(o.get("enabled", 1)) != 0
        except (TypeError, ValueError):
            enabled = bool(o.get("enabled"))
        out[v]["configured"] = True
        out[v]["enabled"] = enabled
        try:
            if v == "2d":
                out[v]["port"] = int(o.get("port", 32328))
            if o.get("pixelSize"):
                out[v]["pixelSize"] = int(o["pixelSize"])
        except (TypeError, ValueError):
            pass
    return out


def vd_config():
    """FPP's 2D HTTP Virtual Display output (kept for the 2D layout code)."""
    o = vd_outputs()["2d"]
    return {"enabled": o["enabled"], "port": o["port"], "pixelSize": o["pixelSize"] or 1}


def _leading_int(s):
    """C atoi(): the leading integer of s, 0 if none."""
    s = s.strip()
    n = 0
    sign = 1
    i = 0
    if s[:1] in "+-":
        sign = -1 if s[0] == "-" else 1
        i = 1
    while i < len(s) and s[i].isdigit():
        n = n * 10 + ord(s[i]) - 48
        i += 1
    return sign * n


def map_lines():
    """virtualdisplaymap lines without comments/blank lines, or None."""
    try:
        with open(os.path.join(MEDIADIR, "config", "virtualdisplaymap")) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    return [l.rstrip("\r") for l in lines if l.strip() and not l.startswith("#")]


def vd_layout3d():
    """The pixels in the order fppd's 3D output numbers them.

    fppd (VirtualDisplayBase::InitializePixelMap) takes the first line as the
    preview size, then every line with at least 5 fields whose channel is in
    range and whose colour is valid, duplicates and off-screen ones included
    for 3D, and the feed names each pixel by that position."""
    outs = vd_outputs()
    result = {"view": "3d", "enabled": outs["3d"]["enabled"], "pixels": [], "objects": []}
    lines = map_lines()
    if lines is None:
        result["error"] = "No virtualdisplaymap. Set up the Virtual Display in FPP first."
        return result
    ps = outs["2d"]["pixelSize"] if outs["2d"]["configured"] else outs["3d"]["pixelSize"]
    ps = ps or 2
    xyz, size = [], []
    for line in lines[1:]:
        e = line.split(",")
        if len(e) < 5:
            continue
        if len(e) >= 6:
            z, ch, color = _leading_int(e[2]), _leading_int(e[3]), e[5]
        else:
            z, ch, color = 0, _leading_int(e[2]), e[4]
        if ch < 0 or ch > FPPD_MAX_CHANNELS - 4:
            continue
        if color.startswith("#") and not (len(color) == 7 and all(c in "0123456789abcdefABCDEF" for c in color[1:])):
            continue
        xyz += [_leading_int(e[0]), _leading_int(e[1]), z]
        size.append((_leading_int(e[6]) if len(e) >= 7 and e[6].strip() else 1) * ps)
    result["xyz"] = xyz
    result["size"] = size
    result["count"] = len(size)
    try:
        with open(os.path.join(MEDIADIR, "config", "virtdisplay.json")) as f:
            vj = json.load(f)
    except (OSError, ValueError):
        vj = {}
    objs = []
    for o in vj.get("view_objects", []) or []:
        if not isinstance(o, dict) or str(o.get("Active", "1")) == "0":
            continue
        kind = o.get("DisplayAs")
        if kind == "Mesh" and asset_name_ok(o.get("ObjFile", "")):
            pass
        elif kind != "Gridlines":
            continue
        keep = {k: o[k] for k in ("DisplayAs", "name", "ObjFile", "WorldPosX", "WorldPosY", "WorldPosZ",
                                    "RotateX", "RotateY", "RotateZ", "ScaleX", "ScaleY", "ScaleZ", "Brightness",
                                    "GridWidth", "GridHeight", "GridLineSpacing", "GridColor") if k in o}
        objs.append(keep)
    result["objects"] = objs
    s2 = vj.get("2D-settings") or {}
    result["centerAt0"] = str(s2.get("Display2DCenter0", "0")) == "1"
    try:
        result["previewWidth"] = float(s2.get("previewWidth") or lines[0].split(",")[0])
    except (ValueError, IndexError):
        result["previewWidth"] = 0
    if not size:
        result["error"] = "The Virtual Display map has no pixels."
    return result


ASSET_EXT = {".obj": "model/obj", ".mtl": "model/mtl", ".png": "image/png", ".jpg": "image/jpeg",
             ".jpeg": "image/jpeg", ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif"}
THREE_FILES = {"three.module.js", "three.core.js", "loaders/OBJLoader.module.js",
               "loaders/MTLLoader.module.js", "controls/OrbitControls.module.js"}


def asset_name_ok(name):
    """A plain file name in the assets folder: no folders, no dot files, known type."""
    if not isinstance(name, str) or not name or name.startswith(".") or len(name) > 200:
        return False
    if any(c in name for c in "/\\\x00") or ".." in name:
        return False
    return os.path.splitext(name)[1].lower() in ASSET_EXT


def views_available():
    """Which views can be shown: the output is enabled and the map exists."""
    outs = vd_outputs()
    lines = map_lines()
    has_map = bool(lines and len(lines) > 1)
    return {v: outs[v]["enabled"] and has_map for v in VIEWS}


def vd_layout():
    """The pixel layout from FPP's virtualdisplaymap, for the page to draw.
    Same parsing and de-duplication as FPP's own virtualdisplaybody.php."""
    cfg = vd_config()
    path = os.path.join(MEDIADIR, "config", "virtualdisplaymap")
    result = {"enabled": cfg["enabled"], "width": 0, "height": 0, "pixels": [],
              "background": os.path.exists(os.path.join(MEDIADIR, "images", "virtualdisplaybackground.jpg"))}
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        result["error"] = "No virtualdisplaymap. Set up the Virtual Display in FPP first."
        return result
    lines = [l.strip() for l in lines]
    i = 0
    while i < len(lines) and (not lines[i] or lines[i].startswith("#")):
        i += 1
    try:
        w, h = (int(float(v)) for v in lines[i].split(",")[:2])
    except (IndexError, ValueError):
        result["error"] = "virtualdisplaymap has no size line"
        return result
    seen = set()
    pixels = []
    for line in lines[i + 1:]:
        if not line or line.startswith("#"):
            continue
        e = line.split(",")
        try:
            ox = int(float(e[0]))
            oy = h - int(float(e[1]))
            size = int(e[6]) if len(e) >= 7 and e[6] != "" else 1
        except (IndexError, ValueError):
            continue
        k = vd_key(ox, oy)
        if k in seen:
            continue
        seen.add(k)
        pixels.append([k, ox, oy, size * cfg["pixelSize"]])
    result.update(width=w, height=h, pixels=pixels)
    return result


class VirtualDisplayRelay:
    """One connection to fppd's Virtual Display feed, shared by every page.

    fppd sends only the pixels that changed, and resets its diff for everyone
    whenever anyone new connects, so we hold the only connection, stamp each
    frame with the time it arrived, and keep the last few seconds. A page that
    joins gets the full picture as it was at the start of that window plus
    every frame since, so it can draw the show as far back as it needs to line
    up with the (delayed) audio."""

    HISTORY = 11.0             # seconds of frames kept for late joiners, delay (up to 7.5 s) and Sync (2.6 s)
    HISTORY_BYTES = 24 << 20   # and never more than this
    IDLE_STOP = 15             # seconds after the last page leaves

    def __init__(self, view="2d"):
        self.view = view
        self.prev3d = {}                   # 3D: last full frame, key -> color
        self.lock = threading.Lock()
        self.clients = set()
        self.frames = collections.deque()  # (time, payload)
        self.frames_bytes = 0
        self.base = {}                     # key -> color, as of the oldest kept frame
        self.base_time = 0.0
        self.thread = None
        self.running = False
        self.connected = False
        self.error = ""
        self.last_client_left = 0.0
        threading.Thread(target=self._watchdog, daemon=True).start()

    @staticmethod
    def _apply(state, payload):
        for grp in payload.split("|"):
            color, _, locs = grp.partition(":")
            if locs:
                state.update(dict.fromkeys(locs.split(";"), color))

    @staticmethod
    def _snapshot(state):
        by_color = collections.defaultdict(list)
        for k, c in state.items():
            if c != "000":
                by_color[c].append(k)
        return "|".join(c + ":" + ";".join(ks) for c, ks in by_color.items())

    def _broadcast(self, msg):
        for q in list(self.clients):
            try:
                q.put_nowait(msg)
            except queue.Full:
                self.clients.discard(q)
                q.dead = True

    def _reset(self, t):
        with self.lock:
            self.frames.clear()
            self.frames_bytes = 0
            self.base = {}
            self.base_time = t
            self._broadcast("R %.3f" % t)

    def _frame(self, t, payload):
        with self.lock:
            self.frames.append((t, payload))
            self.frames_bytes += len(payload)
            while self.frames and (self.frames[0][0] < t - self.HISTORY or
                                   self.frames_bytes > self.HISTORY_BYTES):
                ft, fp = self.frames.popleft()
                self.frames_bytes -= len(fp)
                self._apply(self.base, fp)
                self.base_time = ft
            self._broadcast("F %.3f %s" % (t, payload))

    def _delta3d(self, payload):
        """fppd's 3D feed sends every lit pixel in every frame (an empty frame
        means all black). Turn that into the 2D feed's form: only the pixels
        that changed, unlit ones as 000. Pages and history then work alike."""
        cur = {}
        if payload:
            for grp in payload.split("|"):
                color, _, locs = grp.partition(":")
                if locs:
                    cur.update(dict.fromkeys(locs.split(";"), color))
        prev = self.prev3d
        by_color = collections.defaultdict(list)
        for k, c in cur.items():
            if prev.get(k) != c:
                by_color[c].append(k)
        for k in prev.keys() - cur.keys():
            by_color["000"].append(k)
        self.prev3d = cur
        return "|".join(c + ":" + ";".join(ks) for c, ks in by_color.items())

    def _run(self):
        import http.client
        while self.running:
            outs = vd_outputs()[self.view]
            port = outs["port"]
            try:
                if not outs["enabled"]:
                    raise OSError("the %s Virtual Display output is not enabled in FPP" % self.view.upper())
                conn = http.client.HTTPConnection(FPPD_HOST, port, timeout=10)
                conn.request("GET", "/")
                sock = conn.sock  # the response takes it over (conn.sock goes None)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise OSError("fppd answered %d" % resp.status)
                # An idle show sends nothing at all (2D sends only changes,
                # 3D only lit frames), so don't time out and reconnect every
                # few seconds: that also made fppd re-diff for every viewer.
                # fppd stopping or restarting closes the socket, which ends this.
                sock.settimeout(None)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                # fppd diffs a new connection against black: start from black.
                self.prev3d = {}
                self._reset(time.time())
                self.connected = True
                self.error = ""
                log.info("connected to fppd %s Virtual Display feed on port %d", self.view.upper(), port)
                data = []
                got = False
                while self.running:
                    line = resp.readline()
                    if not line:
                        raise OSError("fppd closed the Virtual Display feed")
                    line = line.decode("ascii", "replace").rstrip("\r\n")
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                        got = True
                    elif line == "":
                        payload = "".join(data)
                        data = []
                        if self.view == "3d":
                            if got:
                                payload = self._delta3d(payload)
                        got = False
                        if payload:
                            self._frame(time.time(), payload)
                conn.close()
            except Exception as e:  # noqa: BLE001 - any failure: retry shortly
                if self.connected or not self.error:
                    log.warning("%s Virtual Display feed: %s", self.view.upper(), e)
                self.error = str(e) or e.__class__.__name__
                self.connected = False
                time.sleep(2)
        self.connected = False
        log.info("disconnected from fppd %s Virtual Display feed", self.view.upper())

    def _watchdog(self):
        while True:
            time.sleep(1)
            with self.lock:
                if self.running and not self.clients and \
                        time.monotonic() - self.last_client_left >= self.IDLE_STOP:
                    self.running = False  # the feed thread exits on its next frame

    def add_client(self):
        q = queue.Queue(maxsize=2000)
        q.dead = False
        with self.lock:
            self.running = True
            if not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
            q.put_nowait("S %.3f %s" % (self.base_time or time.time(), self._snapshot(self.base)))
            for t, p in self.frames:
                if q.full():
                    break
                q.put_nowait("F %.3f %s" % (t, p))
            self.clients.add(q)
        return q

    def remove_client(self, q):
        with self.lock:
            self.clients.discard(q)
            self.last_client_left = time.monotonic()

    def info(self):
        return {"connected": self.connected, "viewers": len(self.clients), "error": self.error if self.running else ""}


def fpp_now_playing():
    try:
        with urllib.request.urlopen(FPPD_STATUS, timeout=2) as r:
            st = json.load(r)
    except Exception:
        return {"fppd": False}
    song = st.get("current_song") or ""
    seq = st.get("current_sequence") or ""
    title = os.path.splitext(song or seq)[0]
    pl = st.get("current_playlist") or {}
    return {
        "fppd": True,
        "state": st.get("status_name", ""),
        "title": title,
        "playlist": pl.get("playlist", "") if isinstance(pl, dict) else "",
        "elapsed": st.get("time_elapsed", ""),
        "remaining": st.get("time_remaining", ""),
        "volume": st.get("volume"),
        "host": st.get("host_name", ""),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ShowListener"
    protocol_version = "HTTP/1.0"  # endless stream, ends when the socket closes

    def log_message(self, fmt, *args):
        pass  # keep the plugin log for real events

    def _authorized(self, query):
        key = self.server.cfg.get("listenKey", "")
        if not key:
            return True
        given = query.get("key", [""])[0]
        return hmac.compare_digest(given.encode(), key.encode())

    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        path = url.path.rstrip("/") or "/"

        if path == "/ping":
            return self._send(200, "text/plain", b"ok")
        # FPP's own copy of the three.js library (public code, nothing of the
        # show): no key, because module imports can't carry one.
        if path.startswith("/three/"):
            name = path[len("/three/"):]
            if name not in THREE_FILES:
                return self._send(404, "text/plain", b"not found\n")
            return self._file(os.path.join(FPP_WWW, "js", "logic", "three", *name.split("/")),
                              "text/javascript; charset=utf-8", 86400)
        if not self._authorized(query):
            return self._send(403, "text/plain; charset=utf-8",
                              b"Listen key required: add ?key=YOURKEY to the address.\n")

        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "www", "player.html"), "rb") as f:
                return self._send(200, "text/html; charset=utf-8", f.read())
        if path == "/display":
            if display_info(self.server)["default"] == "none":
                # No Virtual Display output set up (or audio only chosen): the player.
                q = [("novd", "1")] + [("key", k) for k in query.get("key", [])[:1]]
                return self._send(302, "text/plain", b"audio only\n",
                                  {"Location": "./?" + urllib.parse.urlencode(q)})
            with open(os.path.join(HERE, "www", "display.html"), "rb") as f:
                return self._send(200, "text/html; charset=utf-8", f.read())
        if path == "/sync":
            sid = query.get("sid", [""])[0]
            body = {"now": time.time(), "start": self.server.encoder.sync(sid)}
            return self._send(200, "application/json", json.dumps(body).encode())
        view = query.get("view", ["2d"])[0]
        if view not in VIEWS:
            view = "2d"
        if path == "/vd/layout":
            lay = vd_layout3d() if view == "3d" else vd_layout()
            lay["view"] = view
            return self._send(200, "application/json", json.dumps(lay, separators=(",", ":")).encode())
        if path.startswith("/vd/assets/"):
            name = urllib.parse.unquote(path[len("/vd/assets/"):])
            if not asset_name_ok(name):
                return self._send(404, "text/plain", b"not found\n")
            full = os.path.realpath(os.path.join(ASSETS_DIR, name))
            if os.path.dirname(full) != os.path.realpath(ASSETS_DIR):
                return self._send(404, "text/plain", b"not found\n")
            return self._file(full, ASSET_EXT[os.path.splitext(name)[1].lower()], 300)
        if path == "/vd/background.jpg":
            try:
                with open(os.path.join(MEDIADIR, "images", "virtualdisplaybackground.jpg"), "rb") as f:
                    return self._send(200, "image/jpeg", f.read(), {"Cache-Control": "max-age=300"})
            except OSError:
                return self._send(404, "text/plain", b"no background\n")
        if path == "/vd/events":
            return self._vd_events(view)
        if path == "/icon.png":
            with open(os.path.join(HERE, "icon.png"), "rb") as f:
                return self._send(200, "image/png", f.read(), {"Cache-Control": "max-age=86400"})
        if path == "/status":
            body = dict(fpp_now_playing())
            body["stream"] = self.server.encoder.info()
            body["display"] = display_info(self.server)
            return self._send(200, "application/json",
                              json.dumps(body).encode(), {"Access-Control-Allow-Origin": "*"})
        if path in ("/stream.mp3", "/stream"):
            return self._stream()
        self._send(404, "text/plain", b"not found\n")

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("icy-name", "FPP Show Audio")
        self.end_headers()
        if self.command == "HEAD":
            return
        enc = self.server.encoder
        sid = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("sid", [""])[0][:40]
        q = enc.add_client(sid)
        idle = 0
        try:
            while not q.dead:
                try:
                    data = q.get(timeout=1)
                except queue.Empty:
                    idle += 1
                    if idle >= 30:
                        break  # encoder not producing anything; let the player reconnect
                    continue
                idle = 0
                if data is None:
                    break
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            enc.remove_client(q)


    def _file(self, full, ctype, max_age):
        """Send a file from disk in pieces (meshes and textures can be large)."""
        try:
            f = open(full, "rb")
        except OSError:
            return self._send(404, "text/plain", b"not found\n")
        with f:
            size = os.fstat(f.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "max-age=%d" % max_age)
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                shutil.copyfileobj(f, self.wfile, 256 * 1024)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass

    def _vd_events(self, view="2d"):
        """The Virtual Display frames, each stamped with server time:
             S <t> <pixels>   full picture as of t (start from black, then apply)
             F <t> <pixels>   pixels that changed at t (fppd's own format)
             R <t>            everything went black at t (fppd reconnected)"""
        if not views_available().get(view):
            return self._send(404, "text/plain", b"that Virtual Display view is not set up\n")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        vd = self.server.vd[view]
        q = vd.add_client()
        last = time.monotonic()
        try:
            while not q.dead:
                try:
                    msg = q.get(timeout=1)
                except queue.Empty:
                    if time.monotonic() - last > 15:
                        self.wfile.write(b": keepalive\n\n")
                        last = time.monotonic()
                    continue
                self.wfile.write(b"data: " + msg.encode() + b"\n\n")
                last = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            vd.remove_client(q)


def display_info(server):
    """What the pages need to choose a view: which views FPP has set up, the
    preferred one, and how each feed is doing."""
    avail = views_available()
    pref = server.cfg.get("defaultView", "2d")
    if pref == "none" or not any(avail.values()):
        default = "none"
    elif avail.get(pref):
        default = pref
    else:
        default = "3d" if avail["3d"] else "2d"
    info = {"available": avail, "default": default, "preferred": pref,
            "outputs": {v: {k: o[k] for k in ("configured", "enabled")} for v, o in vd_outputs().items()}}
    feeds = {v: server.vd[v].info() for v in VIEWS}
    info["feeds"] = feeds
    # the flat fields the older pages and the FPP status page read
    info["viewers"] = sum(f["viewers"] for f in feeds.values())
    info["connected"] = any(f["connected"] for f in feeds.values())
    info["error"] = next((f["error"] for f in feeds.values() if f["error"]), "")
    return info


def watch_config(server, mtime):
    while True:
        time.sleep(2)
        try:
            m = os.path.getmtime(CONFIG_FILE)
        except OSError:
            m = None
        if m != mtime:
            log.info("settings changed, restarting")
            server.encoder.shutdown()
            os._exit(0)  # systemd brings us back with the new settings


def main():
    setup_logging()
    for tool in ("gst-launch-1.0",):
        if not shutil.which(tool):
            log.error("%s not found; this plugin needs FPP 10 (GStreamer + PipeWire)", tool)
    cfg = read_config()
    port = int_setting(cfg, "port", 1024, 65535)
    try:
        mtime = os.path.getmtime(CONFIG_FILE)
    except OSError:
        mtime = None

    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.cfg = cfg
    server.encoder = Encoder(cfg)
    server.vd = {v: VirtualDisplayRelay(v) for v in VIEWS}

    def stop(*_):
        server.encoder.shutdown()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=watch_config, args=(server, mtime), daemon=True).start()
    log.info("Show Listener on port %d, %d kbps MP3, capture: %s, key %s",
             port, server.encoder.bitrate, server.encoder.target or "FPP default output",
             "set" if cfg.get("listenKey") else "not set")
    server.serve_forever()


if __name__ == "__main__":
    main()
