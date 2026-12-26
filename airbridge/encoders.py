"""Which video encoders work on this PC, and which one to use.

Every kind is really tried with a short test encode, because a plugin that lists an encoder says
nothing about old drivers or a card that is switched off.  The result is kept while AirBridge runs.

Each kind is looked for in a process of its own, so that a driver that crashes takes only itself along.
A kind that crashed is avoided from then on: Intel's, whose fault is known, until its driver or AirBridge
changes, the others until AirBridge starts anew.
"""
from __future__ import annotations

import ctypes
import json
import logging
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from airbridge import __version__
from airbridge.paths import APP_DIR

log = logging.getLogger("airbridge")

NAMES = {"nvenc": "NVIDIA", "amf": "AMD", "qsv": "Intel", "mf": "Windows", "software": "Software"}
# GStreamer elements of each kind; a second graphics card of the same make has "deviceN" in the name
ELEMENTS = {"nvenc": ("nvd3d11h264", "nvd3d11h265"), "amf": ("amfh264", "amfh265"),
            "qsv": ("qsvh264", "qsvh265"), "mf": ("mfh264", "mfh265"), "software": ("openh264", "")}

TEST_SIZE = (1920, 1080)
TEST_FRAMES = 60
TEST_SECONDS = 10.0                  # a driver that takes longer is not usable

HARDWARE = ("nvenc", "amf", "qsv")
MAKERS = {"nvenc": 0x10DE, "amf": 0x1002, "qsv": 0x8086}
# Intel's drivers for the Core Ultra and Arc chips before this one damage the memory of a program that asks them
# what they can encode, which GStreamer's plugin does as soon as it is loaded: about every third start ends with
# 0xC0000374.  https://github.com/intel/vpl-gpu-rt/issues/383, https://github.com/Eyevinn/strom/issues/1163
# (32.0.101.7xxx is the driver of the older chips, which are not affected.)
INTEL_FAULT = ((32, 0, 101, 8000), (32, 0, 101, 9033))


class NoEncoder(RuntimeError):
    """No encoder on this PC can do what was asked; the text is for the person."""


class HelperCrashed(RuntimeError):
    """The helper was ended by a fault while it looked for or tried an encoder."""


@dataclass(frozen=True)
class Encoder:
    id: str                          # "nvenc" | "amf" | "qsv" | "mf" | "software"
    name: str                        # "NVIDIA" | "AMD" | "Intel" | "Windows" | "Software"
    hevc: bool
    max_fps: int
    # Filled in by available(); empty = the first card of that make
    h264_element: str = ""
    hevc_element: str = ""
    gpu: Tuple[int, int] = (0, 0)    # vendor and device number of its graphics card, zeros = none

    def element(self, hevc: bool) -> str:
        own = self.hevc_element if hevc else self.h264_element
        return own or ELEMENTS[self.id][1 if hevc else 0] + "enc"


NVENC = Encoder("nvenc", NAMES["nvenc"], True, 120)


# --------------------------------------------------------------------------- graphics cards
@dataclass(frozen=True)
class Output:
    device: str                      # \\.\DISPLAYn
    monitor: int                     # HMONITOR
    turned: bool                     # Windows turns its picture (portrait or upside down)
    primary: bool


@dataclass(frozen=True)
class Gpu:
    luid: int
    vendor: int
    device: int
    name: str
    outputs: Tuple[Output, ...] = ()
    driver: str = ""                 # its version, "" = not known

    @property
    def model(self) -> Tuple[int, int]:
        return self.vendor, self.device


class _AdapterDesc(ctypes.Structure):
    _fields_ = [("Description", wintypes.WCHAR * 128), ("VendorId", wintypes.UINT),
                ("DeviceId", wintypes.UINT), ("SubSysId", wintypes.UINT), ("Revision", wintypes.UINT),
                ("VideoMemory", ctypes.c_size_t),
                ("SystemMemory", ctypes.c_size_t), ("SharedMemory", ctypes.c_size_t),
                ("Luid", ctypes.c_int64), ("Flags", wintypes.UINT)]


