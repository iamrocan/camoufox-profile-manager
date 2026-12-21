"""Data models for the Camoufox profile management system."""

import re
import secrets
import string
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Characters used for short IDs, excluding visually confusing ones (0, o, 1, l, i).
_ID_ALPHABET = "".join(c for c in (string.ascii_lowercase + string.digits) if c not in "0o1li")


def generate_short_id(length: int = 8) -> str:
    """Generate a short, readable ID.

    Every character is random, drawn from an alphabet without visually confusing
    characters (0/o, 1/l/i), which gives 31**8 ≈ 8.5e11 possible IDs at the
    default length.

    This used to derive most of the ID from a microsecond timestamp and leave
    only two random characters. IDs minted in the same microsecond — which is
    what a bulk Excel import does — then had just 961 possible values, and
    because profiles are stored with INSERT OR REPLACE keyed on the ID, a
    collision silently overwrote an existing profile.
    """
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))


def generate_profile_id() -> str:
    """Generate a short ID for a profile."""
    return generate_short_id(8)


def generate_group_id() -> str:
    """Generate a short ID for a group."""
    return generate_short_id(8)


def generate_schedule_id() -> str:
    """Generate a short ID for a schedule."""
    return generate_short_id(8)


class ProfileStatus(str, Enum):
    """Profile status."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    BLOCKED = "blocked"
    MAINTENANCE = "maintenance"


class ProxyType(str, Enum):
    """Proxy protocol."""

    HTTP = "http"
    HTTPS = "https"
    SOCKS4 = "socks4"
    SOCKS5 = "socks5"


class PortMode(str, Enum):
    """How a sticky proxy picks its port on each launch."""

    INCREMENTAL = "incremental"  # Last port + 1, wrapping at the end of the range
    RANDOM = "random"  # Any port in the range


class FingerprintMode(str, Enum):
    """How a profile decides which machine it presents.

    PINNED is the original behaviour and stays the default: resolve the machine
    once and replay it, so the profile is the same computer every session. An
    account watching a profile change hardware between logins is the thing this
    was built to avoid.

    The two random modes are the opposite trade, for throwaway work: a
    different real device on every launch, so runs cannot be tied to each other
    by their hardware. They cost persistence -- nothing recognises the profile
    across sessions -- which is why they are opt-in and per profile.
    """

    PINNED = "pinned"  # Same machine every launch (default)
    RANDOM_OS = "random_os"  # New machine each launch, keeping the profile's OS
    RANDOM_ALL = "random_all"  # New machine each launch, OS included


class WebRTCMode(str, Enum):
    """WebRTC IP spoofing mode."""

    FORWARD = "forward"  # Forward the real IP
    REPLACE = "replace"  # Replace with the proxy IP
    REAL = "real"  # Use the real IP
    NONE = "none"  # Disable WebRTC


class ProxyConfig(BaseModel):
    """Proxy configuration."""

    type: ProxyType
    host: str = ""
    port: int = 0
    sticky: bool = False
    port_mode: PortMode = PortMode.INCREMENTAL
    username: str | None = None
    password: str | None = None
    country: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _split_legacy_server(cls, data: Any) -> Any:
        """Accept the old single ``server`` string as ``host`` plus ``port``.

        Covers old database rows, API callers still sending ``server`` and the
        Excel import. ``server`` is always removed from the input; explicit
        ``host``/``port`` win over it. The last colon splits, so ``[::1]:8080``
        keeps its host intact; a tail that is not all digits leaves port at 0.
        """
        if not isinstance(data, dict) or "server" not in data:
            return data
        data = dict(data)
        server = data.pop("server")
        if "host" in data or not isinstance(server, str):
            return data
        head, sep, tail = server.rpartition(":")
        if sep and tail.isdigit():
            data["host"], data["port"] = head, int(tail)
        else:
            data["host"] = server
            data.setdefault("port", 0)
        return data

    @property
    def server(self) -> str:
        """``host:port``, or just the host when no port is set."""
        return f"{self.host}:{self.port}" if self.port else self.host

    @property
    def port_range(self) -> tuple[int, int]:
        """The sticky range: ``port`` to ``port + 9999``, capped at the last TCP port."""
        return (self.port, min(self.port + 9999, 65535))

    def to_camoufox_format(self) -> dict[str, str]:
        """Convert to the proxy dict Camoufox/Playwright expects."""
        config = {"server": f"{self.type.value}://{self.server}"}
        if self.username:
            config["username"] = self.username
        if self.password:
            config["password"] = self.password
        return config


def next_sticky_port(proxy: ProxyConfig | None, last_port: int | None) -> int | None:
    """The sticky port a launch should use, or ``None`` to keep the configured one.

    ``None`` means no proxy, a rotating proxy, or a proxy with no port (an old
    profile saved as a bare host has no range to draw from). Incremental takes
    ``last_port + 1``, wrapping at the end of the range; a ``last_port`` outside
    the range, or none yet, starts at the range start. Random draws anywhere in
    the range. ``port_mode`` is compared with ``==`` because storage hands back
    a plain string, not the enum member.
    """
    if proxy is None or not proxy.sticky or not 0 < proxy.port <= 65535:
        return None
    start, end = proxy.port_range
    if proxy.port_mode == PortMode.RANDOM:
        return start + secrets.randbelow(end - start + 1)
    if last_port is None or not start <= last_port < end:
        return start
    return last_port + 1


class BrowserSettings(BaseModel):
    """Browser fingerprint and behaviour settings.

    High-level fields (os, screen, languages, fonts) are handed to Camoufox,
    which generates a consistent fingerprint. Only explicit overrides that
    Camoufox cannot derive on its own are emitted via :meth:`to_camoufox_config`.
    """

    # Base settings
    os: str = "windows"  # windows, linux, macos
    screen: str = "1920x1080"
    user_agent: str | None = None
    languages: list[str] = ["en-US", "en"]
    timezone: str | None = None
    locale: str | None = None

    # Browser window size
    window_width: int | None = 1280
    window_height: int | None = 720

    # Geolocation
    geolocation: dict[str, float] | None = None

    # WebRTC
    webrtc_mode: WebRTCMode = WebRTCMode.REPLACE
    webrtc_public_ip: str | None = None
    webrtc_local_ips: list[str] | None = None

    # Device characteristics
    hardware_concurrency: int | None = None
    device_memory: int | None = None
    max_touch_points: int = 0

    # Fingerprint noise preferences. Camoufox applies canvas/WebGL/audio spoofing
    # itself; these flags are stored intent and are not forwarded as config keys.
    canvas_noise: bool = True
    webgl_noise: bool = True
    audio_noise: bool = True

    # Make the canvas reproducible across launches instead of randomised per
    # session. Off by default: it trades cross-site unlinkability for a canvas
    # that behaves like real hardware. See to_camoufox_launch_options().
    stable_canvas: bool = False

    # Fonts
    fonts: list[str] | None = None

    def has_geography(self) -> bool:
        """Whether this profile states where it is instead of following its proxy."""
        return bool(self.timezone or self.geolocation)

    def clear_geography(self) -> bool:
        """Drop the stated location so the proxy's exit address supplies it again.

        Only the two fields Camoufox derives from that address. Languages and
        locale are left alone: they are not geography — Camoufox applies them
        after its IP lookup regardless, and an English browser is unremarkable
        from any country — so clearing them would change the profile's identity
        rather than free it to follow the proxy.
        """
        if not self.has_geography():
            return False
        self.timezone = None
        self.geolocation = None
        return True

    def to_camoufox_config(self) -> dict[str, Any]:
        """Build Camoufox ``config`` property overrides.

        Only values Camoufox does not derive itself are included; the browser's
        own generator owns user-agent, WebGL, canvas and audio to keep the
        fingerprint internally consistent.
        """
        config: dict[str, Any] = {}
        if self.geolocation:
            config["geolocation:latitude"] = self.geolocation["lat"]
            config["geolocation:longitude"] = self.geolocation["lon"]
            if "accuracy" in self.geolocation:
                config["geolocation:accuracy"] = self.geolocation["accuracy"]
        if self.timezone:
            config["timezone"] = self.timezone
        if self.hardware_concurrency:
            config["navigator.hardwareConcurrency"] = self.hardware_concurrency
        if self.max_touch_points:
            config["navigator.maxTouchPoints"] = self.max_touch_points
        # webrtc_local_ips is intentionally not emitted. The webrtc:localipv4 key
        # does exist, but setting it replaces the mDNS candidate a real Firefox
        # sends with a literal address. Leaving it alone keeps the real behaviour.
        if self.webrtc_public_ip:
            config["webrtc:ipv4"] = self.webrtc_public_ip
        return config


# What a finding means, defined here because both the live check and the record
# kept on a profile carry one — two definitions would be two types for the same
# value in the same API response.
Level = Literal["error", "warning", "info"]


class ProxyCheckFinding(BaseModel):
    """One thing worth telling the user about this proxy and this profile."""

    level: Level
    field: str
    message: str


class ProxyCheckRecord(BaseModel):
    """The last answer a profile's proxy gave, kept so the list can show it.

    Deliberately smaller than the live check: no coordinates, because the list
    shows where the proxy comes out, not where on the map. Whether the dot is
    green, amber or red is derived from `reachable` and the findings rather than
    stored, so an old row cannot disagree with the rules that read it.
    """

    checked_at: datetime
    reachable: bool
    error: str | None = None
    latency_ms: int | None = None
    ip: str | None = None
    country: str | None = None
    timezone: str | None = None
    findings: list[ProxyCheckFinding] = Field(default_factory=list)


ALLOWED_STARTUP_SCHEMES = ("http", "https")


def normalise_startup_url(raw: str | None) -> str | None:
    """Clean up a user-supplied startup URL, or refuse it.

    Returns None for anything blank, so clearing the field is just emptying it.

    Only http and https are allowed, and a bare host gets https:// put in front
    of it because that is what somebody typing "example.com" means. The refusal
    is the point of the function: this URL is navigated to automatically on
    every launch, with no click in between, so a javascript: URL would be
    arbitrary code running in the profile's own session and a file: one would
    read the disk of whoever launched it.
    """
    from urllib.parse import urlparse

    if raw is None:
        return None
    url = raw.strip()
    if not url:
        return None

    # A bare host or path is the common way to type one; assume the safe scheme
    # rather than refusing something that was never a scheme to begin with.
    if "://" not in url:
        if url.lower().startswith(("javascript:", "data:", "file:", "about:")):
            raise ValueError(
                f"{url.split(':', 1)[0]}: URLs are not allowed as a startup page"
            )
        url = f"https://{url}"

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_STARTUP_SCHEMES:
        raise ValueError(
            f"A startup URL must be http or https, not {parsed.scheme}:"
        )
    if not parsed.netloc:
        raise ValueError("That does not look like a URL")
    return url


class Profile(BaseModel):
    """Browser profile."""

    model_config = ConfigDict(use_enum_values=True)

    id: str = Field(default_factory=generate_profile_id)
    name: str
    group: str | None = None
    status: ProfileStatus = ProfileStatus.ACTIVE
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    last_used: datetime | None = None

    browser_settings: BrowserSettings = Field(default_factory=BrowserSettings)
    proxy: ProxyConfig | None = None
    # When True the launcher ignores `proxy` and starts the browser direct.
    # Set from the UI's "Pause proxy" menu item; the proxy_config itself is
    # kept so "Resume proxy" is a one-click put-back.
    proxy_paused: bool = False

    # Camoufox ships uBlock Origin and loads it unless told otherwise, so the
    # flag is the negative one and an existing profile keeps what it had.
    # Set from the UI's "Disable uBlock" menu item; takes effect on the next
    # launch, because Firefox loads its addons at startup and Playwright has no
    # way to unload one from a running browser.
    ublock_disabled: bool = False

    # Wipe this profile's browser data every time it closes, by any route: the
    # manager's close button, the window's X, a crash, and the mass close the
    # manager's own shutdown does. Off by default, and off for every profile
    # that existed before the column: a profile keeps its logins unless asked.
    # Configuration, so a save owns it — unlike wipe_pending below.
    clear_data_on_close: bool = False

    # Opens every site dark: the `prefers-color-scheme: dark` preference for
    # the sites that have their own dark theme, and the Dark Reader extension
    # recolouring the ones that do not. See core/dark_reader.py.
    #
    # On by default, including for profiles that existed before the column.
    # Worth knowing that this is a surface a page can read: Camoufox's own
    # default is Playwright's `no-override`, where the page sees whatever
    # the host is set to. Forcing dark means every profile answers dark
    # regardless of the machine -- which is an ordinary answer, about half
    # of real users, but it is an answer we are choosing rather than one
    # the host gave.
    force_dark_mode: bool = True

    # Opened in the first tab on every launch. None means Camoufox's own blank
    # page, which is what it has always done. Validated on the way in by
    # normalise_startup_url: this is replayed automatically every time the
    # profile starts, so the scheme it carries matters more than for a link
    # somebody has to click.
    startup_url: str | None = None
    extensions: list[str] = Field(default_factory=list)
    storage_path: str | None = None
    notes: str | None = None

    # The machine this profile pretends to be, resolved once on first launch and
    # replayed from then on so the profile does not look like new hardware every
    # session. See core/fingerprint_store.py for what is frozen and what is not.
    #
    # Ignored while fingerprint_mode is random: the pin is kept rather than
    # cleared, so turning randomisation off returns the profile to the machine
    # it had instead of drawing a new one.
    fingerprint: dict[str, Any] | None = None

    # Whether that pin is used at all. See FingerprintMode.
    fingerprint_mode: FingerprintMode = FingerprintMode.PINNED

    # The last time this profile's proxy was checked, so the list can show it
    # without checking again. Cleared when the proxy changes: an answer from the
    # old proxy says nothing about the new one.
    proxy_check: ProxyCheckRecord | None = None

    # The port the last sticky launch drew. Profile state, not proxy
    # configuration: the form rebuilds proxy_config from the fields it knows and
    # the API replaces it whole, so a counter inside it would reset on every
    # edit. Written only by set_launch_pin().
    sticky_port: int | None = None

    # A wipe that was started and has not been seen to finish. Set *before*
    # clearing and cleared only once the directory is gone, so a manager killed
    # mid-wipe leaves the mark standing without anything having to write it on
    # the way out -- which matters because in --desktop mode the server runs in
    # a daemon thread and closing the window can kill the process before its
    # shutdown runs. launch_browser() finishes the job before it opens.
    #
    # Profile state, not configuration, for the same reason as sticky_port:
    # written by its own setter, never by save_profile, so an edit made from a
    # stale copy cannot clear a wipe that is genuinely still owed.
    wipe_pending: bool = False

    # Optimistic-concurrency counter, bumped by every version-checked save. A
    # caller reads a profile, edits it, and writes back against the version it
    # read; a save that landed in between makes the write fail loudly instead of
    # reverting it. Storage bookkeeping rather than profile data, but the API
    # exposes it so a client editing a form can pass back the version it loaded.
    row_version: int = 0

    def effective_proxy(self) -> ProxyConfig | None:
        """The proxy as this launch should use it.

        The one place the drawn port is substituted, so the launch options, the
        local relay and the proxy check cannot disagree about which port is
        current. A copy: the stored proxy is left exactly as configured.
        """
        if self.proxy is None:
            return None
        if self.proxy.sticky and self.sticky_port:
            return self.proxy.model_copy(update={"port": self.sticky_port})
        return self.proxy

    def get_storage_path(self, base_path: str = "data/profiles") -> str:
        """Return (and lazily assign) the on-disk path for this profile's data."""
        if not self.storage_path:
            self.storage_path = f"{base_path}/profile_{self.id}"
        return self.storage_path

    def to_camoufox_launch_options(self) -> dict[str, Any]:
        """Build the keyword arguments passed to ``AsyncCamoufox``.

        Passes high-level constraints and lets Camoufox generate the fingerprint;
        does not inject a manual user-agent or WebGL renderer.
        """
        bs = self.browser_settings
        options: dict[str, Any] = {
            "os": bs.os,
            "locale": ",".join(bs.languages) if bs.languages else "en-US",
            "config": bs.to_camoufox_config(),
            "user_data_dir": self.get_storage_path(),
            "persistent_context": True,
            "humanize": True,
            "i_know_what_im_doing": True,
            # Let Camoufox derive geo/timezone from the proxy IP unless we set coordinates.
            "geoip": not bool(bs.geolocation),
        }
        # "none" fully disables WebRTC; other modes use Camoufox's default handling
        # (which reports the proxy's public IP when a proxy is set).
        if bs.webrtc_mode == WebRTCMode.NONE:
            options["block_webrtc"] = True
        if bs.stable_canvas:
            # Firefox's baseline fingerprinting protection randomises canvas image
            # export (toDataURL/toBlob, 2D and WebGL) per site and per session.
            # Turning it off makes the canvas reproducible, which is what a
            # long-lived profile needs — together with the pinned fonts:spacing_seed,
            # since text rendering follows that seed rather than the canvas path.
            #
            # The cost is deliberate: the canvas is then identical across sites,
            # exactly as real hardware behaves, so it can be correlated between
            # them. That is why this is per profile and off by default.
            options["firefox_user_prefs"] = {
                "privacy.baselineFingerprintingProtection": False,
            }
        if self.force_dark_mode:
            # Two halves, because neither does the job alone.
            #
            # The preference, for the sites that respect it: Camoufox merges
            # STOCK_MEDIA_DEFAULTS only for keys the caller did not pass, so
            # naming color_scheme replaces its "no-override" rather than
            # fighting it. A site with its own dark theme uses it, and uses the
            # one its designers built rather than a recoloured approximation.
            options["color_scheme"] = "dark"

            # And Dark Reader for everything else, which is most of the web.
            # None when it could not be fetched -- the preference alone is a
            # worse answer than both, and a far better one than not launching.
            from camoufox_pm.core.dark_reader import ensure_dark_reader

            addon = ensure_dark_reader()
            if addon:
                options.setdefault("addons", []).append(addon)
        if bs.window_width and bs.window_height:
            options["window"] = (bs.window_width, bs.window_height)
        if bs.fonts:
            options["fonts"] = bs.fonts
        if self.ublock_disabled:
            # Imported here rather than at module scope: these models are also
            # used by tooling that has no camoufox installed, and a missing
            # addon is not a reason to fail to describe a profile.
            try:
                from camoucat import DefaultAddons

                options["exclude_addons"] = [DefaultAddons.UBO]
            except ImportError:  # pragma: no cover - only without camoufox
                pass
        if (proxy := self.effective_proxy()) and not self.proxy_paused:
            options["proxy"] = proxy.to_camoufox_format()
        elif self.proxy and self.proxy_paused:
            # Omitting `proxy` from the launch options is not enough: Firefox
            # persists network.proxy.* in prefs.js between launches, so a
            # profile that was launched with a proxy once will keep using it
            # until something explicitly turns it off. Force type=0 (no proxy)
            # AND blank the per-protocol host/port keys that Playwright may
            # have persisted, so neither path keeps routing through the proxy.
            prefs = options.setdefault("firefox_user_prefs", {})
            prefs["network.proxy.type"] = 0
            prefs["network.proxy.http"] = ""
            prefs["network.proxy.http_port"] = 0
            prefs["network.proxy.ssl"] = ""
            prefs["network.proxy.ssl_port"] = 0
            prefs["network.proxy.socks"] = ""
            prefs["network.proxy.socks_port"] = 0
            prefs["network.proxy.share_proxy_settings"] = False
        return options


