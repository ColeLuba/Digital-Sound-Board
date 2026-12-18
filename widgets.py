"""
The look of the app: colours, fonts, and the controls tkinter doesn't have.

Rounded shapes are drawn with numpy as small images, because tkinter's own
shapes have jagged edges. Orange always means the video, green always means
your voice.
"""

import ctypes
import functools
import re
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

import numpy as np

BODY = "#1b191e"        # window
SOCKET = "#131115"      # empty pads, slider tracks, text boxes
CAP = "#39343f"         # raised pads and buttons
CAP_HOVER = "#474150"
TEXT = "#f3eee6"
DIM = "#a59eac"
LINE = "#322e37"
VIDEO = "#ff7a45"
VOICE = "#52d3a2"
ON_COLOR = "#20110a"    # text on an orange or green surface

_scale = 1.0


def make_root():
    """A Tk window that is sharp on scaled displays, with its own taskbar icon."""
    for call in (lambda: ctypes.windll.shcore.SetProcessDpiAwareness(1),
                 lambda: ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DigitalSoundBoard")):
        try:
            call()
        except (AttributeError, OSError):
            pass
    return tk.Tk()


def init(root):
    global _scale
    _scale = root.winfo_fpixels("1i") / 96
    for cached in (box, keycap, socket, font, fit_text):
        cached.cache_clear()        # images and fonts belong to one window
    root.configure(bg=BODY)
    style_combobox(root)
    root.iconphoto(True, box(px(32), px(32), px(8), VIDEO, BODY))
    dark_title_bar(root)


def px(n):
    return max(1, round(n * _scale))


@functools.lru_cache(None)
def font(size, kind="body"):
    family = {"body": "Segoe UI", "bold": "Segoe UI Semibold", "label": "Bahnschrift"}[kind]
    return tkfont.Font(family=family, size=-px(size))


def dark_title_bar(window):
    window.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
    r, g, b = _rgb(BODY)
    for attribute, value in ((20, 1), (35, r | g << 8 | b << 16)):     # dark mode, caption colour
        v = ctypes.c_int(value)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), attribute, ctypes.byref(v), 4)


def style_combobox(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground=SOCKET, background=CAP, foreground=TEXT, arrowcolor=TEXT,
                    bordercolor=LINE, lightcolor=SOCKET, darkcolor=SOCKET, padding=px(5), arrowsize=px(14))
    style.map("TCombobox", fieldbackground=[("readonly", SOCKET)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", SOCKET)], selectforeground=[("readonly", TEXT)],
              bordercolor=[("focus", DIM)])
    for option, value in (("background", SOCKET), ("foreground", TEXT), ("selectBackground", CAP_HOVER),
                          ("selectForeground", TEXT), ("font", font(12))):
        root.option_add(f"*TCombobox*Listbox.{option}", value)


def has_focus(widget):
    # focus_get() fails while a dropdown list is open, so ask Tk directly
    return str(widget.tk.call("focus")) == str(widget)


def menu(parent):
    return tk.Menu(parent, tearoff=False, bg=CAP, fg=TEXT, activebackground=VIDEO, activeforeground=ON_COLOR,
                   disabledforeground=DIM, font=font(12), relief="flat", bd=0)


# ---------------------------------------------------------------- drawing
def _rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def mix(a, b, t):
    """Colour `t` of the way from a to b."""
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(_rgb(a), _rgb(b)))


def _distance(shape, x, y, w, h, r):
    """Distance in pixels from a rounded rectangle's edge, negative inside."""
    yy, xx = np.mgrid[0:shape[0], 0:shape[1]] + 0.5
    qx = np.abs(xx - x - w / 2) - (w / 2 - r)
    qy = np.abs(yy - y - h / 2) - (h / 2 - r)
    return np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - r


def _paint(image, color, alpha):
    image += (np.asarray(color, float) - image) * alpha[..., None]


def _photo(image):
    h, w, _ = image.shape
    data = b"P6 %d %d 255\n" % (w, h) + np.clip(image, 0, 255).astype(np.uint8).tobytes()
    return tk.PhotoImage(data=data, format="ppm")


