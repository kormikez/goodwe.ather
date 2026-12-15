#!/usr/bin/env python3
# Lightweight EMS helper script for GoodWe ET inverters
# v0.4 kormik@8dec2026

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Callable, TypedDict


# Default parameters
DEFAULT_HOURS_AHEAD = 6
DEFAULT_MIN_SOC = 15
DEFAULT_MAX_SOC = 95
DEFAULT_SKIP_HOURS = 2
DEFAULT_MAX_TRIES = 3
DEFAULT_RETRY_DELAY = 15
DEFAULT_CHARGING_POWER = 100
WINDOW_STOP_BUFFER = timedelta(seconds=15)
STATUS_INTERVAL = 60 * 60


class ForecastEntry(TypedDict):
    time: datetime
    irr: float


class GoodWeather:

    # Setup logging to file or STDOUT
    @staticmethod
    def setup_logging(log_file: str | None) -> Callable[..., None]:
        logger = logging.getLogger()
        logger.setLevel(logging.INFO)
        logger.handlers.clear()

        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        handler = logging.FileHandler(log_file) if log_file else logging.StreamHandler()
        handler.setFormatter(formatter)
        logger.addHandler(handler)

        return logger.info

    # Get irradiance forecast and sunset time from Open-Meteo
    @staticmethod
    def get_forecast(lat: float, lon: float, hours: int) -> tuple[list[ForecastEntry], datetime | None]:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            "&hourly=shortwave_radiation"
            "&daily=sunset"
            "&timezone=auto"
        )

        import requests

        r = requests.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()

        times = data["hourly"]["time"]
        radiation = data["hourly"]["shortwave_radiation"]

        now = datetime.now().astimezone()
        rows = []

        for t, rad in zip(times, radiation):
            dt = datetime.fromisoformat(t).astimezone(now.tzinfo)
            if dt >= now:
                rows.append({"time": dt, "irr": float(rad)})

        # next sunset
        sunsets = [
            datetime.fromisoformat(t).astimezone(now.tzinfo)
            for t in data["daily"]["sunset"]
        ]

        next_sunset = None
        for s in sunsets:
            if s >= now:
                next_sunset = s
                break

        return rows[:hours], next_sunset

    # Compute average irradiance over selected hours
    @staticmethod
    def calculate_avg_irradiance(forecast: list[ForecastEntry]) -> float:
        if not forecast:
            raise RuntimeError("No irradiance data")

        return sum(item["irr"] for item in forecast) / len(forecast)

    # Convert irradiance to desired SOC
    # More sun -> lower need to charge from grid
    @staticmethod
    def irradiance_to_soc(irr: float, min_soc: int, max_soc: int) -> int:
        irr = max(0.0, min(1000.0, irr))
        sun_factor = irr / 1000.0
        soc = max_soc - sun_factor * (max_soc - min_soc)
        return round(soc)

    # Increase target SOC as sunset approaches
    @staticmethod
    def sunset_proximity_boost(target_soc: int, max_soc: int, next_sunset: datetime | None) -> tuple[int, float, float]:
        now = datetime.now().astimezone()

        # no sunset info or already dark
        if next_sunset is None or now >= next_sunset:
            return max_soc, 1.0, -1.0

        hours_to_sunset = (next_sunset - now).total_seconds() / 3600.0

        # no increase if plenty of daylight left
        if hours_to_sunset >= 4:
            sunset_boost_factor = 0.0

        # linear ramp during last 4 hours
        elif hours_to_sunset > 0:
            sunset_boost_factor = (4.0 - hours_to_sunset) / 4.0

        else:
            sunset_boost_factor = 1.0

        boosted_soc = round(target_soc + sunset_boost_factor * (max_soc - target_soc))

        return min(boosted_soc, max_soc), sunset_boost_factor, hours_to_sunset


