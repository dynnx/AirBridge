"""Updates from the GitHub releases of dynnx/AirBridge.

Only https and only GitHub's own hosts, also after redirects.  The installer is started only if
its SHA-256 is the one in the release's SHA256SUMS.txt.  A copy that was not installed with the
installer is never changed: the update then only names the release page (``sha256`` is empty).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from airbridge import __version__
from airbridge.paths import APP_DIR, PROJECT_ROOT
from airbridge.text import tr

REPOSITORY = "dynnx/AirBridge"
LATEST = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
SUMS = "SHA256SUMS.txt"
MAX_TEXT = 2 << 20                       # release description, checksums
MAX_INSTALLER = 600 << 20
_INSTALLER = re.compile(r"AirBridge[\w.-]*\.exe", re.IGNORECASE)
_VERSION = re.compile(r"v?(\d{1,6}(?:\.\d{1,6}){1,3})(?:-([0-9A-Za-z.-]{1,40}))?(?:\+[0-9A-Za-z.-]*)?")

log = logging.getLogger("airbridge.updater")
_verified: Dict[Path, str] = {}          # installers checked by download(), and their SHA-256


class UpdateError(Exception):
    """The update was not downloaded or not started; the text is for the person."""


@dataclass(frozen=True)
class Update:
    version: str
    notes: str                           # Markdown written on GitHub: show it, don't trust it
    url: str                             # the installer, or the release page if can_install is False
    sha256: str = ""
    page: str = ""                       # the release page

    @property
    def can_install(self) -> bool:
        return bool(self.sha256)


# --------------------------------------------------------------------------- versions
def version_key(text: str) -> Optional[Tuple]:
    """Something to compare versions with (2.10 > 2.9, 2.2.0 > 2.2.0-beta.1), None if it isn't one."""
    match = _VERSION.fullmatch(text.strip())
    if not match:
        return None
    numbers = [int(part) for part in match[1].split(".")]
    numbers += [0] * (4 - len(numbers))
    # a finished version comes after its betas; numbers in a beta's name sort before words
    beta = tuple((0, int(part), "") if part.isdecimal() else (1, 0, part)
                 for part in match[2].split(".")) if match[2] else ()
    return tuple(numbers), not beta, beta


def newer(candidate: str, current: str) -> bool:
    first, second = version_key(candidate), version_key(current)
    return first is not None and second is not None and first > second


def installed_build() -> bool:
    """True for a copy set up by the installer, which leaves its uninstaller next to the app."""
    return bool(getattr(sys, "frozen", False)) and any(PROJECT_ROOT.glob("unins*.exe"))


# --------------------------------------------------------------------------- network
def url_allowed(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
            and any(host == name or host.endswith("." + name)
                    for name in ("github.com", "githubusercontent.com")))


def _open(url: str, allowed: Callable[[str], bool], timeout: float):
    class CheckedRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not allowed(newurl):
                raise UpdateError(tr("The download led to an unknown address."))
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if not allowed(url):
        raise UpdateError(tr("The download led to an unknown address."))
    request = urllib.request.Request(url, headers={"User-Agent": "AirBridge", "Accept": "*/*"})
    return urllib.request.build_opener(CheckedRedirects).open(request, timeout=timeout)


def _read_text(url: str, allowed: Callable[[str], bool]) -> str:
    with _open(url, allowed, 15) as response:
        data = response.read(MAX_TEXT + 1)
    if len(data) > MAX_TEXT:
        raise UpdateError(tr("The answer from GitHub is too large."))
    return data.decode("utf-8-sig")


def _sum_for(sums: str, name: str) -> str:
    """The SHA-256 of a file in the output of sha256sum; "" if missing or given twice differently."""
    found = set()
    for line in sums.splitlines():                       # no pattern over all of it: it could hang
        digest, rest = (line.split(None, 1) + ["", ""])[:2]
        if rest.strip().removeprefix("*") == name and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            found.add(digest.lower())
    return found.pop() if len(found) == 1 else ""


