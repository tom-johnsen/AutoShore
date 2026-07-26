# SPDX-License-Identifier: MIT

"""Control shore power on a Victron GX device from Nord Pool prices.

AutoShore is a long-running Venus OS daemon.  It reads a required text
configuration file, retrieves day-ahead prices from Nord Pool, observes VE.Bus
and battery state through the GX system D-Bus, and writes VE.Bus ``/Mode`` when
its price and state-of-charge rules call for a change.

The module has three cooperating asynchronous loops:

* :class:`PriceScheduler` maintains the price cache.  Its query clock is UTC
  because ``Nord_Pool_Query_Time_UTC`` is explicitly a UTC configuration value.
* :class:`ControlLoop` reacts to D-Bus changes and price boundaries, applying
  the decision tree described in ``docs/workflow.md``.
* :class:`ConfigManager` polls for replacement configuration files and applies
  only fully valid replacements, preserving the last known-good configuration
  after a live edit error.

``AutoShoreGuiService`` publishes the enabled toggle and status in the GX GUI.
The GUI schedule label uses the GX timezone setting, including daylight saving
time, but that presentation conversion never changes scheduling or price-cache
timestamps.
"""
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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, "/opt/victronenergy/dbus-mqtt-integrations")

import aiohttp
from aiovelib.client import Monitor, Service as MonitorService, ServiceHandler
from aiovelib.service import Service as DbusService, IntegerItem, TextItem
from dbus_fast.aio import MessageBus
from dbus_fast.constants import BusType

log = logging.getLogger("autoshore")

# Files are installed beside this module on the GX device.  Keeping paths
# relative to the module avoids depending on the daemon's working directory.
BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "autoshore.conf"
DATA_DIR = BASE_DIR / "data"
# Interval used to detect an operator replacing the text configuration file.
CONFIG_RELOAD_POLL_SECONDS = 2

# Development runs may keep VERSION in the repository root, while installed
# GX deployments place it beside the daemon.  Accept either location.
for version_path in (BASE_DIR / "VERSION", BASE_DIR.parent / "VERSION"):
    if version_path.is_file():
        VERSION = version_path.read_text(encoding="utf-8").strip()
        break
else:
    raise RuntimeError("VERSION file is missing")

AUTOSHORE_SERVICE_NAME = "com.victronenergy.switch.autoshore"

# Values of com.victronenergy.vebus /Mode.  AutoShore only writes ON and
# INVERTER_ONLY; the other values indicate a native user-selected mode that it
# must leave alone.
VEBUS_MODE_CHARGER_ONLY = 1
VEBUS_MODE_INVERTER_ONLY = 2
VEBUS_MODE_ON = 3
VEBUS_MODE_OFF = 4

# Values expected by the Venus OS dbus-switch GUI schema.  This firmware's
# switch pane has momentary and toggle rows, but no three-state selector.
SWITCH_TYPE_MOMENTARY = 0
SWITCH_TYPE_TOGGLE = 1
OUTPUT_FUNCTION_MANUAL = 2

# Nord Pool Day Ahead delivery areas and currencies accepted by the upstream
# API.  Validation is strict so a typo cannot silently fetch another market.
NORDPOOL_ZONES = {
    "EE", "LT", "LV", "AR", "BE", "FR", "GER", "NL", "PL",
    "DK1", "DK2", "FI", "NO1", "NO2", "NO3", "NO4", "NO5",
    "SE1", "SE2", "SE3", "SE4", "BG", "TEL", "SYS",
}
NORDPOOL_CURRENCIES = {"DKK", "EUR", "NOK", "PLN", "RON", "SEK"}
CONNECTION_LOGICS = {"Threshold", "Best"}
BEST_OF_LATE_BEHAVIORS = {"Recalculate", "Keep"}


class ConfigError(Exception):
    """Report a configuration file that cannot safely drive AutoShore.

    Missing keys, malformed values, and values outside a supported choice set
    all use this exception.  Startup treats it as fatal.  A later live reload
    logs it and retains the active configuration instead.
    """


def _clamp(value, lo, hi):
    """Return ``value`` restricted to the inclusive ``lo`` to ``hi`` range."""
    return max(lo, min(hi, value))


def _parse_bool(raw: str) -> bool:
    """Parse the only accepted boolean spellings: ``True`` and ``False``."""
    v = raw.strip().lower()
    if v == "true":
        return True
    if v == "false":
        return False
    raise ConfigError(f"expected True/False, got {raw!r}")


def _parse_percentage(raw: str) -> float:
    """Parse a finite percentage and clamp it to the safe 0 through 100 range."""
    return _clamp(_parse_float(raw, "a percentage"), 0, 100)


def _parse_float(raw: str, description: str) -> float:
    """Parse a finite decimal, raising :class:`ConfigError` with field context."""
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"expected {description}, got {raw!r}") from None
    if not math.isfinite(value):
        raise ConfigError(f"expected a finite {description}, got {raw!r}")
    return value


def _parse_int(raw: str, description: str) -> int:
    """Parse a base-10 integer, preserving a useful configuration error message."""
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"expected {description}, got {raw!r}") from None