class _OutputDesc(ctypes.Structure):
    _fields_ = [("DeviceName", wintypes.WCHAR * 32), ("Rect", wintypes.RECT), ("Attached", wintypes.BOOL),
                ("Rotation", ctypes.c_int), ("Monitor", ctypes.c_void_p)]


_DXGI_DEVICE = (ctypes.c_ubyte * 16)(0xFA, 0x77, 0xEC, 0x54, 0x77, 0x13, 0xE6, 0x44,
                                     0x8C, 0x32, 0x88, 0xFD, 0x5F, 0x44, 0xC8, 0x4C)
_FACTORY1 = (ctypes.c_ubyte * 16)(0x78, 0xAE, 0x0A, 0x77, 0x6F, 0xF2, 0xBA, 0x4D,
                                  0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87)


def _method(obj: ctypes.c_void_p, slot: int, *types):
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    function = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[slot])
    return lambda *args: function(obj, *args)


def gpus() -> List[Gpu]:
    """The graphics cards and their screens as they are now (a fresh look, about 1 ms).

    A virtual display shows up as a card of its own, with the maker and model of the real one.
    """
    found: List[Gpu] = []
    factory = ctypes.c_void_p()
    try:
        if ctypes.WinDLL("dxgi").CreateDXGIFactory1(_FACTORY1, ctypes.byref(factory)) < 0:
            return found
    except (OSError, AttributeError):
        return found
    out = ctypes.POINTER(ctypes.c_void_p)
    try:
        for index in range(32):                     # slot 12 = EnumAdapters1
            adapter = ctypes.c_void_p()
            if _method(factory, 12, wintypes.UINT, out)(index, ctypes.byref(adapter)) < 0:
                break
            try:
                desc = _AdapterDesc()
                if _method(adapter, 10, ctypes.c_void_p)(ctypes.byref(desc)) < 0 or _is_software(desc):
                    continue
                found.append(Gpu(desc.Luid, desc.VendorId, desc.DeviceId, desc.Description,
                                 _outputs(adapter), _driver(adapter)))
            finally:
                _method(adapter, 2)()
    finally:
        _method(factory, 2)()
    return found


def _driver(adapter: ctypes.c_void_p) -> str:
    version = ctypes.c_uint64()                     # slot 9 = CheckInterfaceSupport
    check = _method(adapter, 9, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64))
    if check(ctypes.byref(_DXGI_DEVICE), ctypes.byref(version)) < 0:
        return ""
    return ".".join(str(version.value >> shift & 0xFFFF) for shift in (48, 32, 16, 0))


def _is_software(desc: _AdapterDesc) -> bool:
    return bool(desc.Flags & 2) or (desc.VendorId, desc.DeviceId) == (0x1414, 0x8C)     # Basic Render Driver


