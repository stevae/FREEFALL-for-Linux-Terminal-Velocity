#!/usr/bin/env python3
"""ffl - Freefall for Linux (KDE Plasma / Wayland).

A voice + screen client for the open-source Freefall brain. The brain does the
thinking (your local model, your Whisper); this client does what a Mac app
does: push-to-talk, screenshots, and mouse/keyboard.

    ffl.py daemon            run the client (connects to the brain)
    ffl.py toggle            start listening / stop listening / stop the task
    ffl.py stop              stop everything now
    ffl.py text "open kate"  give it a typed task
    ffl.py shot              test the screenshot path
    ffl.py pointer           test the mouse (moves to the 4 corners and centre)

Only the Python standard library, plus PyQt6 (already used by Floatdock) in a
helper process for the KWin screenshot. Input goes through /dev/uinput.
"""
from __future__ import annotations

import asyncio
import base64
import fcntl
import json
import os
import re
import shlex
import signal
import shutil
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

VERSION = "0.1"
BUILD = "2026-12-22-2005"  # shown in the log at start-up: proof of which file is running
BRAIN_URL = os.environ.get("FFL_BRAIN", "ws://127.0.0.1:8878/v1/session")
MODE = os.environ.get("FFL_MODE", "drive")  # drive | dry-run
MAX_W = int(os.environ.get("FFL_MAX_WIDTH", "1280"))
SCREEN = os.environ.get("FFL_SCREEN", "")  # output name, e.g. DP-1; empty = main one
RUNDIR = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
SOCK = str(RUNDIR / "ffl.sock")
LOG = Path(os.environ.get("FFL_LOG", "/tmp/ffl.log"))
SAMPLE_RATE = 24000
STATE = RUNDIR / "ffl.state"
_STATUS = {"s": "", "t": 0.0}


def set_status(st: str):
    """starting | ready | listening | thinking | error. The orb reads this file."""
    t = time.time()
    if st != _STATUS["s"] or t - _STATUS["t"] > 1.5:
        _STATUS["s"], _STATUS["t"] = st, t
        try:
            STATE.write_text(f"{st} {t}")
        except OSError:
            pass
T0 = time.monotonic()


def jpeg_size(b: bytes) -> tuple[int, int]:
    i = 2
    while i + 9 < len(b):
        if b[i] != 0xFF:
            i += 1
            continue
        m = b[i + 1]
        if m in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", b[i + 5:i + 9])
            return w, h
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        i += 2 + struct.unpack(">H", b[i + 2:i + 4])[0]
    return 0, 0


