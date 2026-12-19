"""macOS-only helpers (ctypes, no extra dependencies):

- post keystrokes to the frontmost app with Quartz CGEvents (needs Accessibility permission),
- look up the frontmost app's bundle id,
- spawn the daemon as its own "responsible process", so the Accessibility grant belongs to
  Python.app no matter whether a Claude hook, a terminal or the desktop app started it.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import sys
import time
from ctypes import (POINTER, byref, c_bool, c_char_p, c_int, c_long, c_uint8, c_uint16, c_uint32, c_uint64,
                    c_ulong, c_void_p)
from typing import List, Optional, Tuple

IS_MAC = sys.platform == "darwin"
log = logging.getLogger("padpilot")

SHIFT, CTRL, ALT, CMD = 0x20000, 0x40000, 0x80000, 0x100000

# Virtual key codes (Carbon kVK_*): positions on the keyboard, named by what they type on the US
# layout. See layout_key_event for other layouts.
_VK = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
    "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31,
    "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
}
_NAMED = {
    "enter": 36, "return": 36, "tab": 48, "space": 49, "backspace": 51, "esc": 53, "escape": 53,
    "delete": 117, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
}
_MODS = {"shift": SHIFT, "ctrl": CTRL, "alt": ALT, "cmd": CMD}


def key_event(name: str) -> Tuple[int, int]:
    """Key name (same names as keys.encode_key, plus cmd+x) -> (virtual keycode, modifier flags)."""
    parts = name.strip().lower().split("+")
    base, flags = parts[-1], 0
    if name.strip() == "+":
        base, parts = "+", ["+"]
    for m in parts[:-1]:
        if m not in _MODS:
            raise KeyError(name)
        flags |= _MODS[m]
    if base in _NAMED:
        return _NAMED[base], flags
    if base in _VK:
        return _VK[base], flags
    raise KeyError(name)


# ---------------------------------------------------------------- Quartz
class _Quartz:
    def __init__(self):
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        cg.CGEventCreateKeyboardEvent.restype = c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, c_uint16, c_bool]
        cg.CGEventSetFlags.argtypes = [c_void_p, c_uint64]
        cg.CGEventKeyboardSetUnicodeString.argtypes = [c_void_p, c_ulong, POINTER(c_uint16)]
        cg.CGEventPost.argtypes = [c_uint32, c_void_p]
        cg.CGEventPostToPid.argtypes = [c_int, c_void_p]
        cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, c_uint32]
        cf.CFRelease.argtypes = [c_void_p]
        ax.AXIsProcessTrusted.restype = c_bool
        ax.AXIsProcessTrustedWithOptions.restype = c_bool
        ax.AXIsProcessTrustedWithOptions.argtypes = [c_void_p]
        cf.CFDictionaryCreate.restype = c_void_p
        cf.CFDictionaryCreate.argtypes = [c_void_p, POINTER(c_void_p), POINTER(c_void_p), ctypes.c_long,
                                          c_void_p, c_void_p]
        self.cg, self.cf, self.ax = cg, cf, ax

    def trusted(self, prompt: bool = False) -> bool:
        if not prompt:
            return bool(self.ax.AXIsProcessTrusted())
        # Posting events is gated by Accessibility; this shows the system prompt that adds us
        # to Privacy & Security > Accessibility.
        key = c_void_p.in_dll(self.ax, "kAXTrustedCheckOptionPrompt")
        val = c_void_p.in_dll(self.cf, "kCFBooleanTrue")
        keys, vals = (c_void_p * 1)(key.value), (c_void_p * 1)(val.value)
        kcb = ctypes.addressof(ctypes.c_char.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
        vcb = ctypes.addressof(ctypes.c_char.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))
        d = self.cf.CFDictionaryCreate(None, keys, vals, 1, kcb, vcb)
        try:
            return bool(self.ax.AXIsProcessTrustedWithOptions(d))
        finally:
            self.cf.CFRelease(d)

    def _post(self, code: int, flags: int, down: bool, text: Optional[str] = None,
              pid: Optional[int] = None) -> None:
        ev = self.cg.CGEventCreateKeyboardEvent(None, code, down)
        if not ev:
            raise OSError("CGEventCreateKeyboardEvent failed")
        try:
            self.cg.CGEventSetFlags(ev, flags)
            if text is not None:
                units = text.encode("utf-16-le")
                buf = (c_uint16 * (len(units) // 2)).from_buffer_copy(units)
                self.cg.CGEventKeyboardSetUnicodeString(ev, len(buf), buf)
            if pid:
                # To that process alone: a key posted system-wide goes to whatever app is in
                # front when it arrives, which need not be the one that was in front a moment ago.
                self.cg.CGEventPostToPid(pid, ev)
            else:
                self.cg.CGEventPost(0, ev)  # kCGHIDEventTap
        finally:
            self.cf.CFRelease(ev)

    def key(self, name: str, pid: Optional[int] = None) -> None:
        code, flags = layout_key_event(name)
        self._post(code, flags, True, pid=pid)
        self._post(code, flags, False, pid=pid)

    def text(self, s: str, pid: Optional[int] = None, ok=None) -> bool:
        """Type `s`. A long text takes seconds: `ok` is asked every TEXT_CHECK chunks, and when
        it says no the rest is not typed and the result is False."""
        for n, chunk in enumerate(utf16_chunks(s)):
            if ok is not None and n and n % TEXT_CHECK == 0 and not ok():
                return False
            self._post(0, 0, True, chunk, pid)
            self._post(0, 0, False, chunk, pid)
            time.sleep(0.005)
        return True


TEXT_CHECK = 40  # chunks of typed text (about a quarter of a second) between two looks at what is in front


def utf16_chunks(s: str, limit: int = 16) -> List[str]:
    """Split text for keyboard events: one event carries at most ~20 UTF-16 units, and a character
    outside the BMP (most emoji) takes two, so count units, not characters."""
    out, cur, n = [], [], 0
    for ch in s:
        u = 2 if ord(ch) > 0xFFFF else 1
        if cur and n + u > limit:
            out.append("".join(cur))
            cur, n = [], 0
        cur.append(ch)
        n += u
    if cur:
        out.append("".join(cur))
    return out


# ---------------------------------------------------------------- keyboard layout
# A key press is posted by key code, and a key code is a position on the keyboard: which
# character it types depends on the keyboard layout. On a French layout the "a" position types
# q, so Cmd+A posted by position arrives as Cmd+Q. So a character key's position is looked up in
# the layout in use: with Cmd in the layout's own Cmd layer (a Russian or a "Dvorak - QWERTY ⌘"
# layout is Latin QWERTY there), otherwise in its plain layer. Enter, Esc, arrows and the like
# are the same key everywhere.
#
# The layout is read in a short-lived child process (`python -m padpilot.macos layout`): the
# system's text-input calls belong on a main thread, and in a long-lived process without a run
# loop they keep reporting the layout that was active when it started.
LAYOUT_TTL_S = 3.0
_layout: dict = {"at": -1e9, "maps": None}


def read_layout(source_id: Optional[str] = None) -> Optional[dict]:
    """The keyboard layout in use (or the installed one with this input source id) as
    {"id": ..., "plain": {character: key code}, "cmd": {character: key code}}; None if it cannot
    be read. Call it on a main thread."""
    carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cf.CFStringCreateWithCString.restype = c_void_p
    cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
    cf.CFStringGetCString.restype = c_bool
    cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
    cf.CFDictionaryCreate.restype = c_void_p
    cf.CFDictionaryCreate.argtypes = [c_void_p, POINTER(c_void_p), POINTER(c_void_p), c_long, c_void_p, c_void_p]
    cf.CFArrayGetCount.restype = c_long
    cf.CFArrayGetCount.argtypes = [c_void_p]
    cf.CFArrayGetValueAtIndex.restype = c_void_p
    cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
    cf.CFDataGetBytePtr.restype = c_void_p
    cf.CFDataGetBytePtr.argtypes = [c_void_p]
    carbon.TISCopyCurrentKeyboardLayoutInputSource.restype = c_void_p
    carbon.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.restype = c_void_p
    carbon.TISCreateInputSourceList.restype = c_void_p
    carbon.TISCreateInputSourceList.argtypes = [c_void_p, c_bool]
    carbon.TISGetInputSourceProperty.restype = c_void_p
    carbon.TISGetInputSourceProperty.argtypes = [c_void_p, c_void_p]
    carbon.LMGetKbdType.restype = c_uint8
    carbon.UCKeyTranslate.restype = ctypes.c_int32
    carbon.UCKeyTranslate.argtypes = [c_void_p, c_uint16, c_uint16, c_uint32, c_uint32, c_uint32,
                                      POINTER(c_uint32), c_ulong, POINTER(c_ulong), POINTER(c_uint16)]
    k_id = c_void_p.in_dll(carbon, "kTISPropertyInputSourceID").value
    k_data = c_void_p.in_dll(carbon, "kTISPropertyUnicodeKeyLayoutData").value

    def keys_of(src):
        data = carbon.TISGetInputSourceProperty(src, k_data) if src else None
        return cf.CFDataGetBytePtr(data) if data else None

    if source_id:
        keys, vals = (c_void_p * 1)(k_id), (c_void_p * 1)(
            cf.CFStringCreateWithCString(None, source_id.encode(), 0x08000100))
        kcb = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
        vcb = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))
        found = carbon.TISCreateInputSourceList(cf.CFDictionaryCreate(None, keys, vals, 1, kcb, vcb), True)
        src = cf.CFArrayGetValueAtIndex(found, 0) if found and cf.CFArrayGetCount(found) else None
    else:
        src = carbon.TISCopyCurrentKeyboardLayoutInputSource()
        if not keys_of(src):  # an input method without a layout of its own
            src = carbon.TISCopyCurrentASCIICapableKeyboardLayoutInputSource()
    ptr = keys_of(src)
    if not ptr:
        return None
    kbd = carbon.LMGetKbdType()

    def layer(mods: int) -> dict:
        out: dict = {}
        for code in sorted(set(_VK.values()) | {10}):  # the character keys; 10 is the extra ISO key
            dead, n, buf = c_uint32(0), c_ulong(0), (c_uint16 * 4)()
            # 0: key down; 1: no dead keys, so "^" comes out as itself.
            if carbon.UCKeyTranslate(ptr, code, 0, mods, kbd, 1, byref(dead), 4, byref(n), buf) == 0 \
                    and n.value == 1:
                out.setdefault(chr(buf[0]).lower(), code)
        return out

    name = ctypes.create_string_buffer(256)
    ref = carbon.TISGetInputSourceProperty(src, k_id)
    return {"id": name.value.decode() if ref and cf.CFStringGetCString(ref, name, 256, 0x08000100) else "",
            "plain": layer(0), "cmd": layer(1)}  # 1: the Cmd key held


def layout_maps() -> Optional[dict]:
    """read_layout() of the layout in use, asked for at most every LAYOUT_TTL_S; None when it
    cannot be read (then the US positions are used, as before)."""
    if not IS_MAC:
        return None
    now = time.monotonic()
    if now - _layout["at"] > LAYOUT_TTL_S:
        _layout["at"] = now
        try:
            env = dict(os.environ)
            env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) \
                + os.pathsep + env.get("PYTHONPATH", "")
            out = subprocess.run([sys.executable, "-m", "padpilot.macos", "layout"], capture_output=True,
                                 text=True, timeout=2, env=env).stdout
            maps = json.loads(out)
            if isinstance(maps, dict) and isinstance(maps.get("plain"), dict) and isinstance(maps.get("cmd"), dict):
                if (_layout["maps"] or {}).get("id") != maps.get("id"):
                    log.info("keyboard layout: %s", maps.get("id"))
                _layout["maps"] = maps
        except (OSError, subprocess.SubprocessError, ValueError):
            pass  # keep what was read last time
    return _layout["maps"]


def layout_key_event(name: str, maps: Optional[dict] = None) -> Tuple[int, int]:
    """key_event(), with a character key's code taken from the keyboard layout in use (or from
    `maps`, a read_layout() result)."""
    code, flags = key_event(name)
    base = "+" if name.strip() == "+" else name.strip().lower().split("+")[-1]
    if base in _NAMED or base not in _VK:
        return code, flags
    if maps is None:
        maps = layout_maps()
    if maps:
        code = int(maps["cmd" if flags & CMD else "plain"].get(base, code))
    return code, flags


_quartz: Optional[_Quartz] = None


def quartz() -> Optional[_Quartz]:
    """The shared Quartz/Accessibility bindings, loaded on first use; None off macOS or
    when the system frameworks cannot be loaded."""
    global _quartz
    if _quartz is None and IS_MAC:
        try:
            _quartz = _Quartz()
        except (OSError, AttributeError):
            _quartz = None
    return _quartz


def accessibility_trusted(prompt: bool = False) -> bool:
    """Has this process been granted Accessibility (needed to post key events)? With
    `prompt`, macOS also shows its dialog offering to add it. False off macOS."""
    q = quartz()
    return bool(q and q.trusted(prompt))


def post_items(items: List[dict], gap_ms: int = 90, bundle_id: Optional[str] = None, ok=None) -> bool:
    """Post wrapper-style items ({"key": name} / {"text": s}) as key presses: to the app
    `bundle_id` alone, or without one to whatever app is in front. `ok` is asked before every
    further item and now and then inside a long text; when it says no (the app is no longer in
    front) the rest is not sent and the result is False."""
    q = quartz()
    if q is None:
        return True
    pid = _app_pid(bundle_id) if bundle_id else None
    if bundle_id and pid is None:
        return False  # the app has quit
    for i, it in enumerate(items):
        if i:
            time.sleep(gap_ms / 1000.0)
            if ok is not None and not ok():
                return False
        if "text" in it:
            if not q.text(it["text"], pid, ok):
                return False
        else:
            q.key(it["key"], pid)
    return True


def keyboard_idle_s() -> Optional[float]:
    """Seconds since the keyboard, mouse or trackpad was last used; None if that cannot be told.
    The controller does not count (the daemon keeps it to itself), and neither do the keys the
    daemon posts: they go to one process and never enter the session's input, which is what is
    read here. (The "hardware" state looks like the one to read, but those posts reset it:
    measured.)"""
    q = quartz()
    if q is None:
        return None
    try:
        return float(q.cg.CGEventSourceSecondsSinceLastEventType(0, 0xFFFFFFFF))  # session state, any input
    except (OSError, AttributeError, ValueError):
        return None


def frontmost_bundle_id() -> Optional[str]:
    """Bundle id of the frontmost app. lsappinfo asks the window server each time, unlike
    NSWorkspace, which goes stale in a process without a run loop."""
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=1).stdout.strip()
        if not asn:
            return None
        out = subprocess.run(["lsappinfo", "info", "-only", "bundleid", asn],
                             capture_output=True, text=True, timeout=1).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    # "CFBundleIdentifier"="com.anthropic.claudefordesktop"
    if "=" not in out:
        return None
    return out.split("=", 1)[1].strip().strip('"') or None


# ---------------------------------------------------------------- message box focus
# Key presses go to whatever has keyboard focus in the app. After a click on the sidebar or a
# button, typed text is lost and Enter presses that button; after a click in another text field
# (the browser pane's address bar), clear-input empties that field and Enter acts on it. So before
# keys meant for the message box we move focus to it with the Accessibility API, unless a menu
# or a dialog is open. Only roles, labels and the tree's shape are read, never what any element
# says.
_TEXT_ROLES = ("AXTextArea", "AXTextField", "AXComboBox", "AXSearchField")
_DIALOG_SUBROLES = ("AXApplicationDialog", "AXDialog", "AXSystemDialog", "AXFloatingWindow")
_kAXErrorNoValue = -25212


class _AX:
    def __init__(self):
        ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ax.AXUIElementCreateApplication.argtypes = [c_int]
        ax.AXUIElementCreateApplication.restype = c_void_p
        ax.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
        ax.AXUIElementCopyAttributeValue.restype = c_int
        ax.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
        ax.AXUIElementSetAttributeValue.restype = c_int
        ax.AXUIElementSetMessagingTimeout.argtypes = [c_void_p, ctypes.c_float]
        ax.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
        ax.AXUIElementPerformAction.restype = c_int
        cf.CFBooleanGetTypeID.restype = c_ulong
        cf.CFBooleanGetValue.argtypes = [c_void_p]
        cf.CFBooleanGetValue.restype = c_bool
        cf.CFNumberGetTypeID.restype = c_ulong
        cf.CFNumberGetValue.argtypes = [c_void_p, ctypes.c_long, c_void_p]
        cf.CFNumberGetValue.restype = c_bool
        cf.CFStringCreateWithCString.restype = c_void_p
        cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, ctypes.c_long, c_uint32]
        cf.CFStringGetCString.restype = c_bool
        cf.CFGetTypeID.argtypes = [c_void_p]
        cf.CFGetTypeID.restype = c_ulong
        cf.CFStringGetTypeID.restype = c_ulong
        cf.CFArrayGetTypeID.restype = c_ulong
        cf.CFArrayGetCount.argtypes = [c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = c_void_p
        cf.CFEqual.argtypes = [c_void_p, c_void_p]
        cf.CFEqual.restype = c_bool
        cf.CFRelease.argtypes = [c_void_p]
        self.ax, self.cf = ax, cf
        self.true = c_void_p.in_dll(cf, "kCFBooleanTrue").value
        self.names: dict = {}
        self.enabled: set = set()  # pids whose web content we asked to expose
        self.unlabelled: set = set()  # pids whose message box has no "Prompt" label

    def _name(self, s: str) -> int:
        if s not in self.names:  # kept for the life of the process
            self.names[s] = self.cf.CFStringCreateWithCString(None, s.encode(), 0x08000100)
        return self.names[s]

    def copy(self, el, attr: str):
        """(error, value); a value must be released."""
        out = c_void_p()
        err = self.ax.AXUIElementCopyAttributeValue(el, self._name(attr), byref(out))
        return err, (out.value if err == 0 else None)

    def text(self, el, attr: str) -> Optional[str]:
        err, v = self.copy(el, attr)
        if not v:
            return None
        try:
            if self.cf.CFGetTypeID(v) != self.cf.CFStringGetTypeID():
                return None
            buf = ctypes.create_string_buffer(1024)
            return buf.value.decode("utf-8", "replace") if self.cf.CFStringGetCString(v, buf, 1024, 0x08000100) else None
        finally:
            self.cf.CFRelease(v)

    def num(self, el, attr: str) -> Optional[int]:
        """A boolean or number attribute as an int (AXValue of a toggle button: 1 = on)."""
        err, v = self.copy(el, attr)
        if not v:
            return None
        try:
            t = self.cf.CFGetTypeID(v)
            if t == self.cf.CFBooleanGetTypeID():
                return int(self.cf.CFBooleanGetValue(v))
            if t == self.cf.CFNumberGetTypeID():
                out = ctypes.c_int32()
                return out.value if self.cf.CFNumberGetValue(v, 3, byref(out)) else None  # kCFNumberSInt32Type
            return None
        finally:
            self.cf.CFRelease(v)

    def kids(self, el, arrays: list) -> list:
        """Children of `el`, borrowed from an array appended to `arrays` (release those)."""
        err, arr = self.copy(el, "AXChildren")
        if not arr:
            return []
        arrays.append(arr)
        if self.cf.CFGetTypeID(arr) != self.cf.CFArrayGetTypeID():
            return []
        return [self.cf.CFArrayGetValueAtIndex(arr, i) for i in range(self.cf.CFArrayGetCount(arr))]

    def chain(self, el) -> list:
        """Ancestors of `el` from its window down to `el` (all retained; release them)."""
        out = [el]
        cur = el
        for _ in range(80):
            if self.text(cur, "AXRole") == "AXWindow":
                break
            err, p = self.copy(cur, "AXParent")
            if not p:
                break
            out.append(p)
            cur = p
        return out[::-1]

    def find_boxes(self, window) -> Tuple[List[Tuple[list, int]], list]:
        """Message boxes under `window` as (path of elements from the window down, 1 if labelled
        "Prompt"), and the arrays the path elements live in, which the caller releases."""
        found: List[Tuple[list, int]] = []
        arrays: list = []
        budget = [6000]

        def walk(el, path):
            budget[0] -= 1
            if budget[0] < 0 or len(path) > 90:
                return
            if self.text(el, "AXRole") == "AXTextArea":
                found.append((path, 1 if self.text(el, "AXDescription") == "Prompt" else 0))
                return
            err, kids = self.copy(el, "AXChildren")
            if not kids:
                return
            arrays.append(kids)
            if self.cf.CFGetTypeID(kids) != self.cf.CFArrayGetTypeID():
                return
            for i in range(self.cf.CFArrayGetCount(kids)):
                k = self.cf.CFArrayGetValueAtIndex(kids, i)
                walk(k, path + [k])

        walk(window, [window])
        return found, arrays


_ax: Optional[_AX] = None


def _app_pid(bundle_id: str) -> Optional[int]:
    """Process id of the running app `bundle_id`, asked of `lsappinfo`; None when it is not
    running or the lookup fails."""
    try:
        out = subprocess.run(["lsappinfo", "info", "-only", "pid", "-app", bundle_id],
                             capture_output=True, text=True, timeout=1).stdout
        return int(out.split("=", 1)[1]) if "=" in out else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _is_message_box(role: Optional[str], label: Optional[str], unlabelled: bool) -> bool:
    """Is the focused element the message box itself? It is the text area labelled "Prompt";
    where the app's message boxes carry no such label (another interface language), any text
    area may be one."""
    return role == "AXTextArea" and (label == "Prompt" or unlabelled)


def focus_message_box(bundle_id: str) -> str:
    """Give the app's message box keyboard focus, unless it has it already or a menu or a
    dialog is open. A text field elsewhere gives focus up too: what the controller types, sends
    and clears is meant for the message box. Returns what happened, for the log: "kept ...",
    "focused ...", or why it could not."""
    global _ax
    if not IS_MAC:
        return "not macOS"
    if _ax is None:
        try:
            _ax = _AX()
        except (OSError, AttributeError) as e:
            return f"no Accessibility API ({e})"
    a, cf = _ax, _ax.cf
    pid = _app_pid(bundle_id)
    if pid is None:
        return "app not running"
    app = a.ax.AXUIElementCreateApplication(pid)
    held: list = []
    try:
        a.ax.AXUIElementSetMessagingTimeout(app, 0.5)
        if pid not in a.enabled:
            # Electron builds the tree of its web content only for assistive apps that ask.
            a.ax.AXUIElementSetAttributeValue(app, a._name("AXManualAccessibility"), a.true)
            a.enabled.add(pid)
        focused = None
        for _ in range(20):  # the first time, the tree takes a moment to appear
            err, focused = a.copy(app, "AXFocusedUIElement")
            if focused or err != _kAXErrorNoValue:
                break
            time.sleep(0.05)
        if not focused:
            return "no focused element"
        held.append(focused)
        role = a.text(focused, "AXRole")
        label = a.text(focused, "AXDescription") if role == "AXTextArea" else None
        if _is_message_box(role, label, pid in a.unlabelled):
            return f"kept ({role})"
        chain = a.chain(focused)
        held += chain[:-1]
        for el in chain:
            r, sub = a.text(el, "AXRole"), a.text(el, "AXSubrole")
            if r in ("AXMenu", "AXMenuItem", "AXSheet") or sub in _DIALOG_SUBROLES:
                return f"kept ({r}/{sub})"
        window = chain[0]
        if a.text(window, "AXRole") != "AXWindow":
            err, window = a.copy(app, "AXFocusedWindow")
            if not window:
                return "no window"
            held.append(window)
        boxes, arrays = a.find_boxes(window)
        held += arrays
        if not boxes:
            return f"kept ({role})" if role in _TEXT_ROLES else "no message box found"
        if any(labelled for _, labelled in boxes):
            a.unlabelled.discard(pid)
        else:
            a.unlabelled.add(pid)  # no "Prompt" label in this app: a text area with focus may be the box
            if role == "AXTextArea":
                return f"kept ({role})"

        def shared(path):  # how far down the tree it shares with the focused element
            n = 0
            for x, y in zip(path, chain):
                if not cf.CFEqual(x, y):
                    break
                n += 1
            return n
        # The labelled box first, then the one nearest to where focus was (split view).
        path, _ = max(boxes, key=lambda b: (b[1], shared(b[0])))
        box = path[-1]
        err = a.ax.AXUIElementSetAttributeValue(box, a._name("AXFocused"), a.true)
        if err:
            return f"could not focus the message box (AX error {err})"
        for _ in range(10):
            err, now = a.copy(app, "AXFocusedUIElement")
            if now:
                same = cf.CFEqual(now, box)
                cf.CFRelease(now)
                if same:
                    return f"focused (was {role})"
            time.sleep(0.02)
        return f"asked to focus the message box (was {role}), not confirmed"
    finally:
        for v in held:
            cf.CFRelease(v)
        cf.CFRelease(app)


# ---------------------------------------------------------------- question box
# The Claude app's multiple-choice question box (AskUserQuestion): an AXApplicationGroup whose
# options are toggle buttons, then "Other", then Skip and Submit (or Next). The app wraps the
# options and the Skip/Submit row in a click gate: when keyboard focus arrives in one of them
# from outside the card, clicks there are refused for the next 400 ms. An AXPress first moves
# focus to its target and then clicks, so from outside the card the click is always refused
# (only focus moves). Hence: put focus there first, wait out the gate, then activate once.
# Tested in Claude desktop, November 2026.
_GATE_WAIT = 0.6  # the app's 400 ms after focus arrives, plus a margin


def _focus_in(a, app, el, held: list) -> bool:
    """Is keyboard focus on `el` or somewhere inside it?"""
    err, f = a.copy(app, "AXFocusedUIElement")
    if not f:
        return False
    chain = a.chain(f)
    held.extend(chain)
    return any(a.cf.CFEqual(x, el) for x in chain)


def _question_card(a, window, labels: List[str], arrays: list, others: Optional[list] = None):
    """(card, its toggle buttons) of the box whose options start with these labels. A box with
    other options that is passed on the way is appended to `others`."""
    found: list = []
    budget = [8000]

    def walk(el, depth):
        budget[0] -= 1
        if found or budget[0] < 0 or depth > 120:
            return
        if a.text(el, "AXSubrole") == "AXApplicationGroup":
            toggles = []

            def opts(e, d):  # the options sit a level or two below the group
                for k in a.kids(e, arrays):
                    if a.text(k, "AXSubrole") == "AXToggleButton":
                        toggles.append(k)
                    elif d < 3:
                        opts(k, d + 1)
            opts(el, 0)
            titles = [a.text(t, "AXTitle") or "" for t in toggles]
            if labels and len(titles) >= len(labels) and all(
                    t.startswith(l) for t, l in zip(titles, labels)):
                found.append((el, toggles))
                return
            if toggles and others is not None:
                others.append(el)
        for k in a.kids(el, arrays):
            walk(k, depth + 1)

    walk(window, 0)
    return found[0] if found else (None, [])


def _buttons(a, card, arrays: list) -> list:
    """The AXButton elements under `card`, in tree order, looking at most a few levels deep.
    `arrays` collects the CF arrays read on the way, for the caller to release."""
    out: list = []

    def walk(e, d):
        for k in a.kids(e, arrays):
            if a.text(k, "AXRole") == "AXButton":
                out.append(k)
            elif d < 4:
                walk(k, d + 1)
    walk(card, 0)
    return out


def answer_question(bundle_id: str, questions: List[dict], pick: Optional[int]) -> str:
    """Answer the single-choice question box on screen. `questions` are the box's questions as
    the hook saw them ({"options": [label, ...], "multiSelect": bool}); the one whose options
    are on screen is answered. pick = option number (1-based), then Submit (or Next) is pressed;
    pick = None presses Submit with the option already selected."""
    global _ax
    if not IS_MAC:
        return "not macOS"
    if _ax is None:
        try:
            _ax = _AX()
        except (OSError, AttributeError) as e:
            return f"no Accessibility API ({e})"
    a, cf = _ax, _ax.cf
    pid = _app_pid(bundle_id)
    if pid is None:
        return "app not running"
    app = a.ax.AXUIElementCreateApplication(pid)
    held: list = []
    try:
        a.ax.AXUIElementSetMessagingTimeout(app, 0.5)
        if pid not in a.enabled:
            a.ax.AXUIElementSetAttributeValue(app, a._name("AXManualAccessibility"), a.true)
            a.enabled.add(pid)
            time.sleep(0.3)
        err, window = a.copy(app, "AXFocusedWindow")
        if not window:
            return "no window"
        held.append(window)
        card, toggles, q = None, [], None
        others: list = []
        for q in questions:
            card, toggles = _question_card(a, window, list(q.get("options") or []), held, others)
            if card is not None:
                break
        if card is None:
            # No box at all: it was answered or dismissed, or it belongs to a session that is not
            # on screen. A box with other options: another session's, which we cannot answer.
            return "another question box is on screen" if others else "question box not found"
        n_opts = len(q.get("options") or [])
        multi = bool(q.get("multiSelect"))
        if pick is not None:
            if not 1 <= pick <= n_opts:
                return f"the question has no option {pick}"
            el = toggles[pick - 1]
            before = a.num(el, "AXValue")
            how = "press"
            if multi or before != 1:
                # AXPress clicks the option only when focus is already in the card; otherwise
                # it just moves focus there (the click gate above). By the time the Space below
                # is pressed the gate has passed, and the button takes it as a click. So press,
                # look, and use Space only if nothing changed.
                a.ax.AXUIElementPerformAction(el, a._name("AXPress"))
                time.sleep(0.3)
            if (multi or before != 1) and a.num(el, "AXValue") == before:
                if a.ax.AXUIElementSetAttributeValue(el, a._name("AXFocused"), a.true):
                    return "could not focus the option"
                time.sleep(0.3)
                if frontmost_bundle_id() != bundle_id:
                    return "the app is not in front"
                post_items([{"key": "space"}], bundle_id=bundle_id)
                how = "Space"
                for _ in range(20):
                    time.sleep(0.05)
                    if a.num(el, "AXValue") != before:
                        break
                else:
                    return f"option {pick} did not change"
            if multi:
                return f"option {pick} {'ticked' if a.num(el, 'AXValue') == 1 else 'unticked'} ({how})"
        buttons = _buttons(a, card, held)
        if not buttons:
            return "no Submit button"
        submit = buttons[-1]  # Skip first, then Submit / Next (titles are translated)
        if a.num(submit, "AXEnabled") == 0:
            return "Submit is not enabled yet"
        # One AXPress, and only one: it is never repeated, so it cannot submit twice or press
        # the next page's button. With focus outside the card the app would refuse it (see the
        # note above), so focus Submit first and let the 400 ms gate pass.
        title = a.text(submit, "AXTitle")
        asked = a.text(card, "AXDescription")

        def on_submit() -> bool:
            err, f = a.copy(app, "AXFocusedUIElement")
            if not f:
                return False
            held.append(f)
            return bool(cf.CFEqual(f, submit)) or (
                a.text(f, "AXRole") == "AXButton" and a.text(f, "AXTitle") == title)

        if not _focus_in(a, app, card, held):
            if frontmost_bundle_id() != bundle_id:
                return "the app is not in front"
            if a.ax.AXUIElementSetAttributeValue(submit, a._name("AXFocused"), a.true):
                return "could not focus Submit"
            t0 = time.monotonic()
            for _ in range(10):
                if on_submit():
                    break
                time.sleep(0.05)
            else:
                return "Submit did not take focus"
            time.sleep(max(0.0, _GATE_WAIT - (time.monotonic() - t0)))
            if not on_submit():  # focus moved meanwhile: a press now would be refused again
                return "Submit lost focus before it could be pressed"
            if a.num(submit, "AXEnabled") == 0:
                return "Submit is not enabled yet"
        a.ax.AXUIElementPerformAction(submit, a._name("AXPress"))
        labels = list(q.get("options") or [])
        for _ in range(15):  # this question leaves the screen (Submit) or the page (Next)
            time.sleep(0.1)
            err, w = a.copy(app, "AXFocusedWindow")
            if not w:
                break
            held.append(w)
            c = _question_card(a, w, labels, held)[0]
            if c is None or a.text(c, "AXDescription") != asked:
                break
        else:
            return "Submit did not take: the question is still on screen"
        return f"picked option {pick} ({how}) and submitted" if pick else "submitted"
    finally:
        for v in held:
            cf.CFRelease(v)
        cf.CFRelease(app)


# ---------------------------------------------------------------- spawning
POSIX_SPAWN_SETSID = 0x0400
POSIX_SPAWN_CLOEXEC_DEFAULT = 0x4000


def spawn_disclaimed(argv: List[str], env: dict, cwd: str, log_path: str) -> int:
    """posix_spawn `argv` detached (new session), stdin=/dev/null, stdout/stderr appended to
    log_path, with responsibility disclaimed so macOS privacy permissions (TCC) are checked
    against the spawned binary itself instead of whoever launched us. Raises OSError."""
    libc = ctypes.CDLL(None, use_errno=True)
    disclaim = getattr(libc, "responsibility_spawnattrs_setdisclaim", None)
    attr, fa = c_void_p(), c_void_p()
    if libc.posix_spawnattr_init(byref(attr)) or libc.posix_spawn_file_actions_init(byref(fa)):
        raise OSError("posix_spawn init failed")
    try:
        libc.posix_spawnattr_setflags(byref(attr), ctypes.c_short(POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT))
        if disclaim is not None:
            disclaim(byref(attr), c_int(1))
        O_WRONLY, O_APPEND, O_CREAT = 0x1, 0x8, 0x200
        libc.posix_spawn_file_actions_addopen(byref(fa), 0, b"/dev/null", c_int(0), c_int(0))
        libc.posix_spawn_file_actions_addopen(byref(fa), 1, log_path.encode(), c_int(O_WRONLY | O_APPEND | O_CREAT),
                                              c_int(0o600))
        libc.posix_spawn_file_actions_adddup2(byref(fa), 1, 2)
        libc.posix_spawn_file_actions_addchdir_np(byref(fa), cwd.encode())
        c_argv = (c_char_p * (len(argv) + 1))(*[a.encode() for a in argv], None)
        envl = [f"{k}={v}".encode() for k, v in env.items()]
        c_env = (c_char_p * (len(envl) + 1))(*envl, None)
        pid = c_int()
        rc = libc.posix_spawn(byref(pid), argv[0].encode(), byref(fa), byref(attr), c_argv, c_env)
        if rc:
            raise OSError(rc, os.strerror(rc))
        return pid.value
    finally:
        libc.posix_spawn_file_actions_destroy(byref(fa))
        libc.posix_spawnattr_destroy(byref(attr))


# ---------------------------------------------------------------- microphone activity
class _AudioAddr(ctypes.Structure):
    _fields_ = [("sel", c_uint32), ("scope", c_uint32), ("elem", c_uint32)]


def _fourcc(s: str) -> int:
    """A four-character code such as \"glob\" as the big-endian integer CoreAudio expects."""
    return int.from_bytes(s.encode(), "big")


