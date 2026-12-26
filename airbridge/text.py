"""Texts of the app: English in the code, translations in ``locales/<code>.json``.

A translation file is a flat JSON object, English text -> translated text.  An empty or missing
entry shows the English text, so a half-finished translation is usable.
``scripts/extract_texts.py`` collects the texts and keeps the files complete.
"""
from __future__ import annotations

import ctypes
import json
import locale
import logging
import re
import sys
from pathlib import Path
from typing import Dict, List

LOCALES = Path(__file__).resolve().parent / "locales"
TEMPLATE = "template"                    # locales/template.json: every text, for translators

log = logging.getLogger("airbridge.text")

# {name} or {name:.1f}.  Deliberately not str.format: a translation file can't reach into objects.
_FIELD = re.compile(r"\{\{|\}\}|\{(\w+)(?::([^{}]*))?\}")

# Windows says zh-CN where the file is called after the script.  Not zh-TW, zh-HK and zh-MO: those read Traditional.
# Portuguese from anywhere gets the Brazilian texts rather than English.
_ALSO = {"zh": "zh-hans", "zh-cn": "zh-hans", "zh-sg": "zh-hans", "pt": "pt-br", "pt-pt": "pt-br"}
_TRADITIONAL = ("zh-tw", "zh-hk", "zh-mo", "zh-hant")

_texts: Dict[str, str] = {}
_language = "en"


def placeholders(text: str) -> set:
    """Names of the values a text uses."""
    return {match[1] for match in _FIELD.finditer(text) if match[1]}


def _fill(text: str, values: dict) -> str:
    def put(match) -> str:
        if match[1] is None:
            return match[0][0]                           # {{ or }}
        if match[1] not in values:
            return match[0]
        value = values[match[1]]
        try:
            return format(value, match[2] or "")
        except (TypeError, ValueError):
            return str(value)
    return _FIELD.sub(put, text)


def tr(text: str, /, **values) -> str:
    """The text in the person's language, with ``{name}`` replaced by ``name=...``.  Never fails."""
    translated = _texts.get(text) or text
    if translated is not text and not placeholders(translated) <= placeholders(text):
        translated = text                                # asks for a value nobody passes
    return _fill(translated, values) if values else translated


def windows_language() -> str:
    """Language of the Windows display, e.g. "de-DE"; "en" if unknown."""
    if sys.platform != "win32":
        return "en"
    try:
        number = ctypes.WinDLL("kernel32").GetUserDefaultUILanguage()
    except OSError:
        return "en"
    return locale.windows_locale.get(number, "en").replace("_", "-")


def languages() -> List[str]:
    """Codes that can be chosen; English is always one of them."""
    found = {path.stem for path in LOCALES.glob("*.json")} - {TEMPLATE}
    return sorted(found | {"en"})


def language() -> str:
    return _language


def set_language(code: str = "") -> str:
    """Use this language ("" = the one Windows uses); returns the one that was found."""
    global _texts, _language
    code = (code or windows_language()).replace("_", "-").lower()
    files = {path.stem.lower(): path for path in LOCALES.glob("*.json") if path.stem != TEMPLATE}
    texts, chosen = {}, "en"
    candidates = [code, _ALSO.get(code, "")]
    if not code.startswith(_TRADITIONAL):
        short = code.partition("-")[0]                   # de-AT, then de
        candidates += [short, _ALSO.get(short, "")]
    for candidate in candidates:
        if candidate not in files:
            continue
        try:
            data = json.loads(files[candidate].read_text(encoding="utf-8-sig"))
            texts = {key: value for key, value in data.items() if isinstance(value, str) and value}
            chosen = files[candidate].stem
            break
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("translation %s can't be used: %s", candidate, type(exc).__name__)
    _texts, _language = texts, chosen                    # swapped whole: tr runs on other threads too
    return chosen


set_language()
