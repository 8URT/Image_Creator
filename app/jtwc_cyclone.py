"""JTWC warning text enrichment for SWIO storms (reachable from the droplet)."""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests

from app.weather_cyclones import _classify_vmax, _label_fr

# Island reference points (same defaults as Weather Maker)
_MAURITIUS_LATLON = (-20.1609, 57.5012)
_RODRIGUES_LATLON = (-19.7244, 63.4271)
_EARTH_RADIUS_KM = 6371.0

try:
    _MU_TZ = ZoneInfo("Indian/Mauritius")
except Exception:  # pragma: no cover
    from datetime import timedelta

    _MU_TZ = timezone(timedelta(hours=4))

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ImageCreatorCyclone/1.0)",
    "Accept": "text/plain,*/*",
}
_JTWC_PRODUCT = "https://www.metoc.navy.mil/jtwc/products/{pid}web.txt"

_POS_RE = re.compile(
    r"WARNING POSITION:.*?NEAR\s+(\d+(?:\.\d+)?)([NS])\s+(\d+(?:\.\d+)?)([EW])",
    re.I | re.S,
)
_MOVE_RE = re.compile(
    r"MOVEMENT PAST SIX HOURS\s*-\s*(\d+)\s*DEGREES\s+AT\s+(\d+)\s*KTS",
    re.I,
)
_WIND_RE = re.compile(
    r"MAX SUSTAINED WINDS\s*-\s*(\d+)\s*KT",
    re.I,
)
_RADII_BLOCK_RE = re.compile(
    r"RADIUS OF\s+(\d+)\s+KT WINDS\s*-\s*"
    r"(\d+)\s*NM\s+NORTHEAST QUADRANT\s+"
    r"(\d+)\s*NM\s+SOUTHEAST QUADRANT\s+"
    r"(\d+)\s*NM\s+SOUTHWEST QUADRANT\s+"
    r"(\d+)\s*NM\s+NORTHWEST QUADRANT",
    re.I,
)
_SUBJ_RE = re.compile(
    r"SUBJ/.*?(\d{2})([A-Z])\s*\(([^)]+)\)",
    re.I,
)


def _parse_wind_radii(text: str) -> dict[str, dict[str, float]]:
    """Parse first (analysis) JTWC wind-radius block → {34:{ne,se,sw,nw}, ...} NM."""
    out: dict[str, dict[str, float]] = {}
    for m in _RADII_BLOCK_RE.finditer(text or ""):
        thr = str(int(m.group(1)))
        if thr in out:
            continue  # keep analysis radii; skip forecast repeats
        out[thr] = {
            "ne": float(m.group(2)),
            "se": float(m.group(3)),
            "sw": float(m.group(4)),
            "nw": float(m.group(5)),
        }
    return out


def _rammb_id_to_jtwc_product(storm_id: str) -> str | None:
    """SH052027 → sh0527 (basin + number + 2-digit season year)."""
    m = re.match(r"^([A-Za-z]{2})(\d{2})(\d{4})$", str(storm_id or "").strip())
    if not m:
        return None
    basin, num, year = m.group(1).lower(), m.group(2), m.group(3)
    return f"{basin}{num}{year[-2:]}"


def _cardinal_from_deg(deg: float) -> str:
    dirs = [
        "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
        "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
    ]
    idx = int((deg % 360) / 22.5 + 0.5) % 16
    return dirs[idx]


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing from point 1 → point 2 (degrees clockwise from N)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _distance_from_island(island_lat: float, island_lon: float, lat: float, lon: float) -> str:
    """MMS-style label: '3685 ENE' (km + 16-point cardinal from the island)."""
    km = _haversine_km(island_lat, island_lon, lat, lon)
    bearing = _bearing_deg(island_lat, island_lon, lat, lon)
    return f"{int(round(km))} {_cardinal_from_deg(bearing)}"


def apply_island_distances(storm: dict[str, Any] | None) -> dict[str, Any] | None:
    """Fill Distance de Maurice / Rodrigues from cyclone lat/lon when available."""
    if not storm:
        return storm
    try:
        lat = float(storm.get("lat"))
        lon = float(storm.get("lon"))
    except (TypeError, ValueError):
        return storm
    storm["distance_mauritius"] = _distance_from_island(
        _MAURITIUS_LATLON[0], _MAURITIUS_LATLON[1], lat, lon
    )
    storm["distance_rodrigues"] = _distance_from_island(
        _RODRIGUES_LATLON[0], _RODRIGUES_LATLON[1], lat, lon
    )
    storm["distance_source"] = "coords"
    return storm