# MAIN
def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="GoodWe.ather: TOU on steroids",
    )
    parser.add_argument(
        "--inverter-ip", help="IP address of the GoodWe inverter"
    )
    parser.add_argument(
        "--log-file",
        help="File to log to (disables STDOUT)",
    )
    parser.add_argument(
        "--hours-ahead",
        type=int,
        default=DEFAULT_HOURS_AHEAD,
        help="Hours ahead to consider for cloud coverage",
    )
    parser.add_argument(
        "--skip-hours",
        type=int,
        default=DEFAULT_SKIP_HOURS,
        help="Initial hours to skip (assume this time is consumed during charging)",
    )
    parser.add_argument(
        "--min-soc",
        type=int,
        default=DEFAULT_MIN_SOC,
        help="Minimum battery SOC (percent)",
    )
    parser.add_argument(
        "--max-soc",
        type=int,
        default=DEFAULT_MAX_SOC,
        help="Maximum battery SOC (percent)",
    )
    parser.add_argument(
        "--charging-power",
        type=int,
        default=DEFAULT_CHARGING_POWER,
        help="Fast charging power in percent (default: 100)",
    )
    parser.add_argument(
        "--lat",
        type=float,
        help="Location latitude (e.g. 53.272)",
    )
    parser.add_argument(
        "--lon",
        type=float,
        help="Location longitude (e.g. 16.469)",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="Stop fast charging immediately",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Dry run - do not write inverter settings",
    )

    return parser


def parse_job(parser: argparse.ArgumentParser, argv: list[str] | None = None) -> argparse.Namespace:
    args = parser.parse_args(argv)
    if not args.inverter_ip:
        parser.error("--inverter-ip is required")
    if not 1 <= args.charging_power <= 100:
        parser.error("--charging-power must be between 1 and 100")
    if not args.stop and (args.lat is None or args.lon is None):
        parser.error("Please provide --lat and --lon")
    return args


async def run_job(args: argparse.Namespace) -> None:
    import goodwe

    gw = GoodWeather()
    log = logging.info

    log(f"Using inverter IP: {args.inverter_ip}")

    if args.dry_run:
        log("Dry-run mode enabled")

    inverter = await goodwe.connect(args.inverter_ip, family="ET")

    if args.stop:
        await update_setting(inverter, "fast_charging", 0, args.dry_run)
        return

    log(
        f"Config: hours={args.hours_ahead} "
        f"skip_hours={args.skip_hours} "
        f"min_soc={args.min_soc} "
        f"max_soc={args.max_soc} "
        f"charging_power={args.charging_power}%",
    )

    # Get forecast
    forecast, next_sunset = gw.get_forecast(
        args.lat, args.lon, args.skip_hours + args.hours_ahead
    )

    log(f"Irradiance forecast next {args.hours_ahead}h:")
    for f in forecast[args.skip_hours :]:
        log(f"  {f['time'].strftime('%H:%M')} -> {f['irr']:.0f} W/sqm")

    if next_sunset:
        log(f"Next sunset: {next_sunset.strftime('%Y-%m-%d %H:%M')}")
    else:
        log("Next sunset: unavailable")

    # Compute target SOC based on irradiance and sunset proximity
    irradiance_score = gw.calculate_avg_irradiance(forecast[args.skip_hours :])

    irradiance_based_target_soc = gw.irradiance_to_soc(
        irradiance_score,
        args.min_soc,
        args.max_soc,
    )

    target_soc, sunset_boost_factor, hours_to_sunset = gw.sunset_proximity_boost(
        irradiance_based_target_soc,
        args.max_soc,
        next_sunset,
    )

    log(f"Average irradiance: {irradiance_score:.1f} W/sqm")
    log(f"Irradiance based target SOC: {irradiance_based_target_soc}%")

    if hours_to_sunset >= 0:
        log(f"Hours to sunset: {hours_to_sunset:.2f}")
        log(f"Sunset boost factor: {sunset_boost_factor:.2f}")

    await apply_target(inverter, target_soc, args.charging_power, args.dry_run, SocStatus())


@dataclass
class SocStatus:
    current: int | None = None
    target: int | None = None
    forecast_logged_end: datetime | None = None

    def report(self, current: int, target: int) -> None:
        if (current, target) != (self.current, self.target):
            logging.info("Current SOC: %d%%, target SOC: %d%%", current, target)
            self.current, self.target = current, target


async def update_setting(inverter: Any, name: str, desired: int, dry_run: bool) -> None:
    actual = int(await inverter.read_setting(name))
    if actual == desired:
        return
    if dry_run:
        logging.info("[DRY-RUN] Would change %s from %d to %d", name, actual, desired)
        return
    await inverter.write_setting(name, desired)
    if name == "fast_charging" and desired == 0:
        logging.info("Disabled fast_charging")
    else:
        logging.info("Changed %s from %d to %d", name, actual, desired)