def _parse_time_utc(raw: str) -> int:
    """Parse a UTC ``HHMM`` value into minutes after midnight.

    The value drives the daily Nord Pool fetch timer.  Invalid hours or
    minutes are rejected instead of clamped, because a mistyped fetch time
    must not create an unexpected daily schedule.
    """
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
    """Parse a retry interval such as ``30m`` or ``2h`` into seconds.

    Minute values are limited to 0 through 60 and hour values to 1 through 10.
    Clamping keeps a valid unit from creating an unbounded retry delay.
    """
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
    """Parse and clamp a before-boundary control offset to 0 through 60 seconds."""
    return _clamp(_parse_int(raw, "an offset in seconds"), 0, 60)


def _parse_choice(raw: str, choices: set, field: str) -> str:
    """Validate a trimmed setting against its explicit supported choices."""
    value = raw.strip()
    if value not in choices:
        raise ConfigError(f"{field} must be one of {sorted(choices)}, got {raw!r}")
    return value


def _parse_tz_override(raw: str) -> Optional[float]:
    """Parse an optional fixed UTC offset in hours for GUI-label display.

    An empty value or ``null`` selects automatic GX timezone resolution.  A
    numeric value may be fractional, allowing offsets such as UTC+05:30.
    """
    value = raw.strip()
    if not value or value.lower() == "null":
        return None
    return _clamp(_parse_float(value, "a UTC offset in hours"), -13, 12)


def _parse_use_external_battery_soc(raw: str) -> bool:
    """Map required ``Auto`` or ``False`` source selection to a boolean.

    ``Auto`` enables a search for a usable external ttyS battery service and
    falls back to VE.Bus SoC.  ``False`` always uses VE.Bus SoC.  No implicit
    default is accepted because a missing setting is a configuration error.
    """
    value = raw.strip().lower()
    if value == "auto":
        return True
    if value == "false":
        return False
    raise ConfigError(f"expected Auto/False, got {raw!r}")


def _parse_best_of_hours(raw: str) -> int:
    """Parse the required whole-hour daily charging target for Best mode."""
    return _clamp(_parse_int(raw, "a Best Of mode hour count"), 1, 24)


