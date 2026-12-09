"""Multi-model cyclone forecast tracks for the Cyclone Tracker map.

Sources (SWIO-friendly, no paid APIs):
  - JTWC warning text → official forecast positions
  - UCAR TCGP a-deck → GFS/GEFS ensemble mean (AEMN) + UK Met Office (UKM)

ECMWF open tracks are BUFR-only and need eccodes; UKMO stands in as the
third guidance line until that parser is wired.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import requests

from app.jtwc_cyclone import _HEADERS, fetch_jtwc_warning

_CACHE_DIR = Path(__file__).resolve().parent / "static" / "weather_cache"
_CACHE_FILE = _CACHE_DIR / "cyclone_forecast_tracks.json"
_ADECK_CACHE_DIR = _CACHE_DIR / "adecks"
_CACHE_TTL_SEC = 30 * 60
_ADECK_TTL_SEC = 45 * 60
_MAX_TAU_H = 120  # keep guidance comparable to JTWC window

_ADECK_URL = "https://hurricanes.ral.ucar.edu/repository/data/adecks_open/{fname}"

# ATCF tech → public label / color (canvas)
# Soft coastal palette — readable on ocean, quiet next to heat tracks / yellow title
_TRACK_SPECS = (
    {
        "id": "jtwc",
        "label": "JTWC",
        "color": "#F3EDE2",  # warm ivory (official)
        "dash": [11, 9],
    },
    {
        "id": "gfs",
        "label": "GFS (GEFS)",
        "color": "#9BB4C4",  # muted sea steel
        "dash": [8, 7],
        "techs": ("AEMN", "AVNO", "AVNI", "GFSO"),
    },
    {
        "id": "ukmo",
        "label": "UKMO",
        "color": "#C4B09A",  # soft sand
        "dash": [5, 6],
        "techs": ("UKM", "UKX", "UKXI"),
    },
)

_FCST_BLOCK_RE = re.compile(
    r"(?P<tau>\d+)\s*HRS,\s*VALID AT:\s*"
    r"(?P<valid>\d{6}Z)\s*---\s*"
    r"(?P<lat>\d+(?:\.\d+)?)(?P<ns>[NS])\s+"
    r"(?P<lon>\d+(?:\.\d+)?)(?P<ew>[EW])"
    r".*?MAX SUSTAINED WINDS\s*-\s*(?P<vmax>\d+)\s*KT",
    re.I | re.S,
)


def _parse_atcf_lat(token: str) -> float | None:
    s = str(token or "").strip().upper()
    if len(s) < 2 or s[-1] not in "NS":
        return None
    try:
        val = int(s[:-1]) / 10.0
    except ValueError:
        return None
    return -val if s[-1] == "S" else val


def _parse_atcf_lon(token: str) -> float | None:
    s = str(token or "").strip().upper()
    if len(s) < 2 or s[-1] not in "EW":
        return None
    try:
        val = int(s[:-1]) / 10.0
    except ValueError:
        return None
    return -val if s[-1] == "W" else val


def _storm_adeck_filename(storm_id: str) -> str | None:
    """SH052027 → ash052027.dat"""
    m = re.match(r"^([A-Za-z]{2})(\d{2})(\d{4})$", str(storm_id or "").strip())
    if not m:
        return None
    basin, num, year = m.group(1).lower(), m.group(2), m.group(3)
    return f"a{basin}{num}{year}.dat"


def parse_jtwc_forecast_track(text: str, current: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Parse JTWC warning FORECASTS section into lat/lon points."""
    points: list[dict[str, Any]] = []
    if current and current.get("lat") is not None and current.get("lon") is not None:
        try:
            points.append(
                {
                    "lat": float(current["lat"]),
                    "lon": float(current["lon"]),
                    "vmax_kt": float(current["vmax_kt"]) if current.get("vmax_kt") is not None else None,
                    "tau_h": 0,
                    "valid": None,
                }
            )
        except (TypeError, ValueError):
            pass

    for m in _FCST_BLOCK_RE.finditer(text or ""):
        try:
            tau = int(m.group("tau"))
            if tau > _MAX_TAU_H:
                continue
            lat = float(m.group("lat"))
            if m.group("ns").upper() == "S":
                lat = -lat
            lon = float(m.group("lon"))
            if m.group("ew").upper() == "W":
                lon = -lon
            vmax = float(m.group("vmax"))
        except (TypeError, ValueError):
            continue
        points.append(
            {
                "lat": lat,
                "lon": lon,
                "vmax_kt": vmax,
                "tau_h": tau,
                "valid": m.group("valid").upper(),
            }
        )

    # Deduplicate by tau (keep first)
    by_tau: dict[int, dict[str, Any]] = {}
    for p in points:
        tau = int(p.get("tau_h") or 0)
        if tau not in by_tau:
            by_tau[tau] = p
    return [by_tau[t] for t in sorted(by_tau)]


def _fetch_adeck_text(storm_id: str, force: bool = False) -> str | None:
    fname = _storm_adeck_filename(storm_id)
    if not fname:
        return None
    _ADECK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = _ADECK_CACHE_DIR / fname
    now = time.time()
    if not force and cache_path.exists():
        age = now - cache_path.stat().st_mtime
        if age < _ADECK_TTL_SEC and cache_path.stat().st_size > 100:
            try:
                return cache_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass

    url = _ADECK_URL.format(fname=fname)
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=(8, 45))
        if resp.status_code != 200 or not resp.text or len(resp.text) < 50:
            return None
        text = resp.text
        try:
            cache_path.write_text(text, encoding="utf-8")
        except Exception:
            pass
        return text
    except Exception:
        if cache_path.exists():
            try:
                return cache_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                return None
        return None


