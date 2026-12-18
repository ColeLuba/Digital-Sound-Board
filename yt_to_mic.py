"""
YouTube -> Mic
==============
Paste a YouTube link, press Play, and the video's audio is mixed into your
microphone so people in game voice chat hear it. Your real voice keeps going
through at the same time, and you hear the video in your headphones too.

How the audio flows:

    your real mic ─────────────┐
                               ├──► "CABLE Input"  ──► (VB-CABLE) ──► "CABLE Output"  ◄── set as mic in your game
    YouTube audio ─────────────┤
                               └──► your headphones (so you hear it too)

Needs: VB-CABLE (free virtual audio cable, https://vb-audio.com/Cable/),
Python packages yt-dlp, sounddevice, numpy, and ffmpeg on PATH.
Keep this window open while you play: it carries your voice into the cable.

Your voice can be boosted (with a limiter so it doesn't crackle) and gated, so
background noise isn't sent while you aren't talking. Links can be saved and
tied to numpad keys, which work while a game is in front.
"""

import collections
import ctypes
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk, messagebox, simpledialog

import numpy as np
import sounddevice as sd

SR = 48000          # sample rate used everywhere inside the app
CH = 2              # stereo
BLOCK = 480         # 10 ms blocks
DB_FLOOR = -80.0    # left edge of the mic meter
SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".yt_to_mic.json")
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


# ---------------------------------------------------------------- ring buffer
class Ring:
    """Thread-safe float32 frame FIFO with a fixed capacity."""

    def __init__(self, seconds, channels):
        self.buf = np.zeros((int(SR * seconds), channels), np.float32)
        self.cap = len(self.buf)
        self.r = self.w = self.n = 0
        self.lock = threading.Lock()

    def space(self):
        with self.lock:
            return self.cap - self.n

    def size(self):
        with self.lock:
            return self.n

    def clear(self):
        with self.lock:
            self.r = self.w = self.n = 0

    def write(self, data, drop_oldest=False):
        with self.lock:
            k = len(data)
            if k > self.cap:
                data, k = data[-self.cap:], self.cap
            free = self.cap - self.n
            if k > free:
                if not drop_oldest:
                    data, k = data[:free], free
                else:
                    over = k - free
                    self.r = (self.r + over) % self.cap
                    self.n -= over
            first = min(k, self.cap - self.w)
            self.buf[self.w:self.w + first] = data[:first]
            self.buf[:k - first] = data[first:k]
            self.w = (self.w + k) % self.cap
            self.n += k
            return k

    def read(self, k):
        """Return exactly k frames, zero-padded if not enough are buffered."""
        out = np.zeros((k, self.buf.shape[1]), np.float32)
        with self.lock:
            m = min(k, self.n)
            first = min(m, self.cap - self.r)
            out[:first] = self.buf[self.r:self.r + first]
            out[first:m] = self.buf[:m - first]
            self.r = (self.r + m) % self.cap
            self.n -= m
        return out


# ---------------------------------------------------------------- voice processing
class VoiceProcessor:
    """Boost, noise gate and limiter for the mic, one 10 ms block at a time.

    Audio leaves two blocks (20 ms) after it arrives. That head start lets the
    gate open before the first syllable, and the limiter turn down before a peak.
    """

    LOOKAHEAD = 2
    HOLD_BLOCKS = 30        # stay open 300 ms after the last speech
    HYSTERESIS_DB = 6.0     # once open, quieter speech keeps it open
    CEILING = 0.9

    def __init__(self):
        self.window = np.hanning(BLOCK).astype(np.float32)
        self.norm = 2.0 / (BLOCK * float(np.sum(self.window ** 2)))
        freqs = np.fft.rfftfreq(BLOCK, 1 / SR)
        self.band = (freqs >= 200) & (freqs <= 6000)    # ignore rumble and hiss
        self.delay = collections.deque((np.zeros(BLOCK, np.float32), 1.0) for _ in range(self.LOOKAHEAD))
        self.loud_blocks = 0
        self.hold = 0
        self.gate_gain = 0.0
        self.limit_gain = 1.0

    def level_db(self, x):
        power = float(np.sum(np.abs(np.fft.rfft(x * self.window)[self.band]) ** 2)) * self.norm
        return 10 * float(np.log10(power + 1e-12))

    def process(self, x, gain, gate_on, threshold_db):
        """Return (processed block, input level in dB, gate is open)."""
        db = self.level_db(x)
        # two loud blocks in a row to open, so a single click doesn't
        self.loud_blocks = self.loud_blocks + 1 if db > threshold_db else 0
        if self.loud_blocks >= 2 or (self.hold and db > threshold_db - self.HYSTERESIS_DB):
            self.hold = self.HOLD_BLOCKS
        elif self.hold:
            self.hold -= 1
        is_open = not gate_on or self.hold > 0

        boosted = x * gain
        peak = float(np.abs(boosted).max())
        self.delay.append((boosted, min(1.0, self.CEILING / peak) if peak > 0 else 1.0))
        out, limit = self.delay.popleft()

        gate_to = 1.0 if is_open else max(0.0, self.gate_gain - 0.1)
        limit_to = min(limit, self.delay[0][1], self.limit_gain + 0.02)
        out = (out * np.linspace(self.gate_gain, gate_to, BLOCK, dtype=np.float32)
                   * np.linspace(self.limit_gain, limit_to, BLOCK, dtype=np.float32))
        self.gate_gain, self.limit_gain = gate_to, limit_to
        return out, db, is_open


