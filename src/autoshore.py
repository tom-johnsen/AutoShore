"""AutoShore control daemon. See docs/workflow.md for the decision logic
this implements."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, "/opt/victronenergy/dbus-mqtt-integrations")

import aiohttp
from aiovelib.client import Monitor, Service as MonitorService, ServiceHandler
from aiovelib.service import Service as DbusService, IntegerItem, TextItem
from dbus_fast.aio import MessageBus
from dbus_fast.constants import BusType

log = logging.getLogger("autoshore")

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "autoshore.conf"
DATA_DIR = BASE_DIR / "data"
CONFIG_RELOAD_POLL_SECONDS = 2

for version_path in (BASE_DIR / "VERSION", BASE_DIR.parent / "VERSION"):
    if version_path.is_file():
        VERSION = version_path.read_text(encoding="utf-8").strip()
        break
else:
    raise RuntimeError("VERSION file is missing")

AUTOSHORE_SERVICE_NAME = "com.victronenergy.switch.autoshore"

VEBUS_MODE_CHARGER_ONLY = 1
VEBUS_MODE_INVERTER_ONLY = 2
VEBUS_MODE_ON = 3
VEBUS_MODE_OFF = 4

# Per vendor/dbus-switch/dbus-switch.py -- this firmware's switch pane only
# renders these three; no dropdown/three-state widget is available.
SWITCH_TYPE_MOMENTARY = 0
SWITCH_TYPE_TOGGLE = 1
OUTPUT_FUNCTION_MANUAL = 2

NORDPOOL_ZONES = {
    "EE", "LT", "LV", "AR", "BE", "FR", "GER", "NL", "PL",
    "DK1", "DK2", "FI", "NO1", "NO2", "NO3", "NO4", "NO5",
    "SE1", "SE2", "SE3", "SE4", "BG", "TEL", "SYS",
}
NORDPOOL_CURRENCIES = {"DKK", "EUR", "NOK", "PLN", "RON", "SEK"}


class ConfigError(Exception):
    """Raised for a missing/malformed/out-of-choice-set config value.
    Fatal at startup. During a live reload, the last valid configuration
    stays active rather than applying an untrusted replacement."""


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _parse_bool(raw: str) -> bool:
    v = raw.strip().lower()
    if v == "true":
        return True
    if v == "false":
        return False
    raise ConfigError(f"expected True/False, got {raw!r}")


def _parse_percentage(raw: str) -> float:
    return _clamp(_parse_float(raw, "a percentage"), 0, 100)


def _parse_float(raw: str, description: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"expected {description}, got {raw!r}") from None
    if not math.isfinite(value):
        raise ConfigError(f"expected a finite {description}, got {raw!r}")
    return value


def _parse_int(raw: str, description: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"expected {description}, got {raw!r}") from None


def _parse_time_utc(raw: str) -> int:
    """Parse a WXYZ 24h time (e.g. '1500') into minutes since midnight.
    Rejects anything that isn't a valid 24h time rather than clamping it
    into one."""
    digits = raw.strip()
    if not digits.isdigit() or len(digits) > 4:
        raise ConfigError(f"expected a 4-digit UTC time (e.g. 1500), got {raw!r}")
    w, x, y, z = (int(c) for c in digits.zfill(4))
    if not (0 <= w <= 2):
        raise ConfigError(f"invalid UTC time {raw!r}: hour tens digit must be 0-2")
    x_max = 3 if w == 2 else 9
    if not (0 <= x <= x_max):
        raise ConfigError(
            f"invalid UTC time {raw!r}: hour units digit must be 0-{x_max} "
            f"when tens digit is {w}")
    if not (0 <= y <= 5):
        raise ConfigError(f"invalid UTC time {raw!r}: minute tens digit must be 0-5")
    return (w * 10 + x) * 60 + (y * 10 + z)


def _parse_poll_interval(raw: str) -> int:
    """Parse '0-60m' or '1-10h' into seconds."""
    raw = raw.strip()
    if len(raw) < 2 or raw[-1].lower() not in "mh":
        raise ConfigError(f"expected a duration like '30m' or '2h', got {raw!r}")
    unit = raw[-1].lower()
    try:
        amount = int(raw[:-1])
    except ValueError:
        raise ConfigError(f"expected a duration like '30m' or '2h', got {raw!r}") from None
    if unit == "m":
        return _clamp(amount, 0, 60) * 60
    return _clamp(amount, 1, 10) * 3600


def _parse_offset_seconds(raw: str) -> int:
    return _clamp(_parse_int(raw, "an offset in seconds"), 0, 60)


def _parse_choice(raw: str, choices: set, field: str) -> str:
    value = raw.strip()
    if value not in choices:
        raise ConfigError(f"{field} must be one of {sorted(choices)}, got {raw!r}")
    return value


def _parse_tz_override(raw: str) -> Optional[float]:
    value = raw.strip()
    if not value or value.lower() == "null":
        return None
    return _clamp(_parse_float(value, "a UTC offset in hours"), -13, 12)


def _parse_use_external_battery_soc(raw: str) -> bool:
    value = raw.strip().lower()
    if value == "auto":
        return True
    if value == "false":
        return False
    raise ConfigError(f"expected Auto/False, got {raw!r}")


@dataclass(frozen=True)
class Config:
    global_enable: bool
    use_external_battery_soc: bool
    soc_connect_under: float
    soc_disconnect_over: float
    nordpool_query_time_utc: int  # minutes since midnight UTC
    nordpool_poll_interval_on_error: int  # seconds
    nordpool_poll_tries_before_bail: int
    nordpool_zone: str
    nordpool_currency: str
    nordpool_price_threshold: float
    connect_before_offset: int  # seconds
    disconnect_before_offset: int  # seconds
    local_tz_override: Optional[float]  # hours, fractional allowed; None = auto-detect

    @classmethod
    def load(cls, path: Path) -> "Config":
        raw: dict[str, str] = {}
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"{path}: unable to read configuration: {exc}") from None

        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                raise ConfigError(f"{path}:{lineno}: malformed line {line!r}")
            key, _, value = line.partition(":")
            raw[key.strip()] = value.strip()

        def get(key: str) -> str:
            try:
                return raw[key]
            except KeyError:
                raise ConfigError(f"{path}: missing required key {key!r}")

        return cls(
            global_enable=_parse_bool(get("Global_Enable")),
            use_external_battery_soc=_parse_use_external_battery_soc(
                get("Use_External_Battery_Soc")),
            soc_connect_under=_parse_percentage(get("SoC_Percentage_Connect_Under")),
            soc_disconnect_over=_parse_percentage(get("SoC_Percentage_Disconnect_Over")),
            nordpool_query_time_utc=_parse_time_utc(get("Nord_Pool_Query_Time_UTC")),
            nordpool_poll_interval_on_error=_parse_poll_interval(
                get("Nord_Pool_Poll_Interval_On_Error")),
            nordpool_poll_tries_before_bail=_clamp(
                _parse_int(get("Nord_Pool_Poll_Tries_Before_Bail"), "a retry count"), 0, 50),
            nordpool_zone=_parse_choice(
                get("Nord_Pool_Zone"), NORDPOOL_ZONES, "Nord_Pool_Zone"),
            nordpool_currency=_parse_choice(
                get("Nord_Pool_Currency"), NORDPOOL_CURRENCIES, "Nord_Pool_Currency"),
            nordpool_price_threshold=_clamp(
                _parse_float(
                    get("Nord_Pool_Price_Threshold_Per_MWh"), "a price threshold"), 0, 9999),
            connect_before_offset=_parse_offset_seconds(
                get("Nord_Pool_Connect_Before_Offset_Seconds")),
            disconnect_before_offset=_parse_offset_seconds(
                get("Nord_Pool_Disconnect_Before_Offset_Seconds")),
            local_tz_override=_parse_tz_override(get("Local_Time_Zone_Offset_Override")),
        )


ConfigSignature = tuple[int, int, int]


def config_signature(path: Path) -> ConfigSignature:
    try:
        stat = path.stat()
    except OSError as exc:
        raise ConfigError(f"{path}: unable to inspect configuration: {exc}") from None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class ConfigManager:
    """Keeps the last valid configuration active while watching its file.

    A bad replacement after startup is rejected rather than taking the daemon
    down. A bad initial configuration remains fatal and is handled by main().
    """

    def __init__(self, path: Path, config: Config):
        self.path = path
        self.config = config
        self._signature = config_signature(path)
        self._rejected_marker: Optional[object] = None

    def reload_if_changed(self) -> Optional[tuple[Config, Config]]:
        try:
            signature = config_signature(self.path)
        except ConfigError as exc:
            marker = str(exc)
            if marker != self._rejected_marker:
                log.error("Configuration reload rejected: %s", exc)
                self._rejected_marker = marker
            return None

        if signature == self._signature or signature == self._rejected_marker:
            return None

        try:
            replacement = Config.load(self.path)
        except ConfigError as exc:
            log.error("Configuration reload rejected: %s", exc)
            self._rejected_marker = signature
            return None

        previous = self.config
        self.config = replacement
        self._signature = signature
        self._rejected_marker = None
        log.info("Configuration reloaded from %s", self.path)
        return previous, replacement

    async def run(self, on_change) -> None:
        while True:
            await asyncio.sleep(CONFIG_RELOAD_POLL_SECONDS)
            changed = self.reload_if_changed()
            if changed is not None:
                on_change(*changed)


def load_initial_config(path: Path) -> ConfigManager:
    """Loads the startup configuration or exits without a traceback."""
    try:
        return ConfigManager(path, Config.load(path))
    except ConfigError as exc:
        log.critical("AutoShore cannot start: %s", exc)
        raise SystemExit(2) from None


# --- Nord Pool price fetching -----------------------------------------------

class NordPoolClient:
    BASE_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"

    def __init__(self, zone: str, currency: str):
        self.zone = zone
        self.currency = currency

    async def fetch(self, target_date: date) -> Optional[list[dict]]:
        """Single-shot fetch. None on failure or HTTP 204 (not published yet).
        Raises on any other HTTP error -- retrying is the caller's job
        (PriceScheduler), not this client's."""
        params = {
            "date": target_date.isoformat(),
            "market": "DayAhead",
            "deliveryArea": self.zone,
            "currency": self.currency,
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(
                self.BASE_URL, params=params,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 204:
                    log.info("Nord Pool has no data yet for %s", target_date)
                    return None
                resp.raise_for_status()
                payload = await resp.json()

        return [
            {
                "start": entry["deliveryStart"],
                "end": entry["deliveryEnd"],
                "price": entry["entryPerArea"][self.zone],
            }
            for entry in payload["multiAreaEntries"]
        ]


def price_cache_path(target_date: date, config: Config) -> Path:
    """Separates price data by the market settings that produced it.

    Reusing an old date file after a zone or currency change would make the
    control loop act on prices from the wrong market.
    """
    return (
        DATA_DIR / f"{config.nordpool_zone}-{config.nordpool_currency}"
        / f"{target_date:%Y-%m-%d}.json"
    )


def load_cached_prices(target_date: date, config: Config) -> Optional[list[dict]]:
    path = price_cache_path(target_date, config)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Ignoring unreadable price cache %s: %s", path, exc)
        return None


def save_prices(target_date: date, slots: list[dict], config: Config) -> None:
    path = price_cache_path(target_date, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(slots, indent=2), encoding="utf-8")


def price_for(slots: list[dict], at: datetime) -> Optional[float]:
    """Price of the 15-minute slot covering `at`. `at` must be timezone-aware
    (e.g. datetime.now(timezone.utc)) since slot boundaries carry a UTC
    offset."""
    for slot in slots:
        start = datetime.fromisoformat(slot["start"])
        end = datetime.fromisoformat(slot["end"])
        if start <= at < end:
            return slot["price"]
    return None


def merged_upcoming_slots(config: Config) -> list[dict]:
    """Today's + tomorrow's cached slots, deduplicated by start time and
    sorted chronologically. Nord Pool's day files overlap slightly (each
    starts the previous evening), hence the dedup by start timestamp."""
    today = datetime.now(timezone.utc).date()
    tomorrow = today + timedelta(days=1)
    merged: dict[str, dict] = {}
    for d in (today, tomorrow):
        for slot in load_cached_prices(d, config) or []:
            merged[slot["start"]] = slot
    return sorted(merged.values(), key=lambda s: s["start"])


def upcoming_boundaries(config: Config) -> list[tuple[datetime, str]]:
    """Points where the price actually crosses config's threshold (not
    every 15-minute slot edge -- a boundary only matters if the
    cheap/expensive verdict actually flips there). SOC isn't predictable
    ahead of time, so this is a price-only approximation of when a
    connect/disconnect might happen."""
    slots = merged_upcoming_slots(config)
    threshold = config.nordpool_price_threshold

    boundaries = []
    for prev, curr in zip(slots, slots[1:]):
        prev_cheap = prev["price"] < threshold
        curr_cheap = curr["price"] < threshold
        if prev_cheap == curr_cheap:
            continue
        at = datetime.fromisoformat(curr["start"])
        if curr_cheap:
            boundaries.append((at - timedelta(seconds=config.connect_before_offset), "connect"))
        else:
            boundaries.append((at - timedelta(seconds=config.disconnect_before_offset), "disconnect"))
    return boundaries


def local_tzinfo(config: Config):
    """config.local_tz_override wins if set (fractional hours, e.g. 5.5
    for UTC+5:30); otherwise queries the device's own configured local
    timezone."""
    if config.local_tz_override is not None:
        return timezone(timedelta(hours=config.local_tz_override))
    return datetime.now().astimezone().tzinfo


def describe_next_change(config: Config) -> str:
    """Human-readable "next scheduled change" line, used both for the
    GUI toggle's Name and for startup/fetch logging."""
    now = datetime.now(timezone.utc)
    future = sorted(b for b in upcoming_boundaries(config) if b[0] > now)
    if future:
        when, kind = future[0]
        offset = (
            config.connect_before_offset
            if kind == "connect"
            else config.disconnect_before_offset
        )
        display_when = when + timedelta(seconds=offset)
        local = display_when.astimezone(local_tzinfo(config))
        return f"Next: {kind} at {local:%H:%M}"

    today = now.date()
    tomorrow = today + timedelta(days=1)
    outlook_date = tomorrow if load_cached_prices(tomorrow, config) else today
    return f"Next: no change during {outlook_date} scheduled"


# --- Price fetch scheduler (SG1 in docs/workflow.md) ------------------------

class PriceScheduler:
    def __init__(self, config: Config, client: NordPoolClient):
        self.config = config
        self.client = client
        self._wake = asyncio.Event()

    def apply_config(self, previous: Config, replacement: Config) -> None:
        """Applies a live configuration replacement and wakes the timer."""
        market_changed = (
            previous.nordpool_zone != replacement.nordpool_zone
            or previous.nordpool_currency != replacement.nordpool_currency
        )
        self.config = replacement
        if market_changed:
            self.client = NordPoolClient(
                replacement.nordpool_zone, replacement.nordpool_currency)
            asyncio.create_task(self._refresh_market_prices())
        self._wake.set()

    async def _refresh_market_prices(self) -> None:
        """Fetches prices for the new zone/currency cache namespace."""
        today = datetime.now(timezone.utc).date()
        log.info(
            "Nord Pool market changed to %s/%s, fetching fresh prices",
            self.config.nordpool_zone, self.config.nordpool_currency)
        await self.fetch_with_retry(today)
        await self.fetch_with_retry(today + timedelta(days=1))

    async def run(self) -> None:
        """Startup catch-up (today, if missing; tomorrow too if we've
        already passed today's query time -- e.g. the daemon was
        restarted late in the day and missed the scheduled fetch) then
        the daily fetch loop (tomorrow, at nordpool_query_time_utc, with
        retries)."""
        today = datetime.now(timezone.utc).date()
        if load_cached_prices(today, self.config) is None:
            log.info("No cached prices for today (%s), catching up", today)
            await self.fetch_with_retry(today)

        now = datetime.now(timezone.utc)
        past_query_time_today = (now.hour * 60 + now.minute) >= self.config.nordpool_query_time_utc
        tomorrow = today + timedelta(days=1)
        if past_query_time_today and load_cached_prices(tomorrow, self.config) is None:
            log.info(
                "Past today's query time and no cached prices for tomorrow (%s), catching up",
                tomorrow)
            await self.fetch_with_retry(tomorrow)

        # fetch_with_retry() already logs this when it actually fetches;
        # log it here too so startup always reports the outlook even when
        # everything was already cached and no fetch happened.
        log.info(describe_next_change(self.config))

        while True:
            try:
                await asyncio.wait_for(
                    self._wake.wait(), timeout=self._seconds_until_query_time())
                self._wake.clear()
                continue
            except asyncio.TimeoutError:
                pass
            tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
            await self.fetch_with_retry(tomorrow)

    def _seconds_until_query_time(self) -> float:
        now = datetime.now(timezone.utc)
        target = now.replace(hour=0, minute=0, second=0, microsecond=0) \
            + timedelta(minutes=self.config.nordpool_query_time_utc)
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()

    async def fetch_with_retry(self, target_date: date) -> None:
        # Keep a coherent market client and cache namespace even if a config
        # reload occurs while a request or its retry delay is in progress.
        config = self.config
        client = self.client
        tries = 0
        while True:
            try:
                slots = await client.fetch(target_date)
            except Exception:
                log.exception("Nord Pool fetch failed for %s", target_date)
                slots = None

            if slots is not None:
                save_prices(target_date, slots, config)
                log.info("Saved %d Nord Pool price slots for %s", len(slots), target_date)
                log.info(describe_next_change(self.config))
                return

            tries += 1
            deadline_passed = datetime.now(timezone.utc).date() >= target_date
            if tries >= config.nordpool_poll_tries_before_bail or deadline_passed:
                log.warning(
                    "Giving up on Nord Pool prices for %s after %d tries "
                    "(defaults to disconnected)", target_date, tries)
                return

            await asyncio.sleep(config.nordpool_poll_interval_on_error)

    async def force_fetch_next_day(self) -> None:
        """Triggered by the GUI /ForceFetchNextDay item."""
        tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
        if load_cached_prices(tomorrow, self.config) is not None:
            log.info("Nord Pool prices for %s already cached, nothing to do", tomorrow)
            return
        await self.fetch_with_retry(tomorrow)


# --- dbus readers: vebus + battery, event-driven via aiovelib.client.Monitor -

class VebusService(MonitorService, ServiceHandler):
    servicetype = "com.victronenergy.vebus"
    paths = {"/Ac/State/AcIn1Available", "/Mode", "/Soc"}


class BatteryService(MonitorService, ServiceHandler):
    servicetype = "com.victronenergy.battery"
    paths = {"/Connected", "/Soc"}


class AutoShoreMonitor(Monitor):
    """Wakes the control loop when a monitored service appears or vanishes."""

    def __init__(self, bus, itemsChanged=None, servicesChanged=None):
        super().__init__(bus, itemsChanged=itemsChanged)
        self._services_changed = servicesChanged

    async def serviceAdded(self, service) -> None:
        if self._services_changed is not None:
            self._services_changed(service)

    async def serviceRemoved(self, service) -> None:
        if self._services_changed is not None:
            self._services_changed(service)


# --- AutoShore's own dbus service (GUI-visible switch) ----------------------

class AutoShoreGuiService:
    """Publishes com.victronenergy.switch.autoshore: an AutoShore
    Enabled toggle and the force-fetch-next-day button.

    No connect/disconnect override here -- that's what the Multiplus's
    own native switch panel (vebus Mode) is for. Disabling AutoShore
    just means it stops touching Mode and steps back."""

    def __init__(self, bus: MessageBus, on_enabled, on_force_fetch):
        self.bus = bus
        self.on_enabled = on_enabled
        self.on_force_fetch = on_force_fetch
        self.service: Optional[DbusService] = None
        self._enabled_item: Optional[IntegerItem] = None
        self._enabled_name_item: Optional[TextItem] = None
        self._status_item: Optional[IntegerItem] = None
        self._force_fetch_item: Optional[IntegerItem] = None
        self._last_reason = "starting up"

    def _add_output(self, service: DbusService, channel: str, name: str,
                     output_type: int, onchange, status_text=None, state_text=None):
        """Mirrors vendor/dbus-switch/dbus-switch.py's add_output(): the
        Settings/* fields (especially ShowUIControl and ValidTypes) turn
        out to be required for the GUI to render this as a live toggle
        rather than a plain settings/nav entry -- confirmed by testing
        without them first and getting an empty "Type" picker page."""
        path = f"/SwitchableOutput/{channel}/"
        state_item = IntegerItem(
            path + "State", 0, writeable=True, onchange=onchange, text=state_text)
        service.add_item(state_item)
        name_item = TextItem(path + "Name", name)
        service.add_item(name_item)
        status_item = IntegerItem(path + "Status", 0, text=status_text)
        service.add_item(status_item)
        service.add_item(TextItem(path + "Settings/Group", ""))
        service.add_item(TextItem(path + "Settings/CustomName", ""))
        service.add_item(IntegerItem(path + "Settings/ShowUIControl", 1))
        service.add_item(IntegerItem(path + "Settings/Type", output_type))
        service.add_item(IntegerItem(path + "Settings/ValidTypes", 1 << output_type))
        service.add_item(IntegerItem(path + "Settings/Function", OUTPUT_FUNCTION_MANUAL))
        service.add_item(IntegerItem(
            path + "Settings/ValidFunctions", 1 << OUTPUT_FUNCTION_MANUAL))
        return state_item, status_item, name_item

    async def register(self) -> None:
        service = DbusService(self.bus, AUTOSHORE_SERVICE_NAME)

        service.add_item(TextItem("/Mgmt/ProcessName", "autoshore"))
        service.add_item(TextItem("/Mgmt/ProcessVersion", VERSION))
        service.add_item(TextItem("/Mgmt/Connection", "AutoShore"))
        service.add_item(IntegerItem("/DeviceInstance", 50))
        service.add_item(IntegerItem("/ProductId", 0))
        service.add_item(TextItem("/ProductName", "AutoShore"))
        service.add_item(TextItem("/FirmwareVersion", VERSION))
        service.add_item(IntegerItem("/Connected", 1))
        service.add_item(TextItem("/Serial", "autoshore-0001"))

        # Manual connect/disconnect override is intentionally not
        # provided here -- that's what the Multiplus's own native switch
        # panel (vebus Mode) is for. This toggle only tells AutoShore to
        # step back and stop touching Mode at all.
        self._enabled_item, self._status_item, self._enabled_name_item = self._add_output(
            service, "output_1", "AutoShore Enabled", SWITCH_TYPE_TOGGLE,
            onchange=self._on_enabled_changed, status_text=lambda _: self._last_reason)

        # Commented out for now -- re-enable once the Enabled row's
        # single-line-vs-multiline layout is sorted out; having a second
        # row while testing that made it harder to tell what was wrong.
        # self._force_fetch_item, _, _ = self._add_output(
        #     service, "output_2", "Next Day Prices", SWITCH_TYPE_MOMENTARY,
        #     onchange=self._on_force_fetch_changed, state_text=lambda _: "Force Fetch")

        await service.register()
        self.service = service

    def set_status(self, enabled: bool, schedule_text: str) -> None:
        """Syncs the toggle position (handles both user-initiated changes
        and server-initiated ones, e.g. auto-disable on detected manual
        mode change) and embeds the schedule outlook in the Name via one
        newline -- trying a single line break this time instead of the
        three-newline version that broke row layout."""
        assert self._enabled_item is not None, "register() not called yet"
        self._enabled_item.set_local_value(int(enabled))
        label = "AutoShore Enabled" if enabled else "AutoShore Disabled"
        assert self._enabled_name_item is not None, "register() not called yet"
        self._enabled_name_item.set_local_value(f"{schedule_text}\n{label}")

    def _on_enabled_changed(self, value: int) -> bool:
        self.on_enabled(bool(value))
        return True

    def _on_force_fetch_changed(self, value: int) -> bool:
        if value:
            self.on_force_fetch()
        assert self._force_fetch_item is not None, "register() not called yet"
        self._force_fetch_item.set_local_value(0)
        return True

    def publish_status(self, connected: bool, reason: str) -> None:
        self._last_reason = reason
        assert self._status_item is not None, "register() not called yet"
        self._status_item.set_local_value(int(connected))


# --- Control loop (SG2 in docs/workflow.md) ---------------------------------

class ControlLoop:
    def __init__(self, config: Config, monitor: Monitor, gui: AutoShoreGuiService):
        self.config = config
        self.monitor = monitor
        self.gui = gui
        self.enabled = config.global_enable
        # The Mode value we expect while AutoShore is enabled.  It is seeded
        # from the device on activation, then updated whenever we write Mode.
        self._expected_mode: Optional[int] = None
        self._soc_source_name: Optional[str] = None
        self._wake = asyncio.Event()

    def on_dbus_change(self, service, values) -> None:
        """Monitor callback: wake the loop for immediate re-evaluation."""
        self._wake.set()

    def set_enabled(self, value: bool) -> None:
        """Live toggle from the GUI -- overrides config.global_enable at
        runtime without touching the config file."""
        self.enabled = value
        if not value:
            # Native mode changes while disabled belong to the user.  Capture
            # a fresh baseline if AutoShore is later enabled again.
            self._expected_mode = None
        self._wake.set()

    def apply_config(self, previous: Config, replacement: Config) -> None:
        """Applies a validated configuration file replacement immediately."""
        self.config = replacement
        # The GUI toggle is a temporary runtime override until GUI edits are
        # written to disk. Do not discard it for an unrelated file edit.
        if previous.global_enable != replacement.global_enable:
            self.set_enabled(replacement.global_enable)
        else:
            self._wake.set()

    def _find_service(self, cls):
        for service in self.monitor.services:
            if isinstance(service, cls):
                return service
        return None

    @staticmethod
    def _valid_soc(value) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and 0 <= value <= 100
        )

    def _external_battery_services(self) -> list[BatteryService]:
        """Available external shunts, ordered by their dynamic ttyS name."""
        services = []
        for service in self.monitor.services:
            if not isinstance(service, BatteryService):
                continue
            device = service.name.rsplit(".", 1)[-1]
            if device.startswith("ttyS") and service.get_value("/Connected") != 0:
                services.append(service)
        return sorted(services, key=lambda service: service.name)

    def _read_soc(self, vebus: VebusService) -> Optional[float]:
        source_name: Optional[str] = None
        soc: Optional[float] = None

        if self.config.use_external_battery_soc:
            for battery in self._external_battery_services():
                candidate = battery.get_value("/Soc")
                if self._valid_soc(candidate):
                    soc = candidate
                    source_name = f"external {battery.name}"
                    break

        if soc is None:
            candidate = vebus.get_value("/Soc")
            if self._valid_soc(candidate):
                soc = candidate
                source_name = "VE.Bus internal SoC"

        if source_name != self._soc_source_name:
            if source_name is None:
                log.warning("No usable battery SoC source")
            else:
                log.info("SoC source changed: %s", source_name)
            self._soc_source_name = source_name
        return soc

    @staticmethod
    def _shore_in_use(mode: Optional[int]) -> bool:
        return mode in (VEBUS_MODE_CHARGER_ONLY, VEBUS_MODE_ON)

    async def _set_mode(self, vebus, value: int) -> None:
        await vebus.set_value("/Mode", value)
        self._expected_mode = value

    async def run(self) -> None:
        """Waits on either a dbus-change event or a timer to the next
        price-slot boundary, then calls evaluate_and_act()."""
        while True:
            await self.evaluate_and_act()
            timeout = max(0.0, (self.next_wake_time() - datetime.now(timezone.utc)).total_seconds())
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def evaluate_and_act(self) -> None:
        """Single source of truth: the SG2 decision tree from
        docs/workflow.md (enabled -> collision check -> shore presence ->
        manual vebus mode -> price/SOC thresholds).

        No manual connect/disconnect override branch here -- when
        disabled, AutoShore simply stops touching Mode at all and steps
        back for the Multiplus's own native switch panel."""
        try:
            await self._evaluate_and_act()
        finally:
            # In a finally so it reflects self.enabled's final value for
            # this cycle even if the collision check below flipped it.
            schedule_text = describe_next_change(self.config)
            self.gui.set_status(self.enabled, schedule_text)
            log.debug(schedule_text)

    async def _evaluate_and_act(self) -> None:
        vebus = self._find_service(VebusService)
        if vebus is None:
            self.gui.publish_status(connected=False, reason="waiting for VE.Bus device")
            return

        if not self.enabled:
            self.gui.publish_status(connected=False, reason="disabled")
            return

        mode = vebus.get_value("/Mode")
        if self._expected_mode is None:
            # On startup (and after re-enabling), learn the current native
            # mode before deciding whether a later change is manual.  Without
            # this, the first user change from Mode 1/4 to 2/3 is treated as
            # AutoShore-owned and can be overwritten by the scheduler.
            self._expected_mode = mode
        elif mode != self._expected_mode:
            # Someone changed Mode via the native switch panel since we
            # last observed or set it ourselves -- back off entirely rather than
            # fight them. The finally block above syncs the GUI toggle.
            self._expected_mode = None
            self.enabled = False
            self.gui.publish_status(
                connected=self._shore_in_use(mode),
                reason="manual mode change detected, disabled")
            return

        if not vebus.get_value("/Ac/State/AcIn1Available"):
            self.gui.publish_status(connected=False, reason="no shore power")
            return

        if mode in (VEBUS_MODE_CHARGER_ONLY, VEBUS_MODE_OFF):
            self.gui.publish_status(
                connected=self._shore_in_use(mode), reason="manual vebus mode, not ours to touch")
            return

        async def default_disconnect() -> None:
            if mode != VEBUS_MODE_INVERTER_ONLY:
                log.info("Disconnecting shore power (no price data available)")
                await self._set_mode(vebus, VEBUS_MODE_INVERTER_ONLY)
            self.gui.publish_status(connected=False, reason="no price data")

        now = datetime.now(timezone.utc)
        slots = load_cached_prices(now.date(), self.config)
        if not slots:
            await default_disconnect()
            return

        price = price_for(slots, now)
        if price is None:
            await default_disconnect()
            return

        soc = self._read_soc(vebus)
        if soc is None:
            self.gui.publish_status(connected=False, reason="waiting for battery SOC")
            return
        connect_price = price_for(slots, now + timedelta(seconds=self.config.connect_before_offset))
        disconnect_price = price_for(slots, now + timedelta(seconds=self.config.disconnect_before_offset))

        want_connect = (
            connect_price is not None
            and connect_price < self.config.nordpool_price_threshold
            and soc < self.config.soc_connect_under)
        want_disconnect = (
            disconnect_price is None
            or disconnect_price >= self.config.nordpool_price_threshold
            or soc >= self.config.soc_disconnect_over)

        if want_connect and not want_disconnect:
            if mode != VEBUS_MODE_ON:
                log.info(
                    "Connecting shore power (price %s < threshold %s, SOC %s%% < %s%%)",
                    price, self.config.nordpool_price_threshold,
                    soc, self.config.soc_connect_under)
                await self._set_mode(vebus, VEBUS_MODE_ON)
            self.gui.publish_status(
                connected=True, reason=f"price {price} < threshold, SOC {soc}%")
        elif want_disconnect:
            if mode != VEBUS_MODE_INVERTER_ONLY:
                log.info(
                    "Disconnecting shore power (price %s, threshold %s, SOC %s%%)",
                    price, self.config.nordpool_price_threshold, soc)
                await self._set_mode(vebus, VEBUS_MODE_INVERTER_ONLY)
            self.gui.publish_status(
                connected=False, reason=f"price {price} or SOC {soc}% over limit")
        else:
            self.gui.publish_status(connected=self._shore_in_use(mode), reason="no change")

    def next_wake_time(self) -> datetime:
        """Next price-slot boundary. Falls back to a short poll if
        there's no cached data to compute one from (e.g. just after
        midnight, before today's file is loadable, or no data at all)."""
        now = datetime.now(timezone.utc)
        future = [t for t, _ in upcoming_boundaries(self.config) if t > now]
        if future:
            return min(future)
        return now + timedelta(minutes=1)


# --- entrypoint --------------------------------------------------------------

async def main() -> None:
    logging.basicConfig(level=logging.INFO)

    config_manager = load_initial_config(CONFIG_PATH)
    config = config_manager.config
    DATA_DIR.mkdir(exist_ok=True)

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()

    # None-initialized and reassigned below rather than passed in directly:
    # Monitor.create()'s initial service scan can in principle yield to the
    # event loop before control_loop/scheduler exist, and a stray dbus
    # signal arriving in that window would otherwise hit an
    # UnboundLocalError in these closures.
    control_loop: Optional[ControlLoop] = None
    scheduler: Optional[PriceScheduler] = None

    def on_enabled(value):
        assert control_loop is not None
        control_loop.set_enabled(value)

    def on_force_fetch():
        assert scheduler is not None
        asyncio.create_task(scheduler.force_fetch_next_day())

    def on_dbus_change(service, values):
        if control_loop is not None:
            control_loop.on_dbus_change(service, values)

    def on_monitor_service_changed(service):
        if control_loop is not None:
            control_loop.on_dbus_change(service, {})

    def on_config_changed(previous: Config, replacement: Config):
        assert control_loop is not None
        assert scheduler is not None
        control_loop.apply_config(previous, replacement)
        scheduler.apply_config(previous, replacement)

    gui = AutoShoreGuiService(bus, on_enabled=on_enabled, on_force_fetch=on_force_fetch)
    await gui.register()

    monitor = await AutoShoreMonitor.create(
        bus,
        itemsChanged=on_dbus_change,
        servicesChanged=on_monitor_service_changed,
    )

    client = NordPoolClient(config.nordpool_zone, config.nordpool_currency)
    scheduler = PriceScheduler(config, client)
    control_loop = ControlLoop(config, monitor, gui)
    gui.set_status(config.global_enable, describe_next_change(config))

    log.info("AutoShore starting -- zone=%s currency=%s threshold=%s enabled=%s",
              config.nordpool_zone, config.nordpool_currency,
              config.nordpool_price_threshold, config.global_enable)

    await asyncio.gather(
        scheduler.run(),
        control_loop.run(),
        config_manager.run(on_config_changed),
        bus.wait_for_disconnect(),
    )


if __name__ == "__main__":
    asyncio.run(main())