@functools.lru_cache(None)
def box(w, h, r, fill, bg, border=None):
    image = np.full((h, w, 3), _rgb(bg), float)
    d = _distance((h, w), 0, 0, w, h, min(r, w / 2, h / 2))
    if border:
        _paint(image, _rgb(border), np.clip(0.5 - d, 0, 1))
        d = d + px(1.5)
    _paint(image, _rgb(fill), np.clip(0.5 - d, 0, 1))
    return _photo(image)


@functools.lru_cache(None)
def keycap(w, h, margin, face, down=False, glow=0.0):
    """A raised key with `margin` around it for the glow. Pressed keys sit lower."""
    image = np.full((h + 2 * margin, w + 2 * margin, 3), _rgb(BODY), float)
    r, depth = px(9), px(4)
    shape = image.shape[:2]
    if glow:
        d = _distance(shape, margin, margin, w, h, r)
        _paint(image, _rgb(face), glow * np.clip(1 - d / margin, 0, 1) ** 1.5)
    _paint(image, _rgb(mix(face, "#000000", 0.45)), np.clip(0.5 - _distance(shape, margin, margin, w, h, r), 0, 1))
    top = margin + (px(3) if down else 0)
    light = np.linspace(1.07, 0.95, shape[0])[:, None, None]
    d = _distance(shape, margin, top, w, h - depth, r)
    _paint(image, np.asarray(_rgb(face), float) * light, np.clip(0.5 - d, 0, 1))
    return _photo(image)


@functools.lru_cache(None)
def socket(w, h, margin, border):
    """An empty pad: a hole where a key would go."""
    image = np.full((h + 2 * margin, w + 2 * margin, 3), _rgb(BODY), float)
    d = _distance(image.shape[:2], margin, margin, w, h, px(9))
    _paint(image, _rgb(border or SOCKET), np.clip(0.5 - d, 0, 1))
    _paint(image, _rgb(SOCKET), np.clip(0.5 - d - px(1.5), 0, 1))
    return _photo(image)


@functools.lru_cache(512)
def fit_text(text, size, kind, width, lines):
    """Wrap text to `width`, ending in … if it needs more than `lines`."""
    fnt, out, line = font(size, kind), [], ""
    for word in text.split():
        while fnt.measure(word) > width:        # longer than a whole line
            cut = next(i for i in range(len(word), 0, -1) if i == 1 or fnt.measure(word[:i]) <= width)
            if line:
                out.append(line)
                line = ""
            out.append(word[:cut])
            word = word[cut:]
            if not word:
                break
        joined = f"{line} {word}".strip()
        if fnt.measure(joined) <= width:
            line = joined
        else:
            out.append(line)
            line = word
    if line:
        out.append(line)
    if len(out) > lines:
        last = out[lines - 1]
        while last and fnt.measure(last + "…") > width:
            last = last[:-1]
        out = out[:lines - 1] + [last.rstrip() + "…"]
    return "\n".join(out)


def tidy(name):
    """A video title without its #hashtags."""
    return " ".join(re.sub(r"#\w+", " ", name).split()) or name


# ---------------------------------------------------------------- small controls
def label(parent, text="", size=12, kind="body", color=TEXT, **options):
    return tk.Label(parent, text=text, font=font(size, kind), fg=color, bg=BODY, bd=0, padx=0, pady=0, **options)


class Button(tk.Label):
    def __init__(self, parent, text, command, width, color=CAP):
        super().__init__(parent, text=text, compound="center", font=font(12, "bold"), bg=BODY, bd=0,
                         fg=ON_COLOR if color != CAP else TEXT, cursor="hand2", takefocus=True)
        self.command, self.color, self.size = command, color, (px(width), px(34))
        self.enabled, self.hover = True, False
        self.bind("<Enter>", lambda e: self._set(hover=True))
        self.bind("<Leave>", lambda e: self._set(hover=False))
        self.bind("<ButtonRelease-1>", lambda e: self.hover and self.press())
        self.bind("<Return>", lambda e: self.press())
        self.bind("<space>", lambda e: self.press())
        self.bind("<FocusIn>", lambda e: self._set())
        self.bind("<FocusOut>", lambda e: self._set())
        self._set()

    def press(self):
        if self.enabled:
            self.command()

    def enable(self, on):
        if on != self.enabled:
            self._set(enabled=on)

    def _set(self, **changes):
        self.__dict__.update(changes)
        fill = mix(self.color, "#ffffff", 0.12) if self.hover and self.enabled else self.color
        if not self.enabled:
            fill = mix(self.color, BODY, 0.6)
        border = TEXT if has_focus(self) else None
        self.config(image=box(*self.size, px(8), fill, BODY, border),
                    fg=DIM if not self.enabled else ON_COLOR if self.color != CAP else TEXT)