def soft_clip(x):
    """Round off anything above 0.8 instead of chopping it at 1.0."""
    over = np.abs(x) > 0.8
    if over.any():
        x[over] = np.sign(x[over]) * (0.8 + 0.2 * np.tanh((np.abs(x[over]) - 0.8) / 0.2))
    return x


# ---------------------------------------------------------------- audio engine
class Playback:
    """One press of Play. The engine ignores it once it's no longer `current`."""

    def __init__(self, url):
        self.url = url
        self.proc = None


class Engine:
    CACHE_SECONDS = 3 * 3600    # YouTube's stream addresses last about 6 hours

    def __init__(self, on_status):
        self.on_status = on_status
        self.mic_ring = Ring(0.5, 1)
        self.hear_ring = Ring(0.5, 1)       # your own voice heading to headphones
        self.cable_ring = Ring(1.0, CH)     # video audio heading into the mic
        self.monitor_ring = Ring(1.0, CH)   # video audio heading to headphones
        self.streams = []
        self.lock = threading.Lock()        # guards `current` and what it writes
        self.current = None
        self.cache = {}
        self.paused = False
        self.playing = False
        self.played_frames = 0
        self.duration = 0.0
        self.title = ""
        # live-adjustable settings
        self.video_to_mic = 0.6
        self.video_to_ears = 0.6
        self.mic_gain = 1.0
        self.mic_enabled = True
        self.gate_on = False
        self.gate_db = -50.0
        self.hear_myself = False
        # for the meters
        self.mic_level = 0.0
        self.mic_db = DB_FLOOR
        self.gate_open = False
        self.video_level = 0.0
        self.noise_samples = None           # a list while learning background noise

    # ----- device streams
    @staticmethod
    def _extra():
        try:
            return sd.WasapiSettings(auto_convert=True)
        except Exception:
            return None

    def open_devices(self, mic_idx, cable_idx, monitor_idx):
        self.close_devices()
        extra = self._extra()
        voice = VoiceProcessor()

        def mic_cb(indata, frames, t, status):
            out, db, self.gate_open = voice.process(
                indata.mean(axis=1), self.mic_gain, self.gate_on, self.gate_db)
            self.mic_db = max(db, self.mic_db - 1.0)
            self.mic_level = max(float(np.abs(out).max()), self.mic_level * 0.95)
            samples = self.noise_samples
            if samples is not None:
                samples.append(db)
            if self.mic_enabled:
                self.mic_ring.write(out[:, None], drop_oldest=True)
            if self.hear_myself:
                self.hear_ring.write(out[:, None], drop_oldest=True)

        def read_fresh(ring, frames):
            # keep voice latency low: if a backlog grows, skip ahead
            backlog = ring.size()
            if backlog > frames * 4:
                ring.read(backlog - frames * 2)
            return ring.read(frames)

        def cable_cb(outdata, frames, t, status):
            mix = np.zeros((frames, CH), np.float32)
            if self.playing and not self.paused:
                mix = self.cable_ring.read(frames)
                self.played_frames += frames
            self.video_level = float(np.abs(mix).max())
            # the voice is mono and is added to both channels
            mix = mix * self.video_to_mic + read_fresh(self.mic_ring, frames)
            outdata[:] = soft_clip(mix)[:, :outdata.shape[1]]

        def monitor_cb(outdata, frames, t, status):
            mix = np.zeros((frames, CH), np.float32)
            if self.playing and not self.paused:
                mix = self.monitor_ring.read(frames) * self.video_to_ears
            mix = mix + read_fresh(self.hear_ring, frames)
            outdata[:] = soft_clip(mix)[:, :outdata.shape[1]]

        def mk(kind, idx, cb, ch):
            cls = sd.InputStream if kind == "in" else sd.OutputStream
            try:
                return cls(device=idx, channels=ch, samplerate=SR, blocksize=BLOCK,
                           latency="low", callback=cb, extra_settings=extra)
            except Exception:
                return cls(device=idx, channels=ch, samplerate=SR, blocksize=BLOCK,
                           latency="low", callback=cb)

        cable_ch = min(CH, sd.query_devices(cable_idx)["max_output_channels"])
        self.streams.append(mk("out", cable_idx, cable_cb, cable_ch))
        if mic_idx is not None:
            self.streams.append(mk("in", mic_idx, mic_cb, 1))
        if monitor_idx is not None:
            mon_ch = min(CH, sd.query_devices(monitor_idx)["max_output_channels"])
            self.streams.append(mk("out", monitor_idx, monitor_cb, mon_ch))
        for s in self.streams:
            s.start()

    def close_devices(self):
        for s in self.streams:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        self.streams = []

    # ----- playback
    def play(self, url):
        self.stop()
        pb = Playback(url)
        with self.lock:
            self.current = pb
        threading.Thread(target=self._run, args=(pb,), daemon=True).start()

    def stop(self):
        with self.lock:
            pb, self.current = self.current, None
            self.playing = self.paused = False
            self.played_frames = 0
            self.cable_ring.clear()
            self.monitor_ring.clear()
            if pb and pb.proc:
                pb.proc.kill()

    def _cached(self, url):
        hit = self.cache.get(url)
        return hit[1] if hit and time.time() - hit[0] < self.CACHE_SECONDS else None

    def lookup(self, url):
        """Return (stream url, title, duration, headers), remembered for a few hours."""
        result = self._cached(url)
        if result:
            return result
        cmd = [sys.executable, "-m", "yt_dlp", "-f", "bestaudio/best", "-j",
               "--no-playlist", "--no-warnings", "--", url]
        # ask for UTF-8 so titles with accents or emoji survive
        out = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace",
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                             creationflags=NO_WINDOW, timeout=60)
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "yt-dlp failed")
        info = json.loads(out.stdout.splitlines()[0])
        result = (info["url"], info.get("title") or url, float(info.get("duration") or 0),
                  info.get("http_headers") or {})
        self.cache[url] = (time.time(), result)
        return result

    def _run(self, pb):
        status = "Finished"
        try:
            remembered = self._cached(pb.url) is not None
            if not self._stream(pb) and self.current is pb:
                # a remembered stream address may have expired: look it up again
                self.cache.pop(pb.url, None)
                if not remembered or not self._stream(pb):
                    status = "Error: couldn't open this video's audio"
        except Exception as e:  # noqa: BLE001
            status = f"Error: {e}"
        with self.lock:
            if self.current is not pb:
                return
            self.current = None
            self.playing = self.paused = False
        self.on_status(status)

    def _stream(self, pb):
        """Play until the end or until replaced. Returns False if no audio arrived."""
        self.on_status("Loading…" if self._cached(pb.url) else "Looking up video…")
        stream_url, title, duration, headers = self.lookup(pb.url)
        hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
               "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if hdr:
            cmd += ["-headers", hdr]
        cmd += ["-i", stream_url, "-vn", "-f", "f32le", "-ac", str(CH), "-ar", str(SR), "pipe:1"]
        with self.lock:
            if self.current is not pb:
                return True
            pb.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        got_audio = False
        try:
            while raw := pb.proc.stdout.read(BLOCK * CH * 4 * 4):
                raw = raw[:len(raw) - len(raw) % (CH * 4)]
                chunk = np.frombuffer(raw, np.float32).reshape(-1, CH)
                # pace on the cable (the important output); headphones are best-effort
                while self.current is pb and self.cable_ring.space() < len(chunk):
                    time.sleep(0.005)
                with self.lock:
                    if self.current is not pb:
                        return True
                    self.cable_ring.write(chunk)
                    self.monitor_ring.write(chunk, drop_oldest=True)
                    if not got_audio:
                        got_audio = True
                        self.title, self.duration = title, duration
                        self.playing = True
                        self.on_status(f"Playing: {title}")
            # let the buffered tail play out
            while self.current is pb and self.cable_ring.size() > 0:
                time.sleep(0.02)
            return got_audio
        finally:
            pb.proc.kill()
            pb.proc.stdout.close()


