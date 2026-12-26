"""What the window shows and the settings store about each device.  No logic, no Qt."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

IPAD, TV, BROWSER = "ipad", "tv", "browser"                      # Device.kind
MIRROR, EXTEND, WINDOW = "mirror", "extend", "window"            # Device.show
FAST, BALANCED, SHARP, CUSTOM = "fast", "balanced", "sharp", "custom"      # Device.picture

# DeviceView.state
OFFLINE = "offline"            # not seen: app closed, other network, TV off
READY = "ready"                # can be connected now
CONNECTING = "connecting"
LIVE = "live"
PAUSED = "paused"
ERROR = "error"                # the last try ended with an error; detail says why

# DeviceView.error_kind: what the window can offer to do about it
ERR_PASSWORD, ERR_UNPAIRED, ERR_FIREWALL, ERR_DRIVER, ERR_ENCODER, ERR_UPDATE, ERR_NETWORK = (
    "password", "unpaired", "firewall", "driver", "encoder", "update", "network")


@dataclass
class Device:
    """A known device and its own choices; stored in settings.json."""
    id: str                                  # "ipad:<app id>", "tv:<address>" or "browser"
    kind: str
    name: str
    model: str = ""                          # "iPad (A16)", "Apple TV 4K (gen 3)"
    address: str = ""                        # last IPv4 address
    secret: str = ""                         # iPad only: protected with secretstore.protect
    show: str = EXTEND
    window: str = ""                         # show == window: "program.exe|title" last chosen
    monitor: str = ""                        # show == mirror: \\\\.\\DISPLAYn, "" = main display
    picture: str = BALANCED
    max_height: int = 1080                   # for picture == custom: 720 | 1080 | 1440 | 2160 | 0 = own size
    fps: int = 60                            #   30 | 60 | 120
    bitrate_mbps: int = 20                   #   2..80
    touch: bool = False                      # iPad only: may control this PC
    sound: bool = False                      # on a TV experimental
    share_out: bool = False                  # iPad only: gets what is copied here, and files
    share_in: bool = False                   # iPad only: may send its clipboard and files here
    auto: bool = True                        # connect as soon as its app is open
    delay: str = "normal"                    # TV only: settings.DELAYS
    width: int = 0                           # its screen in pixels, 0 = not known yet
    height: int = 0
    refresh: int = 60
    hevc: bool = False
    scale: int = 0                           # Windows scaling of its extra screen in %, 0 = automatic
    position: Optional[List[int]] = None     # top left of its extra screen, main display = 0, 0


@dataclass
class Stats:
    fps: float = 0.0
    mbps: float = 0.0
    delay_ms: float = 0.0                    # iPad: capture to shown and answered; TV: capture to sent
    width: int = 0
    height: int = 0
    codec: str = ""                          # "H.264" | "HEVC"
    encoder: str = ""                        # "NVIDIA" | "AMD" | "Intel" | "Windows" | "Software"


@dataclass
class History:
    """How the picture ran since the device was connected.  Numbers only, for "Report how it runs"."""
    seconds: float = 0.0                     # with a picture
    slow: float = 0.0                        # of these, with less than nine tenths of the wanted rate
    wanted_fps: int = 0
    lowest_fps: Optional[float] = None       # None = nothing measured yet; 0 is a picture that stood still
    lowest_kbps: int = 0                     # the encoder had to go down to this
    wanted_kbps: int = 0
    longest_delay_ms: float = 0.0
    interruptions: int = 0                   # the picture ended without a word from this PC
    routes: Tuple[str, ...] = ()
    last: Stats = field(default_factory=Stats)
    fps_sum: float = 0.0
    delay_sum: float = 0.0

    WARM_UP = 3.0                            # seconds that say nothing yet

    def add(self, seconds: float, stats: Stats, wanted_fps: int, kbps: int, wanted_kbps: int, route: str) -> None:
        self.wanted_fps, self.wanted_kbps, self.last = wanted_fps, wanted_kbps, stats
        if route and route not in self.routes:
            self.routes += (route,)
        early = self.seconds < self.WARM_UP
        self.seconds += seconds
        self.fps_sum += stats.fps * seconds
        self.delay_sum += stats.delay_ms * seconds
        if early:
            return
        self.slow += seconds if stats.fps < 0.9 * wanted_fps else 0.0
        self.lowest_fps = stats.fps if self.lowest_fps is None else min(self.lowest_fps, stats.fps)
        self.lowest_kbps = min(self.lowest_kbps or kbps, kbps) if kbps else self.lowest_kbps
        self.longest_delay_ms = max(self.longest_delay_ms, stats.delay_ms)

    @property
    def fps(self) -> float:
        return self.fps_sum / self.seconds if self.seconds else 0.0

    @property
    def delay_ms(self) -> float:
        return self.delay_sum / self.seconds if self.seconds else 0.0


@dataclass(frozen=True)
class Transfer:
    """A file on its way to or from an iPad, or one that has arrived."""
    number: int
    name: str
    out: bool                                # to the iPad
    size: int
    done: int
    state: str                               # "waiting" | "running" | "done" | "failed" | "cancelled"
    detail: str = ""                         # why it failed
    path: str = ""                           # where it was saved on this PC


@dataclass
class DeviceView:
    """One device as the window shows it.  A snapshot: read it, never change it."""
    device: Device
    state: str = OFFLINE
    detail: str = ""                         # a sentence for the person, may be empty
    error_kind: str = ""
    route: str = ""                          # "Wi-Fi" | "Cable" | "AirPlay" | "Safari", "" = none now
    stats: Stats = field(default_factory=Stats)
    screen: str = ""                         # \\\\.\\DISPLAYn being sent
    rect: Optional[Tuple[int, int, int, int]] = None    # x, y, width, height of its extra screen
    live_since: float = 0.0                  # time.monotonic()
    paired: bool = True
    can_share: bool = False                  # an iPad whose open app knows the clipboard and files
    transfers: Tuple[Transfer, ...] = ()
    history: Optional[History] = None        # None = it has not shown a picture yet

    @property
    def id(self) -> str:
        return self.device.id

    @property
    def active(self) -> bool:
        return self.state in (CONNECTING, LIVE, PAUSED)


@dataclass
class Found:
    """A device in the network that has not been added yet."""
    id: str
    kind: str
    name: str
    address: str = ""
    model: str = ""
    detail: str = ""                         # e.g. "Has an older AirBridge app"
    old: bool = False                        # its app is too old for this PC and must be updated
    asking: bool = False                     # by cable: the iPad itself asks the person, there is no code


@dataclass
class WindowInfo:
    handle: int
    title: str
    program: str                             # "notepad.exe"
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0

    @property
    def key(self) -> str:
        return f"{self.program}|{self.title}"


@dataclass
class Check:
    """One line of "Check my setup"."""
    id: str
    title: str
    ok: Optional[bool]                       # None = could not be checked, or only a note
    text: str
    fix_label: str = ""                      # "" = nothing to press
    fix: str = ""                            # what to do: "driver" | "firewall" | "url:https://..." | "add" ...