async def apply_target(inverter: Any, target_soc: int, power: int | Callable[[int], int], dry_run: bool, status: SocStatus) -> None:
    runtime = await inverter.read_runtime_data()
    current_soc = int(runtime["battery_soc"])
    status.report(current_soc, target_soc)

    if current_soc >= target_soc:
        await update_setting(inverter, "fast_charging", 0, dry_run)
        return

    charging_power = power(current_soc) if callable(power) else power
    await update_setting(inverter, "fast_charging_soc", target_soc, dry_run)
    await update_setting(inverter, "fast_charging_power", charging_power, dry_run)
    await update_setting(inverter, "fast_charging", 1, dry_run)


@dataclass(frozen=True)
class ChargingWindow:
    start: wall_time
    end: wall_time
    min_soc: int
    max_soc: int
    hours_ahead: int
    full_power_charge: bool

    @property
    def crosses_midnight(self) -> bool:
        return self.end < self.start

    def bounds(self, start_date: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
        end_date = start_date + timedelta(days=self.crosses_midnight)
        start = datetime.combine(start_date, self.start, zone).astimezone(timezone.utc)
        end = datetime.combine(end_date, self.end, zone).astimezone(timezone.utc)
        return start, end


@dataclass(frozen=True)
class DaemonConfig:
    zone: ZoneInfo
    inverter_ip: str
    latitude: float
    longitude: float
    log_file: str | None
    refresh_seconds: int
    full_charge_minutes: int
    windows: dict[int, list[ChargingWindow]]
    dry_run: bool


WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def parse_days(value: int | str | list[int | str]) -> list[int]:
    aliases = {
        "weekdays": range(1, 6),
        "weekend": (6, 7),
        "daily": range(1, 8),
    }
    for day, name in enumerate(WEEKDAY_NAMES, 1):
        aliases[name] = aliases[name[:3]] = (day,)

    days = set()
    for selector in value if isinstance(value, list) else [value]:
        if type(selector) is int and 1 <= selector <= 7:
            days.add(selector)
        elif isinstance(selector, str) and selector.strip().lower() in aliases:
            days.update(aliases[selector.strip().lower()])
        else:
            raise ValueError(f"Unknown day {selector!r}; use a weekday name, weekdays, weekend or daily")
    if not days:
        raise ValueError("Every window needs at least one weekday")
    return sorted(days)


def resolve_timezone(name: str, latitude: float, longitude: float) -> ZoneInfo:
    if name != "auto":
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown timezone: {name!r}") from exc

    import requests

    service_cache = os.environ.get("CACHE_DIRECTORY")
    cache_dir = (Path(service_cache) if service_cache else
                 Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "goodweather")
    cache_file = cache_dir / f"timezone-{latitude!r},{longitude!r}.txt"
    try:
        return ZoneInfo(cache_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError, ZoneInfoNotFoundError):
        pass

    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": latitude, "longitude": longitude, "timezone": "auto",
                    "forecast_days": 1},
            timeout=15,
        )
        response.raise_for_status()
        zone = ZoneInfo(response.json()["timezone"])
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise ValueError("Could not detect timezone from location; check the internet connection or set timezone explicitly") from exc

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache_dir) as temp_dir:
            pending = Path(temp_dir) / cache_file.name
            pending.write_text(zone.key + "\n", encoding="utf-8")
            pending.replace(cache_file)
    except OSError as exc:
        logging.warning("Could not cache detected timezone: %s", exc)
    return zone