_ca = None


def _coreaudio():
    """The CoreAudio framework with argument types set for the property calls used here,
    loaded once and cached."""
    global _ca
    if _ca is None:
        ca = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        p = POINTER(_AudioAddr)
        ca.AudioObjectGetPropertyDataSize.argtypes = [c_uint32, p, c_uint32, c_void_p, POINTER(c_uint32)]
        ca.AudioObjectGetPropertyData.argtypes = [c_uint32, p, c_uint32, c_void_p, POINTER(c_uint32), c_void_p]
        _ca = ca
    return _ca


def mic_in_use() -> bool:
    """True while any process records from any input device (the same signal as the orange
    menu-bar dot). Reading it needs no microphone permission."""
    if not IS_MAC:
        return False
    try:
        ca = _coreaudio()
        a = _AudioAddr(_fourcc("dev#"), _fourcc("glob"), 0)
        size = c_uint32()
        if ca.AudioObjectGetPropertyDataSize(1, byref(a), 0, None, byref(size)):
            return False
        ids = (c_uint32 * (size.value // 4))()
        if ca.AudioObjectGetPropertyData(1, byref(a), 0, None, byref(size), ids):
            return False
        for d in ids:
            streams = _AudioAddr(_fourcc("stm#"), _fourcc("inpt"), 0)
            n = c_uint32()
            if ca.AudioObjectGetPropertyDataSize(d, byref(streams), 0, None, byref(n)) or not n.value:
                continue
            running = _AudioAddr(_fourcc("gone"), _fourcc("glob"), 0)
            v, vs = c_uint32(), c_uint32(4)
            if not ca.AudioObjectGetPropertyData(d, byref(running), 0, None, byref(vs), byref(v)) and v.value:
                return True
    except (OSError, AttributeError):
        pass
    return False


if __name__ == "__main__":  # `python -m padpilot.macos layout [input source id]`: see layout_maps
    if len(sys.argv) >= 2 and sys.argv[1] == "layout" and IS_MAC:
        print(json.dumps(read_layout(sys.argv[2] if len(sys.argv) > 2 else None)))
