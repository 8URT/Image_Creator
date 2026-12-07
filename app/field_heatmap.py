"""Basin wind / cloud heat grids via Open-Meteo (reachable from the droplet)."""

from __future__ import annotations

import math
import time
from typing import Any

import requests

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ImageCreatorCyclone/1.0)",
    "Accept": "application/json",
}
_CACHE: dict[str, Any] = {}
_CACHE_TTL_SEC = 20 * 60

# Matches app/weather_synoptic.py / frontend WEATHER_SYNOPTIC_BOUNDS
_FULL_BOUNDS = {
    "lat_n": 59.5,
    "lat_s": -78.0,
    "lon_w": 16.3,
    "lon_e": 126.3,
}


def _grid_points_centered(
    center_lat: float,
    center_lon: float,
    half_span: float = 10.0,
    step: float = 2.5,
) -> tuple[list[tuple[float, float]], float, float]:
    lats: list[float] = []
    lat = center_lat - half_span
    while lat <= center_lat + half_span + 1e-9:
        lats.append(round(lat, 3))
        lat += step
    lons: list[float] = []
    lon = center_lon - half_span
    while lon <= center_lon + half_span + 1e-9:
        lons.append(round(lon, 3))
        lon += step
    pts = [(la, lo) for la in lats for lo in lons]
    return pts, step, step


def _grid_points_full(max_points: int = 100) -> tuple[list[tuple[float, float]], float, float]:
    """Coarse equirectangular grid covering the whole synoptic canvas."""
    lat_n = _FULL_BOUNDS["lat_n"]
    lat_s = _FULL_BOUNDS["lat_s"]
    lon_w = _FULL_BOUNDS["lon_w"]
    lon_e = _FULL_BOUNDS["lon_e"]
    lat_span = lat_n - lat_s
    lon_span = lon_e - lon_w
    # Prefer roughly square cells in degree space, ≤ max_points
    aspect = lon_span / lat_span if lat_span else 1.0
    n_lat = max(6, int(round(math.sqrt(max_points / max(aspect, 0.25)))))
    n_lon = max(6, int(max_points // n_lat))
    while n_lat * n_lon > max_points and n_lon > 4:
        n_lon -= 1
    while n_lat * n_lon > max_points and n_lat > 4:
        n_lat -= 1

    step_lat = lat_span / n_lat
    step_lon = lon_span / n_lon
    # Cell centers
    lats = [round(lat_n - (i + 0.5) * step_lat, 3) for i in range(n_lat)]
    lons = [round(lon_w + (j + 0.5) * step_lon, 3) for j in range(n_lon)]
    pts = [(la, lo) for la in lats for lo in lons]
    return pts, step_lat, step_lon


def fetch_field_heatmap(
    center_lat: float | None = None,
    center_lon: float | None = None,
    kind: str = "cloud",
    coverage: str = "storm",
    force: bool = False,
    timeout: tuple[float, float] = (4, 20),
) -> dict[str, Any]:
    """
    Sample an Open-Meteo grid.
    kind: 'cloud' | 'wind'
    coverage: 'storm' (around cyclone) | 'full' (entire synoptic canvas)
    """
    kind_key = "cloud" if kind == "cloud" else "wind"
    coverage_key = "full" if coverage == "full" else "storm"
    if coverage_key == "full":
        cache_key = f"{kind_key}:full"
        points, step_lat, step_lon = _grid_points_full()
        center = {
            "lat": (_FULL_BOUNDS["lat_n"] + _FULL_BOUNDS["lat_s"]) / 2,
            "lon": (_FULL_BOUNDS["lon_w"] + _FULL_BOUNDS["lon_e"]) / 2,
        }
    else:
        if center_lat is None or center_lon is None:
            return {
                "success": False,
                "kind": kind_key,
                "coverage": coverage_key,
                "cells": [],
                "error": "center_lat/lon required for storm coverage",
            }
        cache_key = f"{kind_key}:storm:{round(center_lat, 1)}:{round(center_lon, 1)}"
        points, step_lat, step_lon = _grid_points_centered(center_lat, center_lon)
        center = {"lat": center_lat, "lon": center_lon}

    now = time.time()
    cached = _CACHE.get(cache_key)
    if cached and not force and now - float(cached.get("fetched_at_epoch") or 0) < _CACHE_TTL_SEC:
        return cached

    if len(points) > 100:
        points = points[:100]

    lat_csv = ",".join(str(p[0]) for p in points)
    lon_csv = ",".join(str(p[1]) for p in points)
    current = "cloud_cover" if kind_key == "cloud" else "wind_speed_10m"
    params: dict[str, Any] = {
        "latitude": lat_csv,
        "longitude": lon_csv,
        "current": current,
        "timezone": "UTC",
    }
    if kind_key == "wind":
        params["wind_speed_unit"] = "kn"

    result: dict[str, Any] = {
        "success": False,
        "kind": kind_key,
        "coverage": coverage_key,
        "center": center,
        "step_lat": step_lat,
        "step_lon": step_lon,
        "bounds": dict(_FULL_BOUNDS) if coverage_key == "full" else None,
        "cells": [],
        "source": "open-meteo",
        "fetched_at_epoch": now,
    }
    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params=params,
            headers=_HEADERS,
            timeout=timeout,
        )
        if resp.status_code != 200:
            result["error"] = f"Open-Meteo HTTP {resp.status_code}"
            if cached:
                stale = dict(cached)
                stale["stale"] = True
                stale["error"] = result["error"]
                return stale
            return result
        payload = resp.json()
    except Exception as exc:
        result["error"] = str(exc)
        if cached:
            stale = dict(cached)
            stale["stale"] = True
            stale["error"] = result["error"]
            return stale
        return result

    rows = payload if isinstance(payload, list) else [payload]
    cells: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            lat = float(row.get("latitude"))
            lon = float(row.get("longitude"))
        except (TypeError, ValueError):
            continue
        cur = row.get("current") or {}
        raw = cur.get("cloud_cover") if kind_key == "cloud" else cur.get("wind_speed_10m")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        cells.append({"lat": lat, "lon": lon, "value": value})

    result["cells"] = cells
    result["success"] = bool(cells)
    result["count"] = len(cells)
    if not cells:
        result["error"] = "No Open-Meteo cells returned"
        if cached:
            return cached
        return result

    _CACHE[cache_key] = result
    return result