def load_config(path: Path, dry_run: bool) -> DaemonConfig:
    try:
        import yaml
    except ImportError as exc:
        raise ValueError("Install PyYAML in the Python environment used by the daemon") from exc

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML: {exc}") from exc

    def integer(value: Any, name: str, minimum: int, maximum: int) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
        return value

    windows = {day: [] for day in range(1, 8)}
    occupied = {day: [] for day in windows}
    if not data["windows"]:
        raise ValueError("Configure at least one charging window")
    for entry in data["windows"]:
        unknown = entry.keys() - {
            "days", "start", "end", "min_soc", "max_soc", "hours_ahead", "full_power_charge", "full_power_at_100",
        }
        if unknown:
            raise ValueError(f"Unknown window options: {sorted(unknown)}")
        start, end = (datetime.strptime(entry[key], "%H:%M").time() for key in ("start", "end"))
        if start == end:
            raise ValueError("Window start and end must differ")
        max_soc = integer(entry.get("max_soc", DEFAULT_MAX_SOC), "max_soc", 0, 100)
        min_soc = integer(entry.get("min_soc", DEFAULT_MIN_SOC), "min_soc", 0, max_soc)
        hours = integer(entry.get("hours_ahead", DEFAULT_HOURS_AHEAD), "hours_ahead", 1, 24)
        boost = entry.get("full_power_charge", entry.get("full_power_at_100", False))
        if type(boost) is not bool:
            raise ValueError("full_power_charge must be true or false")
        window = ChargingWindow(start, end, min_soc, max_soc, hours, boost)
        for day in parse_days(entry["days"]):
            windows[day].append(window)
            first_minute = start.hour * 60 + start.minute
            last_minute = end.hour * 60 + end.minute
            if window.crosses_midnight:
                occupied[day].append((first_minute, 24 * 60))
                if last_minute:
                    occupied[day % 7 + 1].append((0, last_minute))
            else:
                occupied[day].append((first_minute, last_minute))

    for day, intervals in occupied.items():
        intervals.sort()
        for (_, end_minute), (start_minute, _) in zip(intervals, intervals[1:]):
            if start_minute < end_minute:
                raise ValueError(f"Overlapping windows on {WEEKDAY_NAMES[day - 1].title()}")

    location = data.get("location", data)
    latitude = float(location["lat"])
    longitude = float(location["lon"])
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("location.lat must be within ±90 and location.lon within ±180")
    return DaemonConfig(
        zone=resolve_timezone(data.get("timezone", "auto"), latitude, longitude),
        inverter_ip=data["inverter_ip"],
        latitude=latitude,
        longitude=longitude,
        log_file=data.get("log_file"),
        refresh_seconds=60 * integer(data.get("refresh_minutes", 15), "refresh_minutes", 1, 60),
        full_charge_minutes=integer(
            data.get("full_charge_minutes", data.get("full_power_charge_minutes")),
            "full_charge_minutes", 1, 1440
        ),
        windows=windows,
        dry_run=dry_run,
    )


def active_window(now: datetime, config: DaemonConfig) -> tuple[ChargingWindow | None, datetime | None]:
    today = now.astimezone(config.zone).date()
    for start_date in (today - timedelta(days=1), today):
        for window in config.windows[start_date.isoweekday()]:
            start, end = window.bounds(start_date, config.zone)
            if start <= now < end - WINDOW_STOP_BUFFER:
                return window, end
    return None, None


def next_window(now: datetime, config: DaemonConfig) -> tuple[datetime, datetime] | None:
    """Return the next scheduled start and end, in UTC."""
    local_date = now.astimezone(config.zone).date()
    candidates = []
    for offset in range(8):
        date = local_date + timedelta(days=offset)
        for window in config.windows[date.isoweekday()]:
            start, end = window.bounds(date, config.zone)
            if start > now:
                candidates.append((start, end))
    return min(candidates, default=None)


async def log_status(now: datetime, config: DaemonConfig, window: ChargingWindow | None, end: datetime | None, soc: int | None) -> None:
    upcoming = next_window(now, config)
    if upcoming:
        start, next_end = (dt.astimezone(config.zone).strftime("%Y-%m-%d %H:%M %Z")
                           for dt in upcoming)
        next_info = f"next window: {start} - {next_end}"
    else:
        next_info = "next window: unavailable"
    if window:
        state = f"charging window active until {end.astimezone(config.zone):%Y-%m-%d %H:%M %Z}"
    else:
        state = "outside charging window"
    soc_info = f"{soc}%" if soc is not None else "unavailable"
    if window is not None and end is not None:
        forecast_start, hours = end, window.hours_ahead
        period = f"{hours}h after window end"
    else:
        forecast_start, hours = now, 1
        period = "next hour"

    forecast = None
    try:
        # Keep the weather request off the charging scheduler's critical path.
        forecast = await asyncio.wait_for(
            asyncio.to_thread(irradiance_breakdown, config.latitude, config.longitude, forecast_start, hours),
            timeout=18,
        )
        forecast_info = f"{forecast.average:.1f} W/m²"
    except Exception as exc:
        logging.warning("Could not read irradiance forecast for status: %s", exc)
        forecast_info = "unavailable"
    logging.info("Status: SOC %s; %s; %s; average forecast irradiance (%s): %s",
                 soc_info, state, next_info, period, forecast_info)
    if forecast is not None and window is not None and end is not None:
        log_irradiance_samples(forecast, config.zone, forecast_start, hours)


