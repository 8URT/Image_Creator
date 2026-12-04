"""Mauritius Meteorological Services — Current Storm/Cyclone page scraper."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

MMS_CURRENT_CYCLONE_URL = "https://metservice.intnet.mu/current-cyclone.php"
MMS_TRACK_URL = "https://metservice.intnet.mu/cyclone-track.php"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ImageCreatorWeather/1.0)",
    "Accept": "text/html,application/xhtml+xml,*/*",
}

_CACHE_TTL_SEC = 15 * 60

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


def fetch_mms_current_cyclone(force: bool = False) -> dict[str, Any]:
    """Fetch official MMS current-storm bulletin fields."""
    cache_file = _cache_path()
    now = time.time()
    if not force and cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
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
        resp = requests.get(MMS_CURRENT_CYCLONE_URL, headers=_HEADERS, timeout=30)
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
        if cache_file.exists():
            try:
                stale = json.loads(cache_file.read_text(encoding="utf-8"))
                stale["error"] = result["error"]
                stale["stale"] = True
                return stale
            except Exception:
                pass
        return result

    try:
        cache_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception:
        pass
    return result
