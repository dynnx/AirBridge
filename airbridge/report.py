"""A report for a GitHub issue, without anything that says who or where somebody is.

Two layers: the parts we write ourselves only contain known, harmless values; the rest (error
texts, the log) goes through ``Scrubber``.  Of the log only warnings and errors are used.  When
in doubt it removes too much, and the person sees the report before sharing it.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import os
import platform
import re
import sys
import unicodedata
from pathlib import Path
from typing import Iterable, List, Sequence

from airbridge import __version__
from airbridge.model import BROWSER, IPAD, TV, Check, DeviceView
from airbridge.paths import APP_DIR

LOG_LINES = 60
LONGEST_LINE = 2000                      # the patterns take minutes for a line of 100 000 characters
# settings that say nothing about a person; every other text in the settings counts as private
HARMLESS = {"kind", "show", "picture", "delay", "theme", "encoder", "hotkeys", "mode", "resolution",
            "quality", "extend_via", "ipad_via", "ipad_link", "extra_resolution", "model", "monitor",
            "monitor_device", "language"}
# names that are just the product: removing them would only make the report unreadable
GENERIC = {"ipad", "ipad pro", "ipad air", "ipad mini", "iphone", "apple tv", "tv", "airbridge", "safari",
           "browser", "windows", "pc", "true", "false", "error", "warning", "file", "line", "in", "the"}

_ID = "[id]"
_DEVICE_WORDS = r"(?:iPad|iPhone|iPod|Apple\s?TV|TV|MacBook|iMac|Mac|PC|Laptop|Desktop|HomePod)"
_RULES = [(re.compile(pattern, re.IGNORECASE), replacement) for pattern, replacement in (
    (r'File "(?:[^"\n]*[\\/])?([\w.-]+\.py)", line (\d+)', r"File \1 line \2"),       # tracebacks stay useful
    (r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»|„[^“”\n]*[“”]|‘[^’\n]*’(?!\w)', "[text]"),
    (r"(?<!\w)'[^\n]*?'(?!\w)", "[text]"),
    (r"\b[a-z][a-z0-9+.-]+://\S+", "[link]"),
    (r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "[mail]"),
    (r"[^\n]*?\._[\w-]+\._(?:tcp|udp)(?:\.local\.?)?", "[device]"),                   # Bonjour names
    # paths can hold spaces, so everything up to a character that no path can have goes
    (r'\\\\\?\\unc\\[^\n"<>|*?:]*', "[path]"),
    (r'(?<![a-z])[a-z]:[\\/][^\n"<>|*?:]*', "[path]"),
    (r'\\\\(?![.?]\\)[^\n"<>|*?:]+', "[path]"),
    (r"%\w+%[^\n\"<>|*?:]*|~[\\/][^\n\"<>|*?:]*", "[path]"),
    (r"(?<![\w/])/(?:users|home|var|private|mnt|tmp|c)/[^\n\"<>|*?:]*", "[path]"),
)]
_LATER_RULES = [(re.compile(pattern, re.IGNORECASE), replacement) for pattern, replacement in (
    (r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", _ID),                                   # MAC address
    (r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", _ID),
    (r"(?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2}|:\d{1,5})?(?![\d.]*\d)", "[address]"),
    (r"\b[\w-]+(?:\.[\w-]+)*\.(?:local|lan|home|internal|box|localdomain|arpa)\b\.?", "[device]"),
    (r"\b(passwor[dt]|passphrase|secret|token|(?<!exit )(?<!error )code|pin|key|k|ssid|user(?:name)?"
     r"|title|window)(\s*[=:]\s*|\s+is\s+)[^\n,;]+", r"\1\2[removed]"),
    (r"(?<![\w.])\d{3}[ -]?\d{3}(?![\w.])", "[code]"),
    (r"\b(pin|code)\s+\d{3,8}\b", r"\1 [removed]"),
    (r"(?<![\w+/=-])(?=[\w+/=-]*\d)(?=[\w+/=-]*[a-z])[\w+/=-]{16,}", _ID),             # keys, serial numbers
    (r"\b[0-9a-f]{12,}\b", _ID),
    (r"\b[^\W\d_][\w.-]*(?:\s[^\W\d_][\w.-]*)?['’`]s?[\s-]+" + _DEVICE_WORDS + r"\b", "[device]"),
)]
_IPV6 = re.compile(r"(?<![\w:.])[0-9a-f:]*:[0-9a-f:.]*(?:%\w+)?", re.IGNORECASE)
_LOG_LINE = re.compile(r"\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d),\d+ ([A-Z]+) (.*)")


def _is_ipv6(text: str) -> bool:
    try:
        ipaddress.IPv6Address(text.partition("%")[0].rstrip("."))
        return True
    except ValueError:
        return False


def _hide_ipv6(match) -> str:
    text = match[0]
    if _is_ipv6(text):
        return "[address]"
    if text.endswith(":") and _is_ipv6(text[:-1]):
        return "[address]:"                              # "fe80::1: no answer"
    return text


def _pattern(value: str) -> str:
    """Matches a name however it is written: Bob's iPad, Bob’s iPad, Bobs-iPad, BOB'S IPAD."""
    words = re.findall(r"[^\W_]+", value)
    return r"[\W_]{0,3}".join(map(re.escape, words)) if words else re.escape(value)


class Scrubber:
    def __init__(self, private: Iterable[str]) -> None:
        values = {unicodedata.normalize("NFC", value).strip() for value in private if value}
        values = {value for value in values if len(value) > 1 and value.lower() not in GENERIC}
        patterns = {_pattern(value) for value in values}
        # not inside another word, but next to "_" counts
        self._known = re.compile(r"(?<![^\W_])(?:" + "|".join(sorted(patterns, key=len, reverse=True))
                                 + r")(?:['’]?s)?(?![^\W_])", re.IGNORECASE) if patterns else None

    def __call__(self, text: str) -> str:
        text = unicodedata.normalize("NFC", str(text))
        for pattern, replacement in _RULES:
            text = pattern.sub(replacement, text)
        if self._known:
            text = self._known.sub("[name]", text)
        text = _LATER_RULES[0][0].sub(_LATER_RULES[0][1], text)            # MAC before IPv6, they look alike
        text = _IPV6.sub(_hide_ipv6, text)
        for pattern, replacement in _LATER_RULES[1:]:
            text = pattern.sub(replacement, text)
        return text


def _texts(value) -> Iterable[str]:
    """Every text inside settings, except in the harmless fields."""
    if isinstance(value, str):
        yield value
        if "|" in value:                                 # "program.exe|window title"
            yield from value.split("|")
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in HARMLESS:
                yield str(key)
                yield from _texts(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _texts(item)


def _settings_texts(thing) -> Iterable[str]:
    data = {**vars(thing), **(dataclasses.asdict(thing) if dataclasses.is_dataclass(thing) else {})}
    names = set(data)
    return (text for text in _texts(data) if text not in names and not _is_field(text))


def _is_field(text: str) -> bool:
    from airbridge.model import Device
    return text in {field.name for field in dataclasses.fields(Device)}


def _about_this_pc() -> List[str]:
    values = [os.environ.get(name, "") for name in ("USERNAME", "COMPUTERNAME", "USERDOMAIN")]
    values += [Path(os.environ.get("USERPROFILE", "")).name, platform.node()]
    try:
        from airbridge import windows
        values += [window.title for window in windows.list_windows() if len(window.title) > 3]
    except Exception:  # noqa: BLE001 - only makes the list longer
        pass
    return values


def _log_lines(scrub: Scrubber) -> List[str]:
    """The last warnings and errors with their tracebacks.  Other lines can name things we don't know."""
    try:
        with open(APP_DIR / "airbridge.log", "rb") as file:
            file.seek(max(0, os.path.getsize(file.name) - 200_000))
            lines = file.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    kept, wanted = [], False
    for line in lines:
        match = _LOG_LINE.match(line)
        if match:
            wanted = match[2] in ("WARNING", "ERROR", "CRITICAL")
            line = match[3]
        if wanted:
            text = scrub(line[:LONGEST_LINE])[:300]
            kept.append(f"{match[1]} {match[2]} {text}" if match else text)
    return [line.replace("`", "'") for line in kept[-LOG_LINES:]]