class Toggle(tk.Frame):
    """An on/off switch with a label, tied to a BooleanVar."""

    def __init__(self, parent, text, var, command=None):
        super().__init__(parent, bg=BODY, cursor="hand2", takefocus=True)
        self.var, self.command = var, command
        self.switch = tk.Canvas(self, width=px(34), height=px(20), bg=BODY, highlightthickness=0)
        self.switch.pack(side="left")
        self.text = label(self, text)
        self.text.pack(side="left", padx=(px(8), 0))
        for w in (self, self.switch, self.text):
            w.bind("<Button-1>", lambda e: self.flip())
        self.bind("<space>", lambda e: self.flip())
        self.bind("<FocusIn>", lambda e: self.draw())
        self.bind("<FocusOut>", lambda e: self.draw())
        var.trace_add("write", lambda *a: self.draw())
        self.draw()

    def flip(self):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def draw(self):
        on = self.var.get()
        fill = VOICE if on else SOCKET
        border = TEXT if has_focus(self) else fill if on else DIM
        self.switch.delete("all")
        self.switch.create_image(0, 0, anchor="nw", image=box(px(34), px(20), px(10), fill, BODY, border))
        knob = px(14 if on else 10)
        self.switch.create_image(px(24 if on else 10), px(10), image=box(knob, knob, knob // 2, ON_COLOR if on else DIM, fill))


class Slider(tk.Canvas):
    """A labelled slider. Drag it, scroll over it, or use the arrow keys."""

    def __init__(self, parent, text, value, maximum, color, width, command):
        self.w, self.knob, self.track_y = px(width), px(16), px(32)
        super().__init__(parent, width=self.w, height=px(44), bg=BODY, highlightthickness=0,
                         cursor="hand2", takefocus=True)
        self.value, self.maximum, self.color, self.command = value, maximum, color, command
        self.create_text(0, px(9), anchor="w", text=text, fill=TEXT, font=font(12))
        self.number = self.create_text(self.w, px(9), anchor="e", fill=TEXT, font=font(13, "label"))
        half = px(5) // 2
        self.create_rectangle(0, self.track_y - half, self.w, self.track_y + half, fill=SOCKET, width=0)
        self.fill = self.create_rectangle(0, 0, 0, 0, fill=color, width=0)
        self.handle = self.create_image(0, self.track_y)
        self.bind("<Button-1>", lambda e: (self.focus_set(), self._drag(e)))
        self.bind("<B1-Motion>", self._drag)
        self.bind("<MouseWheel>", lambda e: self._nudge(1 if e.delta > 0 else -1))
        for key, step in (("Left", -1), ("Down", -1), ("Right", 1), ("Up", 1)):
            self.bind(f"<{key}>", lambda e, s=step: self._nudge(s))
        self.bind("<FocusIn>", lambda e: self.draw())
        self.bind("<FocusOut>", lambda e: self.draw())
        self.draw()

    def _drag(self, event):
        if event.y > px(18) or event.type == tk.EventType.Motion:
            self.set((event.x - self.knob / 2) / (self.w - self.knob) * self.maximum)

    def _nudge(self, step):
        self.set(self.value + step * self.maximum / 50)

    def set(self, value):
        self.value = min(max(value, 0.0), self.maximum)
        self.command(self.value)
        self.draw()

    def draw(self):
        x = self.knob / 2 + (self.w - self.knob) * self.value / self.maximum
        half = px(5) // 2
        self.coords(self.fill, 0, self.track_y - half, x, self.track_y + half)
        self.coords(self.handle, x, self.track_y)
        border = self.color if not has_focus(self) else VIDEO if self.color == VOICE else VOICE
        self.itemconfig(self.handle, image=box(self.knob, self.knob, self.knob // 2, TEXT, BODY, border))
        self.itemconfig(self.number, text=f"{self.value:.0%}")


class LinkBox(tk.Canvas):
    """A one-line text box with rounded corners and a hint while it's empty."""

    def __init__(self, parent, hint, width):
        w, h = px(width), px(34)
        super().__init__(parent, width=w, height=h, bg=BODY, highlightthickness=0)
        self.create_image(0, 0, anchor="nw", image=box(w, h, px(8), SOCKET, BODY, LINE))
        self.entry = tk.Entry(self, font=font(13), bg=SOCKET, fg=TEXT, insertbackground=TEXT, relief="flat", bd=0,
                              highlightthickness=0, selectbackground=VIDEO, selectforeground=ON_COLOR)
        self.create_window(px(12), h // 2, anchor="w", window=self.entry, width=w - px(24))
        self.hint = tk.Label(self.entry, text=hint, font=font(13), bg=SOCKET, fg=DIM, bd=0, padx=0, cursor="xterm")
        self.hint.bind("<Button-1>", lambda e: self.entry.focus_set())
        self.text = tk.StringVar()
        self.entry.config(textvariable=self.text)
        self.text.trace_add("write", lambda *a: self._show_hint())
        self._show_hint()

    def _show_hint(self):
        if self.text.get():
            self.hint.place_forget()
        else:
            self.hint.place(x=px(2), rely=0.5, anchor="w")


# ---------------------------------------------------------------- meters
class GateMeter(tk.Canvas):
    """Mic level as a row of lights, with a marker you drag to set the noise level."""

    LIGHTS = 44

    def __init__(self, parent, width, floor_db, on_drag):
        self.w, self.h, self.floor = px(width), px(30), floor_db
        super().__init__(parent, width=self.w, height=self.h, bg=BODY, highlightthickness=0,
                         cursor="sb_h_double_arrow")
        step = self.w / self.LIGHTS
        self.lights = [self.create_rectangle(i * step, px(10), (i + 1) * step - px(2), self.h, fill=SOCKET, width=0)
                       for i in range(self.LIGHTS)]
        self.shown = [SOCKET] * self.LIGHTS
        self.line = self.create_line(0, 0, 0, 0, width=px(2))
        self.arrow = self.create_polygon(0, 0, 0, 0, 0, 0)
        for event in ("<Button-1>", "<B1-Motion>"):
            self.bind(event, lambda e: on_drag(self.floor * (1 - min(max(e.x, 0), self.w) / self.w)))

    def show(self, db, gate_db, gate_on, is_open):
        def x(level):
            return self.w * (1 - max(self.floor, min(0.0, level)) / self.floor)
        lit = round(x(db) / self.w * self.LIGHTS)
        color = VOICE if is_open else mix(DIM, BODY, 0.35)
        for i, item in enumerate(self.lights):
            want = color if i < lit else SOCKET
            if self.shown[i] != want:
                self.itemconfig(item, fill=want)
                self.shown[i] = want
        at, size = min(max(x(gate_db), px(6)), self.w - px(6)), px(6)
        mark = TEXT if gate_on else DIM
        self.coords(self.line, at, 0, at, self.h)
        self.coords(self.arrow, at - size, 0, at + size, 0, at, px(8))
        self.itemconfig(self.line, fill=mark)
        self.itemconfig(self.arrow, fill=mark)


class TeamScope(tk.Canvas):
    """The last few seconds of what teammates hear: video upwards, voice downwards."""

    BARS = 68

    def __init__(self, parent, width, height):
        w, h = px(width), px(height)
        super().__init__(parent, width=w, height=h, bg=SOCKET, highlightthickness=0)
        self.mid, step = h // 2, w / self.BARS
        self.reach = self.mid - px(4)
        self.x = [(round(i * step) + px(1), round((i + 1) * step) - px(1)) for i in range(self.BARS)]
        self.create_line(0, self.mid, w, self.mid, fill=LINE)
        self.bars = [[self.create_rectangle(0, 0, 0, 0, fill=c, width=0, state="hidden") for _ in range(self.BARS)]
                     for c in (VIDEO, VOICE)]
        self.levels = [[0] * self.BARS, [0] * self.BARS]

    def push(self, video, voice):
        for row, sign, level in ((0, -1, video), (1, 1, voice)):
            old = self.levels[row]
            new = old[1:] + [round(min(1.0, level) ** 0.6 * self.reach)]
            for i, (was, now) in enumerate(zip(old, new)):
                if was != now:
                    left, right = self.x[i]
                    self.coords(self.bars[row][i], left, self.mid + sign, right, self.mid + sign * (now + 1))
                    if bool(was) != bool(now):
                        self.itemconfig(self.bars[row][i], state="normal" if now else "hidden")
            self.levels[row] = new


class Progress(tk.Canvas):
    def __init__(self, parent, width):
        self.w = px(width)
        super().__init__(parent, width=self.w, height=px(4), bg=SOCKET, highlightthickness=0)
        self.bar = self.create_rectangle(0, 0, 0, px(4), fill=VIDEO, width=0)

    def show(self, fraction):
        self.coords(self.bar, 0, 0, self.w * min(1.0, fraction), px(4))


# ---------------------------------------------------------------- the numpad
class PadGrid(tk.Canvas):
    """Pads laid out like a real numpad.

    show() says what each pad holds; the grid reports clicks, right-clicks, and
    one pad being dragged onto another.
    """

    # name: (column, row, columns wide, rows tall)
    LAYOUT = {
        "lock": (0, 0, 1, 1), "Num /": (1, 0, 1, 1), "Num *": (2, 0, 1, 1), "Num -": (3, 0, 1, 1),
        "Num 7": (0, 1, 1, 1), "Num 8": (1, 1, 1, 1), "Num 9": (2, 1, 1, 1), "Num +": (3, 1, 1, 2),
        "Num 4": (0, 2, 1, 1), "Num 5": (1, 2, 1, 1), "Num 6": (2, 2, 1, 1),
        "Num 1": (0, 3, 1, 1), "Num 2": (1, 3, 1, 1), "Num 3": (2, 3, 1, 1), "stop": (3, 3, 1, 2),
        "Num 0": (0, 4, 2, 1), "Num .": (2, 4, 1, 1),
    }
    PAD_W, PAD_H, GAP = 106, 92, 10

    def __init__(self, parent, on_click, on_menu, on_swap):
        pw, ph, gap = px(self.PAD_W), px(self.PAD_H), px(self.GAP)
        super().__init__(parent, width=4 * (pw + gap), height=5 * (ph + gap), bg=BODY, highlightthickness=0)
        self.on_click, self.on_menu, self.on_swap = on_click, on_menu, on_swap
        self.margin = gap // 2
        self.hover = self.held = self.drag = self.target = None
        self.pressed = {}
        self.pads = {}
        for name, (c, r, cw, rh) in self.LAYOUT.items():
            x, y = c * (pw + gap) + self.margin, r * (ph + gap) + self.margin
            w, h = cw * pw + (cw - 1) * gap, rh * ph + (rh - 1) * gap
            tag = f"pad{len(self.pads)}"
            self.pads[name] = {
                "box": (x, y, w, h), "tag": tag, "drawn": None, "state": ("empty", "", 0.0, 0),
                "image": self.create_image(x - self.margin, y - self.margin, anchor="nw", tags=tag),
                "key": self.create_text(x + px(10), y + px(14), anchor="w", tags=tag, font=font(13, "label"),
                                        text="" if name in ("lock", "stop") else name[4:]),
                "title": self.create_text(0, 0, tags=tag, font=font(12, "bold"),
                                          **({"anchor": "center", "justify": "center"}
                                             if name in ("lock", "stop") else {"anchor": "nw"})),
                "bar": self.create_rectangle(0, 0, 0, 0, width=0, fill=ON_COLOR, tags=tag),
            }
        self.bind("<Motion>", self._move)
        self.bind("<Leave>", lambda e: self._set_hover(None))
        self.bind("<Button-1>", self._down)
        self.bind("<B1-Motion>", self._dragging)
        self.bind("<ButtonRelease-1>", self._up)
        self.bind("<Button-3>", self._menu)

    def at(self, x, y):
        for name, pad in self.pads.items():
            px0, py0, w, h = pad["box"]
            if px0 <= x < px0 + w and py0 <= y < py0 + h:
                return name
        return None

    def has_link(self, name):
        return name not in (None, "lock", "stop") and self.pads[name]["state"][0] != "empty"

    def show(self, name, mode, title="", progress=0.0, level=0.0):
        """mode: empty, idle, loading, playing, paused, on (lit green) or off."""
        self.pads[name]["state"] = (mode, title, progress, round(min(1.0, level) * 6))
        self._draw(name)

    def press(self, name, ms=130):
        """Push a pad down for a moment, as if a finger hit it."""
        if name in self.pressed:
            self.after_cancel(self.pressed[name])

        def release():
            self.pressed.pop(name, None)
            self._draw(name)
        self.pressed[name] = self.after(ms, release)
        self._draw(name)

    def _draw(self, name):
        pad = self.pads[name]
        mode, title, progress, level = pad["state"]
        x, y, w, h = pad["box"]
        down = name in self.pressed or (self.held == name and not self.drag)
        hover = self.hover == name
        target = self.target == name
        bar = round((w - px(20)) * min(1.0, progress)) if mode in ("playing", "paused") else 0
        look = (mode, title, level if mode == "playing" else 0, down, hover, target, bar)
        if pad["drawn"] == look:
            return
        pad["drawn"] = look

        ink = key_ink = TEXT
        if mode == "empty" and not target:
            image = socket(w, h, self.margin, DIM if hover else None)
            ink = key_ink = DIM if hover else mix(DIM, BODY, 0.4)
            title = "+ Add link" if hover else ""
        else:
            face, glow = CAP_HOVER if hover else CAP, 0.0
            key_ink = DIM
            if target:
                face = CAP_HOVER
                key_ink = TEXT
            elif mode == "playing":
                face, glow = mix(VIDEO, "#ffffff", level * 0.04), 0.25 + level * 0.11
                ink = key_ink = ON_COLOR
            elif mode in ("loading", "paused"):
                face = mix(CAP, VIDEO, 0.45)
                key_ink = TEXT
            elif mode == "off":
                ink = DIM
            image = keycap(w, h, self.margin, face, down, glow)
        drop = px(3) if down and mode != "empty" else 0
        self.itemconfig(pad["image"], image=image)
        self.coords(pad["key"], x + px(10), y + px(14) + drop)
        self.itemconfig(pad["key"], fill=key_ink)
        if name in ("lock", "stop"):
            self.coords(pad["title"], x + w // 2, y + h // 2 - px(2) + drop)
        else:
            self.coords(pad["title"], x + px(10), y + px(26) + drop)
        lines = (h - px(40)) // font(12, "bold").metrics("linespace")     # leave room for the progress bar
        self.itemconfig(pad["title"], fill=ink, text=fit_text(title, 12, "bold", w - px(18), lines))
        bottom = y + h - px(8) + drop
        self.coords(pad["bar"], x + px(10), bottom - px(3), x + px(10) + bar, bottom)
        self.itemconfig(pad["bar"], state="normal" if bar else "hidden",
                        fill=ON_COLOR if mode == "playing" else VIDEO)

    # ----- mouse
    def _set_hover(self, name):
        if name != self.hover:
            was, self.hover = self.hover, name
            for n in (was, name):
                if n:
                    self._draw(n)
            self.config(cursor="hand2" if name else "")

    def _move(self, event):
        self._set_hover(self.at(event.x, event.y))

    def _down(self, event):
        self.focus_set()
        self.held, self.start = self.at(event.x, event.y), (event.x, event.y)
        if self.held:
            self._draw(self.held)

    def _dragging(self, event):
        if not self.has_link(self.held):
            return
        tag = self.pads[self.held]["tag"]
        if not self.drag:
            if abs(event.x - self.start[0]) + abs(event.y - self.start[1]) < px(8):
                return
            self.drag = self.start
            self._draw(self.held)
            self.tag_raise(tag)
        self.move(tag, event.x - self.drag[0], event.y - self.drag[1])
        self.drag = (event.x, event.y)
        over = self.at(event.x, event.y)
        over = over if over not in (None, "lock", "stop", self.held) else None
        if over != self.target:
            was, self.target = self.target, over
            for n in (was, over):
                if n:
                    self._draw(n)

    def _up(self, event):
        held, dragged, target = self.held, self.drag, self.target
        self.held = self.drag = self.target = None
        if not held:
            return
        if dragged:
            pad = self.pads[held]
            x, y, _, _ = pad["box"]
            self.coords(pad["image"], x - self.margin, y - self.margin)
            pad["drawn"] = None
            self._draw(held)
            if target:
                self._draw(target)
                self.on_swap(held, target)
            return
        self._draw(held)
        if self.at(event.x, event.y) == held:
            self.on_click(held)

    def _menu(self, event):
        name = self.at(event.x, event.y)
        if self.has_link(name):
            self.on_menu(name, event.x_root, event.y_root)