# ---------------------------------------------------------------- numpad keys
# Physical key positions, so they work with Num Lock off or Shift held, and the
# separate arrow / Home / End keys never count as numpad keys.
NUMPAD = {
    (0x52, False): "Num 0", (0x4F, False): "Num 1", (0x50, False): "Num 2", (0x51, False): "Num 3",
    (0x4B, False): "Num 4", (0x4C, False): "Num 5", (0x4D, False): "Num 6", (0x47, False): "Num 7",
    (0x48, False): "Num 8", (0x49, False): "Num 9", (0x53, False): "Num .", (0x4E, False): "Num +",
    (0x4A, False): "Num -", (0x37, False): "Num *", (0x35, True): "Num /",
}


class NumpadListener:
    """Calls on_key(name) for each numpad press, even when a game is in front.

    Uses Windows Raw Input, which only listens: the game still gets the key.
    """

    WM_INPUT, WM_QUIT, HWND_MESSAGE = 0x00FF, 0x0012, -3
    RIDEV_INPUTSINK, RID_INPUT = 0x100, 0x10000003

    class Device(ctypes.Structure):
        _fields_ = [("page", wintypes.USHORT), ("usage", wintypes.USHORT),
                    ("flags", wintypes.DWORD), ("hwnd", wintypes.HWND)]

    class KeyEvent(ctypes.Structure):   # RAWINPUTHEADER followed by RAWKEYBOARD
        _fields_ = [("type", wintypes.DWORD), ("size", wintypes.DWORD),
                    ("device", wintypes.HANDLE), ("wparam", wintypes.WPARAM),
                    ("scan", wintypes.USHORT), ("flags", wintypes.USHORT),
                    ("reserved", wintypes.USHORT), ("vkey", wintypes.USHORT),
                    ("message", wintypes.UINT), ("extra", wintypes.ULONG)]

    HEADER_SIZE = KeyEvent.scan.offset

    def __init__(self, on_key, keys=NUMPAD):
        self.on_key = on_key
        self.keys = keys
        self.down = set()
        self.error = None
        self.thread_id = None
        ready = threading.Event()
        threading.Thread(target=self._run, args=(ready,), daemon=True).start()
        ready.wait(2)

    def handle(self, scan, flags):
        key = (scan, bool(flags & 2))
        name = self.keys.get(key)
        if name is None:
            return
        if flags & 1:                   # released
            self.down.discard(key)
        elif key not in self.down:      # ignore auto-repeat while held
            self.down.add(key)
            self.on_key(name)

    def _run(self, ready):
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32")
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u.RegisterRawInputDevices.argtypes = [ctypes.POINTER(self.Device), wintypes.UINT, wintypes.UINT]
        u.GetRawInputData.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                      ctypes.POINTER(wintypes.UINT), wintypes.UINT]
        u.GetRawInputData.restype = wintypes.UINT
        u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]

        hwnd = u.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0,
                                 wintypes.HWND(self.HWND_MESSAGE), None, None, None)
        device = self.Device(1, 6, self.RIDEV_INPUTSINK, hwnd)  # generic desktop / keyboard
        if not hwnd or not u.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)):
            self.error = f"Windows error {ctypes.get_last_error()}"
            ready.set()
            return
        self.thread_id = k.GetCurrentThreadId()
        ready.set()

        msg, event = wintypes.MSG(), self.KeyEvent()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_INPUT:
                size = wintypes.UINT(ctypes.sizeof(event))
                got = u.GetRawInputData(msg.lParam, self.RID_INPUT, ctypes.byref(event),
                                        ctypes.byref(size), self.HEADER_SIZE)
                if got != 0xFFFFFFFF and event.type == 1:
                    self.handle(event.scan, event.flags)
            u.DispatchMessageW(ctypes.byref(msg))

    def close(self):
        if self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, self.WM_QUIT, 0, 0)