class ProfileGroup(BaseModel):
    """A group of profiles."""

    id: str = Field(default_factory=generate_group_id)
    name: str
    description: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    profile_count: int = 0


class UsageStats(BaseModel):
    """Profile usage record."""

    id: int | None = None
    profile_id: str
    action: str
    timestamp: datetime = Field(default_factory=datetime.now)
    duration: int | None = None  # seconds
    success: bool = True
    details: dict[str, Any] | None = None


class ProxyTestResult(BaseModel):
    """Result of testing a proxy."""

    proxy_id: str
    success: bool
    response_time: int | None = None  # milliseconds
    error_message: str | None = None
    ip_address: str | None = None
    country: str | None = None
    tested_at: datetime = Field(default_factory=datetime.now)


class SystemStatus(BaseModel):
    """System status snapshot."""

    total_profiles: int
    active_profiles: int
    running_browsers: int
    total_groups: int
    system_load: float
    memory_usage: float
    disk_usage: float
    uptime_seconds: int


class ScheduleAction(str, Enum):
    """What a schedule does to its profile when it fires.

    Deliberately absent: regenerating the hardware fingerprint. The pinned
    machine exists so a profile stays the same computer between sessions;
    swapping its GPU, screen and cores on a timer would hand a warmed-up
    account new hardware overnight — the one thing the pin prevents. Hardware
    regeneration stays a manual action (reset-fingerprint), which warns about
    the cost. REFRESH_BROWSER is the honest scheduled rotation: it moves only
    the browser version, which is what a real machine does when it updates.
    """

    LAUNCH = "launch"
    REFRESH_BROWSER = "refresh_browser"