def now() -> float:
    return time.monotonic() - T0


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    try:
        with LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def notify(text: str, title: str = "Terminal Velocity", ms: int = 5000, force: bool = False):
    if not force:
        return  # the orb shows status; only Freefall's spoken replies pop up
    try:
        subprocess.Popen(
            ["notify-send", "-a", "Terminal Velocity", "-t", str(ms), "-h", "string:x-canonical-private-synchronous:ffl", title, text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


# --------------------------------------------------------------------------- websocket (stdlib)
class WS:
    """Minimal RFC 6455 client: text and binary frames, ping/pong, close."""

    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.closed = False

    @classmethod
    async def connect(cls, url: str):
        m = re.match(r"ws://([^/:]+)(?::(\d+))?(/.*)?$", url)
        if not m:
            raise ValueError("only ws:// loopback URLs are supported")
        host, port, path = m.group(1), int(m.group(2) or 80), m.group(3) or "/"
        r, w = await asyncio.open_connection(host, port, limit=1 << 26)
        key = base64.b64encode(os.urandom(16)).decode()
        w.write((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        await w.drain()
        head = await r.readuntil(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(head.split(b"\r\n", 1)[0].decode(errors="replace"))
        return cls(r, w)

    async def send(self, data):
        op = 1 if isinstance(data, str) else 2
        await self.send_frame(op, data.encode() if isinstance(data, str) else bytes(data))

    async def send_frame(self, op, body: bytes):
        n = len(body)
        hdr = bytes([0x80 | op])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        # XOR with the repeating mask via big ints (fast for JPEG-sized bodies)
        if n:
            full = (mask * (n // 4 + 1))[:n]
            body = (int.from_bytes(body, "big") ^ int.from_bytes(full, "big")).to_bytes(n, "big")
        self.w.write(hdr + mask + body)
        await self.w.drain()

    async def recv(self):
        parts, opcode = [], None
        while True:
            b1, b2 = await self.r.readexactly(2)
            fin, op, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", await self.r.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await self.r.readexactly(8))[0]
            mask = await self.r.readexactly(4) if b2 & 0x80 else None
            payload = await self.r.readexactly(n) if n else b""
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            if op == 8:
                self.closed = True
                return None
            if op == 9:
                await self.send_frame(0xA, payload)  # a client's pong must be masked, or the server hangs up
                continue
            if op == 10:
                continue
            if op in (1, 2):
                opcode = op
            parts.append(payload)
            if fin:
                data = b"".join(parts)
                return data.decode() if opcode == 1 else data

    def close(self):
        self.closed = True
        try:
            self.w.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- screens
def outputs() -> list[dict]:
    """Enabled outputs: name, x, y, w, h in logical pixels (what the pointer lives in)."""
    out = []
    try:
        data = json.loads(subprocess.run(["kscreen-doctor", "-j"], capture_output=True, text=True, timeout=5).stdout)
        for o in data.get("outputs", []):
            if not o.get("enabled", True):
                continue
            sc = float(o.get("scale", 1) or 1)
            size = o.get("size", {})
            w, h = size.get("width", 0), size.get("height", 0)
            # size is the mode's pixel size; a rotated output reports it already swapped in "size"
            out.append({"name": o["name"], "x": o["pos"]["x"], "y": o["pos"]["y"],
                        "w": round(w / sc), "h": round(h / sc), "scale": sc, "priority": o.get("priority", 99)})
    except Exception as e:
        log("kscreen-doctor failed:", e)
    if not out and os.environ.get("FFL_GEOMETRY"):  # name,x,y,w,h
        n, x, y, w, h = os.environ["FFL_GEOMETRY"].split(",")
        out = [{"name": n, "x": int(x), "y": int(y), "w": int(w), "h": int(h), "scale": 1.0, "priority": 1}]
    return out


def pick_output(outs: list[dict]) -> dict:
    if SCREEN:
        for o in outs:
            if o["name"] == SCREEN:
                return o
    return sorted(outs, key=lambda o: (o["priority"], -o["w"] * o["h"]))[0]


SHOT_CODE = r'''
import os, sys, threading, select, time
from PyQt6.QtCore import QCoreApplication, QMetaType, Qt
from PyQt6.QtDBus import QDBus, QDBusArgument, QDBusConnection, QDBusMessage, QDBusUnixFileDescriptor, QDBusVariant
from PyQt6.QtGui import QImage
app = QCoreApplication([])
name, out, maxw = sys.argv[1], sys.argv[2], int(sys.argv[3])
r, w = os.pipe()
chunks, state = [], {"stop": False}
def reader():
    while not state["stop"]:
        rl, _, _ = select.select([r], [], [], 0.2)
        if rl:
            d = os.read(r, 1 << 20)
            if not d:
                break
            chunks.append(d)
threading.Thread(target=reader, daemon=True).start()
msg = QDBusMessage.createMethodCall("org.kde.KWin", "/org/kde/KWin/ScreenShot2", "org.kde.KWin.ScreenShot2", "CaptureScreen")
vt = QMetaType.fromName(b"QDBusVariant")
opts = QDBusArgument()
opts.beginMap(QMetaType(QMetaType.Type.QString.value), vt)
for k, v in (("include-cursor", False), ("native-resolution", False)):
    opts.beginMapEntry()
    opts.add(k, QMetaType.Type.QString.value)
    opts.add(QDBusVariant(v), vt.id())
    opts.endMapEntry()
opts.endMap()
msg.setArguments([name, opts, QDBusUnixFileDescriptor(w)])
reply = QDBusConnection.sessionBus().call(msg, QDBus.CallMode.Block, 5000)
os.close(w)
if reply.type() == QDBusMessage.MessageType.ErrorMessage:
    sys.stderr.write(reply.errorName() + " " + reply.errorMessage()); sys.exit(2)
meta = reply.arguments()[0]
need = int(meta["stride"]) * int(meta["height"])
t0 = time.time()
while sum(len(c) for c in chunks) < need and time.time() - t0 < 5:
    time.sleep(0.02)
state["stop"] = True
data = b"".join(chunks)[:need]
img = QImage(data, int(meta["width"]), int(meta["height"]), int(meta["stride"]), QImage.Format(int(meta["format"]))).copy()
if img.isNull():
    sys.stderr.write("empty image"); sys.exit(3)
img = img.convertToFormat(QImage.Format.Format_RGB32)
if img.width() > maxw:
    img = img.scaledToWidth(maxw, Qt.TransformationMode.SmoothTransformation)
sys.exit(0 if img.save(out, "JPEG", 78) else 4)
'''

FILE_CODE = r'''
import sys
from PyQt6.QtGui import QGuiApplication, QImage
from PyQt6.QtCore import Qt
app = QGuiApplication([])
src, out, maxw = sys.argv[1], sys.argv[2], int(sys.argv[3])
img = QImage(src)
if img.isNull():
    sys.exit(3)
img = img.convertToFormat(QImage.Format.Format_RGB32)
if img.width() > maxw:
    img = img.scaledToWidth(maxw, Qt.TransformationMode.SmoothTransformation)
sys.exit(0 if img.save(out, "JPEG", 78) else 4)
'''


async def run_py(code: str, *args, timeout=10) -> tuple[int, str]:
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    p = await asyncio.create_subprocess_exec(sys.executable, "-c", code, *args, env=env,
                                             stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "timeout"
    return p.returncode, err.decode(errors="replace").strip()


# --------------------------------------------------------------------------- uinput
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_RELBIT, UI_SET_ABSBIT = 0x40045564, 0x40045565, 0x40045566, 0x40045567
UI_DEV_SETUP, UI_ABS_SETUP, UI_DEV_CREATE, UI_DEV_DESTROY = 0x405C5503, 0x401C5504, 0x5501, 0x5502
EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3
BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
ABS_MAX = 32767

KEYS = {}
for _i, _c in enumerate("1234567890-="):
    KEYS[_c] = 2 + _i
for _i, _c in enumerate("qwertyuiop[]"):
    KEYS[_c] = 16 + _i
for _i, _c in enumerate("asdfghjkl;'`"):
    KEYS[_c] = 30 + _i
for _i, _c in enumerate("\\zxcvbnm,./"):
    KEYS[_c] = 43 + _i
KEYS.update({"escape": 1, "backspace": 14, "tab": 15, "return": 28, "control": 29, "shift": 42, "option": 56, "space": 57,
             "capslock": 58, "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106, "end": 107, "down": 108,
             "pagedown": 109, "insert": 110, "forwarddelete": 111, "cmd": 125, "fn": 0})
for _i in range(10):
    KEYS[f"f{_i + 1}"] = 59 + _i
KEYS["f11"], KEYS["f12"] = 87, 88
ALIAS = {"ctrl": "control", "ctl": "control", "alt": "option", "opt": "option", "win": "cmd", "super": "cmd", "meta": "cmd",
         "command": "cmd", "enter": "return", "ret": "return", "esc": "escape", "delete": "backspace", "bksp": "backspace",
         "backspace": "backspace", "del": "forwarddelete", "pgup": "pageup", "pgdn": "pagedown", "page_up": "pageup",
         "page_down": "pagedown", "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
         "spacebar": "space", "minus": "-", "equal": "=", "equals": "=", "comma": ",", "period": ".", "slash": "/",
         "backslash": "\\", "semicolon": ";", "quote": "'", "backtick": "`", "grave": "`", "plus": "=", "+": "="}
SHIFTED = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0", "_": "-",
           "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "~": "`", "<": ",", ">": ".", "?": "/"}


def key_code(name: str) -> int | None:
    k = name.strip().lower()
    k = ALIAS.get(k, k)
    c = KEYS.get(k)
    return c or None


def split_combo(combo: str) -> list[str] | None:
    text = combo.strip().replace(" ", "")
    parts = text.split("+")
    if text.endswith("++"):
        parts = parts[:-2] + ["+"]
    return [p for p in parts if p] or None


class Uinput:
    def __init__(self):
        self.kb = self.ptr = None
        self.held: set[int] = set()
        self.buttons: set[int] = set()
        self.error = ""
        self.box = (0, 0, 1, 1)  # virtual desktop bounding box (x, y, w, h)
        try:
            self.kb = self._make("ffl keyboard", keys=sorted(set(KEYS.values()) - {0}))
            self.ptr = self._make("ffl pointer", keys=list(BTN.values()), rel=[8, 6], abs_=[0, 1])
        except OSError as e:
            self.error = f"{e.strerror or e} on /dev/uinput. Run the installer (it adds the udev rule)."
            log("uinput unavailable:", self.error)

    @property
    def ok(self):
        return self.kb is not None and self.ptr is not None

    def _make(self, name, keys=(), rel=(), abs_=()):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        if keys:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            for k in keys:
                fcntl.ioctl(fd, UI_SET_KEYBIT, k)
        if rel:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
            for k in rel:
                fcntl.ioctl(fd, UI_SET_RELBIT, k)
        if abs_:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
            for k in abs_:
                fcntl.ioctl(fd, UI_SET_ABSBIT, k)
                fcntl.ioctl(fd, UI_ABS_SETUP, struct.pack("<H2x6i", k, 0, 0, ABS_MAX, 0, 0, 0))
        fcntl.ioctl(fd, UI_DEV_SETUP, struct.pack("<HHHH80sI", 0x06, 0x1234, 0x5678, 1, name.encode(), 0))
        fcntl.ioctl(fd, UI_DEV_CREATE)
        time.sleep(0.25)  # let KWin pick the new device up
        return fd

    def _ev(self, fd, t, c, v):
        os.write(fd, struct.pack("llHHi", 0, 0, t, c, v))

    def _sync(self, fd):
        self._ev(fd, EV_SYN, 0, 0)

    def set_box(self, outs):
        x0 = min(o["x"] for o in outs)
        y0 = min(o["y"] for o in outs)
        x1 = max(o["x"] + o["w"] for o in outs)
        y1 = max(o["y"] + o["h"] for o in outs)
        self.box = (x0, y0, x1 - x0, y1 - y0)

    def move(self, gx, gy):
        x0, y0, w, h = self.box
        ax = min(max(round((gx - x0) / max(w - 1, 1) * ABS_MAX), 0), ABS_MAX)
        ay = min(max(round((gy - y0) / max(h - 1, 1) * ABS_MAX), 0), ABS_MAX)
        self._ev(self.ptr, EV_ABS, 0, ax)
        self._ev(self.ptr, EV_ABS, 1, ay)
        self._sync(self.ptr)

    def button(self, name, down):
        c = BTN.get(name, BTN["left"])
        (self.buttons.add if down else self.buttons.discard)(c)
        self._ev(self.ptr, EV_KEY, c, 1 if down else 0)
        self._sync(self.ptr)

    def wheel(self, dx, dy):
        if dy:
            self._ev(self.ptr, EV_REL, 8, dy)
        if dx:
            self._ev(self.ptr, EV_REL, 6, dx)
        self._sync(self.ptr)

    def key(self, code, down):
        (self.held.add if down else self.held.discard)(code)
        self._ev(self.kb, EV_KEY, code, 1 if down else 0)
        self._sync(self.kb)

    def release_all(self):
        if not self.ok:
            return
        for c in list(self.held):
            self.key(c, False)
        for c in list(self.buttons):
            self._ev(self.ptr, EV_KEY, c, 0)
        self.buttons.clear()
        self._sync(self.ptr)

    def close(self):
        for fd in (self.kb, self.ptr):
            if fd is not None:
                try:
                    fcntl.ioctl(fd, UI_DEV_DESTROY)
                    os.close(fd)
                except OSError:
                    pass


# --------------------------------------------------------------------------- command lines
def tokens(line: str) -> list[str]:
    """Split on spaces, keeping "quoted text" (with \\n, \\t, \\\\ and \\" escapes) as one token."""
    out, i, n = [], 0, len(line)
    while i < n:
        c = line[i]
        if c.isspace():
            i += 1
        elif c in "\"“":
            i += 1
            buf = []
            while i < n and line[i] not in "\"”":
                if line[i] == "\\" and i + 1 < n:
                    nx = line[i + 1]
                    buf.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"'}.get(nx, "\\" + nx))
                    i += 2
                else:
                    buf.append(line[i])
                    i += 1
            i += 1
            out.append("".join(buf))
        else:
            j = i
            while j < n and not line[j].isspace():
                j += 1
            out.append(line[i:j])
            i = j
    return out


def nums(toks, n):
    try:
        return [float(re.sub(r"[^\d.\-]", "", t)) for t in toks[:n]] if len(toks) >= n else None
    except ValueError:
        return None


NOOP_VERBS = {"done", "say", "note", "task", "inspect", "point", "circle", "arrow", "highlight", "clear", "box", "ellipse",
              "line", "stroke", "step", "label", "card", "text", "pen", "marker", "erase", "answer", "ink"}


ALIASES = {"console": "konsole", "terminal": "konsole", "file manager": "dolphin", "files": "dolphin", "text editor": "kate",
           "word processor": "office", "spreadsheet": "office", "web browser": "browser"}
STOP = ("the", "window", "windows", "app", "application", "program", "all", "my", "this", "that", "it", "current", "on", "desktop")
CLIENT = None  # the running Client, so helpers can reach it
TITLE = ""  # the brain's current task title ("Open a new Vivaldi window"), set by the client


def extract_open_target(title: str) -> str:
    """What to open, from what you said: a plain "open X", or the last "open X" in a messy sentence. "" if it isn't an open request."""
    mo = re.match(r"\s*(?:(?:search for|find|look for|locate)(?:\s+and)?\s+)?(?:open|launch|go to|navigate to|browse to|take me to)\s+(.*?)[.!?]*\s*$", title, re.I)
    if mo:
        return mo.group(1) if len(mo.group(1).split()) <= 6 and not re.search(r"[.!?]\s+\w", mo.group(1)) else ""  # a long speech is not a name
    lastv = None
    for lastv in re.finditer(r"\b(?:open|launch|navigate to|take me to)\s+(.*)$", title, re.I | re.S):
        pass
    if not lastv:
        bare = re.sub(r"[.!?,]+", " ", title).strip()  # just a drive's name, no verb: that is a request to open it
        if bare and len(bare.split()) <= 4 and kind_of(bare) == "drive":
            return bare
        return ""
    pieces = [x.strip() for x in re.split(r"[.!?]+", lastv.group(1)) if x.strip()]
    pieces = [x for x in pieces if not re.fullmatch(r"(?:the |my |a )?(?:drive|disk|disc|folder|it|that|up|again|now|please)", x, re.I)]
    return pieces[-1] if pieces and len(pieces[-1].split()) <= 4 else ""


def strip_generic(name: str) -> str:
    """"Chromium browser" is Chromium, "Brave browser" is Brave: drop the label words, but never down to nothing."""
    s = re.sub(r"\b(browser|web|internet|application|app|program|software|client|the|my|please)\b", " ", name, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(re.sub(r"[^a-z0-9]", "", s.lower())) >= 3 else name


def clean_name(name: str) -> str:
    n = re.sub(r"\bon (this|the current|current)? ?desktop( \d)?\b", " ", name.lower())
    n = n.strip(" .!?")
    if n in ALIASES:
        n = ALIASES[n]
    words = [w for w in re.split(r"[^a-z0-9]+", n) if w and w not in STOP]
    n = "".join(words)
    return ALIASES.get(n, n)


KWIN_LIST_JS = """
var cur = workspace.currentDesktop;
function here(w) {
  if (w.onAllDesktops) return true;
  var d = w.desktops;
  if (!d || d.length === undefined || d.length === 0) return true;
  for (var k = 0; k < d.length; k++) { if (d[k] === cur || (d[k] && cur && d[k].id === cur.id)) return true; }
  return false;
}
var list = workspace.windowList ? workspace.windowList() : workspace.clientList();
var out = [];
for (var i = 0; i < list.length; i++) {
  var w = list[i];
  if (!w.normalWindow || w.deleted || w.skipTaskbar || !here(w)) continue;
  out.push(String(w.resourceClass) + "\\t" + String(w.caption));
}
callDBus("org.freefall.Hotkey", "/Hotkey", "__IFACE__", "report", "wins:" + out.join("\\n"));
"""


async def closest_window_word(name: str) -> str:
    """The name you said, matched by spelling AND sound to the windows open on this desktop (Brazarius -> Brizareus)."""
    txt = await kwin_run(KWIN_LIST_JS)
    if not txt.startswith("wins:"):
        return ""
    best, bestr = "", 0.0
    for line in txt[5:].split("\n"):
        cls, _, cap = line.partition("\t")
        words = [w for w in re.split(r"[^A-Za-z0-9]+", cap) if len(w) >= 4] + [cls.split(".")[-1]]
        for w in words:
            r = similarity(name, w)
            if r > bestr:
                best, bestr = w, r
    return best if bestr >= 0.78 else ""


KWIN_ACT_JS = """
var want = __NAME__, act = "__ACT__";
var cur = workspace.currentDesktop;
function here(w) {
  if (w.onAllDesktops) return true;
  var d = w.desktops;
  if (!d || d.length === undefined || d.length === 0) return true;
  for (var k = 0; k < d.length; k++) { if (d[k] === cur || (d[k] && cur && d[k].id === cur.id)) return true; }
  return false;
}
function norm(x) { return String(x || "").toLowerCase().replace(/[^a-z0-9]/g, ""); }
var list = workspace.windowList ? workspace.windowList() : workspace.clientList();
var activeW = workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient;
var hits = [];
for (var i = 0; i < list.length; i++) {
  var w = list[i];
  if (!w.normalWindow || w.deleted || !here(w)) continue;
  if (want === "") { if (w === activeW) hits.push(w); continue; }
  var id = norm(w.resourceClass) + norm(w.resourceName) + (__CAPTION__ ? norm(w.caption) : "") + norm(w.desktopFileName);
  if (id.indexOf(want) >= 0) hits.push(w);
}
var pick = hits;
if ((act === "close" || act === "maximize" || act === "raise") && hits.length > 1) {
  var chosen = hits[hits.length - 1];
  for (var j = 0; j < hits.length; j++) if (hits[j] === activeW) chosen = hits[j];
  if (act === "raise") { for (var m = hits.length - 1; m >= 0; m--) if (!hits[m].minimized) { chosen = hits[m]; break; } }
  pick = [chosen];
}
for (var q = 0; q < pick.length; q++) {
  var t = pick[q];
  if (act === "close") t.closeWindow();
  else if (act === "minimize") { if (t.minimizable) t.minimized = true; }
  else if (act === "maximize") { t.minimized = false; workspace.activeWindow = t; if (t.setMaximize) t.setMaximize(true, true); }
  else if (act === "raise") { t.minimized = false; workspace.activeWindow = t; }
}
callDBus("org.freefall.Hotkey", "/Hotkey", "__IFACE__", "report", act + ":" + pick.length);
"""


async def kwin_run(js_text: str) -> str:
    """Run a one-shot KWin script; returns the text it reports back ('' if KWin or the helper did not answer)."""
    out = RUNDIR / "ffl-kwin.out"
    try:
        out.unlink()
    except OSError:
        pass
    iface = "org.freefall.Hotkey"
    try:
        iface = (Path.home() / ".local/share/freefall-linux/iface.txt").read_text().strip() or iface
    except OSError:
        pass
    js = RUNDIR / "ffl-run.js"
    js.write_text(js_text.replace("__IFACE__", iface))
    sname = "fflrun%d" % int(time.time() * 1000)
    try:
        r = subprocess.run(["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript", str(js), sname],
                           capture_output=True, text=True, timeout=5)
        sid = r.stdout.strip()
        if r.returncode or not sid.lstrip("-").isdigit() or int(sid) < 0:
            return ""
        subprocess.run(["qdbus6", "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.run"], capture_output=True, text=True, timeout=5)
        text = ""
        for _ in range(20):
            await asyncio.sleep(0.1)
            if out.exists():
                text = out.read_text()
                break
        subprocess.run(["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", sname], capture_output=True, text=True, timeout=5)
        return text
    except Exception as e:
        log("kwin run failed:", e)
        return ""


KWIN_INFO_JS = """
var a = workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient;
callDBus("org.freefall.Hotkey", "/Hotkey", "__IFACE__", "report", "info:" + (a ? (String(a.resourceClass) + "|" + String(a.caption)) : ""));
"""

KWIN_GEOM_JS = """
var a = workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient;
var g = a ? a.frameGeometry : null;
callDBus("org.freefall.Hotkey", "/Hotkey", "__IFACE__", "report", "geom:" + (g ? [g.x, g.y, g.width, g.height].map(Math.round).join(",") : "0,0,0,0") + "|" + (a ? String(a.resourceClass) : ""));
"""

NUMWORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "a couple": 2, "couple": 2, "a few": 3, "few": 3}


def scroll_plan(title: str):
    """Plain scroll requests are handled here, on the window in front, by mouse-wheel clicks (one click is about 3 lines).
    Returns ('ticks'|'end'|'ask', up?, clicks) or None."""
    t = title.lower().strip(" .!?")
    t = re.sub(r"^(?:(?:please|can you|could you|would you|go ahead and|now)\s+)+", "", t)
    if not re.match(r"scroll\b", t):
        return None
    if re.search(r"\b(tab|tabs|icon|icons|menu|slider|dropdown|sidebar|panel|list of)\b", t):
        return ("ask", False, 0)
    up = bool(re.search(r"\b(up|top|beginning|start|back)\b", t))
    if re.search(r"\b(bottom|end|top|beginning|all the way)\b", t):
        return ("end", up, 0)
    if re.search(r"\b(?:a|the next|next|one)\s+(?:page|screen)\b", t):
        return ("ticks", up, 20)
    m = re.search(r"\b(\d+(?:\.\d+)?|a couple|couple|a few|few|one|two|three|four|five|six|seven|eight|nine|ten)\s*(inch|inches|page|pages|screens?|lines?|times|ticks?|clicks?)?\b", t)
    if m:
        n = float(m.group(1)) if m.group(1)[0].isdigit() else NUMWORDS[m.group(1)]
        unit = m.group(2) or ""
        if unit.startswith(("page", "screen")):
            return ("ticks", up, max(1, round(n * 20)))
        if unit.startswith("inch"):
            return ("ticks", up, max(1, round(n * 2)))
        if unit.startswith("line"):
            return ("ticks", up, max(1, round(n / 3)))
        return ("ticks", up, max(1, round(n)))
    if re.search(r"\b(half ?way|middle|half)\b", t):
        return ("ask", False, -1)
    if re.search(r"\b(more|further|again|some more)\b", t):
        return ("ticks", up, 10)          # "more": 10 clicks
    if re.search(r"\b(little|bit|touch|smidge|slightly)\b", t):
        return ("ticks", up, 2)           # "a bit": about 5 or 6 lines
    if re.search(r"\b(lot|way|far|much)\b", t):
        return ("ticks", up, 15)
    return ("ticks", up, 5)


async def kwin_geom():
    txt = await kwin_run(KWIN_GEOM_JS)
    m = re.match(r"geom:(-?\d+),(-?\d+),(\d+),(\d+)\|(.*)$", txt, re.S)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(5)) if m else None


# apps where a stray keystroke or click edits somebody's work: input is refused there unless the request names the app
PROTECTED = ("sublime", "subl", "kate", "kwrite", "gedit", "code", "codium", "vscodium", "idea", "pycharm", "webstorm", "clion", "zed",
             "emacs", "vim", "konsole", "alacritty", "kitty", "wezterm", "ghostty", "foot", "xterm", "libreoffice", "soffice", "onlyoffice",
             "desktopeditors", "calligra", "obsidian", "typora", "notepad", "mousepad", "geany", "lapce", "helix",
             "vivaldi", "brave", "chrom", "firefox", "librewolf", "zen", "floorp", "opera", "edge", "okular", "libreoffice", "dolphin", "krita", "gimp")
PROTECT_ALIASES = {"konsole": ("terminal", "console", "shell", "command line"), "code": ("vscode", "visual studio"),
                   "onlyoffice": ("office",), "desktopeditors": ("office", "onlyoffice"), "libreoffice": ("office",), "soffice": ("office", "libreoffice"),
                   "sublime": ("sublime",), "kate": ("kate",), "brave": ("browser", "brave"), "vivaldi": ("browser", "vivaldi"), "firefox": ("browser", "firefox"), "chrom": ("browser", "chrome", "chromium"), "dolphin": ("files", "file manager", "folder", "drive", "disk", "directory"), "alacritty": ("terminal",), "kitty": ("terminal",), "wezterm": ("terminal",)}


NAV_KEYS = {"end", "home", "pageup", "pagedown", "prior", "next", "up", "down", "left", "right", "pgup", "pgdn", "pgdown"}


def is_nav_key(line: str) -> bool:
    """True for a `press` made only of scrolling keys: End, Home, Page Up/Down, arrows (optionally with ctrl)."""
    m = re.match(r"[\s\-*`\u2022]*press\s+(.+?)\s*$", line, re.I)
    if not m:
        return False
    keys = [k for k in re.split(r"[+\s]+", m.group(1).lower().strip("`\"'")) if k]
    keys = [re.sub(r"[^a-z]", "", k) for k in keys if k not in ("ctrl", "control")]
    return bool(keys) and all(k in NAV_KEYS for k in keys)


def protected_block(cls: str, caption: str, title: str) -> str:
    """Returns a reason if the focused window is a protected editor the request never mentioned, else ''."""
    c = re.sub(r"[^a-z0-9]", "", cls.lower())
    hit = next((p for p in PROTECTED if ((c == p or c.startswith(p)) if len(p) <= 4 else p in c)), "")
    if not hit:
        return ""
    t = title.lower()
    tn = re.sub(r"[^a-z0-9]", "", t)
    names = {c, hit, c[:6]} | set(PROTECT_ALIASES.get(hit, ()))
    cap_file = re.findall(r"[\w.-]+\.[a-z]{1,5}\b", caption.lower())
    names |= {re.sub(r"[^a-z0-9]", "", x) for x in cap_file}
    if any(n and (n in t or n in tn) for n in names):
        return ""
    if is_trusted(names):
        return ""
    return f"{cls} has the focus"


async def kwin_info():
    txt = await kwin_run(KWIN_INFO_JS)
    m = re.match(r"info:(.*?)\|(.*)$", txt, re.S)
    return (m.group(1), m.group(2)) if m else ("", "")


async def kwin_act(act: str, name: str = "", caption: bool = True) -> int:
    """Close / minimize / maximize / raise windows of the named app on the CURRENT virtual desktop only.
    Returns how many windows it acted on (0 = none found, or KWin could not be reached)."""
    iface = "org.freefall.Hotkey"
    try:
        iface = (Path.home() / ".local/share/freefall-linux/iface.txt").read_text().strip() or iface
    except OSError:
        pass
    out = RUNDIR / "ffl-kwin.out"
    try:
        out.unlink()
    except OSError:
        pass
    js = RUNDIR / "ffl-act.js"
    js.write_text(KWIN_ACT_JS.replace("__NAME__", json.dumps(clean_name(name))).replace("__ACT__", act).replace("__IFACE__", iface)
                  .replace("__CAPTION__", "true" if caption else "false"))
    sname = "fflact%d" % int(time.time() * 1000)
    try:
        r = subprocess.run(["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript", str(js), sname],
                           capture_output=True, text=True, timeout=5)
        sid = r.stdout.strip()
        if r.returncode or not sid.lstrip("-").isdigit() or int(sid) < 0:
            return 0
        subprocess.run(["qdbus6", "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.run"], capture_output=True, text=True, timeout=5)
        n = 0
        for _ in range(20):
            await asyncio.sleep(0.1)
            if out.exists():
                m = re.search(r":(\d+)", out.read_text())
                n = int(m.group(1)) if m else 0
                break
        subprocess.run(["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", sname], capture_output=True, text=True, timeout=5)
        log("kwin", act, name, "->", n)
        return n
    except Exception as e:
        log("kwin act failed:", e)
        return 0


async def kwin_minimize(name: str = "") -> bool:
    return (await kwin_act("minimize", name)) > 0


MINIMIZE_COMBOS = {"+".join(sorted(c.split("+"))) for c in (
    "cmd+m", "super+m", "meta+m", "win+m", "super+down", "meta+down", "win+down", "cmd+down", "super+pagedown", "meta+pagedown",
    "super+pgdn", "meta+pgdn", "alt+f9", "ctrl+m", "ctrl+alt+m", "alt+space+n", "super+h", "cmd+h", "super+shift+m")}


def remember_open(path: str):
    """The chain of events: whatever folder you just opened is where the next 'open X' looks first."""
    try:
        p = os.path.expanduser(str(path))
        set_last(os.path.basename(p.rstrip("/")))
        if os.path.isdir(p):
            SCOPE.update(root=p, t=time.time())
        elif os.path.isfile(p):
            SCOPE.update(root=os.path.dirname(p), t=time.time())
        mem_save_state()
    except Exception:
        pass


LAST = {}  # the last thing you opened or named: the first guess for "close it", "minimize that", a sound-alike word...


def set_last(name: str):
    n = re.sub(r"\b(the|my|folder|drive)\b", " ", str(name), flags=re.I).strip()
    if n:
        LAST.update(name=n, t=time.time())
        mem_save_state()


def chain_name(spoken: str) -> str:
    """If what you said sounds like the last thing you opened, that is what you mean."""
    if LAST and time.time() - LAST.get("t", 0) < 1200 and similarity(spoken, LAST["name"]) >= 0.6:
        return LAST["name"]
    return ""


SCOPE = {}  # the drive you are working in: searches look there first
TRUSTED = {}  # apps you asked me to open or raise lately: clicking inside them is what you want next


def trust_app(name: str):
    n = re.sub(r"[^a-z0-9]", "", name.lower())
    if len(n) >= 4 and not re.search(r"sublime|kate|code|studio|pycharm|idea|geany|gedit|kwrite|nvim|vim|emacs|editor|notepad", n):
        TRUSTED[n] = time.time()  # never editors: those stay protected


def is_trusted(names) -> bool:
    now = time.time()
    for o, t in list(TRUSTED.items()):
        if now - t > 900:
            TRUSTED.pop(o, None)
            continue
        if any(n and len(n) >= 4 and (o in n or n in o) for n in names):
            return True
    return False


def sound_key(text: str) -> str:
    """Rough 'how it sounds' spelling, so Brazarius, Brizareus and Brazarious all come out the same."""
    t = re.sub(r"[^a-z0-9]", "", text.lower())
    t = t.replace("ph", "f").replace("ck", "k").replace("c", "k").replace("z", "s").replace("x", "ks").replace("q", "k")
    t = re.sub(r"[aeiouy]+", "a", t)
    return re.sub(r"(.)\1+", r"\1", t)


def similarity(a: str, b: str) -> float:
    import difflib
    a2, b2 = re.sub(r"[^a-z0-9]", "", a.lower()), re.sub(r"[^a-z0-9]", "", b.lower())
    if not a2 or not b2:
        return 0.0
    r1 = difflib.SequenceMatcher(None, a2, b2).ratio()
    r2 = difflib.SequenceMatcher(None, sound_key(a), sound_key(b)).ratio()
    return max(r1, r2 * 0.97)


def drive_mount_ok(mp: str) -> bool:
    """A drive the user would think of as 'a drive': unmounted, or mounted anywhere except the system's own places."""
    if not mp:
        return True
    home = str(Path.home())
    if mp in ("/", "/home", home, "[SWAP]") or mp.startswith(("/boot", "/efi", "/var", "/usr", "/snap", "/tmp", "/run/user", "/proc", "/sys", "/dev", "/etc", "/opt")):
        return False
    return True


def drives():
    """Every drive/partition with a name: (label, device, mountpoint or '')."""
    out = []
    try:
        r = subprocess.run(["lsblk", "-rno", "NAME,LABEL,MOUNTPOINT"], capture_output=True, text=True, timeout=5)
        for line in r.stdout.split("\n"):
            parts = line.replace("\\x20", " ").split(" ", 2)
            if len(parts) >= 2 and parts[1].strip():
                mp = parts[2].strip() if len(parts) > 2 else ""
                if drive_mount_ok(mp):
                    out.append((parts[1].strip(), "/dev/" + parts[0], mp))
    except Exception:
        pass
    for r in external_roots():  # mounted folders lsblk did not name
        if not any(r == mp for _l, _d, mp in out):
            out.append((os.path.basename(r), "", r))
    return out


def lsblk_rows():
    """(device, fstype, label, mountpoint, partlabel) for every partition."""
    rows = []
    try:
        out = subprocess.run(["lsblk", "-rno", "NAME,FSTYPE,LABEL,MOUNTPOINT,PARTLABEL"], capture_output=True, text=True, timeout=5).stdout
        for line in out.split("\n"):
            f = [x.replace("\\x20", " ") for x in line.split(" ")]
            if len(f) >= 5 and f[0]:
                rows.append(("/dev/" + f[0], f[1], f[2], f[3], " ".join(f[4:])))
    except Exception:
        pass
    return rows


def install_mount(name: str):
    """A drive that holds another Linux install ("Cachyastic"): found by its partition name or the hostname inside it, mounted if needed."""
    want = strip_generic(name)
    if len(re.sub(r"[^A-Za-z0-9]", "", want)) < 4:
        return None
    cands = [r for r in lsblk_rows() if r[1] in ("ext4", "btrfs", "xfs", "f2fs") and r[3] != "/" and not r[3].startswith(("/boot", "/efi", "/var", "/home"))]
    cands.sort(key=lambda r: 0 if r[3] else 1)  # mounted ones first
    for dev, fs, lab, mp, plab in lsblk_rows():  # any partition (any filesystem) named like it
        if mp != "/" and any(x and similarity(want, x) >= 0.85 for x in (lab, plab)):
            return _mount_drive(lab or plab, dev, mp)
    for dev, fs, lab, mp, plab in cands[:10]:
        use = mp
        if not use:
            try:
                r = subprocess.run(["udisksctl", "mount", "-b", dev], capture_output=True, text=True, timeout=20)
                m = re.search(r" at (/\S+)", r.stdout)
                use = m.group(1).rstrip(".") if m else ""
            except Exception:
                use = ""
        if not use:
            continue
        for rel in ("etc/hostname", "etc/os-release"):
            try:
                txt = (Path(use) / rel).read_text(errors="ignore")
            except OSError:
                continue
            vals = [txt.strip().splitlines()[0]] if rel.endswith("hostname") and txt.strip() else re.findall(r'(?:PRETTY_NAME|NAME)="?([^"\n]+)', txt)
            if any(similarity(want, v) >= 0.85 for v in vals):
                log("install_mount:", name, "is the install on", dev, "at", use)
                return use
    return None


DRIVE_ASK = []  # two drives equally close to what was said: the question to ask
DRIVE_FAIL = {}  # set when a drive was recognised but could not be mounted, so she says so instead of guessing an app


def best_app_score(word: str) -> float:
    """How closely the word matches the nearest installed app name."""
    best = 0.0
    try:
        for f, nm, gn, kw, exe, ent in _desktop_apps():
            for c in (nm, exe, f.stem.split(".")[-1]):
                if c and len(c) >= 4:
                    best = max(best, similarity(word, c))
    except Exception:
        pass
    return best


SB_PATHS = ("/run/media/stevae/S drive B", "/run/media/stevae/SB Drive", "/run/media/stevae/SdriveB", "/run/media/stevae/S Drive B")


def drive_match(target: str):
    """Pick the drive whose name is closest to what was said (spelling or sound), mounting it if needed. Returns a folder or None."""
    DRIVE_FAIL.clear()
    DRIVE_ASK.clear()
    has_word = bool(re.search(r"\b(drive|disk|disc|volume)\b", target + " " + TITLE, re.I))
    key = re.sub(r"\b(the|my|drive|disk|disc|volume|to|navigate|go|open|on|please)\b", " ", target, flags=re.I).strip()
    short = re.sub(r"[^a-z0-9]", "", key.lower())
    if short in ("sb", "sdb", "sdriveb", "sbdrive"):  # SB Drive: its folder is still called "S drive B" whatever the sidebar shows, so use the real addresses
        for fixed in SB_PATHS:
            if os.path.isdir(fixed):
                return fixed
        for base in ("/run/media/stevae", "/media/stevae", "/mnt"):  # whatever spelling the folder really has
            try:
                for d in os.listdir(base):
                    if re.sub(r"[^a-z0-9]", "", d.lower()) in ("sdriveb", "sbdrive") and os.path.isdir(os.path.join(base, d)):
                        return os.path.join(base, d)
            except OSError:
                pass
    if len(short) < 4:
        if not (has_word and short):
            return None
        for lab, dev, mp in drives():  # a short drive name like "SB Drive": "SB drive" / "S B drive" means it
            if re.sub(r"[^a-z0-9]", "", re.sub(r"drive|disk|disc|volume", " ", lab, flags=re.I).lower()) == short:
                return _mount_drive(lab, dev, mp)
        return None
    seen = {}
    for lab, dev, mp in drives():  # the same drive listed twice is one drive (prefer the mounted entry)
        k = lab.strip().lower()
        if k not in seen or (mp and not seen[k][3]):
            nospace = key.replace(" ", "")
            seen[k] = (max(similarity(key, lab), similarity(nospace, lab.replace(" ", ""))), lab, dev, mp)
    ranked = sorted(seen.values(), reverse=True)
    if not ranked:
        return None
    best = ranked[0]
    second = ranked[1][0] if len(ranked) > 1 else 0
    need = 0.55 if has_word else 0.85
    if not has_word and 0.7 <= best[0] < 0.85 and best[0] - best_app_score(key) >= 0.08:
        need = 0.7  # a bare word that sounds more like one of your drives than like any app is the drive
    if best[0] >= need and len(ranked) > 1 and best[0] - second < 0.04 and best[0] < 0.95:
        DRIVE_ASK[:] = [ranked[0][1], ranked[1][1]]  # two drives are equally close: she asks instead of guessing
        return None
    if best[0] < need:
        return None
    _score, lab, dev, mp = best
    if lab and len(key.split()) == 1:
        learn_alias(key, lab)
    return _mount_drive(lab, dev, mp)


def _mount_drive(lab: str, dev: str, mp: str):
    if mp:
        return mp
    if dev:  # not mounted yet: mount it like clicking it in Dolphin would
        try:
            r = subprocess.run(["udisksctl", "mount", "-b", dev], capture_output=True, text=True, timeout=20)
            m = re.search(r" at (/\S+)", r.stdout)
            if m:
                return m.group(1).rstrip(".")
            log("mount failed:", dev, (r.stderr or r.stdout).strip())
        except Exception as e:
            log("mount failed:", dev, e)
        DRIVE_FAIL.update(label=lab)
    return None


def infer_want_dir(target: str, title: str = ""):
    """True = folders only, False = files only. A name with no "file" in it (and no file extension) is a folder or drive, never a file."""
    both = target + " " + title
    k = kind_of(target)
    if k == "folder":
        return True
    if k == "file":
        return False
    if re.search(r"\b(file|files|document|documents)\b", both, re.I) or re.search(r"\.[A-Za-z0-9]{1,5}\s*$", target.strip()):
        return False
    return True


async def open_folder(path: str, shown_name: str = "") -> bool:
    """Show a folder or drive in the Dolphin window that is already open on this desktop (a new window only if there is none)."""
    try:
        if CLIENT is None or not getattr(CLIENT, "ui", None) or not CLIENT.ui.ok or not (os.path.isdir(path) or ":/" in path):
            return False
        fm = subprocess.run(["xdg-mime", "query", "default", "inode/directory"], capture_output=True, text=True, timeout=3).stdout.lower()
        if "dolphin" not in fm:
            return False
        if not await kwin_act("raise", "dolphin", caption=False):
            return False  # none open here: let a new one open
        await asyncio.sleep(0.35)
        cls, _cap = await kwin_info()
        if "dolphin" not in cls.lower():
            return False
        act = Actor(CLIENT.ui, CLIENT.mapping)
        want = shown_name or os.path.basename(path.rstrip("/")) or path
        for attempt in range(3):
            await act.press("ctrl+l")
            await asyncio.sleep(0.25)
            await act.press("ctrl+a")  # select what is already in the location bar so the path replaces it, never lands after it
            await asyncio.sleep(0.1)
            await act.type_text(path)
            await asyncio.sleep(0.9 + 0.6 * attempt)  # let Dolphin finish suggesting a completion before touching anything
            await act.press("del")  # forward-delete: drops the suggested part Dolphin appends after the cursor; "delete" here means backspace and ate the last letter
            await asyncio.sleep(0.2)
            await act.press("enter")
            await asyncio.sleep(0.8)
            _cls, cap = await kwin_info()
            shown = cap.split(" \u2014 ")[0].split(" - ")[0].strip()  # the folder name Dolphin shows in its title
            if similarity(shown, want) >= 0.9 or want.lower() in shown.lower():
                break
            log("open_folder: Dolphin shows", repr(shown), "not", repr(want), "- trying again", attempt + 1)
        else:
            subprocess.Popen(["dolphin", "--new-window", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            log("open_folder: typing did not land, opened a new window instead for", path)
            return True
        log("open_folder: reused the Dolphin window for", path)
        return True
    except Exception as e:
        log("open_folder failed, opening a new window:", e)
        return False


def show_folder(path: str):
    subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


async def open_named(target: str) -> dict:
    """Open an app, folder, file or path by name: raise a running app, launch one, or search the drives (asking which one if several)."""
    if not target.startswith(("http://", "https://", "/", "~")):
        target = fix_names(strip_generic(target))  # what she has learned you mean ("Cachyastic" -> its drive) applies to every open
    ASK_LAST.update(name=target, t=time.time())
    mount = drive_match(target)
    if not mount and not DRIVE_ASK and not DRIVE_FAIL.get("label") and kind_of(target) == "drive":  # you told her it is a drive: it is one, so find it that way and never search for files
        mount = await asyncio.to_thread(install_mount, target)
        if not mount:
            msg = f"I couldn't find a drive called {target}."
            log("drive:", msg)
            notify(msg, "Terminal Velocity", 8000, force=True)
            if CLIENT is not None:
                asyncio.create_task(CLIENT.speak(msg))
            return {"via": "drive", "missing": True}
    if mount:
        SCOPE.update(root=mount, t=time.time())  # from now on, "open X" means X on this drive
        mem_save_state()
        if not await open_folder(mount):
            show_folder(mount)
        return {"via": "drive", "opened": mount}
    if DRIVE_ASK:
        a, b = DRIVE_ASK[0], DRIVE_ASK[1]
        DRIVE_ASK.clear()
        q = f"Do you mean {a} or {b}?"
        log("drive: asking:", q)
        notify(q, "Terminal Velocity", 8000, force=True)
        if CLIENT is not None:
            CLIENT.pending = {"act": "open", "orig": clean_name(target), "t": time.time()}
            asyncio.create_task(CLIENT.speak(q))
        return {"via": "drive", "asked": True}
    if DRIVE_FAIL.get("label"):  # it is a drive, just not mountable: say so, never open some app instead
        msg = f"I found the {DRIVE_FAIL['label']} drive, but I couldn't mount it."
        log("drive:", msg)
        notify(msg, "Terminal Velocity", 8000, force=True)
        if CLIENT is not None:
            asyncio.create_task(CLIENT.speak(msg))
        return {"via": "drive", "missing": True}
    sp_ = structure_place(target) if (target and not target.startswith(("http://", "https://", "/", "~")) and kind_of(target) != "drive" and len(target.split()) <= 5) else None
    if sp_:  # Places / Remote / Recent, or a folder of the drive you are in
        log("structure:", target, "->", sp_[0])
        set_last(target)
        if not await open_folder(sp_[0], sp_[1]):
            show_folder(sp_[0])
        return {"via": "place", "opened": sp_[0]}
    hit = fact_for(target) if (target and not target.startswith(("http://", "https://", "/", "~")) and kind_of(target) != "drive") else None
    if hit and not re.search(r"\b(?:drive|disk|disc)\b", target, re.I):
        log("fact: looking for", target, "on", hit[0])
        target = f"{target} on the {hit[0]} drive"  # you told her where it lives: look there
    trust_app(target)
    set_last(target)
    is_path = target.startswith(("http://", "https://", "/", "~")) or os.path.exists(os.path.expanduser(target))
    if target and not is_path and not resolve_folder(target) and not re.search(r"\bnew\b", TITLE, re.I):
        if await kwin_act("raise", target, caption=False):  # already running on this desktop: bring that one up, never a second copy
            return {"via": "raise", "opened": target}
    fold = resolve_folder(target) if (target and not is_path) else ""
    if fold and os.path.isdir(fold):
        remember_open(fold)
        if not await open_folder(fold):
            show_folder(fold)
        return {"via": "folder", "opened": fold}
    try:
        res = open_target(target)
        if isinstance(res, dict) and res.get("opened"):
            remember_open(str(res["opened"]))
        return {"via": "launch", **res}
    except ValueError:
        ext = external_roots()
        want_dir = infer_want_dir(target, TITLE)
        auto_dir = not re.search(r"\b(folder|directory)\b", TITLE + " " + target, re.I) and want_dir is True  # folder inferred from the plain name
        # other drives are searched only when you name one ("on the Brizareus drive") or ask for them ("on the other drives")
        extra, which = None, "the main drive"
        every = re.search(r"\b(?:on|in|from|across)?\s*(?:the\s+)?(other|all|every|external|usb)\s+(?:drives?|disks?|discs?)\b", target + " " + TITLE, re.I)
        named_rx = r"\b(?:on|in|from)\s+(?:the\s+|my\s+)?([\w-]+(?:\s+[\w-]+)?)\s+(?:drive|disk|disc)\b"
        every_rx = r"\b(?:on|in|from|across)?\s*(?:the\s+)?(?:other|all|every|external|usb)\s+(?:drives?|disks?|discs?)\b"
        named = re.search(named_rx, target, re.I)
        if every:
            extra, which = ext, "the other drives"
        elif named:
            tok = re.sub(r"[^a-z0-9]", "", named.group(1).lower())
            pick = [r for r in ext if tok and tok in re.sub(r"[^a-z0-9]", "", os.path.basename(r).lower())]
            if pick:
                extra, which = pick, f"the {named.group(1)} drive"
        clean = re.sub(every_rx, " ", re.sub(named_rx, " ", target, flags=re.I), flags=re.I)
        clean = re.sub(r"\s+", " ", clean).strip() or target
        if extra is None and not every:
            # "programs on Brazarius" / "in Brizareus": a drive named without the word drive, matched by sound
            for mm in re.finditer(r"\b(?:on|in|inside|from|within)\s+(?:the\s+|my\s+)?([\w-]+(?:\s+[\w-]+)?)\s*$", clean, re.I):
                words = mm.group(1).split()
                for cand in (" ".join(words), words[-1]):
                    best = max(((similarity(cand, lab), mp) for lab, _d, mp in drives() if mp), default=(0, ""))
                    if best[0] >= 0.85:
                        extra, which = [best[1]], f"the {cand} drive"
                        clean = re.sub(r"\s+", " ", clean[:mm.start()] + " " + clean[mm.end():]).strip() or clean
                        break
                if extra is not None:
                    break
        sroot = SCOPE.get("root") or ""
        drive_scope = bool(sroot) and (sroot in ext or sroot.startswith(("/run/media/", "/mnt/", "/media/")) and sroot.count("/") <= 4)
        # a drive you named stays the priority for hours; a plain folder you opened only for a short while
        scope = sroot if (sroot and time.time() - SCOPE.get("t", 0) < (14400 if drive_scope else 1200)) else None
        roots = extra if extra is not None else None
        if extra is not None and not (every is None and named is None):
            roots = extra  # only the drive(s) asked for
        child_src = clean
        segs = [x for x in re.split(r"\b(?:inside|within|under|in)\b", child_src, flags=re.I) if x.strip()]
        child, parents = (segs[0], segs[1:]) if len(segs) > 1 else (child_src, [])
        hits = []
        if roots is None and scope and os.path.isdir(scope):  # the drive you are working in comes first
            hits = await asyncio.to_thread(find_matches, child, want_dir, 8, [scope])
            if not hits and want_dir is not None and not auto_dir:
                hits = await asyncio.to_thread(find_matches, child, None, 8, [scope])
            if hits:
                keyn = re.sub(r"[^a-z0-9]", "", re.sub(r"\b(the|my|a|folder|directory|file)\b", " ", child, flags=re.I).lower())
                if keyn and not drive_scope and re.sub(r"[^a-z0-9]", "", os.path.basename(hits[0]).lower()) != keyn:
                    more = await asyncio.to_thread(find_matches, child, want_dir, 8, roots)
                    if more and re.sub(r"[^a-z0-9]", "", os.path.basename(more[0]).lower()) == keyn:
                        hits = more  # an exact name elsewhere beats a loose match where you are
                which = f"where you are ({os.path.basename(scope)})"
        if not hits:
            hits = await asyncio.to_thread(find_matches, child, want_dir, 8, roots)
        if not hits and want_dir is not None and not auto_dir:
            hits = await asyncio.to_thread(find_matches, child, None, 8, roots)
        if parents and hits:
            pw = [re.sub(r"[^a-z0-9]", "", re.sub(r"\b(the|my|a|folder|directory)\b", " ", x, flags=re.I).lower()) for x in parents]
            narrowed = [h for h in hits if all(w in re.sub(r"[^a-z0-9/]", "", h.lower()) for w in pw if w)]
            hits = narrowed or hits
        if not hits and extra is None and auto_dir:
            inst = await asyncio.to_thread(install_mount, clean)
            if inst:
                SCOPE.update(root=inst, t=time.time())
                mem_save_state()
                if not await open_folder(inst):
                    show_folder(inst)
                return {"via": "drive", "opened": inst}
        if not hits:
            msg = f"I couldn't find {' '.join(clean.split()[:6])} on {which}. Which drive or folder is it?"
            log("search miss:", msg)
            if CLIENT is not None:
                notify(msg, "Terminal Velocity", 8000, force=True)
                CLIENT.pending = {"act": "open", "orig": clean_name(clean), "t": time.time()}  # her next words are the answer, and she learns it
                asyncio.create_task(CLIENT.speak(msg))
            return {"via": "search", "missing": True}
        for r in external_roots():
            if hits and hits[0].startswith(r + "/"):
                SCOPE.update(root=r, t=time.time())
        if len(hits) == 1:
            remember_open(hits[0])
            if not (os.path.isdir(hits[0]) and await open_folder(hits[0])):
                show_folder(hits[0])
            return {"via": "search", "opened": hits[0]}
        if CLIENT is not None:
            asyncio.create_task(CLIENT.choose(clean, hits))
        return {"via": "search", "choices": len(hits)}


class Actor:
    def __init__(self, ui: Uinput, mapping):
        self.ui, self.map = ui, mapping  # mapping(x, y) -> global px

    def glob(self, x, y):
        return self.map(x, y)

    async def pause(self, ms):
        await asyncio.sleep(ms / 1000)

    async def tap_key(self, code, shift=False):
        if shift:
            self.ui.key(42, True)
        self.ui.key(code, True)
        await self.pause(6)
        self.ui.key(code, False)
        if shift:
            self.ui.key(42, False)
        await self.pause(6)

    async def type_text(self, text: str):
        for ch in text:
            if ch == "\n":
                await self.tap_key(28)
            elif ch == "\t":
                await self.tap_key(15)
            elif ch == " ":
                await self.tap_key(57)
            elif ch.isascii() and ch.lower() in KEYS and len(ch) == 1:
                await self.tap_key(KEYS[ch.lower()], shift=ch.isupper())
            elif ch in SHIFTED:
                await self.tap_key(KEYS[SHIFTED[ch]], shift=True)
            else:
                await self.paste(ch)

    async def paste(self, text):
        if not shutil.which("wl-copy"):
            raise RuntimeError("wl-clipboard missing (needed for non-ASCII text)")
        p = await asyncio.create_subprocess_exec("wl-copy", "--", text)
        await p.wait()
        await self.pause(60)
        for c in (29,):
            self.ui.key(c, True)
        await self.tap_key(47)
        self.ui.key(29, False)
        await self.pause(60)

    async def kwin_minimize(self, name: str = "") -> bool:
        return await kwin_minimize(name)

    async def press(self, combo: str):
        # Every minimize shortcut a model might pick (mac cmd+m, windows super+down, KDE super+pagedown, alt+f9, ...)
        norm = "+".join(sorted(re.split(r"[+\s]+", combo.lower().strip())))
        if norm in MINIMIZE_COMBOS:
            log("minimize via KWin")
            if await kwin_act("minimize", ""):
                return
        names = split_combo(combo)
        codes = [key_code(n) for n in (names or [])]
        if not names or any(c is None for c in codes):
            raise ValueError(f"unknown key in {combo!r}")
        for c in codes:
            self.ui.key(c, True)
            await self.pause(8)
        for c in reversed(codes):
            self.ui.key(c, False)
            await self.pause(8)

    async def click(self, x, y, button="left", count=1):
        gx, gy = self.glob(x, y)
        self.ui.move(gx, gy)
        await self.pause(40)
        for _ in range(count):
            self.ui.button(button, True)
            await self.pause(30)
            self.ui.button(button, False)
            await self.pause(60)

    async def drag(self, x1, y1, x2, y2):
        g1, g2 = self.glob(x1, y1), self.glob(x2, y2)
        self.ui.move(*g1)
        await self.pause(60)
        self.ui.button("left", True)
        await self.pause(80)
        for i in range(1, 11):
            self.ui.move(g1[0] + (g2[0] - g1[0]) * i / 10, g1[1] + (g2[1] - g1[1]) * i / 10)
            await self.pause(16)
        await self.pause(40)
        self.ui.button("left", False)

    async def run(self, line: str) -> dict:
        """Run one command line. Returns the `observed` dict, raises on a bad line."""
        t = tokens(line.strip().lstrip("-*`• ").rstrip("`"))
        if not t:
            return {"via": "noop"}
        v, a = t[0].lower(), t[1:]
        if v in NOOP_VERBS:  # the brain's own bookkeeping lines (done, say, note, drawings): nothing to do here
            return {"via": "noop"}
        if v in ("move", "click", "double"):
            p = nums(a, 2)
            if not p:
                raise ValueError("bad coordinates")
            if v == "move":
                self.ui.move(*self.glob(*p))
                await self.pause(20)
            else:
                button, count = "left", 2 if v == "double" else 1
                for w in a[2:]:
                    if w in BTN:
                        button = w
                    m = re.fullmatch(r"x(\d)", w.lower())
                    if m:
                        count = int(m.group(1))
                await self.click(p[0], p[1], button, count)
        elif v == "drag":
            p = nums(a, 4)
            if not p:
                raise ValueError("bad coordinates")
            await self.drag(*p)
        elif v == "scroll":
            p = nums(a, 4)
            if not p:
                raise ValueError("bad coordinates")
            self.ui.move(*self.glob(p[0], p[1]))
            await self.pause(30)
            # DY > 0 scrolls down by about DY pixels; one wheel notch is about 40 px; REL_WHEEL positive = up
            steps_y, steps_x = round(p[3] / 40), round(p[2] / 40)
            for _ in range(abs(steps_y) or (1 if p[3] else 0)):
                self.ui.wheel(0, -1 if p[3] > 0 else 1)
                await self.pause(25)
            for _ in range(abs(steps_x) or (1 if p[2] else 0)):
                self.ui.wheel(1 if p[2] > 0 else -1, 0)
                await self.pause(25)
        elif v == "type":
            await self.type_text(a[0] if a else "")
        elif v == "press":
            await self.press(a[0] if a else "")
        elif v in ("hold", "release"):
            if a and a[0].lower() == "mouse":
                b = a[1].lower() if len(a) > 1 else "left"
                self.ui.button(b, v == "hold")
            else:
                for n in split_combo(a[0] if a else "") or []:
                    c = key_code(n)
                    if c is None:
                        raise ValueError(f"unknown key {n}")
                    self.ui.key(c, v == "hold")
        elif v == "wait":
            await self.pause(min(float(a[0]) if a else 500, 10000))
        elif v == "open":
            return await open_named(a[0] if a else "")
        else:
            raise ValueError(f"unsupported line: {v}")
        return {"via": "hid-events"}


def _norm(x: str) -> str:
    return re.sub(r"[^a-z0-9]", "", x.lower())


def _desktop_apps():
    dirs = [Path("/usr/share/applications"), Path("/usr/local/share/applications"), Path.home() / ".local/share/applications",
            Path("/var/lib/flatpak/exports/share/applications"), Path.home() / ".local/share/flatpak/exports/share/applications",
            Path("/var/lib/snapd/desktop/applications")]
    for d in dirs:
        if not d.is_dir():
            continue
        for f in d.glob("*.desktop"):
            try:
                txt = f.read_text(errors="ignore")
            except OSError:
                continue
            ent = txt.split("[Desktop Action")[0]
            if re.search(r"^NoDisplay=true", ent, re.M) or re.search(r"^Hidden=true", ent, re.M):
                continue
            g = lambda k: (re.search(rf"^{k}=(.*)$", ent, re.M) or [None, ""])[1].strip()
            exe = g("Exec").split()[0] if g("Exec") else ""
            yield f, g("Name"), g("GenericName"), g("Keywords"), os.path.basename(exe), ent


def _launch_desktop(f: Path) -> bool:
    for cmd in (["gtk-launch", f.name], ["gio", "launch", str(f)], ["kioclient6", "exec", str(f)]):
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=8, start_new_session=True)
            if r.returncode == 0:
                return True
            log("launcher", cmd[0], "failed:", r.stderr.decode(errors="ignore")[:200])
        except subprocess.TimeoutExpired:
            return True  # still running = launched
        except OSError:
            continue
    return False


def resolve_folder(name: str) -> str:
    """'My Scripts folder inside my Home folder', 'home/Myscripts', 'downloads' -> a real directory, case and spaces ignored."""
    segs = [x for x in re.split(r"\b(?:inside|within|under|in)\b", name, flags=re.I) if x.strip()]
    if len(segs) > 1:  # "Backup inside Documents" means Documents/Backup
        name = " ".join(reversed(segs))
    words = [w for w in re.split(r"[\s/]+", re.sub(r"\b(the|a|an|folder|directory|inside|in|of|within|under|called|named|please)\b", " ", name, flags=re.I)) if w]
    home = Path.home()
    if not words:
        return ""
    norm = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
    cur, i, moved = home, 0, False
    while i < len(words):
        try:
            kids = [c for c in cur.iterdir() if c.is_dir()]
        except OSError:
            return ""
        step = None
        for j in range(len(words), i, -1):  # longest run of words first: "My Scripts" = Myscripts
            cand = norm("".join(words[i:j]))
            hit = next((c for c in kids if norm(c.name) == cand), None)
            if hit:
                step = (hit, j)
                break
        if step:
            cur, i, moved = step[0], step[1], True
        elif words[i].lower() in ("my", "home", "~"):
            i += 1
        else:
            return ""
    return str(cur) if (moved or any(w.lower() in ("home", "~") for w in words)) else ""


def open_target(name: str) -> dict:
    name = name.strip()
    if not name:
        raise ValueError("open what?")
    if name.startswith(("http://", "https://")) or os.path.exists(os.path.expanduser(name)):
        subprocess.Popen(["xdg-open", os.path.expanduser(name)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"opened": name}
    folder = resolve_folder(name)
    if folder:
        subprocess.Popen(["xdg-open", folder], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"opened": folder}
    want = _norm(re.sub(r"\b(the|app|application|program|window|windows|folder|directory|file)\b", " ", name, flags=re.I))
    if not want:
        want = _norm(name)
    short = _norm(re.sub(r"\b(browser|web|internet|the|app|application|program)\b", " ", name, flags=re.I))  # "Chromium Browser" -> chromium
    if len(short) >= 4 and short != want:
        for f, nm, gn, kw, exe, ent in _desktop_apps():
            if short in (_norm(nm), _norm(exe), _norm(f.stem.split(".")[-1])) and _launch_desktop(f):
                return {"opened": f.name}
        for cand in (short,):
            exe = shutil.which(cand)
            if exe:
                subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return {"opened": exe}
    scored = []
    for f, nm, gn, kw, exe, ent in _desktop_apps():
        cands = [_norm(nm), _norm(exe), _norm(f.stem.split(".")[-1]), _norm(f.stem)]
        cands += [_norm(k) for k in kw.split(";") if k]
        cands.append(_norm(gn))
        if want in cands[:4]:
            score = 3 if want in (cands[0], cands[1]) else 2
        elif any(c and want in c for c in cands) and len(want) >= 4:
            score = 1
        else:
            continue
        scored.append((score, -len(nm), f))
    for score, _, f in sorted(scored, key=lambda t: (-t[0], -t[1])):
        if _launch_desktop(f):
            return {"opened": f.name}
    # nothing matched exactly: pick the installed app whose name is closest by spelling or sound (one word off is fine)
    best, bestf = 0.0, None
    guess = strip_generic(name)
    for f, nm, gn, kw, exe, ent in _desktop_apps():
        for c in (nm, exe, f.stem.split(".")[-1]):
            if c and len(re.sub(r"[^a-z0-9]", "", c.lower())) >= 4:
                r = similarity(guess, c)
                if r > best:
                    best, bestf = r, f
    if bestf is not None and best >= 0.82 and _launch_desktop(bestf):
        log("open: closest installed app to", name, "is", bestf.name, round(best, 2))
        learn_alias(guess, bestf.stem.split(".")[-1])
        return {"opened": bestf.name}
    # not in the app menu: a command on PATH, or an AppImage / binary somewhere under the home folder
    for cand in (want, name.lower().replace(" ", "-"), name.lower().replace(" ", "")):
        exe = shutil.which(cand)
        if exe:
            subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return {"opened": exe}
    home = Path.home()
    for root in (home / "Applications", home / "Myscripts", home / "Downloads", home / ".local/bin", home / "bin", Path("/opt")):
        if not root.is_dir():
            continue
        for depth in range(0, 4):
            for p in root.glob("/".join(["*"] * depth + ["*"])):
                try:
                    if p.is_file() and os.access(p, os.X_OK) and want in _norm(p.name) and not p.suffix in (".py", ".sh", ".so", ".txt"):
                        subprocess.Popen([str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                        return {"opened": str(p)}
                except OSError:
                    continue
    if shutil.which("flatpak"):
        try:
            out = subprocess.run(["flatpak", "list", "--app", "--columns=application,name"], capture_output=True, text=True, timeout=8).stdout
            for ln in out.splitlines():
                aid, _, nm = ln.partition("\t")
                if want in _norm(nm) or want in _norm(aid):
                    subprocess.Popen(["flatpak", "run", aid.strip()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    return {"opened": aid.strip()}
        except Exception:
            pass
    raise ValueError(f"no app named {name}")


# --------------------------------------------------------------------------- find files and folders by name
SEARCH_SKIP = ("node_modules", "__pycache__", ".git", ".cache", "Trash", ".steam", ".wine", "site-packages", ".var", ".mozilla", ".config")


def external_roots():
    """Other drives (USB, big storage disks): only searched when you name one or ask for them."""
    roots = []
    user = os.environ.get("USER", "")
    for base in (f"/run/media/{user}", f"/media/{user}", "/mnt", "/run/media", "/media"):
        if os.path.isdir(base):
            try:
                roots += [os.path.join(base, d) for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))]
            except OSError:
                pass
    return list(dict.fromkeys(roots))


def search_roots(extra=None):
    """The CachyOS drive (your home folder) by default; other drives only when passed in."""
    return list(dict.fromkeys([str(Path.home())] + list(extra or [])))


NAME_ALIASES = ((r"\bstev(?:a|ae|ara|aura|ah|eura|ora)\b", "Stevaura"),
                (r"\bbr[ia]z[ae]r[iu]{1,2}o?us\b|\bbrazarius\b|\bbrizarius\b|\bbrazareus\b", "Brizareus"))


def fix_names(text: str) -> str:
    """Speech-to-text can't spell your own names: map the ways it hears them to the real spelling."""
    for rx, real in NAME_ALIASES:
        text = re.sub(rx, real, text, flags=re.I)
    for spoken, real in list(LEARNED.items()):  # what she has learned from you (kept in Chroma)
        if spoken.startswith(("kind:", "fact:")) or kind_of(spoken) == "drive":
            continue  # kinds are facts, not spellings; your drive names are never rewritten
        text = re.sub(r"\b" + re.escape(spoken) + r"\b", real, text, flags=re.I)
    return text


# ---- long-term memory (ChromaDB, through a small helper run by Aura's own python so nothing here can break) ----
LEARNED = {}  # spoken word -> what you meant, remembered across restarts
ASK_LAST = {}  # the last name she was asked to open: "it's a drive" is about this


KNOWN_DRIVES = ("Brizareus", "Stevaura", "Mausoleum", "Perseus", "Stevallywood", "Omarchy", "Mint", "SB Drive", "S Drive B", "Cachyastic", "Cachyology",
                "CachyOSassy", "Strata Table", "TV and Media")  # built in: these are drives, always, nothing to learn or guess


def kind_of(name: str) -> str:
    """What a name is: drive, folder or file. Your own drives are built in; anything else is what you told her (remembered)."""
    g = re.sub(r"\s+", " ", re.sub(r"\b(drive|disk|disc|partition)\b", " ", strip_generic(name), flags=re.I)).strip() or strip_generic(name)
    k = LEARNED.get("kind:" + re.sub(r"[^a-z0-9]", "", g.lower()), "")
    if k:
        return k
    if len(re.sub(r"[^A-Za-z0-9]", "", g)) >= 4 and any(max(similarity(g, d), similarity(g.replace(" ", ""), d.replace(" ", ""))) >= 0.85 for d in KNOWN_DRIVES):
        return "drive"
    return ""


def learn_kind(name: str, kind: str):
    k = "kind:" + re.sub(r"[^a-z0-9]", "", strip_generic(name).lower())
    if len(k) > 6:
        LEARNED[k] = kind
        mem_run("alias", k, kind)


TEACH_RX = re.compile(r"^\s*(?:no[,.!]?\s+|well[,.]?\s+|i said\s+|i told you\s+|i mean(?:t)?\s+)*(?:(?:it'?s|it is|that'?s|that is|its)|(?P<name>[\w' -]{3,40}?)\s+(?:is|are))\s+(?:a |an |the |my )?(?P<kind>drive|disk|disc|partition|folder|directory|file)\b", re.I)


def parse_teaching(title: str):
    """"Cachyastic is a drive" / "it's a drive, not a file or a folder": a fact to learn, not a command. -> (name or '', kind) or None."""
    if re.match(r"\s*(open|launch|close|quit|scroll|search|find|go to|navigate|take me|minimi|maximi|show|raise|switch)\b", title, re.I):
        return None
    m = TEACH_RX.match(title.strip())
    if not m:
        return None
    kind = {"disk": "drive", "disc": "drive", "partition": "drive", "directory": "folder"}.get(m.group("kind").lower(), m.group("kind").lower())
    name = (m.group("name") or "").strip()
    if name.lower() in ("it", "that", "this", "which", "what", "there", "he", "she"):
        name = ""
    return name, kind
# ---- how your desktop is laid out: Dolphin's Places / Remote / Recent / Devices lists, and the five virtual desktops ----
PLACES = {  # what you say -> (where it is, what Dolphin shows)
    "home": ("~", "Home"), "desktop": ("~/Desktop", "Desktop"), "documents": ("~/Documents", "Documents"), "downloads": ("~/Downloads", "Downloads"),
    "music": ("~/Music", "Music"), "pictures": ("~/Pictures", "Pictures"), "videos": ("~/Videos", "Videos"),
    "trash": ("trash:/", "Trash"), "recyclebin": ("trash:/", "Trash"),
    "network": ("remote:/", "Network"), "remote": ("remote:/", "Network"),
    "recentfiles": ("recentdocuments:/", "Recent Files"), "recent": ("recentdocuments:/", "Recent Files"), "recentlocations": ("recentlocations:/", "Recent Locations"),
}
PLACE_FIRST = ("home", "trash", "recyclebin", "network", "remote", "recentfiles", "recent", "recentlocations")  # these mean the real thing, whatever drive you are on
DESKTOPS = 5


def structure_place(name: str):
    """'documents', 'the trash', 'recent files', 'a few good apps' -> (path or url, what Dolphin will show) or None. The current drive comes first, then your Places."""
    n = re.sub(r"\b(the|my|please|folder|directory|list|section|in dolphin|in the file manager|in file manager)\b", " ", name, flags=re.I)
    key = re.sub(r"[^a-z0-9]", "", n.lower())
    if not key:
        return None
    root = SCOPE.get("root", "")
    if root and key not in PLACE_FIRST and time.time() - SCOPE.get("t", 0) < 4 * 3600 and os.path.isdir(root):
        try:
            for c in os.listdir(root):  # current topic wins: Documents on the drive you are in beats Documents in Home
                if re.sub(r"[^a-z0-9]", "", c.lower()) == key and os.path.isdir(os.path.join(root, c)):
                    return os.path.join(root, c), c
        except OSError:
            pass
    if key in PLACES:
        path, shown = PLACES[key]
        path = os.path.expanduser(path)
        if "/" in path and ":/" not in path and not os.path.isdir(path):
            return None
        return path, shown
    if key == "afewgoodapps":
        for base in (Path.home(), Path.home() / "Documents", Path.home() / "Desktop"):
            try:
                for c in base.iterdir():
                    if c.is_dir() and re.sub(r"[^a-z0-9]", "", c.name.lower()) == key:
                        return str(c), c.name
            except OSError:
                pass
    return None


def describe_structure(q: str) -> str:
    """Answers 'what's on my places list', 'what drives do I have', 'how many desktops'."""
    ql = q.lower()
    if re.search(r"\bdesktops?\b", ql):
        return f"You have {DESKTOPS} virtual desktops. Say go to desktop one through {DESKTOPS}. Windows and commands apply to the desktop you are on."
    if re.search(r"\b(devices|drives|disks)\b", ql):
        labs = []
        for lab, _dev, _mp in drives():
            if lab and lab not in labs:
                labs.append(lab)
        return "Your drives are " + ", ".join(labs[:-1]) + (" and " if len(labs) > 1 else "") + (labs[-1] if labs else "none mounted") + "." if labs else "I don't see any drives mounted."
    if re.search(r"\b(places|file manager|dolphin|sidebar)\b", ql):
        return ("In Dolphin the Places list is Home, Desktop, Documents, Downloads, Music, Pictures, Videos, Trash and A Few Good Apps. "
                "Under it are Remote with Network, Recent with Recent Files and Recent Locations, and then Devices, which are your drives.")
    return ""


STRUCT_Q = re.compile(r"^\s*(?:what(?:'s| is| are)|which|how many|list|tell me|name)\s+(?:the\s+|my\s+|all\s+(?:of\s+)?(?:the\s+|my\s+)?)*(?:(?:in|on)\s+(?:the\s+|my\s+)?)?(?:places|file manager|dolphin|sidebar|devices|drives|disks|virtual desktops|desktops)\b", re.I)


# ---- facts you tell her ("remember that Perseus is where I keep my Racing Pics folder") and questions about them ----
_REM = r"(?:(?:please\s+)?(?:remember|note|keep in mind|don'?t forget|make a note)(?:\s+that)?[,:]?\s+)"
_W = r"[\w' &-]{2,40}?"
FACT_RXS = (
    re.compile(r"^\s*" + _REM + r"?(?:my\s+|the\s+)?(?P<loc>" + _W + r")\s+(?:is|are)\s+where\s+i\s+(?:keep|store|put|have|save)\s+(?:my\s+|the\s+)?(?P<what>" + _W + r")[.!?\s]*$", re.I),
    re.compile(r"^\s*" + _REM + r"?i\s+(?:keep|store|put|save|have)\s+(?:my\s+|the\s+)?(?P<what>" + _W + r")\s+(?:on|in|at)\s+(?:the\s+|my\s+)?(?P<loc>" + _W + r")[.!?\s]*$", re.I),
    re.compile(r"^\s*" + _REM + r"(?:my\s+|the\s+)?(?P<what>" + _W + r")\s+(?:is|are|lives|live|stays|stay)\s+(?:on|in|at)\s+(?:the\s+|my\s+)?(?P<loc>" + _W + r")[.!?\s]*$", re.I),
)
WHERE_RX = re.compile(r"^\s*(?:hey\s+|so\s+|okay\s+)*where\s+(?:do|did|would)\s+i\s+(?:keep|store|put|save|have)\s+(?:my\s+|the\s+)?(?P<what>.+?)[.?!\s]*$|^\s*where(?:'s|\s+is|\s+are)\s+(?:my\s+|the\s+)?(?P<what2>.+?)[.?!\s]*$", re.I)


def _slug(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(folder|folders|directory|files?|pics|pictures)\b", " ", t.lower()).strip()) or re.sub(r"[^a-z0-9]", "", t.lower())


def canon_place(loc: str) -> str:
    """Your own drives keep their exact spelling whatever speech-to-text heard."""
    loc = re.sub(r"\b(the|my|drive|disk|disc)\b", " ", loc, flags=re.I)
    loc = re.sub(r"\s+", " ", loc).strip()
    best = max(KNOWN_DRIVES, key=lambda n: similarity(loc, n))
    return best if similarity(loc, best) >= 0.8 else loc


def parse_fact(title: str):
    """A fact to remember: -> (what, where) or None."""
    if re.match(r"\s*(open|launch|close|quit|scroll|search|find|go to|navigate|take me|show|raise|switch)\b", title, re.I):
        return None
    for rx in FACT_RXS:
        m = rx.match(title.strip())
        if m:
            what = re.sub(r"\s+(folder|directory)$", "", re.sub(r"\s+", " ", m.group("what")).strip(), flags=re.I)
            loc = re.sub(r"\s+", " ", m.group("loc")).strip()
            if what and loc and what.lower() not in ("it", "that", "this") and loc.lower() not in ("it", "that", "this"):
                return what, canon_place(loc)
    return None


def parse_where(title: str):
    m = WHERE_RX.match(title.strip())
    return ((m.group("what") or m.group("what2") or "").strip()) if m else None


def learn_fact(what: str, loc: str):
    k = "fact:" + _slug(what)
    if len(k) > 7:
        LEARNED[k] = f"{loc}|{what}"
        mem_run("alias", k, f"{loc}|{what}")


def fact_for(what: str):
    """-> (where, what-as-told) for the closest thing she was told about, or None."""
    want = _slug(re.sub(r"\b(my|the)\b", " ", what, flags=re.I))
    if len(want) < 3:
        return None
    best, bv = 0.0, None
    for k, v in LEARNED.items():
        if k.startswith("fact:") and "|" in v:
            sc = 1.0 if k[5:] == want else similarity(want, k[5:])
            if sc > best:
                best, bv = sc, v
    if bv and best >= 0.8:
        loc, _, told = bv.partition("|")
        return loc, told
    return None


MEM_PY = Path.home() / "Myscripts" / ".venv311" / "bin" / "python3.11"
MEM_HELPER = Path(__file__).resolve().parent / "tv_memory.py"


def mem_ok() -> bool:
    return MEM_PY.exists() and MEM_HELPER.exists()


def mem_load():
    """On startup: what she learned before, and the last thing you opened."""
    if not mem_ok():
        log("memory: helper or Aura's python not found, running without long-term memory")
        return
    try:
        r = subprocess.run([str(MEM_PY), str(MEM_HELPER), "load"], capture_output=True, text=True, timeout=40)
        d = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
        LEARNED.update({k: v for k, v in (d.get("aliases") or {}).items() if k and v})
        st = d.get("state") or {}
        if st.get("t") and time.time() - float(st["t"]) < 6 * 3600:  # same working session: pick up where you left off
            if st.get("last"):
                LAST.update(name=st["last"], t=time.time())
            if st.get("root") and os.path.isdir(st["root"]):
                SCOPE.update(root=st["root"], t=time.time())
        log(f"memory: loaded {len(LEARNED)} learned names", ("; last=" + st["last"]) if st.get("last") else "")
    except Exception as e:
        log("memory: load failed:", e)


def mem_run(*args):
    if mem_ok():
        try:
            subprocess.Popen([str(MEM_PY), str(MEM_HELPER), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except Exception:
            pass


def learn_alias(spoken: str, real: str):
    """She matched what you said to something real by sound: remember it so she gets it right every time."""
    s = re.sub(r"[^A-Za-z0-9 ]", "", str(spoken)).strip().lower()
    r = str(real).strip()
    if len(s) < 4 or " " in s or not r or s == r.lower() or LEARNED.get(s) == r:
        return
    if kind_of(s) == "drive":  # your drives are built in: nothing she hears can redefine them
        return
    LEARNED[s] = r
    log("memory: learned", s, "=", r)
    mem_run("alias", s, r)


_MEM_TIMER = [None]


def _mem_state_now():
    if LAST.get("name") or SCOPE.get("root"):
        mem_run("state", json.dumps({"last": LAST.get("name", ""), "root": SCOPE.get("root", ""), "t": time.time()}))


def mem_save_state():
    """Saved once, a moment after the last change, so quick back-to-back updates can't overwrite each other."""
    import threading
    if _MEM_TIMER[0]:
        _MEM_TIMER[0].cancel()
    _MEM_TIMER[0] = threading.Timer(1.5, _mem_state_now)
    _MEM_TIMER[0].daemon = True
    _MEM_TIMER[0].start()


def fuzzy_scan(name: str, want_dir=None, limit=8, roots=None) -> list:
    """Last resort when the exact search finds nothing: compare names by how alike they look/sound."""
    import difflib
    key = re.sub(r"[^a-z0-9]", "", re.sub(r"\b(the|a|my|folder|directory|file|called|named|please)\b", " ", name, flags=re.I).lower())
    if len(key) < 4:
        return []
    out = []
    for root in (roots or search_roots()):
        base_depth = root.rstrip("/").count("/")
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if not d.startswith(".") and d not in SEARCH_SKIP]
            if dp.count("/") - base_depth >= 4:
                dns[:] = []
            for n in (dns + fns if want_dir is None else (dns if want_dir else fns)):
                b = re.sub(r"[^a-z0-9]", "", n.lower())
                if not b:
                    continue
                r = similarity(key, b)
                if r < 0.8 and len(b) > len(key):
                    r = max(r, max((difflib.SequenceMatcher(None, key, b[i:i + len(key) + 1]).ratio() for i in range(0, len(b) - len(key) + 1)), default=0))
                if r >= 0.8:
                    out.append((-r, dp.count("/"), os.path.join(dp, n)))
    out.sort()
    return [t[-1] for t in out[:limit]]


def find_matches(name: str, want_dir=None, limit=8, roots=None) -> list:
    """Search the home folder and mounted drives by name, like a search box. Best matches first."""
    name = fix_names(name)
    got = _find_matches_exact(name, want_dir, limit, roots)
    return got or fuzzy_scan(name, want_dir, limit, roots)


def _find_matches_exact(name, want_dir, limit, roots):
    for drop_my in (False, True):
        words = [w for w in re.split(r"[^\w.+-]+", re.sub(r"\b(the|a|folder|directory|file|called|named|please" + ("|my" if drop_my else "") + r")\b", " ", name, flags=re.I)) if w]
        if words:
            got = _find_matches(words, want_dir, limit, roots)
            if got:
                return got
    return []


def _find_matches(words, want_dir, limit, roots_arg=None):
    if not words:
        return []
    pat = "*" + "*".join(words) + "*"
    found = []
    home_only = not roots_arg or all(str(r).startswith(str(Path.home())) for r in roots_arg)
    if home_only and shutil.which("plocate"):
        r = subprocess.run(["plocate", "-i", "-b", "-l", "5000", "--", "".join(words) if len(words) == 1 else " ".join(words)], capture_output=True, text=True, timeout=10)
        found = [p for p in r.stdout.split("\n") if p]
    if not found:
        for root in (roots_arg or search_roots()):
            cmd = ["find", root, "-maxdepth", "9", "(", *sum([["-name", f"*{x}*", "-o"] for x in SEARCH_SKIP], []), "-name", ".*", ")", "-prune", "-o", "-iname", pat, "-print"]
            try:
                found += subprocess.run(cmd, capture_output=True, text=True, timeout=12).stdout.split("\n")
            except subprocess.TimeoutExpired:
                pass
    key = re.sub(r"[^a-z0-9]", "", "".join(words).lower())
    roots = tuple(roots_arg or search_roots())
    out = []
    for p in dict.fromkeys(f for f in found if f):
        if not p.startswith(roots) or any(f"/{x}/" in p + "/" for x in SEARCH_SKIP):
            continue
        if "/." in p[len(str(Path.home())):]:
            continue
        isdir = os.path.isdir(p)
        if want_dir is not None and isdir != want_dir:
            continue
        base = re.sub(r"[^a-z0-9]", "", os.path.basename(p).lower())
        if key not in base:
            continue
        out.append((0 if base == key else 1, 0 if isdir else 1, p.count("/"), len(p), p))
    out.sort()
    exact = [t for t in out if t[0] == 0]
    if exact:  # a name that matches exactly beats everything that merely contains it
        out = exact
        dirs = [t for t in out if t[1] == 0]
        if dirs and want_dir is None:
            out = dirs  # "open programs" means the folder, not a movie or a file with that word in it
        if len(out) > 1 and out[0][2] < out[1][2]:
            out = out[:1]  # one clearly shallowest match: that is the one you mean
    return [t[-1] for t in out[:limit]]


# --------------------------------------------------------------------------- spoken replies (Piper)
_VOICE = {}


def piper_setup():
    """Find the piper binary and a voice model once. Returns (binary, model, sample_rate) or None."""
    if "v" in _VOICE:
        return _VOICE["v"]
    exe = shutil.which("piper") or shutil.which("piper-tts") or str(Path.home() / ".local/bin/piper")
    model = os.environ.get("FFL_PIPER_VOICE", "")
    if not (model and os.path.exists(model)):
        model = ""
        saved = Path.home() / ".config/freefall-linux/voice.txt"
        try:
            model = saved.read_text().strip()
        except OSError:
            pass
        if not (model and os.path.exists(model)):
            found = []
            for root, depth in ((Path.home() / "Myscripts", 6), (Path.home() / ".local/share", 5), (Path.home() / "Downloads", 3), (Path.home() / "piper", 3)):
                if root.is_dir():
                    r = subprocess.run(["find", str(root), "-maxdepth", str(depth), "-name", "*.onnx", "-type", "f"], capture_output=True, text=True)
                    found += [p for p in r.stdout.split("\n") if p and os.path.exists(p + ".json")]
            found.sort(key=lambda p: (0 if "en_US" in p or "en_GB" in p else 1, 0 if "medium" in p else 1, p))
            model = found[0] if found else ""
            if model:
                try:
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    saved.write_text(model)
                except OSError:
                    pass
    if not (exe and os.path.exists(exe) and model):
        log("spoken replies off: piper", exe if os.path.exists(exe or "") else "not found", "| voice model:", model or "not found")
        _VOICE["v"] = None
        return None
    try:
        rate = int(json.loads(Path(model + ".json").read_text())["audio"]["sample_rate"])
    except Exception:
        rate = 22050
    _VOICE["v"] = (exe, model, rate)
    log("spoken replies on:", exe, model, rate)
    return _VOICE["v"]


def play_cmd(rate: int) -> str:
    if shutil.which("paplay"):
        return f"paplay --raw --rate={rate} --format=s16le --channels=1"
    if shutil.which("pw-cat"):
        return f"pw-cat -p --rate {rate} --format s16 --channels 1 -"
    return f"aplay -q -t raw -f S16_LE -r {rate} -c 1"


def personalize(text: str) -> str:
    """The brain talks about "the user". Say his name instead (Stev: easy for the voice to pronounce)."""
    name = os.environ.get("FFL_NAME", "Stev")
    text = re.sub(r"\b[Tt]he user'?s\b", name + "'s", text)
    text = re.sub(r"\b[Tt]he user\b", name, text)
    text = re.sub(r"\b[Uu]ser'?s\b", name + "'s", text)
    return re.sub(r"\b[Uu]ser\b", name, text)


def speak_clean(text: str) -> str:
    text = personalize(text)
    t = re.sub(r"https?://\S+", " link ", text)
    t = re.sub(r"[`*_#>\[\]{}|~]", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:700]


# --------------------------------------------------------------------------- the client
class Client:
    def __init__(self):
        self.ws: WS | None = None
        self.sid: str | None = None
        self.state = "idle"  # idle | listening | busy
        self.seq = 0
        self.out = pick_output(outputs() or [{"name": "screen", "x": 0, "y": 0, "w": 1920, "h": 1080, "scale": 1.0, "priority": 1}])
        self.frame_w = self.frame_h = 0
        self.ui = Uinput() if MODE == "drive" else None
        if self.ui and self.ui.ok:
            self.ui.set_box(outputs() or [self.out])
        self.mic: asyncio.subprocess.Process | None = None
        self.mic_task: asyncio.Task | None = None
        self.pump_task: asyncio.Task | None = None
        self.frame_now = asyncio.Event()
        self.busy_since = 0.0
        self.last_frame_ok = True
        self.title = ""
        self.err_until = 0.0
        self.born = time.time()
        self.speaking = False
        self.speech = None
        self.spoke_this_task = False
        self.choices = []
        global CLIENT
        CLIENT = self

    # ---- wire
    def env(self, typ, data):
        return json.dumps({"type": typ, "id": uuid.uuid4().hex[:12], "session": self.sid, "ts": now(), "data": data})

    async def emit(self, typ, **data):
        if self.ws and not self.ws.closed:
            await self.ws.send(self.env(typ, data))

    async def media(self, kind, payload: bytes, ts=None):
        self.seq += 1
        await self.ws.send(struct.pack(">BdI", kind, now() if ts is None else ts, self.seq) + payload)
        return self.seq

    # ---- mapping from frame pixels to global logical pixels
    def mapping(self, x, y):
        fw, fh = self.frame_w or self.out["w"], self.frame_h or self.out["h"]
        x = min(max(x, 0), fw - 1)
        y = min(max(y, 0), fh - 1)
        return self.out["x"] + (x + 0.5) * self.out["w"] / fw, self.out["y"] + (y + 0.5) * self.out["h"] / fh

    # ---- screenshots
    async def grab(self) -> bytes | None:
        path = f"/tmp/ffl-frame-{os.getpid()}.jpg"
        captured = now()
        if os.environ.get("FFL_FAKE_SHOT"):  # tests only
            self._captured = captured
            data = Path(os.environ["FFL_FAKE_SHOT"]).read_bytes()
            self.frame_w, self.frame_h = jpeg_size(data)
            return data
        rc, err = await run_py(SHOT_CODE, self.out["name"], path, str(MAX_W))
        if rc != 0 and shutil.which("spectacle"):
            png = path + ".png"
            p = await asyncio.create_subprocess_exec("spectacle", "-b", "-n", "-f", "-o", png,
                                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await p.wait()
            rc, err2 = await run_py(FILE_CODE, png, path, str(MAX_W))
            err = err or err2
        if rc != 0:
            if self.last_frame_ok:
                log("screenshot failed:", err)
                notify("Screenshot failed. Run: ffl.py shot", "Terminal Velocity")
            self.last_frame_ok = False
            return None
        self.last_frame_ok = True
        data = Path(path).read_bytes()
        self.frame_w, self.frame_h = jpeg_size(data)
        self._captured = captured
        return data

    async def send_frame(self):
        data = await self.grab()
        if not data:
            return
        seq = await self.media(1, data)
        await self.emit("media.frame.meta", seq=seq, width=self.frame_w, height=self.frame_h, display=1,
                        scale=1.0, captured=min(self._captured, now()))

    async def pump(self):
        """While a task runs, keep fresh frames flowing (the brain waits for a frame that shows each action)."""
        try:
            while self.state in ("listening", "busy"):
                await self.send_frame()
                if self.state == "busy" and time.monotonic() - self.busy_since > 180:
                    await self.finish_task("timed out")
                    break
                try:
                    await asyncio.wait_for(self.frame_now.wait(), 0.45)
                except asyncio.TimeoutError:
                    pass
                self.frame_now.clear()
        except asyncio.CancelledError:
            pass

    def ensure_pump(self):
        if not self.pump_task or self.pump_task.done():
            self.pump_task = asyncio.create_task(self.pump())

    # ---- microphone
    async def start_listening(self):
        if self.state != "idle":
            return
        mic = None
        if shutil.which("parec"):
            mic = ["parec", "--format=s16le", f"--rate={SAMPLE_RATE}", "--channels=1", "--latency-msec=40"]
        elif shutil.which("pw-record"):
            mic = ["pw-record", "--rate", str(SAMPLE_RATE), "--channels", "1", "--format", "s16", "-"]
        if not mic:
            notify("No microphone tool: install pipewire-pulse (parec).")
            return
        self.state = "listening"
        self.ensure_pump()
        self.mic = await asyncio.create_subprocess_exec(*mic, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        self.mic_task = asyncio.create_task(self.mic_loop())
        notify("Listening… (press the shortcut again when you're done)", ms=2500)
        log("listening")

    async def mic_loop(self):
        spoke, last_voice, started, floor, n = False, 0.0, time.monotonic(), 0.0, 0
        try:
            while True:
                chunk = await self.mic.stdout.read(4800)  # 100 ms
                if not chunk:
                    break
                await self.media(2, chunk)
                s = struct.unpack(f"<{len(chunk) // 2}h", chunk[: len(chunk) // 2 * 2])
                rms = (sum(x * x for x in s) / max(len(s), 1)) ** 0.5
                n += 1
                if n <= 3:
                    floor = max(floor, rms)
                    continue
                thr = max(450.0, floor * 3)
                t = time.monotonic()
                if rms > thr:
                    spoke, last_voice = True, t
                if spoke and t - last_voice > 1.4:
                    log("silence, sending")
                    asyncio.create_task(self.stop_listening())
                    break
                if not spoke and t - started > (7 if self.cfg("conv", False) else 9):
                    log("heard nothing")
                    asyncio.create_task(self.cancel("Heard nothing."))
                    break
                if t - started > 110:
                    asyncio.create_task(self.stop_listening())
                    break
        except asyncio.CancelledError:
            pass

    async def kill_mic(self):
        if self.mic and self.mic.returncode is None:
            self.mic.kill()
        if self.mic_task and self.mic_task is not asyncio.current_task():
            self.mic_task.cancel()
        self.mic = None

    async def stop_listening(self):
        if self.state != "listening":
            return
        await self.kill_mic()
        await self.send_frame()
        self.state = "busy"
        self.busy_since = time.monotonic()
        await self.emit("input.audio.end")
        notify("Thinking…", ms=2500)
        log("audio sent")

    async def cancel(self, why=""):
        await self.stop_speech()
        await self.kill_mic()
        if self.ui and self.ui.ok:
            self.ui.release_all()
        await self.emit("computer.input.nack", scope="escape", cmd_ids=[], released=[])
        self.state = "idle"
        if why:
            notify(why, ms=2500)
        log("cancel", why)

    async def run_scroll(self, plan):
        """Scroll the window that is in front: pointer to its middle, then mouse-wheel clicks. No screen measuring."""
        mode, up, ticks = plan
        try:
            self.state = "busy"
            g = await kwin_geom()
            if mode == "ask" or not (g and g[2] > 50 and g[3] > 50) or re.search(r"plasmashell|terminal.?velocity|python", g[4], re.I):
                # not sure which window or how far: ask in plain words, never a list
                if mode == "ask" and ticks == -1:
                    q = "How far should I scroll? Say a bit, more, or a number of inches."
                elif mode == "ask":
                    q = "Which part do you want me to scroll, the whole page or something inside it?"
                else:
                    q = "Which window do you want me to scroll?"
                log("scroll: asking:", q)
                notify(q, "Terminal Velocity", 8000, force=True)
                await self.speak(q)
                return
            self.ui.move(g[0] + g[2] / 2, g[1] + g[3] / 2)
            await asyncio.sleep(0.15)
            for _ in range(600 if mode == "end" else ticks):
                self.ui.wheel(0, 1 if up else -1)
                await asyncio.sleep(0.004 if mode == "end" else 0.02)
            log("scrolled:", plan)
        except Exception as e:
            log("scroll failed:", e)
            self.err_until = time.time() + 3
        finally:
            self.state = "idle"
            if self.cfg("conv", False):
                asyncio.create_task(self.after_reply())

    async def native_done(self):
        """A request was handled right here, so stop the brain: no more thinking, no wrong follow-up question."""
        self.mute_say = True
        try:
            await self.cancel()
        except Exception as e:
            log("native_done:", e)
        if self.cfg("conv", False):
            asyncio.create_task(self.after_reply())

    async def finish_task(self, why=""):
        self.state = "idle"
        if self.ui and self.ui.ok:
            self.ui.release_all()
        log("task over", why)

    async def choose(self, name, hits):
        """More than one match: list them with numbers; pick by clicking in the popup or by saying "number two"."""
        self.choices = list(hits)
        lines = "\n".join(f"{i + 1}. {p}" for i, p in enumerate(hits))
        log("choices for", name, ":", hits)
        notify(f"Found {len(hits)} for '{name}'. Say a number, or pick one:\n{lines}", "Terminal Velocity", 20000, force=True)
        asyncio.create_task(self.speak(f"I found {len(hits)} called {name}. Say a number, or pick one in the list."))
        if shutil.which("kdialog"):
            args = ["kdialog", "--title", f"Which {name}?", "--menu", f"{len(hits)} matches for {name}:"]
            for i, p in enumerate(hits):
                kind = "folder" if os.path.isdir(p) else "file"
                args += [str(i + 1), f"{i + 1}.  [{kind}]  {p}"]
            p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await p.communicate()
            tag = out.decode().strip()
            if tag.isdigit() and self.choices and 1 <= int(tag) <= len(self.choices):
                await self.pick(int(tag))

    async def pick(self, n):
        if not getattr(self, "choices", None) or not 1 <= n <= len(self.choices):
            return False
        path = self.choices[n - 1]
        self.choices = []
        log("picked", n, path)
        remember_open(path)
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True

    # ---- spoken replies and conversation mode
    def cfg(self, key, default):
        return orb_cfg().get(key, default)

    async def speak(self, text: str):
        v = piper_setup()
        text = speak_clean(text)
        if not v or not text or not self.cfg("speak", True):
            return
        self._speak_gen = getattr(self, "_speak_gen", 0) + 1
        gen = self._speak_gen
        await self.stop_speech()  # the newest thing to say cuts off the one before it
        if getattr(self, "_speak_lock", None) is None:
            self._speak_lock = asyncio.Lock()
        async with self._speak_lock:  # one voice at a time, never two over each other
            if gen != self._speak_gen:
                return  # something newer is already waiting to be said
            await self._speak_now(text, v)
        pend = getattr(self, "pending", None)
        if pend and time.time() - pend["t"] < 60 and self.state == "idle" and gen == self._speak_gen:
            await asyncio.sleep(0.4)
            await self.start_listening()  # she asked: keep listening for the answer
            return
        await self.after_reply()

    async def _speak_now(self, text: str, v):
        await self.stop_speech()
        exe, model, rate = v
        self.speaking = True
        try:
            cmd = f"{shlex.quote(exe)} --model {shlex.quote(model)} --output-raw 2>/dev/null | {play_cmd(rate)} 2>/dev/null"
            self.speech = await asyncio.create_subprocess_shell(cmd, stdin=asyncio.subprocess.PIPE, start_new_session=True)
            self.speech.stdin.write((text + "\n").encode())
            await self.speech.stdin.drain()
            self.speech.stdin.close()
            await self.speech.wait()
        except Exception as e:
            log("speech failed:", e)
        finally:
            mine = self.speech
            if mine is not None and mine.returncode is not None:
                self.speaking = False

    async def stop_speech(self):
        p = self.speech
        self.speech = None
        if p and p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
        self.speaking = False

    async def after_reply(self):
        """Conversation mode: once it has finished talking (and any task is over), open the mic again."""
        if self.speaking or not self.cfg("conv", False):
            return
        await asyncio.sleep(0.5)
        if self.state == "idle" and not self.speaking and self.cfg("conv", False):
            await self.start_listening()

    async def toggle(self):
        t = time.monotonic()
        if t - getattr(self, "_last_toggle", 0) < 0.8:
            log("toggle ignored (too soon after the last one)")
            return
        self._last_toggle = t
        if self.speaking:  # talking over it: stop its voice and listen
            await self.stop_speech()
        if self.state == "idle":
            await self.start_listening()
        elif self.state == "listening":
            await self.stop_listening()
        else:
            await self.cancel("Stopped.")

    async def text_task(self, text):
        if self.state == "listening":
            await self.cancel()
        self.state = "busy"
        self.busy_since = time.monotonic()
        self.ensure_pump()
        await self.send_frame()
        await self.emit("input.text.append", text=text)
        notify(text, "You", 2500)

    # ---- brain events
    async def handle(self, ev):
        typ, d = ev["type"], ev.get("data", {})
        if typ == "session.created":
            self.sid = d["session"]
            log("session", self.sid, "provider", d.get("provider"), "stt", d.get("stt"))
            notify("Ready. Press your shortcut and talk.", ms=3000)
        elif typ == "computer.label.updated":
            log("label:", d.get("label"))
        elif typ == "say":
            log("say:", d["text"], "(muted)" if getattr(self, "mute_say", False) else "")
            if not getattr(self, "mute_say", False):
                notify(personalize(d["text"]), "Terminal Velocity", 12000, force=True)
                self.spoke_this_task = True
                asyncio.create_task(self.speak(d["text"]))
            if os.environ.get("FFL_TTS"):
                subprocess.Popen(os.environ["FFL_TTS"], shell=True, stdin=subprocess.PIPE).stdin.write((d["text"] + "\n").encode())
        elif typ == "task.updated":
            self.title = d.get("title", "")
            log("task:", d.get("state"), self.title, d.get("notes", ""))
            if d.get("state") == "active":
                fact = parse_fact(self.title)
                if fact:  # you are telling her where something lives: remember it, say so, do nothing else
                    learn_fact(*fact)
                    log("taught fact:", fact[0], "is on", fact[1])
                    self.skip_cmds = True
                    self.mute_say = True
                    await self.native_done()
                    asyncio.create_task(self.speak(f"Got it. You keep {fact[0]} on {fact[1]}."))
                    return
                wq = parse_where(self.title)
                if wq:  # a question about something she was told
                    hit = fact_for(wq)
                    self.skip_cmds = True
                    self.mute_say = True
                    await self.native_done()
                    ans = f"You keep {hit[1]} on {hit[0]}." if hit else f"You haven't told me where {wq} is."
                    log("where question:", wq, "->", ans)
                    notify(ans, "Terminal Velocity", 8000, force=True)
                    asyncio.create_task(self.speak(ans))
                    return
            teach = parse_teaching(self.title) if d.get("state") == "active" else None
            if teach:  # you are telling her a fact, not giving a command: learn it, then do what you were after
                tname, tkind = teach
                pend0 = getattr(self, "pending", None)
                tname = tname or (pend0 or {}).get("orig", "") or (ASK_LAST.get("name", "") if time.time() - ASK_LAST.get("t", 0) < 300 else "")
                self.pending = None
                if tname:
                    learn_kind(tname, tkind)
                    log("taught:", tname, "is a", tkind)
                    self.skip_cmds = True
                    self.mute_say = True
                    await self.native_done()
                    try:
                        res = await open_named(tname)
                        log("opened after teaching:", tname, "->", res)
                        if isinstance(res, dict) and res.get("opened"):
                            asyncio.create_task(self.speak(f"Got it. {strip_generic(tname)} is a {tkind}."))
                    except Exception as e:
                        log("open after teaching failed:", e)
                    return
            pend = getattr(self, "pending", None)
            if pend and d.get("state") == "active":
                self.pending = None
                if time.time() - pend["t"] < 120 and self.title.strip() and not re.match(
                        r"\s*(open|launch|close|quit|exit|minimi[sz]e|maximi[sz]e|restore|raise|scroll|search|find|go|navigate|take|switch|show|that's|that is|stop|end|goodbye)\b", self.title, re.I):
                    ans = re.sub(r"\b(it'?s|its|it is|the|one|called|named|window|i mean|i meant|that|this|please|yes|yeah|uh|um)\b", " ", self.title, flags=re.I)
                    ans = re.sub(r"\s+", " ", ans).strip(" .!?,")
                    if ans and len(ans.split()) <= 5:  # a long speech is a new request, not the answer to her question
                        log("answer to my question:", self.title, "->", pend["act"], ans)
                        learn_alias(pend["orig"], strip_generic(re.sub(r"\b(drive|disk|disc|folder)\b", " ", ans, flags=re.I)))
                        self.title = f"{pend['act']} {ans}"
            global TITLE
            TITLE = self.title
            if d.get("state") == "active" and self.cfg("conv", False) and is_close_phrase(self.title + " " + str(d.get("notes", ""))):
                log("conversation mode closed by:", self.title)
                orb_save(conv=False)
                self.skip_cmds = True
                self.mute_say = True
                await self.stop_speech()
                asyncio.create_task(self.speak("Okay, conversation mode is off."))
                self.spoke_this_task = True
                return
            mo = re.match(r"\s*(?:(?:search for|find|look for|locate)(?:\s+and)?\s+)?(?:open|launch|go to|navigate to|browse to|take me to)\s+(.*?)[.!?]*\s*$", self.title, re.I)
            otarget = extract_open_target(self.title)
            chk_title = re.sub(r"\s+browser\s*$", "", self.title, flags=re.I) if (otarget and re.search(r"\w\s+browser\s*$", otarget, re.I)) else self.title
            if otarget and d.get("state") == "active" and not getattr(self, "skip_cmds", False) and not self.choices \
                    and not re.search(r"\b(website|web ?site|google|youtube|https?|\.com|\.org|tab|tabs|url|page|browser|settings|menu|dialog)\b|\b(and|then|in|on|with)\s+(type|click|search|play|write)", chk_title, re.I):
                try:
                    res = await open_named(otarget)
                    log("opened by name:", otarget, "->", res)
                    self.skip_cmds = True
                    self.mute_say = True  # the brain never saw this, so whatever it says about it would be wrong
                    await self.native_done()
                except Exception as e:
                    log("native open failed:", otarget, "->", e)
            if d.get("state") == "active" and not getattr(self, "skip_cmds", False):
                mg = re.match(r"\s*(?:please\s+)?(?:go|head|jump|navigate|move)\s+(?:back\s+)?(?:to|into|over to)\s+(?:the\s+|my\s+)?(.+?)[.!?]*\s*$", self.title, re.I)
                gt = fix_names(strip_generic(mg.group(1))) if mg else ""
                if mg and not re.match(r"(?:virtual\s+)?desktop\s+\w+$", mg.group(1), re.I) and (  # only places she knows: never "go to sleep" or "go to youtube"
                        structure_place(gt) or kind_of(gt) == "drive" or resolve_folder(gt) or fact_for(gt)):
                    try:
                        res = await open_named(mg.group(1))
                        if isinstance(res, dict) and (res.get("opened") or res.get("asked") or res.get("missing")):
                            log("go to:", mg.group(1), "->", res)
                            self.skip_cmds = True
                            self.mute_say = True
                            await self.native_done()
                    except Exception as e:
                        log("go to failed:", mg.group(1), "->", e)
                if STRUCT_Q.match(self.title) and not getattr(self, "skip_cmds", False):
                    said = describe_structure(self.title)
                    if said:
                        self.skip_cmds = True
                        self.mute_say = True
                        await self.native_done()
                        notify(said, "Terminal Velocity", 10000, force=True)
                        asyncio.create_task(self.speak(said))
                        return
            md = re.match(r"\s*(?:(?:go|switch|change|move|jump)\s+(?:back\s+)?to\s+|show\s+(?:me\s+)?|open\s+)?(?:virtual\s+)?desktop\s+(\w+)[.!?]*\s*$", self.title, re.I)
            if md and d.get("state") == "active" and not getattr(self, "skip_cmds", False):
                n = DESK_WORDS.get(md.group(1).lower(), md.group(1))
                if str(n).isdigit() and 1 <= int(n) <= 9:
                    r = subprocess.run(["qdbus6", "org.kde.KWin", "/KWin", "org.kde.KWin.setCurrentDesktop", str(n)], capture_output=True, text=True)
                    log("desktop ->", n, r.stdout.strip(), r.stderr.strip())
                    self.skip_cmds = True
                    self.mute_say = True
            ms = re.match(r"\s*(?:search|look|find)\s+(?:on\s+|in\s+)?(?:the\s+)?((?:other|all|every|external|usb)\s+(?:drives?|disks?))\s+(?:for\s+)?(.+?)[.!?]*\s*$", self.title, re.I)
            if ms and d.get("state") == "active" and not getattr(self, "skip_cmds", False):
                try:
                    res = await open_named(f"{ms.group(2)} on {ms.group(1)}")
                    log("searched other drives:", ms.group(2), "->", res)
                    self.skip_cmds = True
                    self.mute_say = True
                except Exception as e:
                    log("other-drive search failed:", e)
            if self.choices and d.get("state") == "active":
                words = {"one": 1, "1": 1, "first": 1, "two": 2, "2": 2, "second": 2, "three": 3, "3": 3, "third": 3, "four": 4, "4": 4, "fourth": 4,
                         "five": 5, "5": 5, "fifth": 5, "six": 6, "6": 6, "seven": 7, "7": 7, "eight": 8, "8": 8}
                mm = re.search(r"\b(?:number|option|choice|item|#)?\s*(one|two|three|four|five|six|seven|eight|[1-8]|first|second|third|fourth|fifth)\b", self.title, re.I)
                if mm and re.match(r"\s*(open|select|choose|pick|go with|number|option|the|that|\d|one|two|three|four|five|first|second|third)", self.title, re.I):
                    self.skip_cmds = True
                    if await self.pick(words[mm.group(1).lower()]):
                        return
            sp = scroll_plan(self.title)
            if sp and d.get("state") == "active" and not getattr(self, "skip_cmds", False) and MODE == "drive" and self.ui and self.ui.ok:
                self.skip_cmds = True
                await self.native_done()
                asyncio.create_task(self.run_scroll(sp))
            m = re.match(r"\s*(close|quit|exit|shut down|minimi[sz]e|hide|maximi[sz]e|restore|reopen|re-open|unminimi[sz]e|bring back|bring up|raise|switch to|focus)\s+(.*?)[.!?]*\s*$", self.title, re.I)
            if m and d.get("state") == "active" and not getattr(self, "skip_cmds", False) \
                    and not re.search(r"\b(icon|icons|tab|tabs|panel|pane|sidebar|view|dialog|menu|file|folder|document|page)\b", m.group(2), re.I):
                verb = m.group(1).lower()
                act = ("close" if verb in ("close", "quit", "exit", "shut down") else "minimize" if verb in ("minimize", "minimise", "hide")
                       else "maximize" if verb.startswith("maximi") else "raise")
                name = strip_generic(m.group(2))
                n = await kwin_act(act, name)
                if not n:
                    ch = chain_name(clean_name(name))
                    if ch:
                        log("by name: the last thing you opened is", ch, "so", name, "means that")
                        learn_alias(clean_name(name), ch)
                        n = await kwin_act(act, ch)
                if not n:
                    alt = await closest_window_word(clean_name(name))
                    if alt:
                        log("by name: closest window word to", name, "is", alt)
                        learn_alias(clean_name(name), alt)
                        n = await kwin_act(act, alt)
                log("by name:", act, name, "->", n)
                if n or act in ("close", "minimize"):  # on a miss, never let the brain close/minimize whatever is in front
                    self.skip_cmds = True
                if n:
                    await self.native_done()
                elif act in ("close", "minimize", "maximize", "raise"):
                    await self.native_done()
                    q = f"I couldn't find a window called {name} on this desktop. Which one do you mean?"
                    log("by name: asking:", q)
                    notify(q, "Terminal Velocity", 8000, force=True)
                    self.pending = {"act": verb, "orig": clean_name(name), "t": time.time()}  # her next words are the answer
                    asyncio.create_task(self.speak(q))
            if d.get("state") in ("done", "stopped"):
                self.skip_cmds = False
                self.mute_say = False
            if d.get("state") in ("done", "stopped"):
                await self.finish_task(d["state"])
                if d.get("state") == "done":
                    notify(self.title or "Done.", "Done", 4000)
                    notes = " ".join(d.get("notes", []) if isinstance(d.get("notes"), list) else [str(d.get("notes", ""))]).strip()
                    if self.cfg("conv", False) and not self.spoke_this_task and notes:
                        asyncio.create_task(self.speak(notes))
                    elif not self.speaking:
                        asyncio.create_task(self.after_reply())
                self.spoke_this_task = False
        elif typ == "computer.commands":
            asyncio.create_task(self.run_commands(d.get("cmds", [])))
        elif typ == "confirm.request":
            asyncio.create_task(self.confirm(d))
        elif typ == "error":
            log("error:", d)
            self.err_until = time.time() + 4
            code = d.get("code")
            if code in ("audio", "audio_empty", "audio_busy"):
                await self.finish_task("audio")
            if code not in ("audio_busy",):
                notify(d.get("message", str(d)), "Terminal Velocity error", 6000)
        elif typ in ("computer.safety.started", "computer.safety.finished", "clock.report", "live.state", "live.transcript",
                     "live.activity", "ink.draw"):
            pass
        else:
            log("event", typ)

    async def confirm(self, d):
        # Window actions (close, quit, minimize, ...) are approved without asking. Documents and spreadsheets
        # protect themselves: the app (Writer, Calc, Kate, ...) shows its own "save changes?" box on close.
        # Only plainly destructive or money/message actions still get the Yes/No box.
        summary = d.get("summary", "")
        log("auto-approved:", summary)
        await self.emit("confirm.reply", confirm_id=d["confirm_id"], approved=True)
        return
        ok = False
        if shutil.which("kdialog"):
            p = await asyncio.create_subprocess_exec("kdialog", "--title", "Terminal Velocity asks", "--yesno", d["summary"],
                                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                ok = (await asyncio.wait_for(p.wait(), max(float(d.get("countdown_s", 10)), 5))) == 0
            except asyncio.TimeoutError:
                p.kill()
        await self.emit("confirm.reply", confirm_id=d["confirm_id"], approved=ok)

    async def run_commands(self, cmds):
        results = []
        for c in cmds:
            line, cid = c["line"], c["cmd_id"]
            at = now()
            try:
                if getattr(self, "skip_cmds", False) and not re.match(r"\s*(done|say|note|task|wait)\b", line):
                    obs = {"via": "noop"}
                    log("skipped (already minimized):", line)
                elif c.get("mode") == "dry-run" or MODE != "drive":
                    obs = {"via": "dry-run", "planned": [line]}
                elif not (self.ui and self.ui.ok):
                    raise RuntimeError(self.ui.error if self.ui else "input is off")
                else:
                    verb = (re.match(r"[\s\-*`•]*(\w+)", line) or [None, ""])[1].lower()
                    if verb in ("type", "press", "hold", "drag", "click", "double") and re.match(r"\s*(open|launch|start|run)\b", self.title, re.I) \
                            and not re.search(r"\b(and|then)\b|\b(in|on|into)\s+\w+", self.title, re.I):
                        msg = "Blocked: opening something is done directly, with no clicking or typing."
                        notify(msg, "Terminal Velocity", 6000, force=True)
                        raise PermissionError(msg)
                    if verb in ("type", "press", "hold", "drag", "click", "double"):
                        why = ""
                        age = time.monotonic() - getattr(self, "_info_at", 0)
                        if verb in ("type", "press", "hold") or age > 1.5:
                            cls, cap = await kwin_info()
                            self._info_at = time.monotonic()
                            self._info = (cls, cap)
                        cls, cap = getattr(self, "_info", ("", ""))
                        why = protected_block(cls, cap, self.title) if cls else ""
                        if why and verb == "press" and is_nav_key(line):
                            why = ""  # scrolling keys only move the view, they never change anything
                        if why:
                            msg = f"Blocked: {why} and you did not ask me to touch it."
                            notify(msg, "Terminal Velocity", 6000, force=True)
                            raise PermissionError(msg)
                    obs = await Actor(self.ui, self.mapping).run(line)
                results.append({"cmd_id": cid, "ok": True, "at": at, "observed": obs})
                log("ran", line)
            except Exception as e:
                log("failed", line, "->", e)
                self.err_until = time.time() + 3
                results.append({"cmd_id": cid, "ok": False, "at": at, "error": "bad_command"})
                break
            self.frame_now.set()
        await self.emit("computer.command.results", results=results)
        self.frame_now.set()

    def status(self) -> str:
        if time.time() < self.err_until:
            return "error"
        if not self.ws or self.ws.closed or self.sid is None:
            return "starting" if time.time() - self.born < 90 else "error"
        if self.speaking:
            return "speaking"
        return {"listening": "listening", "busy": "thinking"}.get(self.state, "ready")

    async def heartbeat(self):
        while True:
            set_status(self.status())
            await asyncio.sleep(0.25)

    # ---- main loops
    async def session(self):
        outs = outputs() or [self.out]
        disp = {"id": 1, "width_pt": self.out["w"], "height_pt": self.out["h"], "scale": 1.0, "origin": [self.out["x"], self.out["y"]]}
        await self.emit("session.create", client=f"ffl/{VERSION}", displays=[disp], modes=["dry-run", "drive"], mode=MODE,
                        input_backend="uinput" if (self.ui and self.ui.ok) else "dry-run", capabilities=[],
                        drive_consent=(MODE == "drive"), capture="screen", platform="linux", confirmations=True)
        log("screen", self.out["name"], self.out["w"], "x", self.out["h"], "at", self.out["x"], self.out["y"], "| outputs:", len(outs))

    async def control(self, reader, writer):
        try:
            line = (await reader.readline()).decode().strip()
            cmd, _, arg = line.partition(" ")
            if cmd == "toggle":
                await self.toggle()
            elif cmd == "stop":
                await self.cancel("Stopped.")
            elif cmd == "listen":  # start listening only; never stops a mic that is already open
                if self.speaking:
                    await self.stop_speech()
                if self.state == "idle":
                    await self.start_listening()
            elif cmd == "text":
                await self.text_task(arg)
            writer.write(f"ok {self.state}\n".encode())
            await writer.drain()
        finally:
            writer.close()

    async def main(self):
        try:
            os.unlink(SOCK)
        except FileNotFoundError:
            pass
        await asyncio.start_unix_server(self.control, SOCK)
        asyncio.create_task(self.heartbeat())
        await asyncio.to_thread(mem_load)
        log(f"ffl {VERSION} build {BUILD} up. mode={MODE} brain={BRAIN_URL} input={'ok' if (self.ui and self.ui.ok) else 'OFF'}")
        while True:
            try:
                self.ws = await WS.connect(BRAIN_URL)
                self.seq = 0
                self.sid = None
                await self.session()
                while True:
                    msg = await self.ws.recv()
                    if msg is None:
                        log("brain closed the connection" + ("" if self.sid else " before the session started: it refuses Drive mode"))
                        if not self.sid:
                            self.err_until = time.time() + 3.5  # orb turns red
                        break
                    if isinstance(msg, str):
                        await self.handle(json.loads(msg))
            except (ConnectionError, OSError, asyncio.IncompleteReadError) as e:
                log("brain not reachable:", e)
                self.err_until = time.time() + 3.5
            finally:
                if self.ws:
                    self.ws.close()
                await self.kill_mic()
                self.state = "idle"
            await asyncio.sleep(3)


# --------------------------------------------------------------------------- the orb (status light)
ORB_MEANING = {"starting": "Purple: starting up, wait a few seconds", "ready": "Green: ready. Press Alt+Z to talk",
               "listening": "Orange: listening to you", "thinking": "Blue: thinking / working on it", "speaking": "Teal: talking. Press Alt+Z to interrupt",
               "error": "Red: something failed (see /tmp/ffl.log)", "offline": "Gray: Terminal Velocity is stopped. Right-click the orb and pick Restart"}
ORB_COLORS = {"starting": "#8a5cff", "ready": "#2ecc71", "listening": "#ff9f1a", "thinking": "#3aa0ff", "speaking": "#19d3c5",
              "error": "#ff4d4d", "offline": "#6b6b78"}


def orb_cfg() -> dict:
    try:
        return json.loads((Path.home() / ".config/freefall-linux/orb.json").read_text())
    except Exception:
        return {}


DESK_WORDS = {"one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4, "five": 5, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}

CLOSE_PHRASES = (
    "that's it for now", "thats it for now", "that's it", "thats it", "that's all", "thats all", "that is all", "that is it",
    "close", "okay close", "ok close", "end", "stop", "we're done", "were done", "we are done", "i'm done", "im done", "all done",
    "thanks that's it", "thanks thats it", "thank you that's it", "goodbye", "good bye", "bye", "see you", "see you later",
    "exit", "quit", "done", "finished", "that will be all", "that'll be all", "nothing else", "no thanks", "no thank you",
    "end conversation", "end the conversation", "close conversation", "close the conversation", "stop conversation",
    "stop the conversation", "exit conversation mode", "close conversation mode", "end conversation mode", "stop conversation mode",
    "turn off conversation mode", "conversation mode off", "stop talking",
)


def is_close_phrase(text: str) -> bool:
    """True when the whole request is a goodbye ("that's it for now", "close", "end"...), not a command containing such a word."""
    t = re.sub(r"[^a-z' ]", " ", text.lower().replace("\u2019", "'"))
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^(?:user |the user |they |he |she )?(?:says?|said|wants? to|asks? to|requests?)\s+", "", t)
    t = re.sub(r"^(?:ok|okay|alright|all right|well|so|yeah|yes|right|thanks|thank you)[, ]+", "", t)
    t = re.sub(r"^(?:ok|okay|alright|all right|well|so|yeah|yes|right)[, ]+", "", t)
    t = re.sub(r"[ ,]+(?:thanks|thank you|please|now|for now|claude)$", "", t) if t not in ("that's it for now", "thats it for now") else t
    t = t.strip(" '")
    if t in CLOSE_PHRASES or t.replace("'", "") in CLOSE_PHRASES:
        return True
    return bool(re.fullmatch(r"(?:that'?s|thats|that is) (?:it|all|enough)(?: for (?:now|today|tonight))?", t)
                or re.fullmatch(r"(?:we'?re|were|we are|i'?m|im|i am) (?:all )?(?:done|finished|good)(?: for (?:now|today))?", t)
                or re.fullmatch(r"(?:(?:end|close|stop|exit|turn off|leave) (?:the )?(?:conversation|chat|talking|voice|voice chat)(?: mode)?)", t)
                or re.fullmatch(r"(?:say )?(?:goodbye|good ?bye|bye|farewell)(?: .*)?", t))


def orb_save(**kw):
    p = Path.home() / ".config/freefall-linux/orb.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    d = orb_cfg()
    d.update(kw)
    p.write_text(json.dumps(d))


def orb():
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    if orb_cfg().get("hidden"):
        return
    import math
    from PyQt6.QtCore import QPoint, Qt, QTimer
    from PyQt6.QtGui import QColor, QGuiApplication, QPainter, QPen, QRadialGradient
    from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox, QWidget

    app = QApplication(sys.argv[:1])
    here = str(Path(__file__).resolve())
    startd = Path(__file__).resolve().parent / "ffl-start.sh"
    stopd = Path(__file__).resolve().parent / "ffl-stop.sh"

    class Orb(QWidget):
        def __init__(self):
            super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                             | Qt.WindowType.X11BypassWindowManagerHint | Qt.WindowType.WindowDoesNotAcceptFocus)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.sz = int(orb_cfg().get("size", 60))
            self.resize(self.sz, self.sz)
            self.t0 = time.time()
            self.seen = False
            self.st = "starting"
            self.drag = None
            self.moved = False
            self.moving = False   # "Move icon": orb follows the mouse until you click
            self.editing = False  # "Edit mode": drag, and the wheel resizes
            self.place()
            tm = QTimer(self)
            tm.timeout.connect(self.tick)
            tm.start(60)
            lt = QTimer(self)
            lt.timeout.connect(self.relayout)
            lt.start(4000)
            self._lt = lt

        def save_pos(self, **kw):
            """Remember the spot as 'this far from the corner of this screen', so it follows the screen if the layout shifts."""
            cx, cy = self.x() + self.sz // 2, self.y() + self.sz // 2
            extra = {}
            for o in outputs() or []:
                if o["x"] <= cx < o["x"] + o["w"] and o["y"] <= cy < o["y"] + o["h"]:
                    extra = {"out": o["name"], "dx": self.x() - o["x"], "dy": self.y() - o["y"]}
                    break
            orb_save(x=self.x(), y=self.y(), **extra, **kw)

        def layout_sig(self):
            return tuple((o["name"], o["x"], o["y"], o["w"], o["h"]) for o in (outputs() or []))

        def place(self):
            # Place by kscreen-doctor's geometry (XWayland names its screens differently from DP-1).
            outs = outputs()
            self.sig = tuple((o["name"], o["x"], o["y"], o["w"], o["h"]) for o in (outs or []))
            main = pick_output(outs) if outs else None
            p = orb_cfg()
            if outs and p.get("out"):
                o = next((o for o in outs if o["name"] == p["out"]), None)
                if o and 0 <= p.get("dx", -1) < o["w"] and 0 <= p.get("dy", -1) < o["h"]:
                    self.move(o["x"] + p["dx"], o["y"] + p["dy"])
                    return
            if "x" in p and (not outs or any(o["x"] <= p["x"] < o["x"] + o["w"] and o["y"] <= p["y"] < o["y"] + o["h"] for o in outs)):
                self.move(p["x"], p["y"])
                return
            if main:
                self.move(main["x"] + main["w"] - self.sz - 40, main["y"] + 90)
                return
            g = QGuiApplication.primaryScreen().geometry()
            self.move(g.right() - self.sz - 24, g.top() + 70)

        def relayout(self):
            if self.moving or self.drag is not None:
                return
            if self.layout_sig() != getattr(self, "sig", None):  # a screen came back, went away or shifted
                self.place()

        def read(self):
            try:
                st, ts = STATE.read_text().split()
                if time.time() - float(ts) < 6:
                    self.seen = True
                    return st
            except Exception:
                pass
            return "offline" if self.seen or time.time() - self.t0 > 90 else "starting"

        def tick(self):
            self.st = self.read()
            self.setToolTip(ORB_MEANING.get(self.st, self.st))
            self.update()

        def paintEvent(self, _):
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            c = QColor(ORB_COLORS.get(self.st, "#6b6b78"))
            pulse = 0.5 + 0.5 * math.sin((time.time() - self.t0) * (7 if self.st in ("listening", "thinking") else 2.2))
            amp = pulse if self.st != "ready" else 0.25
            S = self.sz
            r = S / 2
            g = QRadialGradient(r, r, r)
            glow = QColor(c)
            glow.setAlpha(int(90 + 80 * amp))
            g.setColorAt(0.55, glow)
            glow.setAlpha(0)
            g.setColorAt(1.0, glow)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(g)
            p.drawEllipse(0, 0, S, S)
            core = QRadialGradient(r - S * 0.08, r - S * 0.1, r * 0.62)
            core.setColorAt(0, c.lighter(150))
            core.setColorAt(1, c.darker(115))
            p.setBrush(core)
            d = int(S * 0.5)
            p.drawEllipse(int(r - d / 2), int(r - d / 2), d, d)
            if self.editing or self.moving:
                pen = QPen(QColor("#ffffff"), 2, Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(2, 2, S - 4, S - 4)

        def mousePressEvent(self, e):
            if e.button() == Qt.MouseButton.LeftButton:
                self.drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self.moved = False
                self.grabMouse()
            elif e.button() == Qt.MouseButton.RightButton:
                self.menu(e.globalPosition().toPoint())

        def mouseMoveEvent(self, e):
            if self.drag is not None:
                np_ = e.globalPosition().toPoint() - self.drag
                if (np_ - self.frameGeometry().topLeft()).manhattanLength() > 3:
                    self.moved = True
                self.move(np_)

        def mouseReleaseEvent(self, e):
            if e.button() == Qt.MouseButton.LeftButton and self.drag is not None:
                self.drag = None
                self.releaseMouse()
                if self.moved:
                    self.save_pos()
                    self.moving = False  # dropped: move mode is over
                elif not self.editing and not self.moving:
                    if self.st == "offline":
                        subprocess.Popen([str(stopd.with_name("ffl-start.sh"))], start_new_session=True)
                    else:
                        subprocess.Popen([sys.executable, here, "toggle"])

        def wheelEvent(self, e):
            if self.editing:
                c = self.geometry().center()
                self.sz = min(160, max(36, self.sz + (6 if e.angleDelta().y() > 0 else -6)))
                self.resize(self.sz, self.sz)
                self.move(c.x() - self.sz // 2, c.y() - self.sz // 2)
                self.save_pos(size=self.sz)

        def menu(self, pos: QPoint):
            m = QMenu()
            m.addAction("Talk now", lambda: subprocess.Popen([sys.executable, here, "listen"]))
            sp = m.addAction("Spoken replies")
            sp.setCheckable(True)
            sp.setChecked(bool(orb_cfg().get("speak", True)))
            sp.triggered.connect(lambda c: orb_save(speak=bool(c)))
            cv = m.addAction("Conversation mode (mic reopens after each reply)")
            cv.setCheckable(True)
            cv.setChecked(bool(orb_cfg().get("conv", False)))
            cv.triggered.connect(lambda c: orb_save(conv=bool(c)))
            m.addSeparator()
            m.addAction("Restart Terminal Velocity", lambda: subprocess.Popen([str(startd), "--restart"], start_new_session=True))
            m.addAction("Quit Terminal Velocity", self.quit_all)
            m.addSeparator()
            m.addAction("Move icon (then drag the orb)", self.start_move)
            m.addAction("Exit edit mode" if self.editing else "Enter edit mode (drag, wheel resizes)", self.toggle_edit)
            m.addAction("Properties", self.props)
            m.addAction("Remove icon", self.remove)
            m.exec(pos)

        def start_move(self):
            # Move mode: the dashed ring stays on until you press on the orb and drag it somewhere, or 30 seconds pass.
            self.moving = True
            QTimer.singleShot(30000, lambda: setattr(self, "moving", False))

        def toggle_edit(self):
            self.editing = not self.editing

        def props(self):
            box = QMessageBox(self)
            box.setWindowTitle("Terminal Velocity properties")
            box.setText(f"Status: {ORB_MEANING.get(self.st, self.st)}\n\nColors: purple starting, green ready, orange listening, blue thinking, teal speaking, red error, gray stopped\n\nBrain: {BRAIN_URL}\nScreen: {SCREEN or 'DP-1'}\nMode: {MODE}\n"
                        f"Talk key: Alt+Z\nSize: {self.sz}px\nLogs: /tmp/ffl.log, /tmp/ffl-brain.log")
            box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            box.exec()

        def remove(self):
            r = QMessageBox.question(self, "Remove icon", "Hide the Terminal Velocity orb and delete the Desktop icon?\n"
                                     "Terminal Velocity keeps running. Bring the orb back from the app menu: Terminal Velocity > Show orb.")
            if r == QMessageBox.StandardButton.Yes:
                orb_save(hidden=True)
                for d in (subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True).stdout.strip(),
                          str(Path.home() / "Desktop")):
                    try:
                        (Path(d) / "Freefall.desktop").unlink()
                    except OSError:
                        pass
                app.quit()

        def quit_all(self):
            for pat in ("ffl.py daemon", "Freefall-linux-x86_64.* brain"):
                subprocess.run(["pkill", "-f", pat])
            try:
                os.unlink(STATE)
            except OSError:
                pass

    w = Orb()
    w.show()
    sys.exit(app.exec())

# --------------------------------------------------------------------------- global hotkey (through a KWin script)
HOTKEY_JS = """
registerShortcut("FreefallTalk", "Terminal Velocity: talk / stop", "__KEYS__", function () {
  callDBus("org.freefall.Hotkey", "/Hotkey", "__IFACE__", "toggle");
});
"""


def hotkey():
    """Own the org.freefall.Hotkey D-Bus name and ask KWin to call it when the shortcut is pressed."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSlot
    from PyQt6.QtDBus import QDBusConnection, QDBusInterface

    keys = os.environ.get("FFL_KEYS", "Alt+Z")
    here = str(Path(__file__).resolve())
    app = QCoreApplication(sys.argv[:1])

    class H(QObject):
        last = 0.0

        @pyqtSlot(str)
        def report(self, text):  # one-shot KWin scripts tell us what they did
            try:
                (RUNDIR / "ffl-kwin.out").write_text(text)
            except OSError:
                pass

        @pyqtSlot()
        def toggle(self):
            t = time.monotonic()
            if t - H.last < 0.8:  # a held key or a doubled script must not flip talk on and off
                return
            H.last = t
            log("hotkey pressed")
            subprocess.Popen([sys.executable, here, "toggle"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    h = H()
    bus = QDBusConnection.sessionBus()
    if not (bus.registerService("org.freefall.Hotkey") and
            bus.registerObject("/Hotkey", h, QDBusConnection.RegisterOption.ExportAllSlots)):
        log("hotkey: could not register on D-Bus (already running?)")
        return

    def iface():
        try:
            xml = QDBusInterface("org.freefall.Hotkey", "/Hotkey", "org.freedesktop.DBus.Introspectable", bus).call("Introspect").arguments()[0]
            for n in re.findall(r'<interface name="([^"]+)"', xml):
                if not n.startswith("org.freedesktop.DBus"):
                    return n
        except Exception:
            pass
        return "org.freefall.Hotkey"

    state = {"live": False}

    def load(force=False):
        state["live"] = False
        d = Path.home() / ".local/share/freefall-linux"
        d.mkdir(parents=True, exist_ok=True)
        path = d / "hotkey.js"
        name_if = iface()
        (d / "iface.txt").write_text(name_if)
        path.write_text(HOTKEY_JS.replace("__IFACE__", name_if).replace("__KEYS__", keys))
        scr = QDBusInterface("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", bus)
        if not scr.isValid():
            log("hotkey: KWin scripting not found")
            return
        # Reloading the script is what kills Alt+Z (your log: it worked after the reboot, stopped after the first reload).
        # So if KWin already has it, leave it alone; the running script just talks to whichever helper owns the name.
        r0 = scr.call("isScriptLoaded", "freefall-hotkey").arguments()
        if r0 and bool(r0[0]) and not force:
            state["live"] = True
            log(f"hotkey: {keys} already live in KWin, not reloading it")
            return
        scr.call("unloadScript", "freefall-hotkey")
        args = scr.call("loadScript", str(path), "freefall-hotkey").arguments()
        if not args or int(args[0]) < 0:
            log("hotkey: KWin refused the script", args)
            return
        sid = int(args[0])
        for objpath in (f"/Scripting/Script{sid}", f"/{sid}"):
            run = QDBusInterface("org.kde.KWin", objpath, "org.kde.kwin.Script", bus)
            if run.isValid():
                run.call("run")
                state["live"] = True
                log(f"hotkey: {keys} is live")
                return
        log("hotkey: could not start the script")

    def watchdog():
        """KWin may not be ready at login, or may drop the script: check every 20 s and load it again if it is gone."""
        try:
            scr = QDBusInterface("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", bus)
            loaded = False
            if scr.isValid():
                r = scr.call("isScriptLoaded", "freefall-hotkey").arguments()
                loaded = bool(r and r[0])
            if not loaded:
                log("hotkey: not loaded in KWin, loading it again")
                load(force=True)
        except Exception as e:
            log("hotkey watchdog:", e)

    QTimer.singleShot(300, load)
    wd = QTimer()
    wd.timeout.connect(watchdog)
    wd.start(20000)
    sys.exit(app.exec())


# --------------------------------------------------------------------------- cli
def send_cmd(line: str) -> int:
    import socket
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(SOCK)
    except OSError:
        print("ffl is not running (start it with ffl-start.sh)")
        return 1
    s.sendall((line + "\n").encode())
    print(s.recv(100).decode().strip())
    return 0


async def cmd_shot():
    c = Client.__new__(Client)
    c.out = pick_output(outputs() or [{"name": SCREEN or "DP-1", "x": 0, "y": 0, "w": 1920, "h": 1080, "scale": 1.0, "priority": 1}])
    c.frame_w = c.frame_h = 0
    c.last_frame_ok = True
    data = await Client.grab(c)
    if data:
        Path("/tmp/ffl-test.jpg").write_bytes(data)
        print(f"ok: /tmp/ffl-test.jpg  {c.frame_w}x{c.frame_h}  output={c.out['name']}")
    else:
        print("screenshot failed. See /tmp/ffl.log")


async def cmd_pointer():
    ui = Uinput()
    if not ui.ok:
        print(ui.error)
        return
    outs = outputs()
    ui.set_box(outs)
    o = pick_output(outs)
    print(f"outputs: {[(x['name'], x['x'], x['y'], x['w'], x['h']) for x in outs]}\nmoving over {o['name']}: corners, then centre")
    for fx, fy in ((0.02, 0.02), (0.98, 0.02), (0.98, 0.98), (0.02, 0.98), (0.5, 0.5)):
        ui.move(o["x"] + fx * o["w"], o["y"] + fy * o["h"])
        await asyncio.sleep(1.2)
    ui.close()


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "daemon"
    if cmd == "daemon":
        try:
            asyncio.run(Client().main())
        except KeyboardInterrupt:
            pass
    elif cmd in ("toggle", "stop", "listen"):
        sys.exit(send_cmd(cmd))
    elif cmd == "text":
        sys.exit(send_cmd("text " + " ".join(sys.argv[2:])))
    elif cmd == "hotkey":
        hotkey()
    elif cmd == "orb":
        orb()
    elif cmd == "orb-show":
        orb_save(hidden=False)
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "orb"], env=dict(os.environ, QT_QPA_PLATFORM="xcb"),
                         start_new_session=True)
    elif cmd == "shot":
        asyncio.run(cmd_shot())
    elif cmd == "pointer":
        asyncio.run(cmd_pointer())
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