def _extract_adeck_track(adeck_text: str, techs: tuple[str, ...]) -> tuple[str | None, list[dict[str, Any]]]:
    """Latest-init forecast for the first matching ATCF tech code."""
    if not adeck_text:
        return None, []

    # Collect (tech, init) → points
    buckets: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}
    for line in adeck_text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 9:
            continue
        tech = parts[4]
        if tech not in techs:
            continue
        init = parts[2]
        try:
            tau = int(parts[5])
        except ValueError:
            continue
        if tau < 0 or tau > _MAX_TAU_H:
            continue
        lat = _parse_atcf_lat(parts[6])
        lon = _parse_atcf_lon(parts[7])
        if lat is None or lon is None:
            continue
        try:
            vmax = float(parts[8]) if parts[8] not in ("", "nan") else None
        except ValueError:
            vmax = None
        key = (tech, init)
        bucket = buckets.setdefault(key, {})
        # Prefer first occurrence for a tau (a-deck can repeat)
        if tau not in bucket:
            bucket[tau] = {
                "lat": lat,
                "lon": lon,
                "vmax_kt": vmax,
                "tau_h": tau,
                "valid": None,
                "init": init,
            }

    if not buckets:
        return None, []

    # Prefer tech order, then latest init
    for tech in techs:
        candidates = [(init, pts) for (t, init), pts in buckets.items() if t == tech]
        if not candidates:
            continue
        init, pts = max(candidates, key=lambda item: item[0])
        track = [pts[t] for t in sorted(pts)]
        if len(track) >= 2:
            return tech, track
    return None, []


def _primary_storm_id(cyclones: list[dict[str, Any]] | None, storm: dict[str, Any] | None) -> str | None:
    if storm and storm.get("rammb_id"):
        return str(storm["rammb_id"]).upper()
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
    sid = ranked[0].get("id") if ranked else None
    return str(sid).upper() if sid else None


def fetch_cyclone_forecast_tracks(
    cyclones: list[dict[str, Any]] | None = None,
    storm: dict[str, Any] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Return up to 3 guidance tracks with colors/labels for the canvas legend."""
    now = time.time()
    storm_id = _primary_storm_id(cyclones, storm)
    cache_key = storm_id or "none"

    if not force and _CACHE_FILE.exists():
        try:
            cached = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
            if (
                cached.get("storm_id") == cache_key
                and now - float(cached.get("fetched_at_epoch") or 0) < _CACHE_TTL_SEC
            ):
                cached["cached"] = True
                return cached
        except Exception:
            pass

    result: dict[str, Any] = {
        "success": False,
        "storm_id": cache_key,
        "tracks": [],
        "fetched_at_epoch": now,
        "error": None,
        "cached": False,
        "note": "JTWC official + GFS/GEFS mean + UKMO from public a-decks. ECMWF open tracks are BUFR (not wired yet).",
    }
    if not storm_id:
        result["error"] = "No active storm id"
        return result

    tracks_out: list[dict[str, Any]] = []

    # 1) JTWC official forecast
    jtwc_spec = _TRACK_SPECS[0]
    jtwc = None
    try:
        jtwc = fetch_jtwc_warning(storm_id)
    except Exception as exc:
        result["jtwc_error"] = str(exc)
    if jtwc and jtwc.get("raw"):
        current = {
            "lat": jtwc.get("lat") if jtwc.get("lat") is not None else (storm or {}).get("lat"),
            "lon": jtwc.get("lon") if jtwc.get("lon") is not None else (storm or {}).get("lon"),
            "vmax_kt": jtwc.get("vmax_kt")
            or (storm or {}).get("rammb_vmax_kt")
            or (storm or {}).get("vmax_kt"),
        }
        pts = parse_jtwc_forecast_track(jtwc["raw"], current=current)
        if len(pts) >= 2:
            tracks_out.append(
                {
                    "id": jtwc_spec["id"],
                    "label": jtwc_spec["label"],
                    "color": jtwc_spec["color"],
                    "dash": list(jtwc_spec["dash"]),
                    "source": "JTWC warning",
                    "source_url": jtwc.get("source_url"),
                    "points": pts,
                }
            )

    # 2–3) A-deck model tracks
    adeck = _fetch_adeck_text(storm_id, force=force)
    if not adeck:
        result["adeck_error"] = "a-deck unavailable"
    else:
        for spec in _TRACK_SPECS[1:]:
            tech, pts = _extract_adeck_track(adeck, spec.get("techs") or ())
            if len(pts) < 2:
                continue
            # Seed with observed position when tau 0 missing
            if pts[0].get("tau_h", 0) > 0 and storm:
                try:
                    seed = {
                        "lat": float(storm.get("lat")),
                        "lon": float(storm.get("lon")),
                        "vmax_kt": float(storm.get("rammb_vmax_kt") or storm.get("vmax_kt") or 0) or None,
                        "tau_h": 0,
                        "valid": None,
                    }
                    pts = [seed] + pts
                except (TypeError, ValueError):
                    pass
            tracks_out.append(
                {
                    "id": spec["id"],
                    "label": spec["label"],
                    "color": spec["color"],
                    "dash": list(spec["dash"]),
                    "source": f"ATCF a-deck ({tech})",
                    "source_url": _ADECK_URL.format(fname=_storm_adeck_filename(storm_id) or ""),
                    "tech": tech,
                    "init": pts[1].get("init") if len(pts) > 1 else pts[0].get("init"),
                    "points": pts,
                }
            )

    result["tracks"] = tracks_out
    result["success"] = len(tracks_out) > 0
    if not result["success"] and not result.get("error"):
        result["error"] = "No forecast tracks parsed"

    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _CACHE_FILE.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception:
        pass
    return result