class ScheduleKind(str, Enum):
    """How a schedule's fire times are expressed."""

    INTERVAL = "interval"  # every N minutes
    DAILY = "daily"  # at HH:MM on the chosen weekdays


class ScheduleRunOutcome(str, Enum):
    """How one firing of a schedule ended."""

    OK = "ok"
    SKIPPED = "skipped"  # e.g. the browser was already running
    ERROR = "error"
    MISSED = "missed"  # fell due while the process was down; not replayed


_TIME_OF_DAY = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Schedule(BaseModel):
    """A recurring task against one profile.

    ``at_time`` is read on the server's own clock: this is a single-process
    tool that runs next to its browsers, so "09:00" means 09:00 where the
    process runs, with no timezone bookkeeping to get wrong. ``days`` uses
    Python's weekday numbering, 0 = Monday … 6 = Sunday; empty means every day.
    """

    model_config = ConfigDict(use_enum_values=True)

    id: str = Field(default_factory=generate_schedule_id)
    profile_id: str
    action: ScheduleAction
    kind: ScheduleKind
    interval_minutes: int | None = Field(None, ge=1)
    at_time: str | None = None
    days: list[int] | None = None
    # Launch schedules only: close the browser this long after opening it, so a
    # warming session ends by itself instead of staying open until the next run
    # finds it and skips.
    run_minutes: int | None = Field(None, ge=1)
    enabled: bool = True
    next_run_at: datetime | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    @model_validator(mode="after")
    def _expression_is_complete(self) -> "Schedule":
        if self.kind == ScheduleKind.INTERVAL:
            if not self.interval_minutes:
                raise ValueError("An interval schedule needs interval_minutes")
        else:
            if not self.at_time or not _TIME_OF_DAY.match(self.at_time):
                raise ValueError("A daily schedule needs at_time as HH:MM (24-hour)")
        if self.days is not None:
            if any(day < 0 or day > 6 for day in self.days):
                raise ValueError("days entries are weekdays, 0 (Monday) to 6 (Sunday)")
            self.days = sorted(set(self.days)) or None
        if self.action == ScheduleAction.REFRESH_BROWSER and self.run_minutes:
            raise ValueError("run_minutes only applies to launch schedules")
        return self


class ScheduleRun(BaseModel):
    """The record of one firing of a schedule."""

    id: int | None = None
    schedule_id: str
    started_at: datetime = Field(default_factory=datetime.now)
    finished_at: datetime | None = None
    outcome: ScheduleRunOutcome
    message: str | None = None

    model_config = ConfigDict(use_enum_values=True)
