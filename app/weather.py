"""Mauritius weather forecast via Tomorrow.io + MMS French bulletin."""

from __future__ import annotations

import io
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

MMS_BULLETIN_URL = (
    "https://metservice.intnet.mu/forecast-bulletin-french-mauritius.php"
)
MMS_RODRIGUES_BULLETIN_URL = (
    "https://metservice.intnet.mu/forecast-bulletin-french-rodrigues.php"
)
MMS_SYNOPTIC_PAGE_URL = "https://metservice.intnet.mu/synoptic-chart.php"
MMS_BASE_URL = "https://metservice.intnet.mu/"
_MMS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}
_SYNOPTIC_CACHE_TTL_SECONDS = 6 * 3600
_SYNOPTIC_FILENAME = "synoptic.png"

try:
    from zoneinfo import ZoneInfo
    MAURITIUS_TZ = ZoneInfo("Indian/Mauritius")
except Exception:
    MAURITIUS_TZ = timezone(timedelta(hours=4))

# Labels follow MMS Mauritius French bulletin wording (not generic FR meteo).
WEATHER_CODE_FR = {
    1000: "Beau temps",
    1100: "Essentiellement beau",
    1101: "Passages nuageux",
    1102: "Nuageux",
    1001: "Ciel couvert",
    2000: "Nuageux",
    2100: "Nuageux",
    4000: "Averses",
    4001: "Pluie",
    4200: "Averses",
    4201: "Forte pluie",
    5000: "Neige",
    5001: "Averses de neige",
    5100: "Neige légère",
    5101: "Forte neige",
    6000: "Pluie verglaçante",
    6001: "Pluie verglaçante",
    6200: "Pluie verglaçante",
    6201: "Forte pluie verglaçante",
    7000: "Grêle",
    7101: "Forte grêle",
    7102: "Grêle légère",
    8000: "Orage",
}

WEATHER_CODE_ICON = {
    1000: "☀️",
    1100: "🌤️",
    1101: "⛅",
    1102: "☁️",
    1001: "☁️",
    2000: "☁️",
    2100: "☁️",
    4000: "🌦️",
    4001: "🌧️",
    4200: "🌦️",
    4201: "🌧️",
    5000: "❄️",
    5001: "🌨️",
    5100: "🌨️",
    5101: "❄️",
    6000: "🧊",
    6001: "🧊",
    6200: "🧊",
    6201: "🧊",
    7000: "🧊",
    7101: "🧊",
    7102: "🧊",
    8000: "⛈️",
}

_FR_WEEKDAYS = ("Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim")
_FR_MONTHS = (
    "jan", "fév", "mar", "avr", "mai", "juin",
    "juil", "aoû", "sep", "oct", "nov", "déc",
)

_weather_forecast_cache: dict[str, Any] = {"expires_at": 0.0, "payload": None}
_CACHE_TTL_SECONDS = 900
_WEATHER_DISK_CACHE = "weather_forecast.json"


def _weather_disk_cache_path() -> Path:
    return _synoptic_cache_dir() / _WEATHER_DISK_CACHE


def _load_weather_disk_cache() -> dict[str, Any] | None:
    path = _weather_disk_cache_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save_weather_disk_cache(payload: dict[str, Any]) -> None:
    try:
        path = _weather_disk_cache_path()
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _friendly_upstream_error(exc: BaseException | str, label: str) -> str:
    text = str(exc)
    if "ConnectTimeout" in text or "timed out" in text.lower() or "Max retries exceeded" in text:
        return f"{label} unreachable"
    return f"{label}: {text}"


def _weather_round(value: Any, suffix: str = "") -> str:
    if value is None:
        return "—"
    try:
        return f"{int(round(float(value)))}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _code_label(code: int | None) -> str:
    if code is None:
        return "—"
    if code in WEATHER_CODE_FR:
        return WEATHER_CODE_FR[code]
    if 1000 <= code < 2000:
        return "Nuageux"
    if 2000 <= code < 3000:
        return "Nuageux"
    if 4000 <= code < 5000:
        return "Averses"
    if 5000 <= code < 6000:
        return "Neige"
    if 6000 <= code < 7000:
        return "Verglas"
    if 7000 <= code < 8000:
        return "Grêle"
    if code >= 8000:
        return "Orage"
    return "—"


def _code_icon(code: int | None) -> str:
    if code is None:
        return "☁️"
    if code in WEATHER_CODE_ICON:
        return WEATHER_CODE_ICON[code]
    if 1000 <= code < 2000:
        return "☁️"
    if 2000 <= code < 3000:
        return "☁️"
    if 4000 <= code < 5000:
        return "🌧️"
    if 5000 <= code < 6000:
        return "❄️"
    if code >= 8000:
        return "⛈️"
    return "☁️"


def _day_label(iso_time: str | None) -> str:
    if not iso_time:
        return "—"
    try:
        raw = iso_time.replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(MAURITIUS_TZ)
        return f"{_FR_WEEKDAYS[local.weekday()]} {local.day} {_FR_MONTHS[local.month - 1]}"
    except Exception:
        return iso_time[:10] if iso_time else "—"


def _pick_code(values: dict) -> int | None:
    for key in ("weatherCodeMax", "weatherCodeMin", "weatherCode"):
        if values.get(key) is not None:
            try:
                return int(values[key])
            except (TypeError, ValueError):
                continue
    return None


def _temp_string(values: dict) -> str:
    tmin = values.get("temperatureMin")
    tmax = values.get("temperatureMax")
    tavg = values.get("temperatureAvg")
    if tmin is not None and tmax is not None:
        try:
            return f"{int(round(float(tmin)))}–{int(round(float(tmax)))} °C"
        except (TypeError, ValueError):
            pass
    if tmax is not None:
        return f"{_weather_round(tmax)} °C"
    if tavg is not None:
        return f"{_weather_round(tavg)} °C"
    return "—"


def _precip_string(values: dict) -> str:
    for key in ("precipitationProbabilityAvg", "precipitationProbabilityMax"):
        if values.get(key) is not None:
            return _weather_round(values[key], " %")
    return "—"


def _humidity_string(values: dict) -> str:
    for key in ("humidityAvg", "humidityMax"):
        if values.get(key) is not None:
            return _weather_round(values[key], " %")
    return "—"


# Port Louis area / Port Mathurin
DEFAULT_MAURITIUS_LOCATION = "-20.1609,57.5012"
DEFAULT_RODRIGUES_LOCATION = "-19.7244,63.4271"