def _format_local_datetime(utc_dt: datetime) -> str:
    local = utc_dt.astimezone(_MU_TZ)
    hour12 = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    return f"{local.day} {local.strftime('%B %Y')} {hour12} {ampm}"


def fetch_jtwc_warning(storm_id: str, timeout: tuple[float, float] = (5, 12)) -> dict[str, Any] | None:
    """Fetch and parse a JTWC web warning for a RAMMB-style storm id."""
    pid = _rammb_id_to_jtwc_product(storm_id)
    if not pid:
        return None
    url = _JTWC_PRODUCT.format(pid=pid)
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=timeout)
        if resp.status_code != 200 or not resp.text or resp.text.lstrip().startswith("<"):
            return None
        text = resp.text
    except Exception:
        return None

    out: dict[str, Any] = {
        "source": "JTWC",
        "source_url": url,
        "product_id": pid,
        "raw": text,
    }
    subj = _SUBJ_RE.search(text)
    if subj:
        out["name"] = subj.group(3).strip().upper()

    pos = _POS_RE.search(text)
    if pos:
        lat = float(pos.group(1))
        if pos.group(2).upper() == "S":
            lat = -lat
        lon = float(pos.group(3))
        if pos.group(4).upper() == "W":
            lon = -lon
        out["lat"] = lat
        out["lon"] = lon
        hemi_ns = "S" if lat < 0 else "N"
        hemi_ew = "W" if lon < 0 else "E"
        out["position"] = f"{abs(lat):.1f}°{hemi_ns} {abs(lon):.1f}°{hemi_ew}"

    move = _MOVE_RE.search(text)
    if move:
        deg = float(move.group(1))
        kts = float(move.group(2))
        kmh = int(round(kts * 1.852))
        out["movement"] = f"{_cardinal_from_deg(deg)} {kmh} km/h"
        out["movement_deg"] = deg
        out["movement_kt"] = kts

    wind = _WIND_RE.search(text)
    if wind:
        vmax = float(wind.group(1))
        out["vmax_kt"] = vmax
        kind = _classify_vmax(vmax)
        out["category"] = kind
        out["class_fr"] = _label_fr(kind)
        out["class_en"] = {
            "depression": "Tropical Depression",
            "storm": "Tropical Storm",
            "cyclone": "Tropical Cyclone",
            "intense": "Intense Tropical Cyclone",
            "very_intense": "Very Intense Tropical Cyclone",
        }.get(kind, "Tropical Cyclone")

    radii = _parse_wind_radii(text)
    if radii:
        out["wind_radii_nm"] = radii

    # Warning time from header e.g. WTXS31 PGTW 062100
    hdr = re.search(r"PGTW\s+(\d{2})(\d{2})(\d{2})", text)
    if hdr:
        try:
            day, hour, minute = int(hdr.group(1)), int(hdr.group(2)), int(hdr.group(3))
            now = datetime.now(timezone.utc)
            utc_dt = datetime(now.year, now.month, day, hour, minute, tzinfo=timezone.utc)
            # Handle month wrap near boundaries
            if utc_dt.timestamp() - now.timestamp() > 20 * 86400:
                month = now.month - 1 or 12
                year = now.year if now.month > 1 else now.year - 1
                utc_dt = utc_dt.replace(year=year, month=month)
            out["datetime"] = _format_local_datetime(utc_dt)
            out["time"] = utc_dt.isoformat()
        except Exception:
            pass

    return out if out.get("position") or out.get("vmax_kt") or out.get("name") else None


