"""
Digital Sound Board
===================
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
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk, messagebox

import numpy as np
import sounddevice as sd

import widgets as W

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
    LEFT_W = 4 * (W.PadGrid.PAD_W + W.PadGrid.GAP)
    RIGHT_W = 340

    def __init__(self, root):
        self.root = root
        root.title("Digital Sound Board")
        root.resizable(False, False)
        W.init(root)
        # other threads post (kind, *data) here; _tick handles them on the UI thread
        self.events = queue.Queue()
        self.status = tk.StringVar()
        self.engine = Engine(lambda s: self.events.put(("status", s)))
        self.settings = self._load_settings()
        self.links = [dict(name=l["name"], url=l["url"], key=l.get("key", ""))
                      for l in self.settings.get("links", [])]
        self.ticks = 0

        outer = tk.Frame(root, bg=W.BODY)
        outer.grid(padx=W.px(18), pady=W.px(16))
        self._build_link_row(outer)
        left, right = tk.Frame(outer, bg=W.BODY), tk.Frame(outer, bg=W.BODY)
        left.grid(row=1, column=0, sticky="n", pady=(W.px(12), 0))
        right.grid(row=1, column=1, sticky="n", padx=(W.px(22), 0), pady=(W.px(16), 0))
        self._build_pads(left)
        self._build_now_playing(right)
        self._build_video(right)
        self._build_voice(right)
        self._build_devices()
        W.label(outer, textvariable=self.status, color=W.DIM, anchor="w", justify="left",
                wraplength=W.px(self.LEFT_W + self.RIGHT_W)).grid(
            row=2, column=0, columnspan=2, sticky="we", padx=W.px(5), pady=(W.px(12), 0))

        self._links_changed(save=False)
        self.apply_devices()
        self.numpad = NumpadListener(lambda key: self.events.put(("key", key)))
        if self.numpad.error:
            self.status.set(f"Numpad keys are unavailable ({self.numpad.error}).")
        self._preload([l["url"] for l in self.links if l["key"]])
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._tick()

    # ----- layout
    def _build_link_row(self, parent):
        row = tk.Frame(parent, bg=W.BODY)
        row.grid(row=0, column=0, columnspan=2, sticky="we")
        box = W.LinkBox(row, "Paste a YouTube link", 400)
        box.pack(side="left", padx=(W.px(5), W.px(10)))
        self.url = box.entry
        self.url.bind("<Return>", lambda e: self.on_play())
        W.Button(row, "Paste & play", self.on_paste_play, 112, W.VIDEO).pack(side="left")
        W.Button(row, "Play", self.on_play, 64).pack(side="left", padx=W.px(8))
        W.Button(row, "Save", self.on_save_link, 64).pack(side="left")
        W.Button(row, "Devices", self.show_devices, 84).pack(side="right")

    def _build_pads(self, parent):
        self.keys_on = tk.BooleanVar(value=self.settings.get("keys_on", True))
        self.pads = W.PadGrid(parent, self._pad_clicked, self._pad_menu, self._swap_keys)
        self.pads.pack()
        W.label(parent, "Click to play or stop. Drag to move. Right-click for more.", color=W.DIM).pack(
            anchor="w", padx=W.px(5), pady=(W.px(6), 0))

        # saved links that aren't on a key; hidden while there are none
        self.spare = tk.Frame(parent, bg=W.BODY)
        W.label(self.spare, "Not on a key", 13, "label").pack(anchor="w", pady=(W.px(10), W.px(4)))
        inner = tk.Frame(self.spare, bg=W.SOCKET)
        inner.pack(fill="x")
        self.spare_list = tk.Listbox(inner, height=4, font=W.font(12), bg=W.SOCKET, fg=W.TEXT, bd=0,
                                     highlightthickness=0, selectbackground=W.CAP_HOVER, selectforeground=W.TEXT,
                                     activestyle="none", exportselection=False)
        self.spare_list.pack(fill="x", padx=W.px(8), pady=W.px(6))
        self.spare_list.bind("<Double-1>", lambda e: self._with_spare(e, self._toggle_link))
        self.spare_list.bind("<Button-3>", lambda e: self._with_spare(
            e, lambda link: self._link_menu(link, e.x_root, e.y_root)))

    def _build_now_playing(self, parent):
        self.now = W.label(parent, size=15, kind="bold", anchor="nw", justify="left", height=2)
        self.now.pack(anchor="w", fill="x")
        self.progress = W.Progress(parent, self.RIGHT_W)
        self.progress.pack(pady=(W.px(8), W.px(8)))
        row = tk.Frame(parent, bg=W.BODY)
        row.pack(fill="x")
        self.pause_btn = W.Button(row, "Pause", self.on_pause, 84)
        self.pause_btn.pack(side="left")
        self.stop_btn = W.Button(row, "Stop", self.on_stop, 64)
        self.stop_btn.pack(side="left", padx=W.px(8))
        self.time_lbl = W.label(row, size=14, kind="label", color=W.DIM)
        self.time_lbl.pack(side="right")

        head = tk.Frame(parent, bg=W.BODY)
        head.pack(fill="x", pady=(W.px(16), W.px(5)))
        W.label(head, "What your team hears").pack(side="left")
        W.label(head, "Voice", 12, "bold", W.VOICE).pack(side="right")
        W.label(head, "Video", 12, "bold", W.VIDEO).pack(side="right", padx=W.px(10))
        self.scope = W.TeamScope(parent, self.RIGHT_W, 62)
        self.scope.pack()

    def _build_video(self, parent):
        frm = tk.Frame(parent, bg=W.BODY)
        frm.pack(pady=(W.px(14), 0))
        self._slider(frm, "Video volume for teammates", "video_to_mic", 0.6, W.VIDEO)
        self._slider(frm, "Video volume for you", "video_to_ears", 0.6, W.VIDEO)

    def _build_voice(self, parent):
        tk.Frame(parent, bg=W.LINE, height=1).pack(fill="x", pady=W.px(12))
        self._slider(parent, "Your voice volume", "mic_gain", 1.0, W.VOICE, maximum=8.0)

        self.engine.gate_db = float(self.settings.get("gate_db", -50.0))
        head = tk.Frame(parent, bg=W.BODY)
        head.pack(fill="x", pady=(W.px(8), W.px(3)))
        W.label(head, "Mic pickup").pack(side="left")
        self.gate_lbl = W.label(head, size=12, kind="bold")
        self.gate_lbl.pack(side="right")
        self.meter = W.GateMeter(parent, self.RIGHT_W, DB_FLOOR, self._drag_gate)
        self.meter.pack()

        self.gate_on = tk.BooleanVar(value=self.settings.get("gate_on", False))
        self.hear = tk.BooleanVar(value=False)
        self.mic_on = tk.BooleanVar(value=self.settings.get("mic_enabled", True))
        row = tk.Frame(parent, bg=W.BODY)
        row.pack(fill="x", pady=(W.px(10), 0))
        W.Toggle(row, "Block background noise", self.gate_on, self._sync_toggles).pack(side="left")
        self.learn_btn = W.Button(row, "Set it for me", self.on_learn_noise, 108)
        self.learn_btn.pack(side="right")
        row = tk.Frame(parent, bg=W.BODY)
        row.pack(fill="x", pady=(W.px(8), 0))
        W.Toggle(row, "Send my voice", self.mic_on, self._sync_toggles).pack(side="left")
        W.Toggle(row, "Hear myself", self.hear, self._sync_toggles).pack(side="right")
        self._sync_toggles()

    def _slider(self, parent, text, attr, default, color, maximum=1.0):
        value = float(self.settings.get(attr, default))
        setattr(self.engine, attr, value)
        W.Slider(parent, text, value, maximum, color, self.RIGHT_W,
                 lambda v: setattr(self.engine, attr, v)).pack()

    def _dialog(self, title):
        win = tk.Toplevel(self.root, bg=W.BODY)
        win.withdraw()
        win.title(title)
        win.resizable(False, False)
        win.transient(self.root)
        W.dark_title_bar(win)
        frm = tk.Frame(win, bg=W.BODY)
        frm.pack(padx=W.px(20), pady=W.px(18))
        return win, frm

    def _open_dialog(self, win):
        self.root.update_idletasks()
        win.geometry(f"+{self.root.winfo_rootx() + W.px(120)}+{self.root.winfo_rooty() + W.px(70)}")
        win.deiconify()
        win.focus_set()

    def _build_devices(self):
        self.devices_win, frm = self._dialog("Devices")
        self.devices_win.protocol("WM_DELETE_WINDOW", self.devices_win.withdraw)
        self.devices_win.bind("<Escape>", lambda e: self.devices_win.withdraw())
        self.ins = list_devices("in")
        self.outs = list_devices("out")

        def box(text, devices):
            W.label(frm, text).pack(anchor="w", pady=(0, W.px(4)))
            cb = ttk.Combobox(frm, values=[n for _, n in devices], state="readonly", width=58, font=W.font(12))
            cb.pack(pady=(0, W.px(14)))
            cb.bind("<<ComboboxSelected>>", lambda e: self.apply_devices())
            return cb

        self.mic_cb = box("Your real mic", self.ins)
        self.cable_cb = box("Virtual cable", self.outs)
        self.mon_cb = box("Your headphones", self.outs)
        W.label(frm, "In your game, set the microphone to CABLE Output.", color=W.DIM).pack(side="left")
        W.Button(frm, "Done", self.devices_win.withdraw, 72, W.VIDEO).pack(side="right")
        self._pick_defaults()

    def show_devices(self):
        self._open_dialog(self.devices_win)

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

    # ----- voice
    def _sync_toggles(self):
        self.engine.mic_enabled = self.mic_on.get()
        self.engine.gate_on = self.gate_on.get()
        self.engine.hear_myself = self.hear.get()

    def _drag_gate(self, db):
        self.engine.gate_db = db
        self.gate_on.set(True)
        self._sync_toggles()

    def on_learn_noise(self):
        self.engine.noise_samples = []
        self.learn_btn.enable(False)
        self.status.set("Stay quiet for 3 seconds, and leave your background noise on…")
        self.root.after(3000, self._finish_learning)

    def _finish_learning(self):
        samples, self.engine.noise_samples = self.engine.noise_samples, None
        self.learn_btn.enable(True)
        if len(samples) < 50:
            self.status.set("No sound is coming from your mic. Click Devices and check 'Your real mic'.")
            return
        self.engine.gate_db = float(np.clip(np.percentile(samples, 95) + 8, -70, -15))
        self.gate_on.set(True)
        self._sync_toggles()
        self._save_settings()
        self.status.set("Done. Talk normally: the lights should turn green. "
                        "If your words get cut off, drag the marker left.")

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
            self.show_devices()
            return
        if mon == cable:
            mon = None
        try:
            self.engine.open_devices(mic, cable, mon)
            if "cable" not in self.cable_cb.get().lower():
                self.status.set("Warning: the 'Virtual cable' box doesn't look like VB-CABLE. "
                                "Install VB-CABLE and pick 'CABLE Input'.")
                self.show_devices()
            elif not self.engine.playing:
                self.status.set("Ready. In your game, set the microphone to 'CABLE Output'.")
            self._save_settings()
        except Exception as e:  # noqa: BLE001
            self.status.set(f"Could not open audio device: {e}")

    # ----- saved links
    def _links_changed(self, save=True):
        spare = [l for l in self.links if not l["key"]]
        self.spare_list.delete(0, "end")
        for link in spare:
            self.spare_list.insert("end", W.tidy(link["name"]))
        self.spare_list.config(height=min(4, max(1, len(spare))))
        if spare:
            self.spare.pack(fill="x", padx=W.px(5))
        else:
            self.spare.pack_forget()
        if save:
            self._save_settings()

    def _with_spare(self, event, action):
        i = self.spare_list.nearest(event.y)
        bounds = self.spare_list.bbox(i) if i >= 0 else None
        if bounds and event.y < bounds[1] + bounds[3]:
            self.spare_list.selection_clear(0, "end")
            self.spare_list.selection_set(i)
            action([l for l in self.links if not l["key"]][i])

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

    def _on(self, key):
        return next((l for l in self.links if l["key"] == key), None)

    def _save_link(self, url, key=""):
        """Save a link, or find it if it's already saved, and put it on `key` if given."""
        link = next((l for l in self.links if l["url"] == url), None)
        if link is None:
            link = {"name": url, "url": url, "key": ""}     # renamed once the title is known
            self.links.append(link)
            self._preload([url])
        if key:
            self._set_key(link, key)
        self._links_changed()
        return link

    def _set_key(self, link, key):
        """Put a link on a key ("" for none). Whatever was there trades places with it."""
        other = self._on(key) if key else None
        if other and other is not link:
            other["key"] = link["key"]
        link["key"] = key
        self._links_changed()
        self._preload([link["url"]] if key else [])

    def on_save_link(self):
        url = self.url.get().strip()
        if not url.startswith(("http://", "https://")):
            self.status.set("Paste a YouTube link in the box first, then save it.")
            return
        link = self._save_link(url)
        self.url.delete(0, "end")
        self.status.set(f"Already saved on {link['key']}." if link["key"]
                        else "Saved. Right-click it under the pads to put it on a key.")

    def _fill_pad(self, key):
        url = self.url.get().strip()
        if not url:
            try:
                copied = self.root.clipboard_get().strip()
            except tk.TclError:
                copied = ""
            url = copied if re.match(r"https?://([\w-]+\.)*(youtube\.com|youtu\.be)/\S+$", copied) else ""
        if not url.startswith(("http://", "https://")):
            self.status.set("Copy a YouTube link, then click an empty pad to put it there.")
            return
        self._save_link(url, key)
        self.url.delete(0, "end")
        self.status.set(f"Saved to {key}.")

    def _swap_keys(self, source, target):
        link = self._on(source)
        if link:
            self._set_key(link, target)
            self.status.set(f"{target} now plays: {W.tidy(link['name'])}")

    def _rename(self, link):
        win, frm = self._dialog("Rename")
        box = W.LinkBox(frm, "Name", 380)
        box.entry.insert(0, link["name"])
        box.entry.select_range(0, "end")
        box.pack()

        def save(event=None):
            name = box.entry.get().strip()
            if name and link in self.links:
                link["name"] = name
                self._links_changed()
            win.destroy()
        row = tk.Frame(frm, bg=W.BODY)
        row.pack(anchor="e", pady=(W.px(12), 0))
        W.Button(row, "Cancel", win.destroy, 76).pack(side="left", padx=W.px(8))
        W.Button(row, "Save", save, 76, W.VIDEO).pack(side="left")
        box.entry.bind("<Return>", save)
        win.bind("<Escape>", lambda e: win.destroy())
        self._open_dialog(win)
        box.entry.focus_set()

    def _remove(self, link):
        if messagebox.askyesno("Remove link", f"Remove \"{W.tidy(link['name'])}\"?", parent=self.root):
            self.links.remove(link)
            self._links_changed()

    def _link_menu(self, link, x, y):
        menu = W.menu(self.root)
        menu.add_command(label="Stop" if self._is_current(link) else "Play", command=lambda: self._toggle_link(link))
        keys = W.menu(menu)
        for key in NUMPAD.values():
            holder = self._on(key)
            keys.add_command(label=f"{key}   {W.tidy(holder['name'])[:32]}" if holder else key,
                             state="disabled" if holder is link else "normal",
                             command=lambda k=key: self._set_key(link, k))
        menu.add_cascade(label="Put on key", menu=keys)
        if link["key"]:
            menu.add_command(label="Take off key", command=lambda: self._set_key(link, ""))
        menu.add_command(label="Rename…", command=lambda: self._rename(link))
        menu.add_separator()
        menu.add_command(label="Remove…", command=lambda: self._remove(link))
        menu.tk_popup(x, y)

    # ----- pads
    def _is_current(self, link):
        current = self.engine.current
        return current is not None and current.url == link["url"]

    def _toggle_link(self, link):
        if self._is_current(link):
            self.on_stop()
        else:
            self.engine.play(link["url"])

    def _pad_menu(self, name, x, y):
        link = self._on(name)
        if link:
            self._link_menu(link, x, y)

    def _pad_clicked(self, name):
        if name == "stop":
            self.on_stop()
        elif name == "lock":
            self.keys_on.set(not self.keys_on.get())
            self._save_settings()
        elif self._on(name):
            self._toggle_link(self._on(name))
        else:
            self._fill_pad(name)

    def _on_key(self, key):
        if not self.keys_on.get():
            return
        try:
            focus = self.root.focus_get()
        except KeyError:        # an open dropdown list
            focus = None
        if focus is not None and focus.winfo_class() in ("Entry", "TEntry"):
            return              # typing digits in this window
        link = self._on(key)
        if link:
            self.pads.press(key)
            self._toggle_link(link)

    def _draw_pads(self):
        e = self.engine
        active = e.current is not None
        for key in NUMPAD.values():
            link = self._on(key)
            if link is None:
                self.pads.show(key, "empty")
                continue
            mode, progress = "idle", 0.0
            if self._is_current(link):
                mode = "loading" if not e.playing else "paused" if e.paused else "playing"
                progress = e.played_frames / SR / e.duration if e.playing and e.duration else 0.0
            self.pads.show(key, mode, W.tidy(link["name"]), progress, e.video_level)
        self.pads.show("lock", "idle" if self.keys_on.get() else "off",
                       "Numpad keys on" if self.keys_on.get() else "Numpad keys off")
        self.pads.show("stop", "idle" if active else "off", "Stop")

    # ----- buttons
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
        self.engine.play(url)

    def on_stop(self):
        if self.engine.current:
            self.status.set("Stopped")
        self.engine.stop()

    def on_pause(self):
        if self.engine.playing:
            self.engine.paused = not self.engine.paused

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
                    self._links_changed()

    def _draw_now_playing(self):
        e = self.engine
        current = e.current
        if current is None:
            name = "Nothing playing"
        else:
            link = next((l for l in self.links if l["url"] == current.url), None)
            name = W.tidy(link["name"] if link else e.title if e.playing else current.url)
        self.now.config(text=W.fit_text(name, 15, "bold", W.px(self.RIGHT_W), 2),
                        fg=W.TEXT if current else W.DIM)
        fmt = lambda s: f"{int(s // 60)}:{int(s % 60):02d}"
        pos = e.played_frames / SR if e.playing else 0.0
        self.progress.show(pos / e.duration if e.playing and e.duration else 0.0)
        self.time_lbl.config(text="" if not current else "Loading" if not e.playing
                             else f"{fmt(pos)} / {fmt(e.duration)}" if e.duration else fmt(pos))
        self.pause_btn.config(text="Resume" if e.paused else "Pause")
        self.pause_btn.enable(e.playing)
        self.stop_btn.enable(current is not None)

    def _tick(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self._handle_event(*event)
        e = self.engine
        if self.root.state() != "iconic":       # draw nothing while minimized
            self._draw_pads()
            self._draw_now_playing()
            self.meter.show(e.mic_db, e.gate_db, e.gate_on, e.gate_open)
            self.gate_lbl.config(text="" if not e.gate_on else "Sending" if e.gate_open else "Blocked",
                                 fg=W.VOICE if e.gate_open else W.DIM)
            if self.ticks % 2 == 0:
                self.scope.push(e.video_level * e.video_to_mic, e.mic_level if e.mic_enabled else 0.0)
        self.ticks += 1
        self.next_tick = self.root.after(50, self._tick)

    def on_close(self):
        self.root.after_cancel(self.next_tick)
        self._save_settings()
        self.numpad.close()
        self.engine.stop()
        self.engine.close_devices()
        self.root.destroy()


def main():
    root = W.make_root()
    if not shutil.which("ffmpeg"):
        root.withdraw()
        messagebox.showerror("Digital Sound Board", "ffmpeg was not found on PATH.")
        return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