def fetch_tomorrow_weather_forecast(location: str | None = None) -> list[dict]:
    api_key = os.environ.get("TOMORROW_IO_API_KEY", "").strip()
    if not api_key:
        raise ValueError("TOMORROW_IO_API_KEY is not configured")

    location = (location or os.environ.get("WEATHER_LOCATION") or DEFAULT_MAURITIUS_LOCATION).strip()
    units = os.environ.get("WEATHER_UNITS", "metric").strip() or "metric"
    # Ask for enough daily steps so "tomorrow+" can fill a 5-day strip
    end_time = (datetime.now(timezone.utc) + timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")

    response = requests.get(
        "https://api.tomorrow.io/v4/weather/forecast",
        params={
            "location": location,
            "timesteps": "1d",
            "units": units,
            "apikey": api_key,
            "endTime": end_time,
            "fields": ",".join(
                [
                    "temperatureMin",
                    "temperatureMax",
                    "temperatureAvg",
                    "weatherCodeMax",
                    "weatherCodeMin",
                    "precipitationProbabilityAvg",
                    "precipitationProbabilityMax",
                    "humidityAvg",
                    "humidityMax",
                    "windSpeedAvg",
                    "windSpeedMax",
                    "windDirectionAvg",
                    "uvIndexMax",
                ]
            ),
        },
        headers={"accept-encoding": "gzip"},
        timeout=12,
    )
    response.raise_for_status()
    payload = response.json()

    daily = payload.get("timelines", {}).get("daily")
    if isinstance(daily, list):
        return daily

    timelines = payload.get("timelines")
    if isinstance(timelines, list):
        for block in timelines:
            if block.get("timestep") == "1d":
                return block.get("intervals") or block.get("values") or []
    return []


def _round_temp(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _avg_temp_display(day: dict | None) -> tuple[int | None, str]:
    if not day:
        return None, "—"
    tmin = day.get("temp_min")
    tmax = day.get("temp_max")
    try:
        if tmin is not None and tmax is not None:
            avg = int(round((float(tmin) + float(tmax)) / 2))
            return avg, f"{avg}°C"
    except (TypeError, ValueError):
        pass
    temp = (day.get("temp") or "").strip()
    if temp and temp != "—":
        return None, temp.replace(" ", "")
    return None, "—"


def _max_temp_display(day: dict | None) -> tuple[int | None, str]:
    if not day:
        return None, "—"
    tmax = _round_temp(day.get("temp_max"))
    if tmax is not None:
        return tmax, f"{tmax}°C"
    return _avg_temp_display(day)


def _night_temp_display(day: dict | None) -> tuple[int | None, str]:
    if not day:
        return None, "—"
    tmin = _round_temp(day.get("temp_min"))
    if tmin is not None:
        return tmin, f"{tmin}°C"
    return None, "—"


def today_card_from_day(day: dict | None, region: str) -> dict[str, Any]:
    day = day or {}
    temp_avg, temp_avg_display = _avg_temp_display(day)
    temp_max, temp_max_display = _max_temp_display(day)
    temp_night, temp_night_display = _night_temp_display(day)
    return {
        "region": region,
        "icon": day.get("icon") or "⛅",
        "condition": day.get("prevision") or "—",
        "temp_avg": temp_avg,
        "temp_max": temp_max,
        "temp_min": temp_night,
        "temp_display": temp_max_display,
        "temp_max_display": temp_max_display,
        "temp_night_display": temp_night_display,
        "temp_avg_display": temp_avg_display,
        "humidity": day.get("humidity"),
        "humidity_display": None,
    }


def extract_mms_station_humidity(page_text: str) -> dict[str, int]:
    """Parse Humidity: N% from MMS 'Current conditions' station cards."""
    text = page_text or ""
    stations: dict[str, int] = {}
    # Blocks look like: Current conditions \n Station \n ... \n Humidity: 78%
    pattern = re.compile(
        r"(?is)Current\s+conditions\s+(.+?)\s+Humidity:\s*(\d{1,3})\s*%",
    )
    for match in pattern.finditer(text):
        block = re.sub(r"\s+", " ", match.group(1)).strip()
        # Station name is the first line-ish token(s) before condition/temp
        name = block.split(" °")[0].strip()
        # Drop trailing condition words if glued; keep leading station label
        name = re.split(
            r"(?i)\b(cloudy|partly cloudy|clear|sunny|rain|fair|overcast)\b",
            name,
            maxsplit=1,
        )[0].strip(" -")
        name = re.sub(r"\s*\(.*?\)\s*", " ", name).strip()
        if not name:
            continue
        try:
            stations[name] = int(match.group(2))
        except (TypeError, ValueError):
            continue
    return stations


def _humidity_for_region(stations: dict[str, int], region: str) -> tuple[int | None, str | None]:
    if not stations:
        return None, None
    keys = list(stations.keys())
    if region == "Rodrigues":
        preferred = [k for k in keys if re.search(r"(?i)rodrigues", k)]
    else:
        preferred = [
            k
            for k in keys
            if re.search(r"(?i)port\s*louis|vacoas|plaisance", k)
            and not re.search(r"(?i)rodrigues", k)
        ]
        # Prefer Port Louis when present
        port = [k for k in preferred if re.search(r"(?i)port\s*louis", k)]
        if port:
            preferred = port
    if not preferred:
        preferred = keys
    values = [stations[k] for k in preferred if k in stations]
    if not values:
        return None, None
    avg = int(round(sum(values) / len(values)))
    return avg, f"{avg}%"


def normalize_forecast_days(
    raw_days: list[dict],
    max_days: int = 5,
    *,
    start_from_tomorrow: bool = False,
) -> list[dict]:
    max_days = max(1, min(7, int(max_days or 5)))
    today_iso = datetime.now(MAURITIUS_TZ).date().isoformat()
    normalized: list[dict] = []

    for entry in raw_days:
        values = entry.get("values") or {}
        if not isinstance(values, dict):
            values = {}
        code = _pick_code(values)
        iso_time = entry.get("time") or ""
        date_str = iso_time[:10] if iso_time else ""
        if start_from_tomorrow and date_str and date_str <= today_iso:
            continue
        normalized.append(
            {
                "date": date_str,
                "day_label": _day_label(iso_time),
                "weather_code": code,
                "icon": _code_icon(code),
                "prevision": _code_label(code),
                "temp_min": values.get("temperatureMin"),
                "temp_max": values.get("temperatureMax"),
                "temp": _temp_string(values),
                "precipitation": _precip_string(values),
                "humidity": _humidity_string(values),
                "wind": _wind_from_tomorrow_values(values),
                "uv_index": _round_temp(values.get("uvIndexMax")),
            }
        )
        if len(normalized) >= max_days:
            break
    return normalized


def build_weather_brief_from_days(days: list[dict]) -> str:
    """Short one-line fallback from the next forecast day."""
    if not days:
        return ""
    day = days[0]
    return (
        f"{day.get('day_label', '—')} : {day.get('prevision', '—')} "
        f"({day.get('temp', '—')}, précip. {day.get('precipitation', '—')}, "
        f"humidité {day.get('humidity', '—')})"
    )


def build_weather_post_from_forecast(
    today_day: dict | None,
    upcoming: list[dict] | None,
) -> str:
    """French post line from Tomorrow.io — default when MMS bulletin is unavailable."""
    parts: list[str] = []
    if today_day:
        prev = today_day.get("prevision") or "—"
        temp = today_day.get("temp") or "—"
        parts.append(f"Aujourd'hui : {prev}, {temp}")
    for day in (upcoming or [])[:2]:
        label = day.get("day_label") or "—"
        prev = day.get("prevision") or "—"
        temp = day.get("temp") or "—"
        parts.append(f"{label} : {prev}, {temp}")
    if not parts:
        return ""
    return ". ".join(parts) + "."


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        if tag in ("br", "p", "div", "h1", "h2", "h3", "li", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1
        if tag in ("p", "div", "h1", "h2", "h3", "li", "tr"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        text = data.strip()
        if text:
            self.parts.append(text + " ")


def html_to_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(html)
    text = unescape("".join(parser.parts))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def extract_mms_daily_excerpt(page_text: str) -> str:
    """Keep Situation générale + early 24h forecast lines only.

    Stops before max-temp / wind / sea / tides sections.
    """
    lower = page_text.lower()
    start = lower.find("situation générale")
    if start < 0:
        raise ValueError("Could not find 'Situation générale' on MMS bulletin")

    chunk = page_text[start:]
    stop_markers = (
        "La température maximale",
        "Le vent sera",
        "Mer agitée",
        "Marées hautes",
        "Marées basses",
        "Coucher du soleil",
        "Lever du soleil",
        "La pression atmosphérique",
    )
    end = len(chunk)
    for marker in stop_markers:
        idx = chunk.find(marker)
        if idx >= 0:
            end = min(end, idx)

    excerpt = chunk[:end].strip()
    # Drop section headings; keep only the forecast body as one line.
    excerpt = re.sub(
        r"(?i)situation\s+g[ée]n[ée]rale\s*:\s*",
        " ",
        excerpt,
    )
    excerpt = re.sub(
        r"(?i)pr[ée]visions\s+pour\s+les\s+prochaines\s+24\s+heures\s*:\s*",
        " ",
        excerpt,
    )
    excerpt = re.sub(r"\s+", " ", excerpt).strip()
    if not excerpt:
        raise ValueError("MMS daily excerpt was empty")
    return excerpt


def _clean_mms_value(value: str) -> str:
    value = re.sub(r"\s+", " ", (value or "")).strip(" .")
    value = value.replace("\xa0", " ")
    return value


_WIND_DIRS_FR = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO",
)

_WIND_DIR_TO_DEG = {d: i * 22.5 for i, d in enumerate(_WIND_DIRS_FR)}

_WIND_FR_NAME_TO_ABBR = (
    ("nord-nord-est", "NNE"),
    ("nord-nord-ouest", "NNO"),
    ("sud-sud-est", "SSE"),
    ("sud-sud-ouest", "SSO"),
    ("nord-est", "NE"),
    ("nord-ouest", "NO"),
    ("sud-est", "SE"),
    ("sud-ouest", "SO"),
    ("est-nord-est", "ENE"),
    ("est-sud-est", "ESE"),
    ("ouest-nord-ouest", "ONO"),
    ("ouest-sud-ouest", "OSO"),
    ("nord", "N"),
    ("sud", "S"),
    ("est", "E"),
    ("ouest", "O"),
)


def _degrees_to_wind_dir(degrees: Any) -> str | None:
    try:
        deg = float(degrees) % 360.0
    except (TypeError, ValueError):
        return None
    idx = int((deg / 22.5) + 0.5) % 16
    return _WIND_DIRS_FR[idx]


def _wind_dir_to_degrees(direction: Any) -> float | None:
    if direction is None:
        return None
    if isinstance(direction, (int, float)):
        try:
            return float(direction) % 360.0
        except (TypeError, ValueError):
            return None
    key = str(direction).strip().upper().replace(" ", "")
    return _WIND_DIR_TO_DEG.get(key)


def _normalize_wind_dir_abbr(direction: Any) -> str | None:
    """Map French names / abbreviations to compact labels (NO, NE, …)."""
    if direction is None:
        return None
    raw = str(direction).strip()
    if not raw:
        return None
    compact = raw.upper().replace(" ", "").replace(".", "")
    if compact in _WIND_DIR_TO_DEG:
        return compact
    lower = re.sub(r"\s+", " ", raw.lower())
    lower = lower.replace("–", "-").replace("—", "-")
    lower = re.sub(r"\s*-\s*", "-", lower)
    for name, abbr in _WIND_FR_NAME_TO_ABBR:
        if name in lower:
            return abbr
    # Already short French compound without hyphens, e.g. "nordouest"
    collapsed = lower.replace("-", "").replace(" ", "")
    for name, abbr in _WIND_FR_NAME_TO_ABBR:
        if name.replace("-", "") == collapsed:
            return abbr
    return None


def _wind_from_tomorrow_values(values: dict) -> dict[str, Any] | None:
    speed = None
    for key in ("windSpeedAvg", "windSpeedMax", "windSpeed"):
        if values.get(key) is not None:
            try:
                # Tomorrow.io metric wind is m/s → km/h
                speed = int(round(float(values[key]) * 3.6))
                break
            except (TypeError, ValueError):
                continue
    direction = None
    for key in ("windDirectionAvg", "windDirection"):
        if values.get(key) is not None:
            direction = _degrees_to_wind_dir(values.get(key))
            if direction:
                break
    direction = _normalize_wind_dir_abbr(direction) or direction
    degrees = _wind_dir_to_degrees(direction)
    if speed is None and not direction:
        return None
    parts = []
    if direction:
        parts.append(direction)
    if speed is not None:
        parts.append(f"{speed} km/h")
    return {
        "speed": speed,
        "direction": direction,
        "degrees": degrees,
        "display": " ".join(parts) if parts else "—",
    }


def extract_mms_wind(page_text: str) -> dict[str, Any] | None:
    """Parse MMS French wind line (sera / soufflera / vent : …)."""
    match = re.search(
        r"(?is)le\s+vent\s+(?:sera|soufflera|souffle)\s*[:\s]*(.+?)(?=\n\s*(?:Mer|Mar[ée]es|Coucher|Lever|La\s+pression|La\s+temp|La\s+pluv)|$)",
        page_text or "",
    )
    if not match:
        match = re.search(
            r"(?is)vent\s*:\s*(.+?)(?=\n\s*(?:Mer|Mar[ée]es|Coucher|Lever|La\s+pression)|$)",
            page_text or "",
        )
    if not match:
        return None
    raw = _clean_mms_value(match.group(1))
    if not raw:
        return None
    # Compact wording for the post line
    display = re.sub(r"(?i)\bde\s+secteur\s+", "", raw)
    display = re.sub(r"(?i)\b(?:sera|soufflera|souffle)\s+", "", display)
    display = re.sub(r"(?i)\benviron\s+", "", display)
    display = re.sub(r"(?i)\s+devenant\s+variable.*$", "", display)
    display = re.sub(r"(?i)\s+durant\s+la\s+nuit.*$", "", display)
    display = re.sub(r"\s+", " ", display).strip(" .")
    # Prefer "du nord-ouest 15 km/h" style for the canvas
    speed = None
    speed_match = re.search(
        r"(\d{1,3})\s*(?:à|-)?\s*(\d{1,3})?\s*km\s*/?\s*h",
        display,
        flags=re.I,
    )
    if speed_match:
        try:
            a = int(speed_match.group(1))
            b = int(speed_match.group(2)) if speed_match.group(2) else a
            speed = int(round((a + b) / 2))
        except (TypeError, ValueError):
            speed = None
    direction = None
    dir_match = re.search(
        r"(?i)(?:du|d['’]|de\s+)?"
        r"((?:nord|sud|est|ouest)"
        r"(?:\s*-\s*(?:nord|sud|est|ouest)){0,2})",
        display,
    )
    if dir_match:
        direction = _normalize_wind_dir_abbr(dir_match.group(1))
    if not direction:
        abbr_match = re.search(
            r"\b(NNE|NNO|SSE|SSO|ENE|ESE|ONO|OSO|NE|NO|SE|SO|N|S|E|O)\b",
            display,
            flags=re.I,
        )
        if abbr_match:
            direction = abbr_match.group(1).upper()
    degrees = _wind_dir_to_degrees(direction)
    # Compact display: abbr + speed (e.g. "NO 15 km/h")
    if direction and speed is not None:
        display = f"{direction} {speed} km/h"
    elif direction:
        display = direction
    elif speed is not None and "km" not in display.lower():
        display = f"{display} {speed} km/h".strip()
    return {
        "speed": speed,
        "direction": direction,
        "degrees": degrees,
        "display": display,
        "raw": raw,
    }


def extract_mms_details(page_text: str) -> list[dict[str, str]]:
    """Parse tides / sun / pressure / wind lines for post icons."""
    patterns = [
        ("high_tide", "🌊", "Marées hautes", r"(?i)mar[ée]es\s+hautes\s*:\s*(.+?)(?=\n|Mar[ée]es\s+basses|Coucher|Lever|La pression|$)"),
        ("low_tide", "🌊", "Marées basses", r"(?i)mar[ée]es\s+basses\s*:\s*(.+?)(?=\n|Coucher|Lever|La pression|$)"),
        ("sunset", "🌇", "Coucher du soleil", r"(?i)coucher\s+du\s+soleil\s*:\s*(.+?)(?=\n|Lever|La pression|$)"),
        ("sunrise", "🌅", "Lever du soleil", r"(?i)lever\s+du\s+soleil(?:\s*\([^)]*\))?\s*:\s*(.+?)(?=\n|La pression|$)"),
        (
            "pressure",
            "📉",
            "Pression",
            # MMS wording varies: "La pression atmosphérique à … :" or shorter "Pression :"
            r"(?i)(?:la\s+)?pression(?:\s+atmosph[ée]rique)?(?:\s+[àa]\s+[^\n:]{0,40})?\s*:\s*(.+?)(?=\n|$)",
        ),
    ]
    details: list[dict[str, str]] = []
    for key, icon, label, pattern in patterns:
        match = re.search(pattern, page_text, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            continue
        value = _clean_mms_value(match.group(1))
        if not value:
            continue
        # Compact tide wording: drop "demain" / "et", use "/"
        if key in ("high_tide", "low_tide"):
            value = re.sub(r"(?i)\s*et\s+demain\s*", " / ", value)
            value = re.sub(r"(?i)\bdemain\b\s*", "", value)
            value = re.sub(r"(?i)\s+et\s+", " / ", value)
            value = re.sub(r"\s*/\s*", " / ", value)
            value = re.sub(r"\s+", " ", value).strip(" /")
        if key == "pressure":
            # e.g. "1015 hectopascals" -> "1015 hPa"
            num = re.search(r"(\d{3,4})", value)
            if num:
                value = f"{num.group(1)} hPa"
            else:
                value = re.sub(r"(?i)hectopascals?", "hPa", value)
                value = re.sub(r"\s+", " ", value).strip()
        details.append(
            {
                "key": key,
                "icon": icon,
                "label": label,
                "value": value,
            }
        )
    wind = extract_mms_wind(page_text)
    if wind and wind.get("display"):
        wind_item = {
            "key": "wind",
            "icon": "→",
            "label": "Vent",
            "value": wind["display"],
            "speed": wind.get("speed"),
            "direction": wind.get("direction"),
            "degrees": wind.get("degrees"),
        }
        # Keep wind immediately after sunrise (before pressure)
        insert_at = next(
            (i + 1 for i, d in enumerate(details) if d.get("key") == "sunrise"),
            None,
        )
        if insert_at is None:
            details.append(wind_item)
        else:
            details.insert(insert_at, wind_item)
    return details


_FR_MONTH_NAME_TO_INDEX = {
    "janvier": 1,
    "février": 2,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "août": 8,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12,
    "decembre": 12,
}


def _mms_condition_from_text(text: str) -> tuple[str, str]:
    """Pick today's condition + icon from MMS bulletin wording."""
    lower = (text or "").lower()
    checks = (
        ("orage", "Orage", "⛈️"),
        ("forte pluie", "Forte pluie", "🌧️"),
        ("averses", "Averses", "🌦️"),
        ("pluie", "Pluie", "🌧️"),
        ("bruine", "Bruine", "🌦️"),
        ("brouillard", "Nuageux", "☁️"),
        ("ciel voilé", "Nuageux", "☁️"),
        ("ciel voile", "Nuageux", "☁️"),
        ("brume", "Nuageux", "☁️"),
        ("mi-couvert", "Mi-couvert", "⛅"),
        ("passages nuageux", "Passages nuageux", "⛅"),
        ("partiellement nuageux", "Passages nuageux", "⛅"),
        ("parfois nuageux", "Nuageux", "☁️"),
        ("nuageux", "Nuageux", "☁️"),
        ("ciel couvert", "Ciel couvert", "☁️"),
        ("couvert", "Ciel couvert", "☁️"),
        ("beau temps", "Beau temps", "☀️"),
        ("essentiellement beau", "Essentiellement beau", "☀️"),
        ("ensoleillé", "Beau temps", "☀️"),
        ("ensoleille", "Beau temps", "☀️"),
        (" beau", "Beau temps", "☀️"),
    )
    for needle, label, icon in checks:
        if needle in lower:
            return label, icon
    return "Variable", "⛅"


_MOON_PHASES = (
    (0.0625, "Nouvelle lune", "🌑"),
    (0.1875, "Premier croissant", "🌒"),
    (0.3125, "Premier quartier", "🌓"),
    (0.4375, "Lune gibbeuse croissante", "🌔"),
    (0.5625, "Pleine lune", "🌕"),
    (0.6875, "Lune gibbeuse décroissante", "🌖"),
    (0.8125, "Dernier quartier", "🌗"),
    (0.9375, "Dernier croissant", "🌘"),
    (1.0001, "Nouvelle lune", "🌑"),
)

# Legacy fallback only if PyEphem is unavailable
_NEW_MOON_REF = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
_SYNODIC_MONTH_DAYS = 29.530588853


def _moon_label_icon(phase_fraction: float) -> tuple[str, str]:
    label, icon = "Nouvelle lune", "🌑"
    for edge, name, emoji in _MOON_PHASES:
        if phase_fraction < edge:
            return name, emoji
    return label, icon


def moon_phase_for_date(dt: datetime) -> dict[str, Any]:
    """
    Precise moon phase for a calendar date (Mauritius local noon).

    Uses PyEphem lunar ephemeris: illuminated fraction + age in synodic cycle
    between consecutive new moons (not a fixed-month approximation).
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MAURITIUS_TZ)
    # Evaluate at local noon so the "day" phase is stable for the bulletin date
    local_noon = dt.astimezone(MAURITIUS_TZ).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    utc = local_noon.astimezone(timezone.utc)

    try:
        import ephem  # type: ignore

        ephem_date = ephem.Date(utc)
        moon = ephem.Moon(ephem_date)
        # Illuminated percentage from ephemeris (0–100)
        illumination = int(round(float(moon.phase)))
        illumination = max(0, min(100, illumination))

        prev_new = ephem.previous_new_moon(ephem_date)
        next_new = ephem.next_new_moon(ephem_date)
        cycle_days = float(next_new - prev_new) or _SYNODIC_MONTH_DAYS
        age_days = float(ephem_date - prev_new)
        phase = (age_days / cycle_days) % 1.0
        waxing = phase < 0.5

        label, icon = _moon_label_icon(phase)
        return {
            "moon_phase": label,
            "moon_icon": icon,
            "moon_illumination": illumination,
            "moon_phase_fraction": round(phase, 4),
            "moon_waxing": waxing,
            "moon_source": "ephem",
        }
    except Exception:
        # Fallback: fixed synodic-month estimate
        days = (utc - _NEW_MOON_REF).total_seconds() / 86400.0
        phase = (days % _SYNODIC_MONTH_DAYS) / _SYNODIC_MONTH_DAYS
        label, icon = _moon_label_icon(phase)
        illumination = round(abs(0.5 - abs(phase - 0.5)) * 2 * 100)
        return {
            "moon_phase": label,
            "moon_icon": icon,
            "moon_illumination": illumination,
            "moon_phase_fraction": round(phase, 4),
            "moon_waxing": phase < 0.5,
            "moon_source": "approx",
        }


def extract_mms_today_summary(
    page_text: str,
    excerpt: str = "",
    region: str = "Île Maurice",
) -> dict[str, Any]:
    """Today hero card from MMS figures (Maurice or Rodrigues)."""
    now = datetime.now(MAURITIUS_TZ)
    hero_date = now
    date_label = f"{_FR_WEEKDAYS[now.weekday()]} {now.day} {_FR_MONTHS[now.month - 1]}"

    date_match = re.search(
        r"(?i)émis\s+à\s+\S+\s+(\w+)\s+(\d{1,2})\s+(\w+)\s+(\d{4})",
        page_text or "",
    )
    if date_match:
        weekday_raw, day_raw, month_raw, year_raw = date_match.groups()
        month_idx = _FR_MONTH_NAME_TO_INDEX.get(month_raw.lower())
        try:
            day_i = int(day_raw)
            year_i = int(year_raw)
            if month_idx:
                hero_date = datetime(year_i, month_idx, day_i, 12, 0, tzinfo=MAURITIUS_TZ)
                date_label = f"{_FR_WEEKDAYS[hero_date.weekday()]} {hero_date.day} {_FR_MONTHS[hero_date.month - 1]}"
            else:
                date_label = f"{weekday_raw[:3].capitalize()} {day_i} {month_raw[:3].lower()}"
        except (TypeError, ValueError):
            pass

    temp_values: list[int] = []
    for a, b in re.findall(
        r"(?i)entre\s+(\d{1,2})\s+et\s+(\d{1,2})\s+degr",
        page_text or "",
    ):
        try:
            temp_values.extend([int(a), int(b)])
        except (TypeError, ValueError):
            continue

    temp_min = min(temp_values) if temp_values else None
    temp_max = max(temp_values) if temp_values else None
    temp_avg = int(round(sum(temp_values) / len(temp_values))) if temp_values else None
    temp_display = f"{temp_max}°C" if temp_max is not None else "—"
    temp_night_display = f"{temp_min}°C" if temp_min is not None else "—"

    condition, icon = _mms_condition_from_text(excerpt or page_text or "")
    moon = moon_phase_for_date(hero_date)
    return {
        "region": region,
        "date_label": date_label,
        "condition": condition,
        "icon": icon,
        "temp_avg": temp_avg,
        "temp_min": temp_min,
        "temp_max": temp_max,
        "temp_display": temp_display,
        "temp_max_display": temp_display,
        "temp_night_display": temp_night_display,
        **moon,
    }


def _fetch_mms_page(url: str) -> str:
    # Bust intermediate caches on MMS (pages often send max-age=7200)
    # Short connect timeout: metservice.intnet.mu often hangs from the droplet.
    sep = "&" if "?" in url else "?"
    response = requests.get(
        f"{url}{sep}_={int(time.time())}",
        timeout=(5, 15),
        headers=_MMS_HEADERS,
    )
    response.raise_for_status()
    return html_to_text(response.text)


def _synoptic_cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def fetch_mms_synoptic_chart_url() -> str:
    """Parse the live MMS synoptic page for the current *_chart.jpg URL."""
    response = requests.get(MMS_SYNOPTIC_PAGE_URL, timeout=20, headers=_MMS_HEADERS)
    response.raise_for_status()
    html = response.text
    match = re.search(
        r"""(?i)(?:src|href)\s*=\s*["']([^"']*mmsimages/[^"']*_chart\.jpg)["']""",
        html,
    )
    if not match:
        match = re.search(r"""(?i)(https?://[^\s"'<>]+_chart\.jpg)""", html)
    if not match:
        match = re.search(r"""(?i)((?:\.?/)?mmsimages/[^"'<>\s]+_chart\.jpg)""", html)
    if not match:
        raise ValueError("No synoptic chart image found on MMS synoptic page")
    return urljoin(MMS_BASE_URL, match.group(1).strip())


_SYNOPTIC_RESTYLE_VERSION = "obs-isobars-fullcanvas-v10"


def _crop_near_white_border(im: Any, threshold: int = 248) -> Any:
    """Trim near-white margins from the MMS chart JPEG."""
    rgb = im.convert("RGB")
    pixels = rgb.load()
    width, height = rgb.size
    left, top, right, bottom = 0, 0, width, height

    def row_is_border(y: int) -> bool:
        for x in range(width):
            r, g, b = pixels[x, y]
            if r < threshold or g < threshold or b < threshold:
                return False
        return True

    def col_is_border(x: int) -> bool:
        for y in range(height):
            r, g, b = pixels[x, y]
            if r < threshold or g < threshold or b < threshold:
                return False
        return True

    while top < bottom - 1 and row_is_border(top):
        top += 1
    while bottom > top + 1 and row_is_border(bottom - 1):
        bottom -= 1
    while left < right - 1 and col_is_border(left):
        left += 1
    while right > left + 1 and col_is_border(right - 1):
        right -= 1
    if right - left < width * 0.5 or bottom - top < height * 0.5:
        return im
    return im.crop((left, top, right, bottom))


def _is_mms_sea_color(r: int, g: int, b: int) -> bool:
    """Cyan / soft-teal ocean fill used on MMS charts."""
    return g > 200 and b > 200 and r < 220 and abs(g - b) < 55 and (g + b) > (r * 2 + 40)


def _is_mms_grid_color(r: int, g: int, b: int) -> bool:
    """Mint / lime lat-lon grid wash (distinct from deep cyan sea)."""
    # Classic MMS grid: ~ (200, 250, 205)
    if g > 230 and 175 <= b <= 235 and 150 <= r <= 225 and (g - b) >= 12:
        return True
    if g > 240 and b > 185 and r > 170 and (g - b) > 20 and (g - r) > 20:
        return True
    return False


def _erase_lat_lon_grid(im: Any) -> Any:
    """Paint lat/lon grid lines to sea cyan so they drop out in the transparent pass."""
    rgba = im.convert("RGBA")
    pixels = rgba.load()
    width, height = rgba.size
    sea_fill = (170, 255, 255, 255)

    # Direct color replace for mint grid pixels
    for y in range(height):
        for x in range(width):
            r, g, b, a = pixels[x, y]
            if _is_mms_grid_color(r, g, b):
                pixels[x, y] = sea_fill

    # Structural pass: long near-vertical / near-horizontal soft lines that aren't ink
    def is_ink(r: int, g: int, b: int) -> bool:
        if r < 50 and g < 50 and b < 50:
            return True
        if r > 140 and g < 110 and b < 110 and r > g + 40:
            return True
        if b > 130 and b > r + 25 and b >= g and r < 140:
            return True
        return False

    def is_soft_gridish(r: int, g: int, b: int) -> bool:
        if is_ink(r, g, b) or _is_mms_sea_color(r, g, b):
            return False
        if _is_mms_grid_color(r, g, b):
            return True
        # Anti-aliased grid fringe near sea
        if g > 210 and b > 190 and r > 140 and abs(g - b) < 70 and (g + b) > 420:
            return True
        return False

    # Vertical lines
    for x in range(width):
        y = 0
        while y < height:
            if not is_soft_gridish(*pixels[x, y][:3]):
                y += 1
                continue
            y0 = y
            while y < height and is_soft_gridish(*pixels[x, y][:3]):
                y += 1
            if y - y0 >= max(40, height // 12):
                for yy in range(y0, y):
                    pixels[x, yy] = sea_fill

    # Horizontal lines
    for y in range(height):
        x = 0
        while x < width:
            if not is_soft_gridish(*pixels[x, y][:3]):
                x += 1
                continue
            x0 = x
            while x < width and is_soft_gridish(*pixels[x, y][:3]):
                x += 1
            if x - x0 >= max(40, width // 12):
                for xx in range(x0, x):
                    pixels[xx, y] = sea_fill

    return rgba


def _remove_mms_info_label(im: Any) -> Any:
    """Erase the white/red MMS date box (top-left on the official chart)."""
    from PIL import ImageDraw

    rgba = im.convert("RGBA")
    pixels = rgba.load()
    width, height = rgba.size
    search_w = min(width, 520)
    search_h = min(height, 220)
    red_xs: list[int] = []
    red_ys: list[int] = []
    for y in range(search_h):
        for x in range(search_w):
            r, g, b, _a = pixels[x, y]
            if r > 170 and g < 90 and b < 90:
                red_xs.append(x)
                red_ys.append(y)
    if not red_xs:
        return rgba

    left = max(0, min(red_xs) - 8)
    top = max(0, min(red_ys) - 8)
    right = min(width, max(red_xs) + 8)
    bottom = min(height, max(red_ys) + 8)

    # Sample sea color just outside the box to fill
    sample_points = [
        (min(width - 1, right + 12), min(height - 1, (top + bottom) // 2)),
        (min(width - 1, (left + right) // 2), min(height - 1, bottom + 12)),
        (max(0, left - 12), min(height - 1, (top + bottom) // 2)),
    ]
    fill = (170, 255, 255, 255)
    for sx, sy in sample_points:
        r, g, b, a = pixels[sx, sy]
        if _is_mms_sea_color(r, g, b):
            fill = (r, g, b, 255)
            break

    draw = ImageDraw.Draw(rgba)
    draw.rectangle((left, top, right, bottom), fill=fill)
    return rgba


def _crop_synoptic_focus(
    im: Any,
    top_frac: float = 0.10,
    bottom_frac: float = 0.14,
    left_frac: float = 0.02,
    right_frac: float = 0.14,
) -> Any:
    """Crop to zoom on Mauritius / Mascarenes (trim east lon band + outer lat)."""
    width, height = im.size
    left = int(width * left_frac)
    right = int(width * (1.0 - right_frac))
    top = int(height * top_frac)
    bottom = int(height * (1.0 - bottom_frac))
    if right - left < width * 0.45 or bottom - top < height * 0.45:
        return im
    return im.crop((left, top, right, bottom))


def _transparent_white_line_synoptic(im: Any) -> Any:
    """
    Transparent sea/paper; black isobars/labels → white;
    keep red L/W and blue H/fronts.
    """
    rgba = im.convert("RGBA")
    pixels = rgba.load()
    width, height = rgba.size
    for y in range(height):
        for x in range(width):
            r, g, b, a = pixels[x, y]
            # Sea / cyan / lat-lon grid → transparent
            if _is_mms_sea_color(r, g, b) or _is_mms_grid_color(r, g, b):
                pixels[x, y] = (0, 0, 0, 0)
                continue
            # Near-white paper / label fill → transparent
            if r > 235 and g > 235 and b > 235:
                pixels[x, y] = (0, 0, 0, 0)
                continue
            # Soft greys / residual grid wash
            if r > 210 and g > 220 and b > 200 and abs(g - b) < 40:
                pixels[x, y] = (0, 0, 0, 0)
                continue
            # Red marks (L, W, island names) — keep vivid
            if r > 140 and g < 110 and b < 110 and r > g + 40:
                pixels[x, y] = (255, max(40, g), max(40, b), 255)
                continue
            # Blue marks (H, fronts, troughs)
            if b > 130 and b > r + 25 and b >= g and r < 140:
                pixels[x, y] = (max(30, r), max(80, g), 255, 255)
                continue
            # Dark ink (isobars, pressure numbers, coastline) → white
            luminance = 0.299 * r + 0.587 * g + 0.114 * b
            if luminance < 125:
                # Soften mid greys into translucent white, hard black → solid white
                alpha = 255 if luminance < 90 else int(255 - (luminance - 90) * 2.2)
                pixels[x, y] = (255, 255, 255, max(0, min(255, alpha)))
                continue
            # Land texture / residual grid wash → transparent (outlines kept via dark ink)
            pixels[x, y] = (0, 0, 0, 0)
    return rgba


def _apply_rounded_corners(im: Any, radius: int = 28) -> Any:
    from PIL import Image, ImageDraw

    rgba = im.convert("RGBA")
    width, height = rgba.size
    radius = max(8, min(radius, width // 8, height // 8))
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, width, height), radius=radius, fill=255)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.paste(rgba, (0, 0), mask=mask)
    return out


def _strip_residual_grid_lines(im: Any, min_run: int = 36, max_alpha: int = 100) -> Any:
    """Remove faint full-span H/V ghosts left after resize (lat/lon remnants)."""
    rgba = im.convert("RGBA")
    pixels = rgba.load()
    width, height = rgba.size

    def is_faint_grid(r: int, g: int, b: int, a: int) -> bool:
        if a <= 8 or a > max_alpha:
            return False
        if r < 170 or g < 170 or b < 170:
            return False
        return abs(r - g) < 35 and abs(g - b) < 35

    def clear_runs_vertical() -> None:
        for x in range(width):
            y = 0
            while y < height:
                if not is_faint_grid(*pixels[x, y]):
                    y += 1
                    continue
                y0 = y
                while y < height and is_faint_grid(*pixels[x, y]):
                    y += 1
                if y - y0 >= min_run:
                    for yy in range(y0, y):
                        pixels[x, yy] = (0, 0, 0, 0)

    def clear_runs_horizontal() -> None:
        for y in range(height):
            x = 0
            while x < width:
                if not is_faint_grid(*pixels[x, y]):
                    x += 1
                    continue
                x0 = x
                while x < width and is_faint_grid(*pixels[x, y]):
                    x += 1
                if x - x0 >= min_run:
                    for xx in range(x0, x):
                        pixels[xx, y] = (0, 0, 0, 0)

    clear_runs_vertical()
    clear_runs_horizontal()

    def faint_count_row(y: int) -> int:
        return sum(1 for x in range(width) if is_faint_grid(*pixels[x, y]))

    def faint_count_col(x: int) -> int:
        return sum(1 for y in range(height) if is_faint_grid(*pixels[x, y]))

    # Thin H/V bands (lat/lon): lots of faint white on a row/col vs neighbors
    for y in range(2, height - 2):
        faint = faint_count_row(y)
        if faint < width * 0.10:
            continue
        if faint > faint_count_row(y - 2) * 1.8 and faint > faint_count_row(y + 2) * 1.8:
            for x in range(width):
                if is_faint_grid(*pixels[x, y]):
                    pixels[x, y] = (0, 0, 0, 0)
            # also clear 1px fringe
            for yy in (y - 1, y + 1):
                for x in range(width):
                    if is_faint_grid(*pixels[x, yy]):
                        pixels[x, yy] = (0, 0, 0, 0)

    for x in range(2, width - 2):
        faint = faint_count_col(x)
        if faint < height * 0.10:
            continue
        if faint > faint_count_col(x - 2) * 1.8 and faint > faint_count_col(x + 2) * 1.8:
            for y in range(height):
                if is_faint_grid(*pixels[x, y]):
                    pixels[x, y] = (0, 0, 0, 0)
            for xx in (x - 1, x + 1):
                for y in range(height):
                    if is_faint_grid(*pixels[xx, y]):
                        pixels[xx, y] = (0, 0, 0, 0)

    # Degree labels (5S / 40E etc.) sit on the chart edges as small white glyphs
    edge = max(28, width // 36)
    for y in range(height):
        for x in list(range(0, edge)) + list(range(width - edge, width)):
            r, g, b, a = pixels[x, y]
            if a > 0 and r > 160 and g > 160 and b > 160 and abs(r - g) < 40:
                # Keep strong isobar ink near edges; drop soft label glyphs
                if a < 230:
                    pixels[x, y] = (0, 0, 0, 0)

    return rgba


def ensure_mms_synoptic_chart(force: bool = False) -> dict[str, Any]:
    """
    Build SWIO synoptic from free SYNOP/METAR obs (Ogimet + IEM) on a permanent basemap.
    Returns {url, source_url, version, error}.
    """
    from app.weather_synoptic import prepare_observation_synoptic_png

    cache_path = _synoptic_cache_dir() / _SYNOPTIC_FILENAME
    meta_path = _synoptic_cache_dir() / "synoptic.meta"
    now = time.time()

    if not force and cache_path.is_file() and meta_path.is_file():
        try:
            meta_raw = meta_path.read_text(encoding="utf-8").strip().split("\n")
            expires_at = float(meta_raw[0])
            source_url = meta_raw[1] if len(meta_raw) > 1 else ""
            style_ver = meta_raw[2] if len(meta_raw) > 2 else ""
            if expires_at > now and style_ver == _SYNOPTIC_RESTYLE_VERSION:
                version = int(cache_path.stat().st_mtime)
                return {
                    "url": f"/static/weather_cache/{_SYNOPTIC_FILENAME}?v={version}",
                    "source_url": source_url,
                    "version": version,
                    "error": None,
                }
        except Exception:
            pass

    try:
        png_bytes, info = prepare_observation_synoptic_png()
        source_url = (
            f"obs:{info.get('source')} ({info.get('obs_count', 0)} stations)"
        )
        cache_path.write_bytes(png_bytes)
        meta_path.write_text(
            f"{now + _SYNOPTIC_CACHE_TTL_SECONDS}\n{source_url}\n{_SYNOPTIC_RESTYLE_VERSION}\n",
            encoding="utf-8",
        )
        version = int(cache_path.stat().st_mtime)
        return {
            "url": f"/static/weather_cache/{_SYNOPTIC_FILENAME}?v={version}",
            "source_url": source_url,
            "version": version,
            "error": None,
        }
    except Exception as exc:
        if cache_path.is_file():
            version = int(cache_path.stat().st_mtime)
            return {
                "url": f"/static/weather_cache/{_SYNOPTIC_FILENAME}?v={version}",
                "source_url": "",
                "version": version,
                "error": str(exc),
            }
        return {
            "url": None,
            "source_url": None,
            "version": None,
            "error": str(exc),
        }


def fetch_mms_bulletin() -> dict[str, Any]:
    page_text = _fetch_mms_page(MMS_BULLETIN_URL)
    excerpt = extract_mms_daily_excerpt(page_text)
    return {
        "mms_bulletin": excerpt,
        "mms_details": extract_mms_details(page_text),
        "mms_today": extract_mms_today_summary(page_text, excerpt, region="Île Maurice"),
        "mms_humidity_stations": extract_mms_station_humidity(page_text),
    }


def fetch_mms_rodrigues_bulletin() -> dict[str, Any]:
    """Official Rodrigues French bulletin from MMS."""
    page_text = _fetch_mms_page(MMS_RODRIGUES_BULLETIN_URL)
    try:
        excerpt = extract_mms_daily_excerpt(page_text)
    except ValueError:
        # Fallback: keep forecast body before tides/sun if heading differs slightly
        lower = page_text.lower()
        start = lower.find("prévisions pour les prochaines 24")
        if start < 0:
            start = 0
        chunk = page_text[start:]
        end = len(chunk)
        for marker in ("Marées hautes", "Coucher du soleil", "La pluviométrie"):
            idx = chunk.find(marker)
            if idx >= 0:
                end = min(end, idx)
        excerpt = re.sub(r"\s+", " ", chunk[:end]).strip()
    today = extract_mms_today_summary(page_text, excerpt, region="Rodrigues")
    return {
        "mms_bulletin_rodrigues": excerpt,
        "mms_today_rodrigues": today,
        "mms_humidity_stations": extract_mms_station_humidity(page_text),
    }


def _mauritius_mslp_from_obs() -> str | None:
    """Fallback pressure from Mauritius SYNOP/METAR when MMS bulletin omits it."""
    try:
        from app.weather_synoptic import collect_surface_pressure_obs
    except Exception:
        return None
    try:
        obs = collect_surface_pressure_obs()
    except Exception:
        return None
    prefer_ids = {"61990", "FIMP"}
    preferred = [o for o in obs if str(o.get("id", "")).upper() in prefer_ids]
    candidates = preferred or [
        o for o in obs
        if o.get("lon") is not None and o.get("lat") is not None
        and 57.0 <= float(o["lon"]) <= 58.0 and -21.0 <= float(o["lat"]) <= -19.5
    ]
    if not candidates:
        return None
    # Prefer newest observation
    candidates.sort(key=lambda o: o.get("time") or "", reverse=True)
    try:
        mslp = float(candidates[0]["mslp"])
    except (TypeError, ValueError, KeyError):
        return None
    if mslp < 950 or mslp > 1055:
        return None
    return f"{int(round(mslp))} hPa"


def fetch_mauritius_uv_index() -> dict[str, Any] | None:
    """Daily max UV for Mauritius (Open-Meteo — no API key)."""
    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": -20.1609,
                "longitude": 57.5012,
                "daily": "uv_index_max",
                "timezone": "Indian/Mauritius",
                "forecast_days": 1,
            },
            timeout=12,
            headers=_MMS_HEADERS,
        )
        response.raise_for_status()
        daily = (response.json() or {}).get("daily") or {}
        values = daily.get("uv_index_max") or []
        if not values or values[0] is None:
            return None
        uv = float(values[0])
        if uv < 0 or uv > 20:
            return None
        # Round to nearest integer for the post (e.g. 7.7 → 8)
        uv_i = int(round(uv))
        return {
            "uv_index": uv_i,
            "display": f"UV {uv_i}",
        }
    except Exception:
        return None


def _format_mauritius_clock(iso_local: str) -> str:
    """Turn Open-Meteo local ISO time into MMS-style 10h01."""
    try:
        dt = datetime.fromisoformat(iso_local)
    except Exception:
        return ""
    return f"{dt.hour:02d}h{dt.minute:02d}"


def fetch_mauritius_sun_times() -> dict[str, str] | None:
    """Sunrise / sunset for Port Louis via Open-Meteo (no API key)."""
    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": -20.1609,
                "longitude": 57.5012,
                "daily": "sunrise,sunset",
                "timezone": "Indian/Mauritius",
                "forecast_days": 1,
            },
            timeout=(5, 12),
            headers=_MMS_HEADERS,
        )
        response.raise_for_status()
        daily = (response.json() or {}).get("daily") or {}
        sunrises = daily.get("sunrise") or []
        sunsets = daily.get("sunset") or []
        out: dict[str, str] = {}
        if sunrises and sunrises[0]:
            clock = _format_mauritius_clock(str(sunrises[0]))
            if clock:
                out["sunrise"] = clock
        if sunsets and sunsets[0]:
            clock = _format_mauritius_clock(str(sunsets[0]))
            if clock:
                out["sunset"] = clock
        return out or None
    except Exception:
        return None


def fetch_mauritius_tide_times() -> dict[str, str] | None:
    """High/low tide clocks from Open-Meteo marine sea level (modelled, not MMS)."""
    try:
        response = requests.get(
            "https://marine-api.open-meteo.com/v1/marine",
            params={
                "latitude": -20.1609,
                "longitude": 57.5012,
                "hourly": "sea_level_height_msl",
                "timezone": "Indian/Mauritius",
                "forecast_days": 1,
            },
            timeout=(5, 15),
            headers=_MMS_HEADERS,
        )
        response.raise_for_status()
        hourly = (response.json() or {}).get("hourly") or {}
        times = hourly.get("time") or []
        heights = hourly.get("sea_level_height_msl") or []
        if len(times) < 3 or len(heights) != len(times):
            return None

        highs: list[str] = []
        lows: list[str] = []
        for i in range(1, len(heights) - 1):
            prev_h, cur_h, next_h = heights[i - 1], heights[i], heights[i + 1]
            if prev_h is None or cur_h is None or next_h is None:
                continue
            clock = _format_mauritius_clock(str(times[i]))
            if not clock:
                continue
            if cur_h > prev_h and cur_h > next_h:
                highs.append(clock)
            elif cur_h < prev_h and cur_h < next_h:
                lows.append(clock)

        out: dict[str, str] = {}
        if highs:
            out["high_tide"] = " / ".join(highs[:2])
        if lows:
            out["low_tide"] = " / ".join(lows[:2])
        return out or None
    except Exception:
        return None


def _fill_missing_tide_sun_details(details: list[dict[str, Any]]) -> None:
    """Add Open-Meteo tide/sun rows when MMS bulletin did not provide them."""
    have = {d.get("key") for d in details if d.get("key")}
    if "high_tide" not in have or "low_tide" not in have:
        tides = fetch_mauritius_tide_times() or {}
        if "high_tide" not in have and tides.get("high_tide"):
            details.append(
                {
                    "key": "high_tide",
                    "icon": "🌊",
                    "label": "Marées hautes",
                    "value": tides["high_tide"],
                    "source": "open-meteo",
                }
            )
            have.add("high_tide")
        if "low_tide" not in have and tides.get("low_tide"):
            details.append(
                {
                    "key": "low_tide",
                    "icon": "🌊",
                    "label": "Marées basses",
                    "value": tides["low_tide"],
                    "source": "open-meteo",
                }
            )
            have.add("low_tide")

    if "sunrise" not in have or "sunset" not in have:
        sun = fetch_mauritius_sun_times() or {}
        if "sunrise" not in have and sun.get("sunrise"):
            details.append(
                {
                    "key": "sunrise",
                    "icon": "🌅",
                    "label": "Lever du soleil",
                    "value": sun["sunrise"],
                    "source": "open-meteo",
                }
            )
        if "sunset" not in have and sun.get("sunset"):
            details.append(
                {
                    "key": "sunset",
                    "icon": "🌇",
                    "label": "Coucher du soleil",
                    "value": sun["sunset"],
                    "source": "open-meteo",
                }
            )


def _ensure_detail(
    details: list[dict[str, Any]],
    item: dict[str, Any],
    *,
    after_keys: tuple[str, ...],
) -> None:
    """Insert or replace a detail by key, preferring position after given keys."""
    key = item.get("key")
    details[:] = [d for d in details if d.get("key") != key]
    insert_at = None
    for after in after_keys:
        insert_at = next(
            (i + 1 for i, d in enumerate(details) if d.get("key") == after),
            None,
        )
        if insert_at is not None:
            break
    if insert_at is None:
        details.append(item)
    else:
        details.insert(insert_at, item)


def fetch_weather_forecast(force: bool = False) -> dict[str, Any]:
    now = time.time()
    cached = _weather_forecast_cache.get("payload")
    if (
        not force
        and cached
        and _weather_forecast_cache.get("expires_at", 0) > now
    ):
        # Always refresh synoptic asset (style/version may change independently)
        try:
            synoptic = ensure_mms_synoptic_chart()
            cached = dict(cached)
            cached["synoptic_chart_url"] = synoptic.get("url")
            cached["synoptic_chart_source"] = synoptic.get("source_url")
            _weather_forecast_cache["payload"] = cached
        except Exception:
            pass
        return cached

    result: dict[str, Any] = {
        "brief": "",
        "mms_bulletin": "",
        "mms_details": [],
        "mms_today": None,
        "days": [],
        "days_rodrigues": [],
        "synoptic_chart_url": None,
        "synoptic_chart_source": None,
        "error": None,
    }
    errors: list[str] = []

    humidity_stations: dict[str, int] = {}
    disk_cached = _load_weather_disk_cache() or {}
    mms_live_ok = False
    try:
        mms = fetch_mms_bulletin()
        result["mms_bulletin"] = mms.get("mms_bulletin") or ""
        result["mms_details"] = mms.get("mms_details") or []
        result["mms_today"] = mms.get("mms_today")
        humidity_stations = mms.get("mms_humidity_stations") or {}
        mms_live_ok = bool(result["mms_bulletin"] or result["mms_today"])
    except Exception as exc:
        errors.append(_friendly_upstream_error(exc, "MMS"))

    try:
        # Never force-rebuild synoptic inside the weather request — Ogimet/IEM
        # can exceed the gunicorn worker timeout and return HTML 502 to the UI.
        # Cache TTL / /api/weather/synoptic still refresh the chart.
        synoptic = ensure_mms_synoptic_chart(force=False)
        result["synoptic_chart_url"] = synoptic.get("url")
        result["synoptic_chart_source"] = synoptic.get("source_url")
        if synoptic.get("error") and not synoptic.get("url"):
            errors.append(_friendly_upstream_error(synoptic["error"], "MMS synoptic"))
        elif synoptic.get("error"):
            errors.append(f"MMS synoptic (stale cache): {synoptic['error']}")
    except Exception as exc:
        errors.append(_friendly_upstream_error(exc, "MMS synoptic"))

    mms_rod_today: dict[str, Any] = {}
    try:
        mms_rod = fetch_mms_rodrigues_bulletin()
        mms_rod_today = mms_rod.get("mms_today_rodrigues") or {}
        result["mms_bulletin_rodrigues"] = mms_rod.get("mms_bulletin_rodrigues") or ""
        if not humidity_stations:
            humidity_stations = mms_rod.get("mms_humidity_stations") or {}
    except Exception as exc:
        errors.append(_friendly_upstream_error(exc, "MMS Rodrigues"))

    # When live MMS is down, keep details/humidity from disk if useful.
    # Do not auto-restore MMS bulletin text — Tomorrow.io is the default post line;
    # official MMS wording stays a manual paste in the UI.
    if not mms_live_ok and disk_cached:
        if not result.get("mms_details") and disk_cached.get("mms_details"):
            result["mms_details"] = disk_cached.get("mms_details") or []
        if not humidity_stations and isinstance(disk_cached.get("mms_humidity_stations"), dict):
            humidity_stations = disk_cached.get("mms_humidity_stations") or {}

    result["mms_humidity_stations"] = humidity_stations
    mau_hum, mau_hum_disp = _humidity_for_region(humidity_stations, "Île Maurice")
    rod_hum, rod_hum_disp = _humidity_for_region(humidity_stations, "Rodrigues")

    mauritius_loc = os.environ.get("WEATHER_LOCATION") or DEFAULT_MAURITIUS_LOCATION
    rodrigues_loc = os.environ.get("WEATHER_LOCATION_RODRIGUES") or DEFAULT_RODRIGUES_LOCATION
    max_days = int(os.environ.get("WEATHER_FORECAST_DAYS", "5") or 5)

    day0: dict = {}
    day0_rod: dict = {}
    try:
        raw_days = fetch_tomorrow_weather_forecast(mauritius_loc)
        if not raw_days:
            errors.append("No daily forecast data returned")
        else:
            # Hero = Mauritius today; strip = next contiguous days from today (fill 5 cards)
            today_iso = datetime.now(MAURITIUS_TZ).date().isoformat()
            all_days = normalize_forecast_days(raw_days, max_days=7, start_from_tomorrow=False)
            day0 = next((d for d in all_days if d.get("date") == today_iso), None)
            if day0 is None:
                day0 = all_days[0] if all_days else {}
            # Prefer tomorrow+ for the strip; if API only gives ~4 ahead, use today→ forward
            days = [d for d in all_days if d.get("date") and d["date"] > today_iso][:max_days]
            if len(days) < max_days:
                days = [d for d in all_days if d.get("date") and d["date"] >= today_iso][:max_days]
            if not days:
                errors.append("No daily forecast data returned")
            else:
                result["days"] = days
                result["brief"] = build_weather_post_from_forecast(day0, days)
                result["brief_source"] = "tomorrow.io"
    except Exception as exc:
        errors.append(str(exc))

    try:
        raw_rodrigues = fetch_tomorrow_weather_forecast(rodrigues_loc)
        if raw_rodrigues:
            today_rod = normalize_forecast_days(raw_rodrigues, max_days=1, start_from_tomorrow=False)
            day0_rod = today_rod[0] if today_rod else {}
            result["days_rodrigues"] = normalize_forecast_days(
                raw_rodrigues, max_days=max_days, start_from_tomorrow=True
            )
    except Exception as exc:
        errors.append(f"Rodrigues: {exc}")

    # Today hero: Maurice only — max temp (left) + night temp / humidity (right)
    today = result.get("mms_today") if isinstance(result.get("mms_today"), dict) else {}

    mauritius = today_card_from_day(day0, "Île Maurice")
    if today.get("temp_max") is not None:
        mauritius["temp_max"] = today.get("temp_max")
        mauritius["temp_display"] = today.get("temp_max_display") or today.get("temp_display") or mauritius["temp_display"]
        mauritius["temp_max_display"] = mauritius["temp_display"]
    elif today.get("temp_avg") is not None:
        mauritius["temp_avg"] = today.get("temp_avg")
        mauritius["temp_display"] = today.get("temp_display") or mauritius["temp_display"]
        mauritius["temp_max_display"] = mauritius["temp_display"]
    if today.get("temp_min") is not None:
        mauritius["temp_min"] = today.get("temp_min")
        mauritius["temp_night_display"] = today.get("temp_night_display") or f"{today.get('temp_min')}°C"
    if today.get("icon"):
        mauritius["icon"] = today["icon"]
    if today.get("condition") and today.get("condition") != "Variable":
        mauritius["condition"] = today["condition"]
    elif day0.get("prevision"):
        mauritius["condition"] = day0.get("prevision")
    if mau_hum is not None:
        mauritius["humidity"] = mau_hum
        mauritius["humidity_display"] = mau_hum_disp
    elif day0.get("humidity") and day0.get("humidity") != "—":
        # Tomorrow.io fallback, e.g. "78 %"
        mauritius["humidity_display"] = str(day0.get("humidity")).replace(" ", "")

    # Keep Rodrigues data available for API consumers, but hero UI no longer shows it.
    rodrigues = today_card_from_day(day0_rod, "Rodrigues")
    if mms_rod_today.get("temp_avg") is not None:
        rodrigues["temp_avg"] = mms_rod_today.get("temp_avg")
        rodrigues["temp_display"] = mms_rod_today.get("temp_display") or rodrigues["temp_display"]
    if mms_rod_today.get("icon"):
        rodrigues["icon"] = mms_rod_today["icon"]
    if mms_rod_today.get("condition") and mms_rod_today.get("condition") != "Variable":
        rodrigues["condition"] = mms_rod_today["condition"]
    if rod_hum is not None:
        rodrigues["humidity"] = rod_hum
        rodrigues["humidity_display"] = rod_hum_disp

    today.update(
        {
            "region": "Île Maurice",
            "icon": mauritius.get("icon"),
            "condition": mauritius.get("condition"),
            "temp_avg": mauritius.get("temp_avg"),
            "temp_max": mauritius.get("temp_max"),
            "temp_min": mauritius.get("temp_min"),
            "temp_display": mauritius.get("temp_max_display") or mauritius.get("temp_display"),
            "temp_max_display": mauritius.get("temp_max_display") or mauritius.get("temp_display"),
            "temp_night_display": mauritius.get("temp_night_display"),
            "humidity": mauritius.get("humidity"),
            "humidity_display": mauritius.get("humidity_display"),
            "mauritius": mauritius,
            "rodrigues": rodrigues,
        }
    )
    if day0.get("day_label") and not today.get("date_label"):
        today["date_label"] = day0.get("day_label")
    if not today.get("moon_icon"):
        today.update(moon_phase_for_date(datetime.now(MAURITIUS_TZ)))

    # Tides / sun: MMS first; Open-Meteo model when MMS is unreachable
    details = result.setdefault("mms_details", [])
    _fill_missing_tide_sun_details(details)

    # Wind: prefer MMS bulletin line, fallback to Tomorrow.io today values
    wind_detail = next((d for d in (result.get("mms_details") or []) if d.get("key") == "wind"), None)
    wind_info = None
    if wind_detail and wind_detail.get("value"):
        wind_info = {
            "display": wind_detail.get("value"),
            "speed": wind_detail.get("speed"),
            "direction": wind_detail.get("direction"),
            "degrees": wind_detail.get("degrees"),
        }
    elif isinstance(day0.get("wind"), dict) and day0["wind"].get("display"):
        wind_info = day0["wind"]
        details = result.setdefault("mms_details", [])
        wind_item = {
            "key": "wind",
            "icon": "→",
            "label": "Vent",
            "value": wind_info["display"],
            "speed": wind_info.get("speed"),
            "direction": wind_info.get("direction"),
            "degrees": wind_info.get("degrees"),
        }
        insert_at = next(
            (i + 1 for i, d in enumerate(details) if d.get("key") == "sunrise"),
            None,
        )
        if insert_at is None:
            details.append(wind_item)
        else:
            details.insert(insert_at, wind_item)
    if wind_info:
        today["wind"] = wind_info
        mauritius["wind"] = wind_info
        today["mauritius"] = mauritius

    # Pressure: MMS bulletin first; if missing, Mauritius station MSLP from obs
    has_pressure = any(d.get("key") == "pressure" and d.get("value") for d in details)
    if not has_pressure:
        obs_pressure = _mauritius_mslp_from_obs()
        if obs_pressure:
            _ensure_detail(
                details,
                {
                    "key": "pressure",
                    "icon": "📉",
                    "label": "Pression",
                    "value": obs_pressure,
                },
                after_keys=("wind", "sunrise"),
            )

    # UV index after pressure (Open-Meteo, or Tomorrow.io today if present)
    uv_info = fetch_mauritius_uv_index()
    if not uv_info and isinstance(day0.get("uv_index"), int):
        uv_info = {
            "uv_index": day0["uv_index"],
            "display": f"UV {day0['uv_index']}",
        }
    if uv_info and uv_info.get("display"):
        _ensure_detail(
            details,
            {
                "key": "uv",
                "icon": "🔆",
                "label": "UV",
                "value": uv_info["display"],
                "uv_index": uv_info.get("uv_index"),
            },
            after_keys=("pressure", "wind", "sunrise"),
        )
        today["uv_index"] = uv_info.get("uv_index")
        today["uv_display"] = uv_info["display"]
        mauritius["uv_index"] = uv_info.get("uv_index")
        mauritius["uv_display"] = uv_info["display"]
        today["mauritius"] = mauritius

    result["mms_today"] = today

    if errors and not result["mms_bulletin"] and not result["days"]:
        result["error"] = "; ".join(errors)
        return result

    if errors:
        result["error"] = "; ".join(errors)

    if result["mms_bulletin"] or result["days"] or result.get("brief"):
        _weather_forecast_cache["payload"] = result
        _weather_forecast_cache["expires_at"] = now + _CACHE_TTL_SECONDS
        _save_weather_disk_cache(result)
    return result