# ---------------------------------------------------------------- device helpers
def preferred_hostapi():
    for i, h in enumerate(sd.query_hostapis()):
        if "WASAPI" in h["name"]:
            return i
    return sd.default.hostapi if sd.default.hostapi is not None else 0


def list_devices(kind):
    api = preferred_hostapi()
    key = "max_input_channels" if kind == "in" else "max_output_channels"
    return [(i, d["name"]) for i, d in enumerate(sd.query_devices())
            if d["hostapi"] == api and d[key] > 0]


def default_device(kind):
    api = sd.query_hostapis(preferred_hostapi())
    idx = api["default_input_device" if kind == "in" else "default_output_device"]
    return idx if idx is not None and idx >= 0 else None


# ---------------------------------------------------------------- UI
class App:
    METER_W, METER_H = 330, 18

    def __init__(self, root):
        self.root = root
        root.title("YouTube → Mic")
        root.resizable(False, False)
        # other threads post (kind, *data) here; _tick handles them on the UI thread
        self.events = queue.Queue()
        self.status = tk.StringVar(value="Paste a YouTube link and press Play")
        self.engine = Engine(lambda s: self.events.put(("status", s)))
        self.settings = self._load_settings()
        self.links = [dict(name=l["name"], url=l["url"], key=l.get("key", ""))
                      for l in self.settings.get("links", [])]

        outer = ttk.Frame(root, padding=10)
        outer.grid()
        self._build_player(outer)
        self._build_links(outer)
        self._build_voice(outer)
        self._build_devices(outer)
        ttk.Label(outer, textvariable=self.status, wraplength=560, foreground="#444").grid(
            sticky="w", padx=8, pady=(8, 0))

        self.apply_devices()
        self.numpad = NumpadListener(lambda key: self.events.put(("key", key)))
        if self.numpad.error:
            self.status.set(f"Numpad keys are unavailable ({self.numpad.error}).")
        self._preload([l["url"] for l in self.links if l["key"]])
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._tick()

    @staticmethod
    def _section(parent, title):
        frm = ttk.LabelFrame(parent, text=title, padding=6)
        frm.grid(sticky="we", pady=4)
        return frm

    def _build_player(self, parent):
        frm = self._section(parent, "Play a video")
        ttk.Label(frm, text="YouTube link").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        self.url = ttk.Entry(frm, width=62)
        self.url.grid(row=0, column=1, columnspan=2, sticky="we", padx=8, pady=4)
        self.url.bind("<Return>", lambda e: self.on_play())
        btns = ttk.Frame(frm)
        btns.grid(row=1, column=0, columnspan=3, sticky="w", padx=8, pady=4)
        ttk.Button(btns, text="Paste & Play", command=self.on_paste_play).pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="▶ Play", command=self.on_play).pack(side="left", padx=6)
        self.pause_btn = ttk.Button(btns, text="⏸ Pause", command=self.on_pause)
        self.pause_btn.pack(side="left", padx=6)
        ttk.Button(btns, text="■ Stop", command=self.on_stop).pack(side="left", padx=6)
        ttk.Button(btns, text="★ Save link", command=self.on_save_link).pack(side="left", padx=6)
        self.time_lbl = ttk.Label(btns, text="")
        self.time_lbl.pack(side="left", padx=10)
        self._slider(frm, 2, "Video volume in mic", "video_to_mic", 0.6)
        self._slider(frm, 3, "Video volume for you", "video_to_ears", 0.6)

    def _build_links(self, parent):
        frm = self._section(parent, "Saved links")
        self.tree = ttk.Treeview(frm, columns=("key", "name"), show="headings", height=6, selectmode="browse")
        self.tree.heading("key", text="Key")
        self.tree.heading("name", text="Name", anchor="w")
        self.tree.column("key", width=70, anchor="center", stretch=False)
        self.tree.column("name", width=470)
        self.tree.grid(row=0, column=0, sticky="we", padx=(8, 0), pady=4)
        bar = ttk.Scrollbar(frm, command=self.tree.yview)
        bar.grid(row=0, column=1, sticky="ns", pady=4)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.bind("<Double-1>", lambda e: self.tree.identify_row(e.y) and self.on_play_saved())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_selected_key())

        row = ttk.Frame(frm)
        row.grid(row=1, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        ttk.Button(row, text="▶ Play", command=self.on_play_saved).pack(side="left", padx=(0, 6))
        ttk.Label(row, text="Numpad key").pack(side="left", padx=(10, 4))
        self.key_cb = ttk.Combobox(row, values=["None", *NUMPAD.values()], state="readonly", width=8)
        self.key_cb.pack(side="left")
        self.key_cb.bind("<<ComboboxSelected>>", lambda e: self.on_set_key())
        ttk.Button(row, text="Rename", command=self.on_rename).pack(side="left", padx=(16, 6))
        ttk.Button(row, text="Remove", command=self.on_remove).pack(side="left")
        self.keys_on = tk.BooleanVar(value=self.settings.get("keys_on", True))
        ttk.Checkbutton(frm, text="Numpad keys on (they work in games too; press again to stop)",
                        variable=self.keys_on).grid(row=2, column=0, columnspan=2, sticky="w", padx=8)
        self._refresh_links()

    def _build_voice(self, parent):
        frm = self._section(parent, "Your voice")
        self._slider(frm, 0, "Your voice volume", "mic_gain", 1.0, maximum=8.0)

        self.engine.gate_db = float(self.settings.get("gate_db", -50.0))
        ttk.Label(frm, text="Mic pickup").grid(row=1, column=0, sticky="w", padx=8)
        self.meter = tk.Canvas(frm, width=self.METER_W, height=self.METER_H, background="#ddd",
                               highlightthickness=0, cursor="sb_h_double_arrow")
        self.meter.grid(row=1, column=1, sticky="w", padx=8, pady=4)
        self.meter_bar = self.meter.create_rectangle(0, 0, 0, self.METER_H, width=0)
        self.meter_line = self.meter.create_line(0, 0, 0, self.METER_H, width=3)
        for ev in ("<Button-1>", "<B1-Motion>"):
            self.meter.bind(ev, self._drag_gate)
        self.gate_lbl = ttk.Label(frm, width=12)
        self.gate_lbl.grid(row=1, column=2, sticky="w")
        ttk.Label(frm, foreground="#666", text="Drag the line: above your background noise, below your voice."
                  ).grid(row=2, column=1, columnspan=2, sticky="w", padx=8)

        row = ttk.Frame(frm)
        row.grid(row=3, column=0, columnspan=3, sticky="w", padx=8, pady=4)
        self.gate_on = tk.BooleanVar(value=self.settings.get("gate_on", False))
        ttk.Checkbutton(row, text="Block background noise", variable=self.gate_on,
                        command=self._sync_toggles).pack(side="left")
        self.learn_btn = ttk.Button(row, text="Set it for me", command=self.on_learn_noise)
        self.learn_btn.pack(side="left", padx=12)
        self.hear = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Hear myself", variable=self.hear,
                        command=self._sync_toggles).pack(side="left", padx=6)
        self.mic_on = tk.BooleanVar(value=self.settings.get("mic_enabled", True))
        ttk.Checkbutton(row, text="Send my voice", variable=self.mic_on,
                        command=self._sync_toggles).pack(side="left", padx=6)
        self._sync_toggles()

        row = ttk.Frame(frm)
        row.grid(row=4, column=0, columnspan=3, sticky="w", padx=8, pady=4)
        ttk.Label(row, text="Sent to game:   Voice").pack(side="left")
        self.mic_meter = ttk.Progressbar(row, length=150, maximum=1.0)
        self.mic_meter.pack(side="left", padx=(4, 16))
        ttk.Label(row, text="Video").pack(side="left")
        self.vid_meter = ttk.Progressbar(row, length=150, maximum=1.0)
        self.vid_meter.pack(side="left", padx=4)

    def _build_devices(self, parent):
        frm = self._section(parent, "Devices")
        self.ins = list_devices("in")
        self.outs = list_devices("out")

        def box(row, label, devices):
            ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=3)
            cb = ttk.Combobox(frm, values=[n for _, n in devices], state="readonly", width=62)
            cb.grid(row=row, column=1, padx=8, pady=3)
            cb.bind("<<ComboboxSelected>>", lambda e: self.apply_devices())
            return cb

        self.mic_cb = box(0, "Your real mic", self.ins)
        self.cable_cb = box(1, "Virtual cable", self.outs)
        self.mon_cb = box(2, "Your headphones", self.outs)
        self._pick_defaults()

    # ----- settings
    def _load_settings(self):
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_settings(self):
        data = {
            "mic": self.mic_cb.get(), "cable": self.cable_cb.get(), "monitor": self.mon_cb.get(),
            "video_to_mic": self.engine.video_to_mic, "video_to_ears": self.engine.video_to_ears,
            "mic_gain": self.engine.mic_gain, "mic_enabled": self.mic_on.get(),
            "gate_on": self.gate_on.get(), "gate_db": self.engine.gate_db,
            "keys_on": self.keys_on.get(), "links": self.links,
        }
        try:
            # write a new file, then swap it in, so a crash can't lose saved links
            with open(SETTINGS_FILE + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(SETTINGS_FILE + ".tmp", SETTINGS_FILE)
        except OSError as e:
            self.status.set(f"Couldn't save your settings: {e}")

    def _pick_defaults(self):
        def choose(cb, names, saved, fallback_pred, default_idx, devices):
            if saved in names:
                cb.set(saved)
                return
            for n in names:
                if fallback_pred(n):
                    cb.set(n)
                    return
            for i, n in devices:
                if i == default_idx:
                    cb.set(n)
                    return
            if names:
                cb.set(names[0])

        in_names = [n for _, n in self.ins]
        out_names = [n for _, n in self.outs]
        is_cable = lambda n: "cable input" in n.lower() or "vb-audio" in n.lower()
        choose(self.mic_cb, in_names, self.settings.get("mic"),
               lambda n: False, default_device("in"), self.ins)
        # don't pick the cable's own output as "real mic"
        if "cable output" in self.mic_cb.get().lower():
            for n in in_names:
                if "cable" not in n.lower():
                    self.mic_cb.set(n)
                    break
        choose(self.cable_cb, out_names, self.settings.get("cable"), is_cable, None, self.outs)
        choose(self.mon_cb, out_names, self.settings.get("monitor"),
               lambda n: False, default_device("out"), self.outs)

    def _slider(self, frm, row, label, attr, default, maximum=1.0):
        val = float(self.settings.get(attr, default))
        setattr(self.engine, attr, val)
        ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=4)
        pct = ttk.Label(frm, width=12, text=f"{val:.0%}")
        pct.grid(row=row, column=2, sticky="w")

        def changed(v):
            setattr(self.engine, attr, float(v))
            pct.config(text=f"{float(v):.0%}")

        ttk.Scale(frm, from_=0.0, to=maximum, value=val, length=330, command=changed).grid(
            row=row, column=1, sticky="w", padx=8, pady=4)

    # ----- voice
    def _sync_toggles(self):
        self.engine.mic_enabled = self.mic_on.get()
        self.engine.gate_on = self.gate_on.get()
        self.engine.hear_myself = self.hear.get()

    def _drag_gate(self, event):
        x = min(max(event.x, 0), self.METER_W)
        self.engine.gate_db = DB_FLOOR * (1 - x / self.METER_W)
        self.gate_on.set(True)
        self._sync_toggles()

    def on_learn_noise(self):
        self.engine.noise_samples = []
        self.learn_btn.state(["disabled"])
        self.status.set("Stay quiet for 3 seconds, and leave your background noise on…")
        self.root.after(3000, self._finish_learning)

    def _finish_learning(self):
        samples, self.engine.noise_samples = self.engine.noise_samples, None
        self.learn_btn.state(["!disabled"])
        if len(samples) < 50:
            self.status.set("No sound is coming from your mic. Check the 'Your real mic' box.")
            return
        self.engine.gate_db = float(np.clip(np.percentile(samples, 95) + 8, -70, -15))
        self.gate_on.set(True)
        self._sync_toggles()
        self._save_settings()
        self.status.set("Done. Talk normally: the bar should turn green. "
                        "If your words get cut off, drag the line left.")

    # ----- devices
    def _idx(self, devices, name):
        for i, n in devices:
            if n == name:
                return i
        return None

    def apply_devices(self):
        cable = self._idx(self.outs, self.cable_cb.get())
        mic = self._idx(self.ins, self.mic_cb.get())
        mon = self._idx(self.outs, self.mon_cb.get())
        if cable is None:
            self.status.set("Pick your virtual cable (install VB-CABLE first if it isn't listed).")
            return
        if mon == cable:
            mon = None
        try:
            self.engine.open_devices(mic, cable, mon)
            if "cable" not in self.cable_cb.get().lower():
                self.status.set("Warning: the 'Virtual cable' box doesn't look like VB-CABLE. "
                                "Install VB-CABLE and pick 'CABLE Input'.")
            elif not self.engine.playing:
                self.status.set("Ready. In your game, set the microphone to 'CABLE Output'.")
            self._save_settings()
        except Exception as e:  # noqa: BLE001
            self.status.set(f"Could not open audio device: {e}")

    # ----- saved links
    def _selected(self):
        sel = self.tree.selection()
        if not sel:
            self.status.set("Pick a saved link first.")
            return None
        return self.links[int(sel[0])]

    def _refresh_links(self, select=None):
        self.tree.delete(*self.tree.get_children())
        for i, link in enumerate(self.links):
            self.tree.insert("", "end", iid=str(i), values=(link["key"], link["name"]))
            if link is select:
                self.tree.selection_set(str(i))
                self.tree.see(str(i))
        self._show_selected_key()

    def _show_selected_key(self):
        sel = self.tree.selection()
        self.key_cb.set((self.links[int(sel[0])]["key"] or "None") if sel else "None")

    def _links_changed(self, select=None):
        self._refresh_links(select)
        self._save_settings()

    def _preload(self, urls):
        """Look videos up ahead of time, so saved links start right away."""
        def work():
            for url in urls:
                try:
                    self.events.put(("title", url, self.engine.lookup(url)[1]))
                except Exception as e:  # noqa: BLE001
                    self.events.put(("status", f"Couldn't look up {url}: {e}"))
        if urls:
            threading.Thread(target=work, daemon=True).start()

    def on_save_link(self):
        url = self.url.get().strip()
        if not url.startswith(("http://", "https://")):
            self.status.set("Paste a YouTube link in the box first, then save it.")
            return
        link = next((l for l in self.links if l["url"] == url), None)
        if link is None:
            link = {"name": url, "url": url, "key": ""}     # renamed once the title is known
            self.links.append(link)
            self._preload([url])
        self._links_changed(link)
        self.status.set("Saved. Pick a numpad key for it below the list.")

    def on_set_key(self):
        link = self._selected()
        if link is None:
            self.key_cb.set("None")
            return
        key = self.key_cb.get()
        key = "" if key == "None" else key
        for other in self.links:            # one link per key
            if key and other["key"] == key:
                other["key"] = ""
        link["key"] = key
        self._links_changed(link)
        if key:
            self._preload([link["url"]])
            self.status.set(f"{key} now plays: {link['name']}")

    def on_rename(self):
        link = self._selected()
        if link:
            name = simpledialog.askstring("Rename", "New name:", initialvalue=link["name"], parent=self.root)
            if name and name.strip():
                link["name"] = name.strip()
                self._links_changed(link)

    def on_remove(self):
        link = self._selected()
        if link and messagebox.askyesno("Remove link", f"Remove \"{link['name']}\"?", parent=self.root):
            self.links.remove(link)
            self._links_changed()

    def on_play_saved(self):
        link = self._selected()
        if link:
            self._play(link["url"])

    def _on_key(self, key):
        if not self.keys_on.get():
            return
        try:
            focus = self.root.focus_get()
        except KeyError:        # an open dropdown list
            focus = None
        if focus is not None and focus.winfo_class() in ("Entry", "TEntry"):
            return              # typing digits in this window
        link = next((l for l in self.links if l["key"] == key), None)
        if link is None:
            return
        current = self.engine.current
        if current and current.url == link["url"]:
            self.on_stop()
        else:
            self._play(link["url"])

    # ----- buttons
    def _play(self, url):
        self.pause_btn.config(text="⏸ Pause")
        self.engine.play(url)

    def on_paste_play(self):
        try:
            text = self.root.clipboard_get().strip()
        except tk.TclError:
            text = ""
        if text:
            self.url.delete(0, "end")
            self.url.insert(0, text)
        self.on_play()

    def on_play(self):
        url = self.url.get().strip()
        if not url:
            self.status.set("Paste a YouTube link first.")
            return
        self._play(url)

    def on_stop(self):
        if self.engine.current:
            self.status.set("Stopped")
        self.pause_btn.config(text="⏸ Pause")
        self.engine.stop()

    def on_pause(self):
        if not self.engine.playing:
            return
        self.engine.paused = not self.engine.paused
        self.pause_btn.config(text="▶ Resume" if self.engine.paused else "⏸ Pause")

    # ----- 20 times a second
    def _handle_event(self, kind, *data):
        if kind == "status":
            self.status.set(data[0])
        elif kind == "key":
            self._on_key(data[0])
        elif kind == "title":
            url, title = data
            for link in self.links:
                if link["url"] == url and link["name"] == url:
                    link["name"] = title
                    sel = self.tree.selection()
                    self._links_changed(self.links[int(sel[0])] if sel else None)

    def _draw_meter(self):
        e = self.engine
        x = lambda db: self.METER_W * (1 - max(DB_FLOOR, min(0.0, db)) / DB_FLOOR)
        self.meter.coords(self.meter_bar, 0, 0, x(e.mic_db), self.METER_H)
        self.meter.itemconfig(self.meter_bar, fill="#3a3" if e.gate_open else "#999")
        line = x(e.gate_db)
        self.meter.coords(self.meter_line, line, 0, line, self.METER_H)
        self.meter.itemconfig(self.meter_line, fill="#c00" if e.gate_on else "#aaa")
        self.gate_lbl.config(text="" if not e.gate_on else "Sending" if e.gate_open else "Blocked")

    def _tick(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(*event)
        e = self.engine
        self._draw_meter()
        self.mic_meter["value"] = min(1.0, e.mic_level) if e.mic_enabled else 0
        self.vid_meter["value"] = min(1.0, e.video_level * e.video_to_mic)
        if e.playing:
            pos = e.played_frames / SR
            fmt = lambda s: f"{int(s // 60)}:{int(s % 60):02d}"
            self.time_lbl.config(text=f"{fmt(pos)} / {fmt(e.duration)}" if e.duration else fmt(pos))
        else:
            self.time_lbl.config(text="")
        self.root.after(50, self._tick)

    def on_close(self):
        self._save_settings()
        self.numpad.close()
        self.engine.stop()
        self.engine.close_devices()
        self.root.destroy()


def main():
    if not shutil.which("ffmpeg"):
        tk.Tk().withdraw()
        messagebox.showerror("YouTube → Mic", "ffmpeg was not found on PATH.")
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
