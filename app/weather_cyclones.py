"""Active tropical cyclone positions for the SWIO synoptic map.

Primary free source: RAMMB/CIRA TC Realtime (ripastbl guidance tables).
JTWC / SSD feeds are attempted as optional enrichment when reachable.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from app.weather_synoptic import focused_bounds

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ImageCreatorWeather/1.0)",
    "Accept": "text/html,application/xhtml+xml,text/plain,*/*",
}

_RAMMB_INDEX = "https://rammb-data.cira.colostate.edu/tc_realtime/"
_RAMMB_BASE = "https://rammb-data.cira.colostate.edu"

# Indian Ocean + Southern Hemisphere basins that can appear on our synoptic frame.
# Western Pacific storms are included only when their position falls in-bounds.
_PREFERRED_BASINS = frozenset({"sh", "io", "wp", "si", "au"})

_CACHE_TTL_SEC = 20 * 60  # 20 minutes
_INDEX_LINK_RE = re.compile(
    r'href="storm\.asp\?storm_identifier=([a-z]{2}\d{6})"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_LOC_RE = re.compile(
    r"Storm Located at\s*:\s*([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)",
    re.I,
)
_VMAX_RE = re.compile(
    r"(?:Guidance run with Vmax|INTENSITY\s*\(VMAX\))\s*\[kt\]\s*:?\s*([-+]?\d+(?:\.\d+)?)",
    re.I,
)
_NAME_TAIL_RE = re.compile(
    r"^[A-Z0-9]{8}\s*-\s*(?:Tropical\s+(?:Cyclone|Storm|Depression)"
    r"(?:\s*\([^)]*\))?|Severe\s+Tropical\s+Storm|INVEST|Disturbance)\s*(.*)$",
    re.I,
)


def _cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_path() -> Path:
    return _cache_dir() / "cyclones.json"


def _storm_folder(storm_id: str) -> str:
    """sh052027 -> 2027sh05"""
    sid = storm_id.lower()
    basin = sid[:2]
    num = sid[2:4]
    year = sid[4:8]
    return f"{year}{basin}{num}"


def _clean_name(raw: str, storm_id: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"\s+", " ", text).strip(" -")
    m = _NAME_TAIL_RE.match(text)
    if m:
        tail = (m.group(1) or "").strip(" -")
        if tail:
            return tail.upper()
    # INVEST / unnamed
    if re.search(r"\bINVEST\b", text, re.I):
        return f"INVEST {storm_id.upper()}"
    # Fallback: last token that looks like a name
    tokens = [t for t in re.split(r"[\s\-]+", text) if t]
    for tok in reversed(tokens):
        if tok.isalpha() and len(tok) >= 3 and tok.upper() not in {
            "TROPICAL", "CYCLONE", "STORM", "DEPRESSION", "SEVERE", "INVEST"
        }:
            return tok.upper()
    return storm_id.upper()


def _classify_vmax(vmax_kt: float | None) -> str:
    if vmax_kt is None:
        return "unknown"
    if vmax_kt < 34:
        return "depression"
    if vmax_kt < 64:
        return "storm"
    if vmax_kt < 90:
        return "cyclone"
    if vmax_kt < 115:
        return "intense"
    return "very_intense"


def _label_fr(kind: str) -> str:
    return {
        "depression": "Dépression tropicale",
        "storm": "Tempête tropicale",
        "cyclone": "Cyclone tropical",
        "intense": "Cyclone intense",
        "very_intense": "Cyclone très intense",
        "unknown": "Système tropical",
    }.get(kind, "Système tropical")


def _in_synoptic_bounds(lat: float, lon: float, pad: float = 2.0) -> bool:
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    return (lon_w - pad) <= lon <= (lon_e + pad) and (lat_s - pad) <= lat <= (lat_n + pad)


def _fetch_text(url: str, timeout: float | tuple[float, float] = (5, 20)) -> str:
    resp = requests.get(url, headers=_HEADERS, timeout=timeout)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def _list_ripastbl_urls(storm_id: str) -> list[str]:
    sid = storm_id.lower()
    folder = _storm_folder(sid)
    archive_url = (
        f"{_RAMMB_BASE}/tc_realtime/archive_text.asp"
        f"?product=ripastbl&storm_identifier={sid}"
    )
    try:
        html = _fetch_text(archive_url)
    except Exception:
        html = ""
    paths = re.findall(
        rf"/tc_realtime/products/storms/{re.escape(folder)}/ripastbl/[^\"'\s>]+\.txt",
        html,
        re.I,
    )
    if not paths:
        # Storm page may still link the latest bulletin.
        try:
            storm_html = _fetch_text(
                f"{_RAMMB_BASE}/tc_realtime/storm.asp?storm_identifier={sid}"
            )
            paths = re.findall(
                rf"/tc_realtime/products/storms/{re.escape(folder)}/ripastbl/[^\"'\s>]+\.txt",
                storm_html,
                re.I,
            )
        except Exception:
            paths = []
    uniq = sorted(set(paths))
    return [f"{_RAMMB_BASE}{p}" for p in uniq]


def _parse_ripastbl(text: str) -> dict[str, Any] | None:
    loc = _LOC_RE.search(text)
    if not loc:
        return None
    lat = float(loc.group(1))
    lon = float(loc.group(2))
    vmax = None
    vm = _VMAX_RE.search(text)
    if vm:
        try:
            vmax = float(vm.group(1))
        except ValueError:
            vmax = None
    # Time stamp from header like "SH052027 261204 00UTC"
    when = None
    tm = re.search(
        r"\b([A-Z]{2}\d{6})\s+(\d{6})\s+(\d{2})UTC\b",
        text,
        re.I,
    )
    if tm:
        try:
            when = datetime.strptime(
                f"{tm.group(2)}{tm.group(3)}", "%y%m%d%H"
            ).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            when = None
    return {"lat": lat, "lon": lon, "vmax_kt": vmax, "time": when}


def _parse_index_storms(html: str) -> list[dict[str, str]]:
    storms: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in _INDEX_LINK_RE.finditer(html):
        sid = match.group(1).lower()
        if sid in seen:
            continue
        basin = sid[:2]
        if basin not in _PREFERRED_BASINS:
            continue
        seen.add(sid)
        storms.append(
            {
                "id": sid,
                "name": _clean_name(match.group(2), sid),
                "raw_label": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", match.group(2))).strip(),
            }
        )
    return storms


def fetch_active_cyclones(force: bool = False) -> dict[str, Any]:
    """Return active cyclones that fall on (or near) the synoptic map."""
    cache_file = _cache_path()
    now = time.time()
    cached: dict[str, Any] | None = None
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cached = None
    if cached and not force:
        # Serve cache on normal reads (even if TTL expired). Full RAMMB scrapes
        # take 40s+ on the droplet and block the single gunicorn worker.
        return cached
    if cached and force:
        try:
            if now - float(cached.get("fetched_at_epoch") or 0) < _CACHE_TTL_SEC:
                return cached
        except Exception:
            pass

    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    result: dict[str, Any] = {
        "success": True,
        "source": "RAMMB/CIRA tc_realtime",
        "source_url": _RAMMB_INDEX,
        "bounds": {
            "lon_w": lon_w,
            "lon_e": lon_e,
            "lat_n": lat_n,
            "lat_s": lat_s,
        },
        "cyclones": [],
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "fetched_at_epoch": now,
        "error": None,
    }

    try:
        index_html = _fetch_text(_RAMMB_INDEX)
        listed = _parse_index_storms(index_html)
    except Exception as exc:
        result["success"] = False
        result["error"] = f"RAMMB index failed: {exc}"
        if cache_file.exists():
            try:
                stale = json.loads(cache_file.read_text(encoding="utf-8"))
                stale["error"] = result["error"]
                stale["stale"] = True
                return stale
            except Exception:
                pass
        return result

    cyclones: list[dict[str, Any]] = []
    for entry in listed:
        sid = entry["id"]
        try:
            urls = _list_ripastbl_urls(sid)
        except Exception:
            urls = []
        if not urls:
            continue

        track: list[dict[str, Any]] = []
        for url in urls:
            try:
                bulletin = _fetch_text(url)
                point = _parse_ripastbl(bulletin)
                if point:
                    track.append(point)
            except Exception:
                continue
        if not track:
            continue

        current = track[-1]
        lat = float(current["lat"])
        lon = float(current["lon"])
        if not _in_synoptic_bounds(lat, lon):
            continue

        vmax = current.get("vmax_kt")
        kind = _classify_vmax(float(vmax) if vmax is not None else None)
        cyclones.append(
            {
                "id": sid.upper(),
                "name": entry["name"],
                "basin": sid[:2].upper(),
                "lat": lat,
                "lon": lon,
                "vmax_kt": vmax,
                "category": kind,
                "category_label": _label_fr(kind),
                "time": current.get("time"),
                "track": [
                    {"lat": p["lat"], "lon": p["lon"], "time": p.get("time"), "vmax_kt": p.get("vmax_kt")}
                    for p in track
                    if _in_synoptic_bounds(float(p["lat"]), float(p["lon"]), pad=8.0)
                ],
            }
        )

    # Prefer stronger / named systems first
    cyclones.sort(
        key=lambda c: (
            0 if str(c.get("name", "")).startswith("INVEST") else 1,
            float(c.get("vmax_kt") or 0),
        ),
        reverse=True,
    )

    result["cyclones"] = cyclones
    try:
        cache_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception:
        pass
    return result