@dataclass(frozen=True)
class IrradianceBreakdown:
    average: float
    samples: list[tuple[datetime, datetime, float]]
    sunsets: list[datetime]


def irradiance_breakdown(
    latitude: float, longitude: float, start: datetime, hours: int,
    *, include_sunsets: bool = False,
) -> IrradianceBreakdown:
    import requests

    params = {
        "latitude": latitude,
        "longitude": longitude,
        "hourly": "shortwave_radiation",
        "timezone": "GMT",
    }
    if include_sunsets:
        params["daily"] = "sunset"
    response = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params=params,
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    hourly = data["hourly"]
    end = start + timedelta(hours=hours)
    weighted_sum = coverage = 0.0
    samples = []
    for timestamp, radiation in zip(hourly["time"], hourly["shortwave_radiation"]):
        # The API timestamps each hourly mean at the end of its interval.
        sample_end = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
        sample_start = sample_end - timedelta(hours=1)
        interval_start = max(start, sample_start)
        interval_end = min(end, sample_end)
        overlap = (interval_end - interval_start).total_seconds()
        if overlap > 0 and radiation is not None and math.isfinite(radiation):
            weighted_sum += radiation * overlap
            coverage += overlap
            samples.append((interval_start, interval_end, radiation))
    if coverage != hours * 3600:
        raise RuntimeError("Incomplete irradiance forecast after window end")
    sunsets = [
        datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        for value in data.get("daily", {}).get("sunset", []) if value
    ]
    return IrradianceBreakdown(weighted_sum / coverage, samples, sunsets)