def _inline(text: str) -> str:
    """Safe inside Markdown: one line, no formatting, no mentions, no HTML."""
    return re.sub(r"[`*_<>|#@\\]", "", " ".join(text.split()))[:300]


def _device_lines(number: int, view: DeviceView, scrub: Scrubber) -> List[str]:
    device, stats = view.device, view.stats
    model = _inline(scrub(device.model)) or "unknown model"
    lines = [f"- **Device {number}** ({_inline(scrub(device.kind))}, {model}): "
             f"{_inline(scrub(view.state))}" + (f" over {_inline(scrub(view.route))}" if view.route else "")]
    lines.append(f"  - shows {_inline(scrub(device.show))}, picture {_inline(scrub(device.picture))}, "
                 f"{int(device.width)}x{int(device.height)} at {int(device.refresh)} Hz, "
                 f"touch {'on' if device.touch else 'off'}, sound {'on' if device.sound else 'off'}")
    if stats.fps:
        lines.append(f"  - sending {int(stats.width)}x{int(stats.height)}, {stats.fps:.0f} pictures/s, "
                     f"{stats.mbps:.1f} Mbit/s, {stats.delay_ms:.0f} ms, {_inline(scrub(stats.codec))} "
                     f"by {_inline(scrub(stats.encoder))}")
    if view.error_kind or view.detail:
        kind = f"{_inline(scrub(view.error_kind))}: " if view.error_kind else ""
        lines.append(f"  - {kind}{_inline(scrub(view.detail))}")
    return lines


def _scrubber(app, views: Sequence[DeviceView]) -> Scrubber:
    private = [*_about_this_pc(), *_settings_texts(app)]
    for view in views:
        private += _settings_texts(view.device)
    return Scrubber(private)