@dataclass(frozen=True)
class Config:
    """Validated immutable snapshot of ``autoshore.conf``.

    The snapshot is shared by the scheduler and control loop.  Replacing it as
    a whole object on a successful reload prevents either loop from seeing a
    partially parsed configuration.

    ``connection_logic`` selects threshold or daily cheapest-slot operation.
    ``nordpool_query_time_utc`` is minutes after UTC midnight.  The two price
    offsets are seconds before a future slot boundary.  ``local_tz_override``
    is only a display override and never affects UTC fetch scheduling.
    """
    global_enable: bool
    use_external_battery_soc: bool
    connection_logic: str
    best_of_mode_number_of_hours: int
    best_of_mode_late_behavior: str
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
        """Read, validate, and return a complete configuration snapshot.

        The simple ``Key: Value`` format supports blank lines and comments.
        Every supported key is required.  Duplicate keys use the last value,
        matching common line-oriented configuration-file behavior.
        """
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
            """Return a required raw setting or identify the missing key."""
            try:
                return raw[key]
            except KeyError:
                raise ConfigError(f"{path}: missing required key {key!r}")

        return cls(
            global_enable=_parse_bool(get("Global_Enable")),
            use_external_battery_soc=_parse_use_external_battery_soc(
                get("Use_External_Battery_Soc")),
            connection_logic=_parse_choice(
                get("Connection_Logic"), CONNECTION_LOGICS, "Connection_Logic"),
            best_of_mode_number_of_hours=_parse_best_of_hours(
                get("Best_Of_Mode_Number_Of_Hours")),
            best_of_mode_late_behavior=_parse_choice(
                get("Best_Of_Mode_Late_Behavior"), BEST_OF_LATE_BEHAVIORS,
                "Best_Of_Mode_Late_Behavior"),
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


# ``inode, size, mtime_ns`` distinguishes normal file replacement and in-place
# editing while avoiding repeated parsing of an unchanged configuration.
ConfigSignature = tuple[int, int, int]


def config_signature(path: Path) -> ConfigSignature:
    """Return the file identity used by :class:`ConfigManager` change detection."""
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
        """Start watching ``path`` with ``config`` as the known-good baseline."""
        self.path = path
        self.config = config
        self._signature = config_signature(path)
        self._rejected_marker: Optional[object] = None

    def reload_if_changed(self) -> Optional[tuple[Config, Config]]:
        """Apply one changed, valid file and return ``(previous, replacement)``.

        Returns ``None`` for an unchanged file, an unreadable file, or an
        invalid replacement.  A rejected signature is remembered so the same
        bad file is logged once instead of every polling interval.
        """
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
        """Poll forever and synchronously notify ``on_change`` after each reload."""
        while True:
            await asyncio.sleep(CONFIG_RELOAD_POLL_SECONDS)
            changed = self.reload_if_changed()
            if changed is not None:
                on_change(*changed)


def load_initial_config(path: Path) -> ConfigManager:
    """Load startup configuration or exit cleanly without a Python traceback.

    Startup has no safe last-known-good configuration, so unlike a live reload
    a bad file prevents the daemon from starting and exits with status 2.
    """
    try:
        return ConfigManager(path, Config.load(path))
    except ConfigError as exc:
        log.critical("AutoShore cannot start: %s", exc)
        raise SystemExit(2) from None


# --- Nord Pool price fetching -----------------------------------------------

class NordPoolClient:
    """Minimal Nord Pool Day Ahead API client for one delivery area and currency.

    This class performs one HTTP request at a time and deliberately has no
    retry policy.  :class:`PriceScheduler` owns retries so it can apply the
    configured delay, retry limit, cache, and cancellation behavior.
    """

    BASE_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"

    def __init__(self, zone: str, currency: str):
        """Bind requests to a validated Nord Pool ``zone`` and ``currency``."""
        self.zone = zone
        self.currency = currency

    async def fetch(self, target_date: date) -> Optional[list[dict]]:
        """Fetch one delivery day and normalize it to AutoShore price slots.

        Returns ``None`` for HTTP 204, which Nord Pool uses before data is
        published.  Other HTTP and transport errors propagate to the caller,
        which is responsible for retrying.  Each returned slot has ISO 8601
        ``start`` and ``end`` timestamps plus the selected area's ``price``.
        """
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
    """Load one market-specific cached day, or return ``None`` when unavailable.

    Cache corruption and read errors are non-fatal.  The scheduler can fetch a
    replacement, while the control loop takes its documented safe no-price
    path until usable data exists.
    """
    path = price_cache_path(target_date, config)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Ignoring unreadable price cache %s: %s", path, exc)
        return None


def save_prices(target_date: date, slots: list[dict], config: Config) -> None:
    """Persist normalized price slots under their zone and currency namespace."""
    path = price_cache_path(target_date, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(slots, indent=2), encoding="utf-8")


def slot_for(slots: list[dict], at: datetime) -> Optional[dict]:
    """Return the price slot covering timezone-aware ``at``, if any.

    Nord Pool timestamps include their UTC offsets.  Callers must therefore
    pass a timezone-aware instant, normally ``datetime.now(timezone.utc)``, so
    Python compares absolute times rather than ambiguous local clock values.
    """
    for slot in slots:
        start = datetime.fromisoformat(slot["start"])
        end = datetime.fromisoformat(slot["end"])
        if start <= at < end:
            return slot
    return None


def price_for(slots: list[dict], at: datetime) -> Optional[float]:
    """Return the price in the slot covering ``at``, if any."""
    slot = slot_for(slots, at)
    return slot["price"] if slot is not None else None


def cached_delivery_slot_for(
        at: datetime, config: Config) -> Optional[tuple[date, list[dict], dict]]:
    """Return the cached delivery day and slot containing ``at``.

    Nord Pool cache filenames identify API delivery dates, while price slots
    identify absolute instants with UTC offsets.  In a delivery area east of
    UTC, local midnight occurs before UTC midnight: the new delivery day's
    first slot is therefore stored in tomorrow's UTC-named cache file.  Check
    the adjacent cache dates and select by the slot interval, rather than
    assuming a cache filename matches ``at.date()``.
    """
    for target_date in (
        at.date() - timedelta(days=1),
        at.date(),
        at.date() + timedelta(days=1),
    ):
        slots = load_cached_prices(target_date, config)
        if slots is None:
            continue
        slot = slot_for(slots, at)
        if slot is not None:
            return target_date, slots, slot
    return None


def cached_price_for(at: datetime, config: Config) -> Optional[float]:
    """Return the cached price slot containing ``at``, regardless of UTC date."""
    cached = cached_delivery_slot_for(at, config)
    return cached[2]["price"] if cached is not None else None


def best_of_slot_starts(slots: list[dict], count: int) -> set[str]:
    """Select ``count`` cheapest 15-minute slots, breaking ties by start time."""
    return {
        slot["start"]
        for slot in sorted(slots, key=lambda slot: (slot["price"], slot["start"]))[:count]
    }


def late_best_of_slot_starts(
        slots: list[dict], planned: set[str], at: datetime,
        late_behavior: str) -> set[str]:
    """Replan one late selected slot, retaining the useful original plan.

    A delay of three minutes or less follows the original schedule.  A delay
    beyond three minutes honors ``Recalculate`` unless the day lacks enough
    unstarted slots to satisfy the remaining plan.  At fourteen minutes or
    later recalculation is forced, but the same guard still prevents a useless
    replan; in that case the nearly expired current slot is quietly dropped.
    """
    current = slot_for(slots, at)
    if current is None or current["start"] not in planned:
        return planned

    late_seconds = (at - datetime.fromisoformat(current["start"])).total_seconds()
    if late_seconds <= 3 * 60:
        return planned

    force_recalculate = late_seconds >= 14 * 60
    if late_behavior != "Recalculate" and not force_recalculate:
        return planned

    remaining_planned = {
        start for start in planned if start >= current["start"]
    }
    unstarted = [
        slot for slot in slots
        if datetime.fromisoformat(slot["start"]) > at
    ]
    if len(unstarted) >= len(remaining_planned):
        return best_of_slot_starts(unstarted, len(remaining_planned))

    if force_recalculate:
        return planned - {current["start"]}
    return planned


def best_of_selected_starts(
        config: Config, plans: Optional[dict[date, set[str]]] = None) -> set[str]:
    """Return Best-mode selections for cached delivery dates near the present."""
    today = datetime.now(timezone.utc).date()
    selected: set[str] = set()
    for target_date in (today - timedelta(days=1), today, today + timedelta(days=1)):
        slots = load_cached_prices(target_date, config)
        if slots is None:
            continue
        selected.update(
            plans[target_date] if plans is not None and target_date in plans
            else best_of_slot_starts(slots, config.best_of_mode_number_of_hours * 4)
        )
    return selected


def merged_upcoming_slots(config: Config) -> list[dict]:
    """Return a chronological, de-duplicated horizon around the UTC date.

    Nord Pool day responses overlap near their delivery-day edges.  The slot
    start timestamp is therefore used as the identity key before sorting.
    This shared horizon feeds both control wake times and GUI predictions.
    """
    today = datetime.now(timezone.utc).date()
    merged: dict[str, dict] = {}
    for d in (today - timedelta(days=1), today, today + timedelta(days=1)):
        for slot in load_cached_prices(d, config) or []:
            merged[slot["start"]] = slot
    return sorted(merged.values(), key=lambda s: s["start"])


def upcoming_boundaries(
        config: Config, best_of_plans: Optional[dict[date, set[str]]] = None
        ) -> list[tuple[datetime, str]]:
    """Return upcoming control-plan transitions and their action names.

    Threshold mode changes state when price crosses the configured limit.
    Best mode changes state when an adjacent slot enters or leaves that day's
    preselected cheapest set.  The returned timestamp incorporates the
    relevant before-boundary offset.  State of charge remains a runtime check.
    """
    slots = merged_upcoming_slots(config)
    threshold = config.nordpool_price_threshold
    selected = best_of_selected_starts(config, best_of_plans)

    boundaries = []
    for prev, curr in zip(slots, slots[1:]):
        if config.connection_logic == "Best":
            prev_active = prev["start"] in selected
            curr_active = curr["start"] in selected
        else:
            prev_active = prev["price"] < threshold
            curr_active = curr["price"] < threshold
        if prev_active == curr_active:
            continue
        at = datetime.fromisoformat(curr["start"])
        if curr_active:
            boundaries.append((at - timedelta(seconds=config.connect_before_offset), "connect"))
        else:
            boundaries.append((at - timedelta(seconds=config.disconnect_before_offset), "disconnect"))
    return boundaries


def local_tzinfo(config: Config):
    """Return the fixed display override or the daemon-local fallback timezone.

    ``DeviceTimezoneResolver`` normally supplies the GX IANA timezone.  This
    helper handles an explicit override and the final fallback only, and never
    participates in UTC scheduler calculations.
    """
    if config.local_tz_override is not None:
        return timezone(timedelta(hours=config.local_tz_override))
    return datetime.now().astimezone().tzinfo


def describe_next_change(
        config: Config, display_tz=None,
        best_of_plans: Optional[dict[date, set[str]]] = None) -> str:
    """Build the GUI and log label for the next price-driven transition.

    ``display_tz`` changes only the human-readable clock value.  Boundary
    discovery, offsets, and future filtering remain UTC.  When no transition
    is in the cached horizon, name the day for which data was considered.
    """
    now = datetime.now(timezone.utc)
    future = sorted(
        b for b in upcoming_boundaries(config, best_of_plans) if b[0] > now)
    if future:
        when, kind = future[0]
        offset = (
            config.connect_before_offset
            if kind == "connect"
            else config.disconnect_before_offset
        )
        display_when = when + timedelta(seconds=offset)
        local = display_when.astimezone(display_tz or local_tzinfo(config))
        return f"Next: {kind} at {local:%H:%M}"

    today = now.date()
    tomorrow = today + timedelta(days=1)
    outlook_date = tomorrow if load_cached_prices(tomorrow, config) else today
    return f"Next: no change during {outlook_date} scheduled"


# --- Price fetch scheduler (SG1 in docs/workflow.md) ------------------------

class PriceScheduler:
    """Maintain current and next-day Nord Pool caches on a UTC daily clock.

    The scheduler catches up after a restart, waits until the configured UTC
    query time for each next-day fetch, and retries temporary failures.  A
    configuration market change creates a new client and immediately fetches
    its separate cache namespace.  GUI timezone resolution is used only when
    logging the next predicted control action.
    """

    def __init__(self, config: Config, client: NordPoolClient, timezone_resolver=None):
        """Create a scheduler for the active config, API client, and label timezone."""
        self.config = config
        self.client = client
        self.timezone_resolver = timezone_resolver
        self._wake = asyncio.Event()

    def _describe_next_change(self) -> str:
        """Format the schedule label using GX display time when available."""
        display_tz = (
            self.timezone_resolver.resolve(self.config)
            if self.timezone_resolver is not None
            else None
        )
        return describe_next_change(self.config, display_tz)

    def apply_config(self, previous: Config, replacement: Config) -> None:
        """Apply a valid live replacement and wake the daily wait immediately.

        Zone or currency changes also replace the bound API client and launch
        a fetch for both required dates in the new cache namespace.  Other
        changes only alter future timing or retry behavior.
        """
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
        """Populate today and tomorrow for a newly selected market namespace."""
        today = datetime.now(timezone.utc).date()
        log.info(
            "Nord Pool market changed to %s/%s, fetching fresh prices",
            self.config.nordpool_zone, self.config.nordpool_currency)
        await self.fetch_with_retry(today)
        await self.fetch_with_retry(today + timedelta(days=1))

    async def run(self) -> None:
        """Catch up missing data, then fetch tomorrow once per configured UTC day.

        A late daemon start may have missed today's scheduled query, so it
        also obtains tomorrow if required.  An event from live configuration
        wakes the wait and recalculates its UTC deadline without altering the
        current request already in flight.
        """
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
        log.info(self._describe_next_change())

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
        """Return seconds to the next ``nordpool_query_time_utc`` instant.

        This is intentionally UTC-only.  GX timezone and daylight-saving
        conversions are presentation concerns and must not move the API fetch.
        """
        now = datetime.now(timezone.utc)
        target = now.replace(hour=0, minute=0, second=0, microsecond=0) \
            + timedelta(minutes=self.config.nordpool_query_time_utc)
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()

    async def fetch_with_retry(self, target_date: date) -> None:
        """Fetch and cache a day, retrying with the snapshot active at entry.

        The client and config are captured before the first request.  A live
        reload during a request or delay cannot make an old response land in a
        new market namespace.  Repeated failure, a retry limit, or the target
        date arriving ends the attempt and leaves the control loop to use its
        safe no-price behavior.
        """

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
                log.info(self._describe_next_change())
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
        """Fetch tomorrow on GUI request unless its active-market cache exists."""
        tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
        if load_cached_prices(tomorrow, self.config) is not None:
            log.info("Nord Pool prices for %s already cached, nothing to do", tomorrow)
            return
        await self.fetch_with_retry(tomorrow)


# --- dbus readers: vebus + battery, event-driven via aiovelib.client.Monitor -

class VebusService(MonitorService, ServiceHandler):
    """Monitor the VE.Bus device paths used for shore state, mode, and SoC.

    ``/Ac/State/AcIn1Available`` reports shore presence.  ``/Mode`` is both
    observed for manual changes and written by the control loop.  ``/Soc`` is
    the fallback battery source when an external shunt is unavailable.
    """

    servicetype = "com.victronenergy.vebus"
    paths = {"/Ac/State/AcIn1Available", "/Mode", "/Soc"}


class BatteryService(MonitorService, ServiceHandler):
    """Monitor an external battery service for connection state and SoC.

    The control loop considers only connected services with a dynamic ``ttyS``
    suffix, which identifies the external serial battery/shunt sources chosen
    by AutoShore's ``Use_External_Battery_Soc: Auto`` policy.
    """

    servicetype = "com.victronenergy.battery"
    paths = {"/Connected", "/Soc"}


class SettingsService(MonitorService, ServiceHandler):
    """Monitor the GX IANA timezone used to render human-facing schedule time."""

    servicetype = "com.victronenergy.settings"
    paths = {"/Settings/System/TimeZone"}


class AutoShoreMonitor(Monitor):
    """Extend aiovelib's monitor with service lifecycle wake notifications.

    Item changes arrive through aiovelib's ``itemsChanged`` callback.  This
    subclass also reports a service appearing or disappearing, which matters
    when VE.Bus, a battery source, or the GX settings service becomes usable.
    """

    def __init__(self, bus, itemsChanged=None, servicesChanged=None):
        """Build a monitor and retain the optional service lifecycle callback."""
        super().__init__(bus, itemsChanged=itemsChanged)
        self._services_changed = servicesChanged

    async def serviceAdded(self, service) -> None:
        """Forward an added monitored service so control state is re-evaluated."""
        if self._services_changed is not None:
            self._services_changed(service)

    async def serviceRemoved(self, service) -> None:
        """Forward a removed monitored service so stale state is not assumed."""
        if self._services_changed is not None:
            self._services_changed(service)


class DeviceTimezoneResolver:
    """Resolve the GX IANA timezone for presentation, never for scheduling.

    The settings service stores names such as ``Europe/Oslo``.  ``ZoneInfo``
    supplies the correct daylight-saving rule for labels.  An explicit config
    UTC-offset override wins, while a missing or invalid GX setting falls back
    to the daemon-local timezone and logs one warning per distinct problem.
    """

    def __init__(self, monitor: Monitor):
        """Use ``monitor`` as the live source of settings-service values."""
        self.monitor = monitor
        self._last_warning: Optional[str] = None

    def _warn_once(self, message: str) -> None:
        """Log a resolver fallback cause once, avoiding repeated loop noise."""
        if message != self._last_warning:
            log.warning("%s; using daemon local timezone for display", message)
            self._last_warning = message

    def resolve(self, config: Config):
        """Return the display timezone selected by config and live GX settings.

        The return value is passed only to :func:`describe_next_change`.
        Fallbacks preserve a usable GUI label without affecting UTC timers.
        """
        if config.local_tz_override is not None:
            self._last_warning = None
            return local_tzinfo(config)

        settings = next(
            (service for service in self.monitor.services if isinstance(service, SettingsService)),
            None,
        )
        timezone_name = settings.get_value("/Settings/System/TimeZone") if settings else None
        if not isinstance(timezone_name, str) or not timezone_name:
            self._warn_once("GX timezone setting is unavailable")
            return local_tzinfo(config)

        try:
            resolved = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            self._warn_once(f"GX timezone {timezone_name!r} is invalid")
            return local_tzinfo(config)

        self._last_warning = None
        return resolved


# --- AutoShore's own dbus service (GUI-visible switch) ----------------------

class AutoShoreGuiService:
    """Publish the AutoShore Venus OS switch service and its status.

    The enabled toggle controls whether AutoShore may write VE.Bus ``/Mode``.
    It is not a manual shore connect/disconnect control: the native VE.Bus
    switch panel remains authoritative for that.  A disabled AutoShore steps
    back and preserves the user's selected native mode.

    The dormant force-fetch row is retained as implementation support for the
    future GUI action, but is not registered until its GX layout is resolved.
    """

    def __init__(self, bus: MessageBus, on_enabled, on_force_fetch):
        """Store the D-Bus connection and callbacks invoked by GUI writes."""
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
        """Add one GX switch output with all metadata required for rendering.

        This mirrors ``vendor/dbus-switch/dbus-switch.py``.  The ``Settings``
        items, especially ``ShowUIControl`` and ``ValidTypes``, cause Venus OS
        to render a working control instead of a settings-only navigation row.
        The returned items let callers later update state, status, and label.
        """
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
        """Register the service identity and the enabled toggle on system D-Bus."""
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
        """Synchronize enabled state and show the next schedule line in the GUI.

        Updates originate from user toggles, config reloads, and automatic
        disable after a manual VE.Bus mode change.  The label uses one newline
        because the GX row layout accepts this compact two-line form.
        """
        assert self._enabled_item is not None, "register() not called yet"
        self._enabled_item.set_local_value(int(enabled))
        label = "AutoShore Enabled" if enabled else "AutoShore Disabled"
        assert self._enabled_name_item is not None, "register() not called yet"
        self._enabled_name_item.set_local_value(f"{schedule_text}\n{label}")

    def _on_enabled_changed(self, value: int) -> bool:
        """Accept a GUI toggle write and forward its boolean state to ``main``."""
        self.on_enabled(bool(value))
        return True

    def _on_force_fetch_changed(self, value: int) -> bool:
        """Handle the future momentary fetch button, then reset its state to zero."""
        if value:
            self.on_force_fetch()
        assert self._force_fetch_item is not None, "register() not called yet"
        self._force_fetch_item.set_local_value(0)
        return True

    def publish_status(self, connected: bool, reason: str) -> None:
        """Publish current shore-state status text without changing the toggle."""
        self._last_reason = reason
        assert self._status_item is not None, "register() not called yet"
        self._status_item.set_local_value(int(connected))


# --- Control loop (SG2 in docs/workflow.md) ---------------------------------

class ControlLoop:
    """Apply AutoShore's price, SoC, shore-presence, and manual-mode policy.

    The loop waits for D-Bus changes or the next meaningful price transition,
    then evaluates the SG2 decision tree from ``docs/workflow.md``.  It keeps
    an expected VE.Bus mode to distinguish its own writes from a user's native
    mode change.  A detected user change disables AutoShore rather than
    fighting the native GX control.
    """

    def __init__(self, config: Config, monitor: Monitor, gui: AutoShoreGuiService,
                 timezone_resolver=None):
        """Create a control loop using the active config, D-Bus monitor, and GUI."""
        self.config = config
        self.monitor = monitor
        self.gui = gui
        self.timezone_resolver = timezone_resolver
        self.enabled = config.global_enable
        # The Mode value we expect while AutoShore is enabled.  It is seeded
        # from the device on activation, then updated whenever we write Mode.
        self._expected_mode: Optional[int] = None
        self._soc_source_name: Optional[str] = None
        self._wake = asyncio.Event()
        self._best_of_plans: dict[date, set[str]] = {}
        self._best_of_late_check_pending = True

    def on_dbus_change(self, service, values) -> None:
        """Wake the loop after any monitored item change.

        ``service`` and ``values`` are supplied by aiovelib and are not read
        here.  The loop performs a fresh, consistent read of all needed paths.
        """
        self._wake.set()

    def set_enabled(self, value: bool) -> None:
        """Set the GUI runtime override without rewriting the config file.

        Disabling clears the expected-mode baseline because native changes are
        the user's responsibility while AutoShore is inactive.  Re-enabling
        will capture a fresh VE.Bus baseline before judging manual changes.
        """
        self.enabled = value
        if not value:
            # Native mode changes while disabled belong to the user.  Capture
            # a fresh baseline if AutoShore is later enabled again.
            self._expected_mode = None
        self._wake.set()

    def apply_config(self, previous: Config, replacement: Config) -> None:
        """Replace control settings after :class:`ConfigManager` validation.

        A changed file-level ``Global_Enable`` resets the runtime toggle to the
        requested value.  Other file edits preserve a temporary GUI override
        and only wake the loop to apply the new thresholds or offsets.
        """
        self.config = replacement
        if (
            previous.connection_logic != replacement.connection_logic
            or previous.best_of_mode_number_of_hours
            != replacement.best_of_mode_number_of_hours
            or previous.best_of_mode_late_behavior
            != replacement.best_of_mode_late_behavior
        ):
            self._best_of_plans.clear()
            self._best_of_late_check_pending = True
        # The GUI toggle is a temporary runtime override until GUI edits are
        # written to disk. Do not discard it for an unrelated file edit.
        if previous.global_enable != replacement.global_enable:
            self.set_enabled(replacement.global_enable)
        else:
            self._wake.set()

    def _find_service(self, cls):
        """Return the first monitored service of ``cls``, or ``None`` if absent."""
        for service in self.monitor.services:
            if isinstance(service, cls):
                return service
        return None

    def _describe_next_change(self) -> str:
        """Render the shared next-change label using the current display timezone."""
        display_tz = (
            self.timezone_resolver.resolve(self.config)
            if self.timezone_resolver is not None
            else None
        )
        return describe_next_change(self.config, display_tz, self._best_of_plans)

    def _best_of_plan(
            self, target_date: date, slots: list[dict], now: datetime,
            check_late: bool) -> set[str]:
        """Return the delivery-day Best plan, applying one startup late check."""
        plan = self._best_of_plans.get(target_date)
        if plan is None:
            plan = best_of_slot_starts(slots, self.config.best_of_mode_number_of_hours * 4)
            self._best_of_plans[target_date] = plan

        if check_late and self._best_of_late_check_pending:
            self._best_of_plans[target_date] = late_best_of_slot_starts(
                slots, plan, now, self.config.best_of_mode_late_behavior)
            self._best_of_late_check_pending = False
        return self._best_of_plans[target_date]

    def _slot_connection_state(
            self, at: datetime, check_late: bool = False) -> Optional[tuple[bool, dict]]:
        """Return whether the delivery slot at ``at`` belongs to the active plan."""
        cached = cached_delivery_slot_for(at, self.config)
        if cached is None:
            return None
        target_date, slots, slot = cached
        if self.config.connection_logic == "Best":
            plan = self._best_of_plan(target_date, slots, at, check_late)
            return slot["start"] in plan, slot
        return slot["price"] < self.config.nordpool_price_threshold, slot

    def _connection_state_at(self, now: datetime) -> Optional[tuple[bool, dict]]:
        """Apply connect and disconnect lead times without conflicting signals."""
        current = self._slot_connection_state(now, check_late=True)
        if current is None:
            return None

        current_active, current_slot = current
        boundary = datetime.fromisoformat(current_slot["end"])
        next_slot = self._slot_connection_state(boundary)
        if next_slot is None:
            return current

        next_active, next_price_slot = next_slot
        seconds_to_boundary = (boundary - now).total_seconds()
        if (
            not current_active
            and next_active
            and seconds_to_boundary <= self.config.connect_before_offset
        ):
            return next_slot
        if (
            current_active
            and not next_active
            and seconds_to_boundary <= self.config.disconnect_before_offset
        ):
            return next_slot
        return current

    @staticmethod
    def _valid_soc(value) -> bool:
        """Return whether ``value`` is a numeric, finite battery percentage."""
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and 0 <= value <= 100
        )

    def _external_battery_services(self) -> list[BatteryService]:
        """Return connected external ttyS battery sources in stable name order.

        Sorting gives deterministic source selection when multiple qualifying
        shunts appear.  A service with ``/Connected == 0`` is ignored even if
        it still exposes a stale ``/Soc`` value.
        """
        services = []
        for service in self.monitor.services:
            if not isinstance(service, BatteryService):
                continue
            device = service.name.rsplit(".", 1)[-1]
            if device.startswith("ttyS") and service.get_value("/Connected") != 0:
                services.append(service)
        return sorted(services, key=lambda service: service.name)

    def _read_soc(self, vebus: VebusService) -> Optional[float]:
        """Choose a valid SoC source and log only when that source changes.

        When external auto-selection is enabled, the first valid connected
        ttyS battery service wins.  VE.Bus ``/Soc`` is always the fallback.
        ``None`` means no safe source is available, so the control loop must
        avoid a price-and-SoC decision for this cycle.
        """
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
        """Map VE.Bus modes to the GUI's connected-shore boolean."""
        return mode in (VEBUS_MODE_CHARGER_ONLY, VEBUS_MODE_ON)

    async def _set_mode(self, vebus, value: int) -> None:
        """Write a VE.Bus mode and record it as AutoShore's expected value."""
        await vebus.set_value("/Mode", value)
        self._expected_mode = value

    async def run(self) -> None:
        """Evaluate once per D-Bus event or upcoming price transition.

        The timer is derived from cached UTC slot boundaries.  A one-minute
        fallback is used while no cache can supply a precise boundary, allowing
        recovery after price data arrives without a D-Bus event.
        """
        while True:
            await self.evaluate_and_act()
            timeout = max(0.0, (self.next_wake_time() - datetime.now(timezone.utc)).total_seconds())
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def evaluate_and_act(self) -> None:
        """Evaluate the SG2 decision tree and always refresh the GUI label.

    Order is enabled state, manual-mode collision protection, shore
    presence, native VE.Bus modes, price availability, then the selected
    threshold or Best slot and SoC thresholds.  There is no manual
    connect/disconnect branch: disabled
        AutoShore stops touching VE.Bus mode and leaves the native panel in
        control.  The ``finally`` block publishes the final enabled state even
        when the collision check disables AutoShore during evaluation.
        """
        try:
            await self._evaluate_and_act()
        finally:
            # In a finally so it reflects self.enabled's final value for
            # this cycle even if the collision check below flipped it.
            schedule_text = self._describe_next_change()
            self.gui.set_status(self.enabled, schedule_text)
            log.debug(schedule_text)

    async def _evaluate_and_act(self) -> None:
        """Perform the policy decision without the GUI schedule-label cleanup.

        Missing VE.Bus, shore power, prices, or valid SoC each take a safe
        early return.  No price data actively selects Inverter Only when
        possible; missing SoC does not change mode because the threshold
        decision cannot be made safely.
        """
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
            """Select Inverter Only for missing price data and report the reason."""
            if mode != VEBUS_MODE_INVERTER_ONLY:
                log.info("Disconnecting shore power (no price data available)")
                await self._set_mode(vebus, VEBUS_MODE_INVERTER_ONLY)
            self.gui.publish_status(connected=False, reason="no price data")

        now = datetime.now(timezone.utc)
        connection_state = self._connection_state_at(now)
        if connection_state is None:
            await default_disconnect()
            return
        slot_active, price_slot = connection_state
        price = price_slot["price"]

        soc = self._read_soc(vebus)
        if soc is None:
            self.gui.publish_status(connected=False, reason="waiting for battery SOC")
            return

        want_connect = (
            slot_active
            and soc < self.config.soc_connect_under)
        want_disconnect = (
            not slot_active
            or soc >= self.config.soc_disconnect_over)

        if want_connect and not want_disconnect:
            if mode != VEBUS_MODE_ON:
                if self.config.connection_logic == "Best":
                    log.info(
                        "Connecting shore power (Best slot, price %s, SOC %s%% < %s%%)",
                        price, soc, self.config.soc_connect_under)
                else:
                    log.info(
                        "Connecting shore power (price %s < threshold %s, SOC %s%% < %s%%)",
                        price, self.config.nordpool_price_threshold,
                        soc, self.config.soc_connect_under)
                await self._set_mode(vebus, VEBUS_MODE_ON)
            reason = (
                f"Best slot, price {price}, SOC {soc}%"
                if self.config.connection_logic == "Best"
                else f"price {price} < threshold, SOC {soc}%"
            )
            self.gui.publish_status(connected=True, reason=reason)
        elif want_disconnect:
            if mode != VEBUS_MODE_INVERTER_ONLY:
                if self.config.connection_logic == "Best":
                    log.info("Disconnecting shore power (outside Best slot, SOC %s%%)", soc)
                else:
                    log.info(
                        "Disconnecting shore power (price %s, threshold %s, SOC %s%%)",
                        price, self.config.nordpool_price_threshold, soc)
                await self._set_mode(vebus, VEBUS_MODE_INVERTER_ONLY)
            reason = (
                f"outside Best slot or SOC {soc}% over limit"
                if self.config.connection_logic == "Best"
                else f"price {price} or SOC {soc}% over limit"
            )
            self.gui.publish_status(connected=False, reason=reason)
        else:
            self.gui.publish_status(connected=self._shore_in_use(mode), reason="no change")

    def next_wake_time(self) -> datetime:
        """Return the next offset-adjusted price boundary in UTC.

        Falls back to a one-minute poll when the cache cannot reveal one, such
        as just after midnight before today's data is loadable.  It does not
        use GUI timezone conversion because wake timing is always UTC.
        """
        now = datetime.now(timezone.utc)
        future = [
            t for t, _ in upcoming_boundaries(self.config, self._best_of_plans) if t > now
        ]
        if future:
            return min(future)
        return now + timedelta(minutes=1)