def log_irradiance_samples(
    forecast: IrradianceBreakdown, zone: ZoneInfo, start: datetime, hours: int,
) -> None:
    end = start + timedelta(hours=hours)
    logging.info("Irradiance forecast: %s to %s",
                 start.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z"),
                 end.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z"))
    for sample_start, sample_end, radiation in forecast.samples:
        logging.info("  %s–%s: %g W/m²",
                     sample_start.astimezone(zone).strftime("%H:%M %Z"),
                     sample_end.astimezone(zone).strftime("%H:%M %Z"), radiation)


def adaptive_power(current_soc: int, target_soc: int, remaining_minutes: float, full_power_minutes: int, full_power_charge: bool) -> int:
    if full_power_charge and target_soc == 100:
        return 100
    return max(1, min(100, math.ceil((target_soc - current_soc) * full_power_minutes / remaining_minutes)))


async def refresh_window(config: DaemonConfig, window: ChargingWindow | None, end: datetime | None, status: SocStatus) -> None:
    import goodwe

    inverter = await goodwe.connect(config.inverter_ip, family="ET")

    if window is None:
        await update_setting(inverter, "fast_charging", 0, config.dry_run)
        return

    report_forecast = status.forecast_logged_end != end
    forecast = await asyncio.to_thread(
        irradiance_breakdown, config.latitude, config.longitude, end, window.hours_ahead,
        include_sunsets=report_forecast,
    )
    target = GoodWeather.irradiance_to_soc(forecast.average, window.min_soc, window.max_soc)
    if report_forecast:
        logging.info("Config: hours=%d min_soc=%d max_soc=%d (forecast starts at window end)",
                     window.hours_ahead, window.min_soc, window.max_soc)
        log_irradiance_samples(forecast, config.zone, end, window.hours_ahead)
        now = datetime.now(timezone.utc)
        next_sunset = min((sunset for sunset in forecast.sunsets if sunset >= now), default=None)
        if next_sunset is None:
            logging.info("Next sunset: unavailable")
            logging.info("Hours to sunset: unavailable")
        else:
            logging.info("Next sunset: %s", next_sunset.astimezone(config.zone).strftime("%Y-%m-%d %H:%M %Z"))
            logging.info("Hours to sunset: %.2f", (next_sunset - now).total_seconds() / 3600)
        logging.info("Average irradiance: %.1f W/m²", forecast.average)
        logging.info("Irradiance based target SOC: %d%%", target)
        logging.info("Sunset boost factor: 0.00 (disabled in daemon mode)")
        logging.info("Final target SOC: %d%%", target)
        status.forecast_logged_end = end

    def power(current_soc: int) -> int:
        remaining = (end - WINDOW_STOP_BUFFER - datetime.now(timezone.utc)).total_seconds() / 60
        if remaining <= 0:
            raise TimeoutError("Charging window ended")
        return adaptive_power(
            current_soc, target, remaining, config.full_charge_minutes,
            window.full_power_charge,
        )

    await apply_target(inverter, target, power, config.dry_run, status)


async def daemon(config: DaemonConfig) -> None:
    status = SocStatus()
    previous_window = object()
    refresh_at = 0.0
    status_at = 0.0
    status_task: asyncio.Task[None] | None = None
    logging.info("Goodwe.ather started")
    logging.info("Scheduler timezone: %s", config.zone)
    while True:
        now = datetime.now(timezone.utc)
        window, end = active_window(now, config)
        occurrence = (window, end)
        if occurrence != previous_window:
            previous_window = occurrence
            refresh_at = 0.0
            if window is not None and end is not None:
                local_end = end.astimezone(config.zone)
                start_date = local_end.date() - timedelta(days=window.crosses_midnight)
                logging.info(
                    "Charging window started: %s - %s",
                    datetime.combine(start_date, window.start, config.zone).strftime("%Y-%m-%d %H:%M %Z"),
                    local_end.strftime("%Y-%m-%d %H:%M %Z"),
                )


        if time.monotonic() >= refresh_at:
            # Leave the window on time even when a forecast or inverter call stalls.
            timeout = min(45, (end - WINDOW_STOP_BUFFER - now).total_seconds()) if end else 45
            try:
                await asyncio.wait_for(refresh_window(config, window, end, status), timeout=timeout)
            except Exception:
                logging.exception("Could not update inverter for the current charging window")
                refresh_at = time.monotonic() + DEFAULT_RETRY_DELAY
            else:
                refresh_at = time.monotonic() + config.refresh_seconds if window else math.inf
        if time.monotonic() >= status_at and (status_task is None or status_task.done()):
            # Read SOC even outside charging windows; never report an old value as current.
            soc = None
            try:
                import goodwe

                async def read_soc() -> int:
                    inverter = await goodwe.connect(config.inverter_ip, family="ET")
                    runtime = await inverter.read_runtime_data()
                    return int(runtime["battery_soc"])

                status_timeout = min(45, max(0.01, (end - WINDOW_STOP_BUFFER - datetime.now(timezone.utc)).total_seconds())) if end else 45
                soc = await asyncio.wait_for(read_soc(), timeout=status_timeout)
            except Exception:
                logging.warning("Could not read SOC for status", exc_info=True)
            status_now = datetime.now(timezone.utc)
            status_window, status_end = active_window(status_now, config)
            status_task = asyncio.create_task(
                log_status(status_now, config, status_window, status_end, soc)
            )
            status_at = time.monotonic() + STATUS_INTERVAL
        # Wake at the cutoff even when it is less than a polling interval away.
        delay = 1.0
        if end:
            remaining = (end - WINDOW_STOP_BUFFER - datetime.now(timezone.utc)).total_seconds()
            delay = min(delay, max(0, remaining))
        await asyncio.sleep(delay)


def main() -> None:
    import sys

    if sys.argv[1:2] == ["daemon"]:
        parser = argparse.ArgumentParser(prog=f"{Path(sys.argv[0]).name} daemon")
        parser.add_argument("--config", type=Path, required=True, help="Path to the YAML configuration")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true")
        mode.add_argument("--check-config", action="store_true")
        args = parser.parse_args(sys.argv[2:])
        try:
            config = load_config(args.config, args.dry_run)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            parser.error(f"{args.config}: {exc}")
        if args.check_config:
            count = sum(map(len, config.windows.values()))
            print(f"Config OK: {count} weekly windows in {config.zone}")
            return
        GoodWeather.setup_logging(config.log_file)
        asyncio.run(daemon(config))
        return

    args = parse_job(make_parser())
    GoodWeather.setup_logging(args.log_file)
    for attempt in range(1, DEFAULT_MAX_TRIES + 1):
        try:
            asyncio.run(run_job(args))
            return
        except Exception:
            logging.exception("Error (attempt %d/%d)", attempt, DEFAULT_MAX_TRIES)
            if attempt >= DEFAULT_MAX_TRIES:
                raise
            logging.error("Retrying in %d seconds...", DEFAULT_RETRY_DELAY)
            time.sleep(DEFAULT_RETRY_DELAY)


if __name__ == "__main__":
    main()