def build_storm_from_rammb_jtwc(
    cyclones: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Primary cyclone post payload when MMS is unavailable: RAMMB + JTWC."""
    if not cyclones:
        return None

    ranked = sorted(
        [
            c
            for c in cyclones
            if c and not str(c.get("name") or "").upper().startswith("INVEST")
        ],
        key=lambda c: float(c.get("vmax_kt") or 0),
        reverse=True,
    )
    if not ranked:
        ranked = list(cyclones)
    primary = ranked[0]
    if not primary:
        return None

    lat = primary.get("lat")
    lon = primary.get("lon")
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None

    hemi_ns = "S" if lat_f < 0 else "N"
    hemi_ew = "W" if lon_f < 0 else "E"
    position = f"{abs(lat_f):.1f}°{hemi_ns} {abs(lon_f):.1f}°{hemi_ew}"
    vmax = primary.get("vmax_kt")
    try:
        vmax_f = float(vmax) if vmax is not None else None
    except (TypeError, ValueError):
        vmax_f = None
    kind = primary.get("category") or _classify_vmax(vmax_f)
    name = str(primary.get("name") or primary.get("id") or "Système").upper()

    storm: dict[str, Any] = {
        "name": name,
        "class_fr": primary.get("category_label") or _label_fr(kind),
        "class_en": "Tropical Cyclone",
        "lat": lat_f,
        "lon": lon_f,
        "position": position,
        "position_source": "rammb",
        "pressure": "",
        "movement": "",
        "distance_mauritius": "",
        "distance_rodrigues": "",
        "remarks": "",
        "source_url": "https://rammb-data.cira.colostate.edu/tc_realtime/",
        "rammb_id": primary.get("id"),
        "rammb_vmax_kt": vmax_f,
        "data_source": "rammb",
    }

    if primary.get("time"):
        try:
            utc_dt = datetime.fromisoformat(str(primary["time"]).replace("Z", "+00:00"))
            storm["datetime"] = _format_local_datetime(utc_dt)
            storm["datetime_source"] = "rammb"
            storm["rammb_time"] = primary.get("time")
        except Exception:
            storm["datetime"] = str(primary.get("time"))

    jtwc = None
    sid = str(primary.get("id") or "")
    if sid:
        jtwc = fetch_jtwc_warning(sid)
    if jtwc:
        storm["data_source"] = "rammb+jtwc"
        storm["jtwc_source_url"] = jtwc.get("source_url")
        if jtwc.get("name"):
            storm["name"] = jtwc["name"]
        if jtwc.get("class_fr"):
            storm["class_fr"] = jtwc["class_fr"]
        if jtwc.get("class_en"):
            storm["class_en"] = jtwc["class_en"]
        if jtwc.get("position"):
            storm["position"] = jtwc["position"]
            storm["position_source"] = "jtwc"
        if jtwc.get("lat") is not None:
            storm["lat"] = jtwc["lat"]
        if jtwc.get("lon") is not None:
            storm["lon"] = jtwc["lon"]
        if jtwc.get("movement"):
            storm["movement"] = jtwc["movement"]
        if jtwc.get("datetime"):
            storm["datetime"] = jtwc["datetime"]
            storm["datetime_source"] = "jtwc"
        if jtwc.get("vmax_kt") is not None:
            storm["rammb_vmax_kt"] = jtwc["vmax_kt"]
        if jtwc.get("wind_radii_nm"):
            storm["wind_radii_nm"] = jtwc["wind_radii_nm"]
        # Keep remarks empty — brief is filled manually in the UI
        storm["remarks"] = ""
    else:
        storm["remarks"] = ""

    apply_island_distances(storm)
    storm["fetched_at_epoch"] = time.time()
    return storm


def attach_wind_radii_to_cyclones(
    cyclones: list[dict[str, Any]] | None,
    storm: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Copy JTWC wind radii onto the matching RAMMB cyclone for map drawing."""
    if not cyclones:
        return []
    if not storm or not storm.get("wind_radii_nm"):
        return list(cyclones)
    name = str(storm.get("name") or "").upper()
    sid = str(storm.get("rammb_id") or "")
    out = []
    for c in cyclones:
        item = dict(c)
        cname = str(c.get("name") or "").upper()
        cid = str(c.get("id") or "")
        if (sid and cid == sid) or (
            name and cname and (cname == name or name in cname or cname in name)
        ):
            item["wind_radii_nm"] = storm["wind_radii_nm"]
            if storm.get("lat") is not None:
                item["lat"] = storm["lat"]
            if storm.get("lon") is not None:
                item["lon"] = storm["lon"]
            if storm.get("rammb_vmax_kt") is not None:
                item["vmax_kt"] = storm["rammb_vmax_kt"]
        out.append(item)
    return out