def _outputs(adapter: ctypes.c_void_p) -> Tuple[Output, ...]:
    found = []
    for index in range(32):
        output = ctypes.c_void_p()
        enum_outputs = _method(adapter, 7, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
        if enum_outputs(index, ctypes.byref(output)) < 0:
            break
        desc = _OutputDesc()
        if _method(output, 7, ctypes.c_void_p)(ctypes.byref(desc)) >= 0 and desc.Attached:
            found.append(Output(desc.DeviceName, desc.Monitor or 0, desc.Rotation in (2, 3, 4),
                                desc.Rect.left == 0 and desc.Rect.top == 0))
        _method(output, 2)()
    return tuple(found)


def find_screen(monitor_handle: Optional[int] = None,
                monitor_index: int = -1) -> Tuple[Optional[Gpu], Optional[Output]]:
    """The screen, by handle or else by index (-1 = main display), and the card it hangs on."""
    screens = [(gpu, output) for gpu in gpus() for output in gpu.outputs]
    if monitor_handle:
        matches = [pair for pair in screens if pair[1].monitor == int(monitor_handle)]
    elif monitor_index >= 0:
        matches = screens[monitor_index:monitor_index + 1]
    else:
        matches = [pair for pair in screens if pair[1].primary]
    return matches[0] if matches else (None, None)


# --------------------------------------------------------------------------- trying them
_lock = threading.Lock()
_known: Optional[List[Encoder]] = None
_problems: Dict[str, str] = {}
_crashes: Dict[str, List[float]] = {}        # when, while AirBridge runs, by encoder id
CRASH_SPAN = 600.0                   # seconds
_MEMORY = "encoders.json"            # {encoder id: the driver and AirBridge it crashed with}
_memory_lock = threading.Lock()
_off: Set[str] = set()               # the others that crashed, until AirBridge starts anew


# ------------------------------------------------------------------ those that crash
def _remembered() -> Dict[str, str]:
    try:
        kept = json.loads((APP_DIR / _MEMORY).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(kind): str(setup) for kind, setup in kept.items()} if isinstance(kept, dict) else {}


def _setup(kind: str, cards: List[Gpu]) -> str:
    drivers = sorted({card.driver for card in cards if card.vendor == MAKERS.get(kind)})
    return f"AirBridge {__version__}, driver {' and '.join(drivers) or 'unknown'}"


def _avoid(kind: str, cards: List[Gpu]) -> None:
    with _memory_lock:
        kept = _remembered()
        kept[kind] = _setup(kind, cards)
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            fresh = APP_DIR / (_MEMORY + ".new")
            fresh.write_text(json.dumps(kept, indent=2), encoding="utf-8")
            fresh.replace(APP_DIR / _MEMORY)
        except OSError as exc:
            log.warning("the encoder that crashed could not be remembered (%s)", exc)


def _faulty_driver(cards: List[Gpu]) -> str:
    """The version of an Intel driver that is known to crash, "" if there is none."""
    for card in cards:
        parts = tuple(int(part) for part in card.driver.split(".") if part.isdigit())
        if card.vendor == MAKERS["qsv"] and INTEL_FAULT[0] <= parts < INTEL_FAULT[1]:
            return card.driver
    return ""


def avoided(cards: Optional[List[Gpu]] = None) -> Dict[str, str]:
    """The encoders that are left alone because they crash here, and why, by encoder id."""
    cards = gpus() if cards is None else cards
    kept = _remembered()
    found = {kind: "it crashed" for kind in (*HARDWARE, "mf") if kind in _off or
             kept.get(kind) == _setup(kind, cards)}
    faulty = _faulty_driver(cards)
    if faulty:
        found["qsv"] = f"driver {faulty} is known to crash"
    return found


def crashes() -> Dict[str, int]:
    """How often the helper crashed since AirBridge started, by encoder id ("" = without one)."""
    return {kind: len(times) for kind, times in _crashes.items()}


def _crashed(kind: str, cards: Optional[List[Gpu]] = None) -> None:
    """Count a crash.  Two within CRASH_SPAN, or the first of Intel's, are enough to use something else."""
    now = time.monotonic()
    times = _crashes.setdefault(kind, [])
    times.append(now)
    log.warning("the capture helper crashed (%s)", NAMES.get(kind, "no encoder"))
    if kind == "qsv":
        _off.add(kind)
        _avoid(kind, gpus() if cards is None else cards)
    elif kind in NAMES and kind != "software" and len([at for at in times if now - at < CRASH_SPAN]) > 1:
        _off.add(kind)


def crashed_in_use(kind: str) -> None:
    """The helper crashed while it sent a picture: look anew, without this kind if it is to be avoided."""
    global _known
    before = avoided()               # with it in there already, nothing else works on this PC
    _crashed(kind)
    if kind in avoided() and kind not in before:
        with _lock:
            _known = None


# ------------------------------------------------------------------ what works
def available(refresh: bool = False) -> List[Encoder]:
    """The encoders that work here, best first.  The first call takes about 2 s: not for the UI thread.

    "mf" (Windows' own way to the graphics card) is slow to look up and only tried when no other
    hardware encoder works, or when choose() is asked for it.
    """
    global _known
    with _lock:
        if not _known or refresh:        # also when none worked: the driver may not have been ready yet
            _known = _probe()
        return list(_known)


def problems() -> Dict[str, str]:
    """Why an encoder that this PC seems to have did not work, by encoder id (for the setup check)."""
    return dict(_problems)


def choose(hevc: bool = False, encoder_id: str = "", monitor_handle: Optional[int] = None) -> Encoder:
    """The encoder to use: the wanted one if it works, else the best.

    With monitor_handle the graphics card that owns this screen is preferred (no detour through memory).
    """
    usable = available()
    if not usable:
        raise NoEncoder("This PC has no working video encoder. Update the graphics driver and try again.")
    if encoder_id == "mf" and not any(encoder.id == "mf" for encoder in usable):
        usable = _add_media_foundation()
    wanted = [encoder for encoder in usable if encoder.id == encoder_id]
    fitting = [encoder for encoder in (wanted or usable) if encoder.hevc or not hevc]
    if not fitting:
        raise NoEncoder("This PC cannot encode HEVC video. Use H.264 instead.")
    gpu = find_screen(monitor_handle)[0] if monitor_handle else None
    return _best_first(fitting, gpu)[0]


def _best_first(encoders: List[Encoder], screen_gpu: Optional[Gpu]) -> List[Encoder]:
    order = list(NAMES)

    def rank(encoder: Encoder) -> Tuple[int, bool, int]:
        group = {"mf": 1, "software": 2}.get(encoder.id, 0)
        elsewhere = screen_gpu is not None and encoder.gpu != screen_gpu.model
        return group, elsewhere, order.index(encoder.id)

    return sorted(encoders, key=rank)


def _probe() -> List[Encoder]:
    _problems.clear()
    cards = gpus()
    models = {gpu.luid: gpu.model for gpu in cards}
    main = next((gpu for gpu in cards if any(output.primary for output in gpu.outputs)), None)
    software: List[Tuple[str, int]] = []
    for _ in range(2):
        try:
            software = _list_elements("software")    # first and alone: it may have to fill the plugin cache
            break
        except HelperCrashed as exc:
            _crashed("software", cards)
            _problems["software"] = str(exc)
        except (OSError, subprocess.SubprocessError) as exc:
            _problems["helper"] = f"{type(exc).__name__}: {exc}"
            return []
    bad = avoided(cards)
    for kind, reason in bad.items():
        _problems[kind] = reason
    with ThreadPoolExecutor(len(HARDWARE)) as threads:
        results = list(threads.map(lambda kind: _look(kind, models, cards),
                                   [kind for kind in HARDWARE if kind not in bad]))
    if not any(results) and "mf" not in bad:
        results.append(_look("mf", models, cards))
    if software:
        results.append(_look("software", models, cards, software))   # alone: its speed is the processor's
    if not any(results):                             # better one that crashes now and then than no picture
        for kind in avoided(cards):
            results.append(_look(kind, models, cards, tries=2))
    return _best_first([encoder for encoder in results if encoder], main)


def _look(kind: str, models: Dict[int, Tuple[int, int]], cards: List[Gpu],
          elements: Optional[List[Tuple[str, int]]] = None, tries: int = 0) -> Optional[Encoder]:
    """Find and try the encoder of one kind; after a crash once more, except Intel's (Windows' way is next)."""
    for _ in range(tries or (1 if kind == "qsv" else 2)):
        try:
            return _try_kind(kind, _list_elements(kind) if elements is None else elements, models)
        except HelperCrashed as exc:
            _crashed(kind, cards)
            _problems[kind] = str(exc)
        except (OSError, subprocess.SubprocessError) as exc:
            _problems[kind] = f"{type(exc).__name__}: {exc}"
            return None
    return None


def _add_media_foundation() -> List[Encoder]:
    global _known
    with _lock:
        known = list(_known or [])
        if "mf" not in _problems and not any(encoder.id == "mf" for encoder in known):
            cards = gpus()
            extra = _look("mf", {gpu.luid: gpu.model for gpu in cards}, cards)
            if extra:
                software = [encoder for encoder in known if encoder.id == "software"]
                known = [encoder for encoder in known if encoder.id != "software"] + [extra] + software
                _known = known
            else:
                _problems.setdefault("mf", "not on this PC")     # do not look again
        return list(known)


def _list_elements(kind: str) -> List[Tuple[str, int]]:
    """(element, LUID of its card) of one kind as the helper sees them, in a process that touches no other."""
    from airbridge.capture import helper_environment, helper_path, is_crash
    done = subprocess.run([str(helper_path()), "--encoders", kind], env=helper_environment(kind == "qsv"),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if is_crash(done.returncode):
        raise HelperCrashed(f"the helper crashed while looking for it ({done.returncode & 0xFFFFFFFF:#010x})")
    return parse_elements(done.stdout.decode("utf-8", "replace"))


def parse_elements(text: str) -> List[Tuple[str, int]]:
    found = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
            found.append((parts[0], int(parts[1])))
    return found


def _candidates(kind: str, codec: int, elements: List[Tuple[str, int]]) -> List[Tuple[str, int]]:
    prefix = ELEMENTS[kind][codec]
    if not prefix:
        return []
    names = [(name, luid) for name, luid in elements
             if name == prefix + "enc" or (name.startswith(prefix + "device") and name.endswith("enc"))]
    if kind == "mf":                 # without a card it is Microsoft's slow software encoder
        names = [(name, luid) for name, luid in names if luid]
    return names


def _try_kind(kind: str, elements: List[Tuple[str, int]],
              models: Dict[int, Tuple[int, int]]) -> Optional[Encoder]:
    for name, luid in _candidates(kind, 0, elements):
        fps = _test_encode(Encoder(kind, NAMES[kind], False, 60, h264_element=name), False)
        if fps <= 0:
            continue
        hevc = next((other for other, other_luid in _candidates(kind, 1, elements) if other_luid == luid), "")
        if hevc and _test_encode(Encoder(kind, NAMES[kind], True, 60, name, hevc), True) <= 0:
            hevc = ""
        return Encoder(kind, NAMES[kind], bool(hevc), _comfortable_fps(kind, fps), name, hevc,
                       models.get(luid, (0, 0)))
    return None


def _comfortable_fps(kind: str, measured: float) -> int:
    """What it can keep up with at 1080p.  Software stops at 60: 120 would eat the whole processor."""
    if kind == "software":
        return 60 if measured >= 75 else 30
    return 120 if measured >= 110 else 60


def _test_encode(encoder: Encoder, hevc: bool) -> float:
    """Pictures a second in a short full-speed test, 0 = does not work."""
    from airbridge.capture import REC_LOG, REC_VCODEC, REC_VIDEO, CaptureProcess, speed_test_pipeline
    capture = CaptureProcess(speed_test_pipeline(*TEST_SIZE, TEST_FRAMES, encoder, hevc))
    frames, configured, first, last, log = 0, False, 0.0, 0.0, ""
    watchdog = threading.Timer(TEST_SECONDS, capture.kill)
    watchdog.daemon = True
    try:
        capture.start()
        watchdog.start()
        while True:
            record = capture.read_record()
            if record is None:
                break
            if record.type == REC_VCODEC:
                configured = True
            elif record.type == REC_VIDEO:
                last = time.monotonic()
                first = first or last
                frames += 1
            elif record.type == REC_LOG:
                text = record.payload.decode("utf-8", "replace")
                log = text if text.startswith("ERROR") else log
    except OSError as exc:
        log = f"{type(exc).__name__}: {exc}"
    finally:
        watchdog.cancel()
        capture.stop()
    if capture.crashed:              # also when all pictures came: it would crash while sending, too
        raise HelperCrashed(f"the helper crashed in the test encode ({capture.exit_code & 0xFFFFFFFF:#010x})")
    if not configured or frames < TEST_FRAMES // 2:
        _problems.setdefault(encoder.id, log or "the test encode gave no pictures")
        return 0.0
    return (frames - 1) / max(last - first, 1e-3)