def _setup_lines(scrub: Scrubber) -> List[str]:
    from airbridge.checks import graphics_cards

    build_number = sys.getwindowsversion().build if sys.platform == "win32" else 0
    lines = [f"- AirBridge {__version__} ({'app' if getattr(sys, 'frozen', False) else 'from source'})",
             f"- Windows {'11' if build_number >= 22000 else '10'}, build {build_number}"]
    for name, version in graphics_cards():
        version = version if re.fullmatch(r"[\d.]{1,30}", version) else "unknown"
        lines.append(f"- Graphics: {_inline(scrub(name))}, driver {version}")
    try:
        from airbridge import encoders
        found = ", ".join(f"{item.name}{' + HEVC' if item.hevc else ''}" for item in encoders.available())
        lines.append(f"- Video encoders: {found or 'none'}")
        for kind, reason in getattr(encoders, "avoided", dict)().items():
            lines.append(f"- Not used: {encoders.NAMES.get(kind, 'another')}, {reason}")
    except Exception as exc:  # noqa: BLE001 - the report is most needed when things are broken
        lines.append(f"- Video encoders: {type(exc).__name__}")
    return lines


def _long(seconds: float) -> str:
    minutes = int(seconds) // 60
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else (
        f"{minutes} min" if minutes else f"{int(seconds)} s")


def _run_lines(view: DeviceView, scrub: Scrubber) -> List[str]:
    """How one device ran.  Numbers and words of our own; only its model is somebody else's text."""
    device, run = view.device, view.history
    last = run.last
    size = f", screen {int(device.width)}x{int(device.height)} at {int(device.refresh)} Hz" if device.width else ""
    lines = [f"- **{_inline(scrub(device.model)) or _inline(scrub(device.kind))}**{size}",
             f"  - {_inline(scrub(device.show))}, picture {_inline(scrub(device.picture))}: "
             f"{int(last.width)}x{int(last.height)} {_inline(scrub(last.codec))} "
             f"by {_inline(scrub(last.encoder)) or 'unknown'}, over {_inline(' and '.join(run.routes)) or 'unknown'}",
             f"  - ran for {_long(run.seconds)}, interruptions: {run.interruptions}",
             f"  - {run.fps:.1f} of {run.wanted_fps} pictures/s on average, {run.lowest_fps or 0:.0f} in the worst second; "
             f"{_long(run.slow)} below nine tenths",
             f"  - {run.delay_ms:.0f} ms on average, {run.longest_delay_ms:.0f} ms at worst "
             + ("(from capture to shown, as the screen reports it)" if device.kind == IPAD else
                "(on the PC only; the TV adds its own fixed delay)" if device.kind == TV else "(as the page reports it)"),
             f"  - {run.wanted_kbps / 1000:.0f} Mbit/s wanted, "
             + (f"{run.lowest_kbps / 1000:.0f} at the lowest" if run.lowest_kbps else "lowest not known")]
    if device.kind != BROWSER:
        used = [word for word, on in (("touch", device.touch), ("sound", device.sound),
                                      ("clipboard and files", device.share_out or device.share_in)) if on]
        lines.append(f"  - switched on: {', '.join(used) or 'nothing else'}")
    return lines


def how_it_runs(app, views: Sequence[DeviceView]) -> str:
    """For "It works on my PC" on GitHub: what this PC has, and how the picture ran on each device."""
    scrub = _scrubber(app, views)
    lines = ["### This PC", "", *_setup_lines(scrub), "", "### How it ran", ""]
    ran = [view for view in views if view.history is not None]
    for view in ran:
        lines += _run_lines(view, scrub)
    if not ran:
        lines.append("Nothing was shown since AirBridge started.")
    lines += ["", "### What I noticed", "", "(Please write a line: smooth or not, sharp or not, anything odd.)", ""]
    return "\n".join(lines)


def build(app, views: Sequence[DeviceView], checks: Iterable[Check] = ()) -> str:
    """Markdown for a GitHub issue.  Can take seconds the first time: not for the UI thread."""
    scrub = _scrubber(app, views)
    lines = ["### What happened", "", "(Please describe it here: what you did, what you saw.)", "",
             "### Setup", "", *_setup_lines(scrub)]
    lines.append(f"- Safari page: {'on' if getattr(app, 'browser_enabled', False) else 'off'}")
    words = {True: "ok", False: "PROBLEM", None: "note"}
    results = [f"{item.id} {words[item.ok]}" for item in checks]
    if results:
        lines.append("- Check my setup: " + ", ".join(results))
    lines += ["", "### Devices", ""]
    for number, view in enumerate(views, 1):
        lines += _device_lines(number, view, scrub)
    if not views:
        lines.append("None added.")
    entries = _log_lines(scrub)
    lines += ["", "### Last warnings and errors", "", "```text", *(entries or ["none"]), "```", ""]
    return "\n".join(lines)
