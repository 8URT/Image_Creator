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


def _grid_points(
    center_lat: float,
    center_lon: float,
    half_span: float = 10.0,
    step: float = 2.5,
) -> list[tuple[float, float]]:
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
    pts: list[tuple[float, float]] = []
    for la in lats:
        for lo in lons:
            pts.append((la, lo))
    return pts


def fetch_field_heatmap(
    center_lat: float,
    center_lon: float,
    kind: str = "cloud",
    force: bool = False,
    timeout: tuple[float, float] = (4, 18),
) -> dict[str, Any]:
    """
    Sample a coarse Open-Meteo grid around the cyclone.
    kind: 'cloud' (cloud_cover %) or 'wind' (wind_speed_10m kn).
    """
    kind_key = "cloud" if kind == "cloud" else "wind"
    cache_key = f"{kind_key}:{round(center_lat, 1)}:{round(center_lon, 1)}"
    now = time.time()
    cached = _CACHE.get(cache_key)
    if cached and not force and now - float(cached.get("fetched_at_epoch") or 0) < _CACHE_TTL_SEC:
        return cached

    points = _grid_points(center_lat, center_lon)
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
        "center": {"lat": center_lat, "lon": center_lon},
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
        if kind_key == "cloud":
            raw = cur.get("cloud_cover")
        else:
            raw = cur.get("wind_speed_10m")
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
