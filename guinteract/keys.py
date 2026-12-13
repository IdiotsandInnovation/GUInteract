"""Key-name / character -> X keysym translation via libxkbcommon."""

from __future__ import annotations

import ctypes
import ctypes.util

_xkb = ctypes.CDLL(ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0")
_xkb.xkb_keysym_from_name.argtypes = [ctypes.c_char_p, ctypes.c_int]
_xkb.xkb_keysym_from_name.restype = ctypes.c_uint32
_xkb.xkb_utf32_to_keysym.argtypes = [ctypes.c_uint32]
_xkb.xkb_utf32_to_keysym.restype = ctypes.c_uint32
XKB_KEYSYM_CASE_INSENSITIVE = 1

ALIASES = {
    "ctrl": "Control_L", "control": "Control_L", "lctrl": "Control_L", "rctrl": "Control_R",
    "shift": "Shift_L", "lshift": "Shift_L", "rshift": "Shift_R",
    "alt": "Alt_L", "lalt": "Alt_L", "ralt": "Alt_R", "altgr": "ISO_Level3_Shift",
    "super": "Super_L", "win": "Super_L", "windows": "Super_L", "meta": "Super_L",
    "cmd": "Super_L", "command": "Super_L",
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": "space", "backspace": "BackSpace", "bksp": "BackSpace",
    "del": "Delete", "delete": "Delete", "ins": "Insert", "insert": "Insert",
    "home": "Home", "end": "End", "pgup": "Prior", "pageup": "Prior",
    "pgdn": "Next", "pagedown": "Next", "up": "Up", "down": "Down", "left": "Left",
    "right": "Right", "capslock": "Caps_Lock", "menu": "Menu", "print": "Print",
    "printscreen": "Print", "plus": "plus", "minus": "minus",
}

# Ordinary characters that have dedicated keysyms (0x20-0x7e map 1:1 anyway).
_SPECIAL_CHARS = {"\n": "Return", "\r": "Return", "\t": "Tab", "\b": "BackSpace"}


def char_to_keysym(ch: str) -> int:
    if ch in _SPECIAL_CHARS:
        return key_to_keysym(_SPECIAL_CHARS[ch])
    sym = _xkb.xkb_utf32_to_keysym(ord(ch))
    if not sym:
        raise ValueError(f"no keysym for character {ch!r}")
    return sym


def key_to_keysym(name: str) -> int:
    if len(name) == 1:
        return char_to_keysym(name)
    resolved = ALIASES.get(name.lower(), name)
    sym = _xkb.xkb_keysym_from_name(resolved.encode(), 0)
    if not sym:
        sym = _xkb.xkb_keysym_from_name(resolved.encode(), XKB_KEYSYM_CASE_INSENSITIVE)
    if not sym:
        raise ValueError(f"unknown key name {name!r}")
    return sym


def parse_combo(combo: str) -> list[int]:
    """'ctrl+shift+t' -> keysyms in press order. A literal '+' key can be given as 'plus'
    or as a trailing '+' (e.g. 'ctrl++')."""
    combo = combo.strip()
    if combo == "+":
        parts = ["+"]
    elif combo.endswith("++"):
        parts = combo[:-2].split("+") + ["+"]
    else:
        parts = combo.split("+")
    parts = [p.strip() for p in parts if p.strip()]
    if not parts:
        raise ValueError("empty key combo")
    return [key_to_keysym(p) for p in parts]