# --- entrypoint --------------------------------------------------------------

async def main() -> None:
    """Start all services and run until the system D-Bus connection closes.

    This is the composition root: it validates configuration, creates the GX
    D-Bus service and monitor, connects callbacks between GUI/config events
    and the two loops, then runs scheduler, controller, config watcher, and
    D-Bus lifetime wait concurrently.
    """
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
        """Forward a GUI enabled-toggle write after the loop has been created."""
        assert control_loop is not None
        control_loop.set_enabled(value)

    def on_force_fetch():
        """Launch the optional GUI next-day fetch without blocking a D-Bus write."""
        assert scheduler is not None
        asyncio.create_task(scheduler.force_fetch_next_day())

    def on_dbus_change(service, values):
        """Forward an aiovelib item update to the controller when it is ready."""
        if control_loop is not None:
            control_loop.on_dbus_change(service, values)

    def on_monitor_service_changed(service):
        """Treat a monitored service arrival or removal like a control update."""
        if control_loop is not None:
            control_loop.on_dbus_change(service, {})

    def on_config_changed(previous: Config, replacement: Config):
        """Apply each validated config snapshot to both long-running loops."""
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

    timezone_resolver = DeviceTimezoneResolver(monitor)
    client = NordPoolClient(config.nordpool_zone, config.nordpool_currency)
    scheduler = PriceScheduler(config, client, timezone_resolver)
    control_loop = ControlLoop(config, monitor, gui, timezone_resolver)
    gui.set_status(
        config.global_enable,
        describe_next_change(config, timezone_resolver.resolve(config)),
    )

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
