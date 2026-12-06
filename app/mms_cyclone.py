"""Mauritius Meteorological Services — Current Storm/Cyclone page scraper."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

MMS_CURRENT_CYCLONE_URL = "https://metservice.intnet.mu/current-cyclone.php"
MMS_TRACK_URL = "https://metservice.intnet.mu/cyclone-track.php"

# Mauritius Civil Time (no DST)
_MU_TZ = timezone(timedelta(hours=4))

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}

_CACHE_TTL_SEC = 15 * 60

_BULLETIN_DT_RE = re.compile(
    r"(?P<day>\d{1,2})\s+"
    r"(?P<month>January|February|March|April|May|June|July|August|September|October|November|December)\s+"
    r"(?P<year>20\d{2})\s+"
    r"(?P<hour>\d{1,2})\s*(?P<ampm>AM|PM)",
    re.I,
)

_CLASS_NAME_RE = re.compile(
    r"(?P<cls>"
    r"(?:Very\s+Intense\s+)?(?:Tropical\s+Cyclone)|"
    r"Intense\s+Tropical\s+Cyclone|"
    r"Severe\s+Tropical\s+Storm|"
    r"Moderate\s+Tropical\s+Storm|"
    r"Tropical\s+Depression|"
    r"Zone\s+of\s+Disturbed\s+Weather|"
    r"Disturbance|"
    r"INVEST"
    r")\s+(?P<name>[A-Z][A-Z\-]+)",
    re.I,
)

_POS_RE = re.compile(
    r"(?P<lat>\d+(?:\.\d+)?)\s*°?\s*(?P<ns>[NS])\s*"
    r"(?P<lon>\d+(?:\.\d+)?)\s*°?\s*(?P<ew>[EW])",
    re.I,
)

_FIELD_LABELS = {
    "date and time": "datetime",
    "position": "position",
    "estimated central pressure": "pressure",
    "movement": "movement",
    "distance from mauritius": "distance_mauritius",
    "distance from rodrigues": "distance_rodrigues",
    "distance from st brandon": "distance_st_brandon",
    "distance from agalega": "distance_agalega",
    "remarks": "remarks",
}

_CLASS_FR = {
    "very intense tropical cyclone": "Cyclone tropical très intense",
    "intense tropical cyclone": "Cyclone tropical intense",
    "tropical cyclone": "Cyclone tropical",
    "severe tropical storm": "Tempête tropicale sévère",
    "moderate tropical storm": "Tempête tropicale modérée",
    "tropical depression": "Dépression tropicale",
    "zone of disturbed weather": "Zone de temps perturbé",
    "disturbance": "Perturbation",
    "invest": "Invest",
}


def _cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_path() -> Path:
    return _cache_dir() / "mms_cyclone.json"


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<script[\s\S]*?</script>", " ", text)
    text = re.sub(r"(?is)<style[\s\S]*?</style>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&deg;", "°")
        .replace("&rsquo;", "'")
        .replace("&lsquo;", "'")
        .replace("&rdquo;", '"')
        .replace("&ldquo;", '"')
        .replace("&#39;", "'")
        .replace("&amp;", "&")
    )
    return re.sub(r"\s+", " ", text).strip()


def _parse_position(text: str) -> tuple[float | None, float | None]:
    m = _POS_RE.search(text or "")
    if not m:
        return None, None
    lat = float(m.group("lat"))
    lon = float(m.group("lon"))
    if m.group("ns").upper() == "S":
        lat = -lat
    if m.group("ew").upper() == "W":
        lon = -lon
    return lat, lon


def _split_label_value(cell: str) -> tuple[str | None, str]:
    raw = _strip_html(cell)
    if not raw:
        return None, ""
    lower = raw.lower()
    for label, key in _FIELD_LABELS.items():
        if lower.startswith(label):
            value = raw[len(label) :].strip(" :.-")
            return key, value
    return None, raw


def _class_fr(english_class: str | None) -> str:
    if not english_class:
        return "Système tropical"
    return _CLASS_FR.get(english_class.strip().lower(), english_class)


def parse_mms_bulletin_epoch(datetime_str: str | None) -> float | None:
    """Parse MMS '4 December 2026 04 AM' (Mauritius local) to UTC epoch."""
    if not datetime_str:
        return None
    m = _BULLETIN_DT_RE.search(str(datetime_str))
    if not m:
        return None
    try:
        hour = int(m.group("hour")) % 12
        if m.group("ampm").upper() == "PM":
            hour += 12
        local_dt = datetime.strptime(
            f"{m.group('day')} {m.group('month')} {m.group('year')} {hour:02d}",
            "%d %B %Y %H",
        ).replace(tzinfo=_MU_TZ)
        return local_dt.astimezone(timezone.utc).timestamp()
    except Exception:
        return None


def _storm_bulletin_epoch(storm: dict[str, Any] | None) -> float | None:
    if not storm:
        return None
    return parse_mms_bulletin_epoch(storm.get("datetime"))


def _extract_track_image(html: str, base_url: str) -> str | None:
    for src in re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', html, re.I):
        if re.search(r"track|mmsimages", src, re.I):
            return urljoin(base_url, src)
    return None


def _parse_mms_html(html: str, page_url: str) -> dict[str, Any] | None:
    heading = None
    for m in _CLASS_NAME_RE.finditer(html):
        cls = re.sub(r"\s+", " ", m.group("cls")).strip()
        name = m.group("name").strip().upper()
        if name in {"MAURITIUS", "RODRIGUES", "SERVICES"}:
            continue
        heading = {"class_en": cls, "name": name}
        break

    fields: dict[str, str] = {}
    cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", html, re.I | re.S)
    for cell in cells:
        key, value = _split_label_value(cell)
        if key and value:
            fields[key] = value

    # Fallback: plain-text scan if table cells were empty
    if not fields:
        text = _strip_html(html)
        for label, key in _FIELD_LABELS.items():
            m = re.search(
                rf"{re.escape(label)}\s+(.+?)(?=(?:{'|'.join(map(re.escape, _FIELD_LABELS.keys()))})|$)",
                text,
                re.I,
            )
            if m:
                fields[key] = m.group(1).strip(" .")

    if not heading and not fields:
        return None

    # Empty / no-storm pages sometimes keep nav chrome only
    if not fields.get("position") and not fields.get("remarks") and not heading:
        return None

    position_text = fields.get("position") or ""
    lat, lon = _parse_position(position_text)
    pressure_raw = fields.get("pressure") or ""
    pressure_m = re.search(r"(\d+(?:\.\d+)?)\s*hPa", pressure_raw, re.I)
    movement = fields.get("movement") or ""

    storm = {
        "name": (heading or {}).get("name") or "",
        "class_en": (heading or {}).get("class_en") or "",
        "class_fr": _class_fr((heading or {}).get("class_en")),
        "datetime": fields.get("datetime") or "",
        "position": position_text,
        "lat": lat,
        "lon": lon,
        "pressure": pressure_raw,
        "pressure_hpa": float(pressure_m.group(1)) if pressure_m else None,
        "movement": movement,
        "distance_mauritius": fields.get("distance_mauritius") or "",
        "distance_rodrigues": fields.get("distance_rodrigues") or "",
        "distance_st_brandon": fields.get("distance_st_brandon") or "",
        "distance_agalega": fields.get("distance_agalega") or "",
        "remarks": fields.get("remarks") or "",
        "track_image_url": _extract_track_image(html, page_url),
        "source_url": page_url,
    }

    if not storm["name"] and storm["remarks"]:
        m = _CLASS_NAME_RE.search(storm["remarks"])
        if m:
            storm["name"] = m.group("name").upper()
            storm["class_en"] = re.sub(r"\s+", " ", m.group("cls")).strip()
            storm["class_fr"] = _class_fr(storm["class_en"])

    return storm


def enrich_mms_storm_with_positions(
    storm: dict[str, Any] | None,
    cyclones: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """If RAMMB has a newer fix for the same named storm, overlay lat/lon/time."""
    if not storm:
        return storm
    name = str(storm.get("name") or "").strip().upper()
    if not name or not cyclones:
        return storm

    match = None
    for c in cyclones:
        cname = str(c.get("name") or "").strip().upper()
        if not cname:
            continue
        if cname == name or name in cname or cname in name:
            match = c
            break
    if not match:
        return storm

    out = dict(storm)
    out["mms_datetime"] = storm.get("datetime")
    out["mms_position"] = storm.get("position")
    bulletin_epoch = _storm_bulletin_epoch(storm) or 0.0
    pos_time = match.get("time")
    pos_epoch = None
    if pos_time:
        try:
            pos_epoch = datetime.fromisoformat(str(pos_time).replace("Z", "+00:00")).timestamp()
        except Exception:
            pos_epoch = None

    out["rammb_time"] = pos_time
    out["rammb_vmax_kt"] = match.get("vmax_kt")
    out["rammb_id"] = match.get("id")

    # Prefer RAMMB coords when they are newer than the MMS bulletin clock
    if pos_epoch is not None and pos_epoch >= bulletin_epoch - 1800:
        lat = match.get("lat")
        lon = match.get("lon")
        if lat is not None and lon is not None:
            try:
                lat_f = float(lat)
                lon_f = float(lon)
            except (TypeError, ValueError):
                lat_f = lon_f = None
            if lat_f is not None and lon_f is not None:
                out["lat"] = lat_f
                out["lon"] = lon_f
                hemi_ns = "S" if lat_f < 0 else "N"
                hemi_ew = "W" if lon_f < 0 else "E"
                out["position"] = f"{abs(lat_f):.1f}°{hemi_ns} {abs(lon_f):.1f}°{hemi_ew}"
                out["position_source"] = "rammb"
                # Show the fresher analysis time on the KPI strip
                try:
                    utc_dt = datetime.fromisoformat(str(pos_time).replace("Z", "+00:00"))
                    local_dt = utc_dt.astimezone(_MU_TZ)
                    hour12 = local_dt.hour % 12 or 12
                    ampm = "AM" if local_dt.hour < 12 else "PM"
                    out["datetime"] = (
                        f"{local_dt.day} {local_dt.strftime('%B %Y')} {hour12} {ampm}"
                    )
                    out["datetime_source"] = "rammb"
                except Exception:
                    pass
    return out


def fetch_mms_current_cyclone(force: bool = False) -> dict[str, Any]:
    """Fetch official MMS current-storm bulletin fields."""
    cache_file = _cache_path()
    now = time.time()
    cached: dict[str, Any] | None = None
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cached = None

    if not force and cached:
        try:
            if now - float(cached.get("fetched_at_epoch") or 0) < _CACHE_TTL_SEC:
                return cached
        except Exception:
            pass

    result: dict[str, Any] = {
        "success": False,
        "active": False,
        "storm": None,
        "source_url": MMS_CURRENT_CYCLONE_URL,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "fetched_at_epoch": now,
        "error": None,
    }

    try:
        # Cache-buster: MMS sends Cache-Control: max-age=7200 on this page
        url = MMS_CURRENT_CYCLONE_URL
        if force:
            url = f"{MMS_CURRENT_CYCLONE_URL}?refresh={int(now)}"
        # (connect, read) — MMS is often unreachable from the droplet; fail fast to cache
        resp = requests.get(url, headers=_HEADERS, timeout=(5, 15))
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
        storm = _parse_mms_html(resp.text, MMS_CURRENT_CYCLONE_URL)
        if storm and (storm.get("name") or storm.get("position") or storm.get("remarks")):
            result["success"] = True
            result["active"] = True
            result["storm"] = storm
        else:
            result["success"] = True
            result["active"] = False
            result["error"] = "No active storm on MMS current-cyclone page"
    except Exception as exc:
        result["error"] = f"MMS cyclone fetch failed: {exc}"
        if cached:
            stale = dict(cached)
            stale["error"] = result["error"]
            stale["stale"] = True
            return stale
        return result

    # Never replace a newer bulletin with an older scrape (CDN/stale origin)
    if cached and cached.get("storm") and result.get("storm"):
        cached_epoch = _storm_bulletin_epoch(cached.get("storm"))
        fresh_epoch = _storm_bulletin_epoch(result.get("storm"))
        if cached_epoch is not None and fresh_epoch is not None and fresh_epoch < cached_epoch:
            kept = dict(cached)
            kept["fetched_at"] = result["fetched_at"]
            kept["fetched_at_epoch"] = now
            kept["success"] = True
            kept["active"] = True
            kept["kept_newer_bulletin"] = True
            kept["error"] = (
                f"Live MMS page returned older bulletin "
                f"({result['storm'].get('datetime')}); kept cached "
                f"{cached['storm'].get('datetime')}"
            )
            try:
                cache_file.write_text(json.dumps(kept, indent=2), encoding="utf-8")
            except Exception:
                pass
            return kept

    try:
        cache_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception:
        pass
    return result