# --------------------------------------------------------------------------- the three steps
def check(*, api: str = LATEST, allowed: Callable[[str], bool] = url_allowed, current: str = __version__,
          installed: Optional[bool] = None) -> Optional[Update]:
    """A newer release, or None: also when there is no internet.  Blocking; never raises."""
    try:
        release = json.loads(_read_text(api, allowed))
        tag = str(release["tag_name"])
        if release.get("draft") or release.get("prerelease") or not newer(tag, current):
            return None
        version = tag.strip().lstrip("v")
        page = f"https://github.com/{REPOSITORY}/releases/tag/{urllib.parse.quote(tag.strip())}"
        notes = str(release.get("body") or "")[:20000]
        by_hand = Update(version, notes, page, "", page)
        if not (installed_build() if installed is None else installed):
            return by_hand
        assets = {str(asset["name"]): str(asset["browser_download_url"])
                  for asset in release.get("assets", [])}
        installers = [name for name in assets if _INSTALLER.fullmatch(name)]
        if len(installers) != 1 or SUMS not in assets or not allowed(assets[installers[0]]):
            return by_hand
        sha256 = _sum_for(_read_text(assets[SUMS], allowed), installers[0])
        return Update(version, notes, assets[installers[0]], sha256, page) if sha256 else by_hand
    except Exception as exc:  # noqa: BLE001 - looking for updates must never disturb anybody
        log.info("could not look for updates (%s)", type(exc).__name__)
        return None


def download(update: Update, progress: Optional[Callable[[int, int], None]] = None, *,
             allowed: Callable[[str], bool] = url_allowed) -> Path:
    """Get and check the installer.  Raises UpdateError with a text for the person.  Blocking.

    ``progress(done, total)`` in bytes, total 0 if unknown; an exception from it cancels.
    """
    if not update.can_install or version_key(update.version) is None:
        raise UpdateError(tr("This update has to be installed by hand from its page on GitHub."))
    target = APP_DIR / "updates" / f"AirBridge-{update.version}-setup.exe"       # our name, not the server's
    part = target.with_suffix(".part")
    _verified.pop(target, None)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        for old in target.parent.glob("AirBridge-*"):
            old.unlink(missing_ok=True)
        digest, done = hashlib.sha256(), 0
        with _open(update.url, allowed, 30) as response, open(part, "wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            while total <= MAX_INSTALLER:
                block = response.read(256 * 1024)
                if not block:
                    break
                done += len(block)
                if done > MAX_INSTALLER:
                    break
                digest.update(block)
                out.write(block)
                if progress:
                    progress(done, total)
        if max(done, total) > MAX_INSTALLER:
            raise UpdateError(tr("The download is far too large, so it was stopped."))
        if digest.hexdigest() != update.sha256.lower():
            raise UpdateError(tr("The download is damaged or was changed. "
                                 "It was deleted and nothing was installed."))
        os.replace(part, target)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        log.info("update not downloaded (%s)", type(exc).__name__)
        raise UpdateError(tr("The update could not be downloaded. Try again later.")) from exc
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
    _verified[target] = update.sha256.lower()
    return target


def install(path: Path) -> bool:
    """Start an installer that download() has checked.  True = started: quit the app now.  Never raises."""
    path = Path(path)
    try:
        expected = _verified.get(path)
        with open(path, "rb") as file:                   # again: the file may have waited here for days
            actual = hashlib.file_digest(file, "sha256").hexdigest()
        if not expected or actual != expected:
            log.warning("the update was not started: it is not the file that was checked")
            return False
        os.startfile(str(path), "open", "/SILENT /SP- /NORESTART /CLOSEAPPLICATIONS")
        return True
    except OSError as exc:
        log.warning("the update was not started (%s)", type(exc).__name__)
        return False
