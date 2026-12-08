"""Open-Meteo precip stats + soft grid overlay for the Mauritius 40 km frame."""

from __future__ import annotations

import io
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image

from app.mauritius_map import focused_bounds, target_size

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Cache-Control": "no-cache",
}
_CACHE_TTL_SEC = 10 * 60
_STYLE_VERSION = "openmeteo-precip-v5-lightmap"
_FILENAME = "mauritius_precip_overlay.png"
_META = "mauritius_precip.meta"
_GRID_N = 6


def _cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _point_center() -> tuple[float, float]:
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    return (lon_w + lon_e) / 2.0, (lat_n + lat_s) / 2.0


def fetch_mauritius_precip_stats(force: bool = False) -> dict[str, Any]:
    """Island-center precip probability % and mm for the next few hours / today."""
    cache_path = _cache_dir() / "mauritius_precip_stats.json"
    now = time.time()
    if not force and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if now - float(cached.get("fetched_at_epoch") or 0) < _CACHE_TTL_SEC:
                return cached
        except Exception:
            pass

    lon, lat = _point_center()
    result: dict[str, Any] = {
        "success": False,
        "probability_pct": None,
        "mm": None,
        "mm_3h": None,
        "window_label": "Prochaines heures",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "fetched_at_epoch": now,
        "error": None,
        "source": "open-meteo",
    }
    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "hourly": "precipitation_probability,precipitation",
                "daily": "precipitation_sum,precipitation_probability_max",
                "timezone": "Indian/Mauritius",
                "forecast_days": 1,
            },
            timeout=15,
            headers=_HEADERS,
        )
        resp.raise_for_status()
        data = resp.json() or {}
        hourly = data.get("hourly") or {}
        daily = data.get("daily") or {}
        times = hourly.get("time") or []
        probs = hourly.get("precipitation_probability") or []
        precs = hourly.get("precipitation") or []

        # Next 3 available hours from "now" index (Open-Meteo returns local times)
        idx = 0
        now_local = datetime.now().strftime("%Y-%m-%dT%H:00")
        for i, t in enumerate(times):
            if str(t) >= now_local:
                idx = i
                break
        slice_probs = [p for p in probs[idx: idx + 3] if p is not None]
        slice_mm = [float(p) for p in precs[idx: idx + 3] if p is not None]
        prob = max(slice_probs) if slice_probs else None
        mm_3h = sum(slice_mm) if slice_mm else None

        daily_prob = (daily.get("precipitation_probability_max") or [None])[0]
        daily_mm = (daily.get("precipitation_sum") or [None])[0]

        result["probability_pct"] = int(round(float(prob if prob is not None else daily_prob or 0)))
        result["mm_3h"] = round(float(mm_3h or 0), 1)
        result["mm"] = round(float(daily_mm if daily_mm is not None else (mm_3h or 0)), 1)
        result["window_label"] = "Aujourd'hui"
        result["success"] = True
    except Exception as exc:
        result["error"] = str(exc)
        if cache_path.is_file():
            try:
                stale = json.loads(cache_path.read_text(encoding="utf-8"))
                stale["error"] = result["error"]
                stale["stale"] = True
                return stale
            except Exception:
                pass

    try:
        cache_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception:
        pass
    return result


def _sample_grid() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Sample precip mm over the local frame (GRID_N x GRID_N)."""
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    lons = np.linspace(lon_w, lon_e, _GRID_N)
    lats = np.linspace(lat_s, lat_n, _GRID_N)
    lon_list: list[float] = []
    lat_list: list[float] = []
    for lat in lats:
        for lon in lons:
            lon_list.append(float(lon))
            lat_list.append(float(lat))

    # Open-Meteo accepts multiple coords as comma-separated lists
    resp = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": ",".join(f"{v:.4f}" for v in lat_list),
            "longitude": ",".join(f"{v:.4f}" for v in lon_list),
            "hourly": "precipitation",
            "timezone": "Indian/Mauritius",
            "forecast_days": 1,
        },
        timeout=25,
        headers=_HEADERS,
    )
    resp.raise_for_status()
    payload = resp.json()
    # Multi-location response is a list
    rows = payload if isinstance(payload, list) else [payload]
    values = np.zeros((_GRID_N, _GRID_N), dtype=float)
    now_local = datetime.now().strftime("%Y-%m-%dT%H:00")
    for i, row in enumerate(rows):
        gy, gx = divmod(i, _GRID_N)
        hourly = (row or {}).get("hourly") or {}
        times = hourly.get("time") or []
        precs = hourly.get("precipitation") or []
        idx = 0
        for ti, t in enumerate(times):
            if str(t) >= now_local:
                idx = ti
                break
        mm = 0.0
        for p in precs[idx: idx + 3]:
            if p is not None:
                mm += float(p)
        if 0 <= gy < _GRID_N and 0 <= gx < _GRID_N:
            values[gy, gx] = mm
    return lons, lats, values


def _render_precip_overlay(grid: np.ndarray) -> Image.Image:
    tw, th = target_size()
    # Upsample nearest then soft alpha blues
    small = Image.fromarray(
        np.clip(grid / max(float(np.max(grid)), 0.5) * 255.0, 0, 255).astype(np.uint8),
        mode="L",
    ).resize((tw, th), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32) / 255.0
    rgba = np.zeros((th, tw, 4), dtype=np.uint8)
    # Blue rain wash — transparent when dry
    rgba[..., 0] = (40 + 40 * arr).astype(np.uint8)
    rgba[..., 1] = (90 + 80 * arr).astype(np.uint8)
    rgba[..., 2] = (180 + 60 * arr).astype(np.uint8)
    rgba[..., 3] = np.clip(arr * 140.0, 0, 140).astype(np.uint8)
    # Zero alpha where essentially dry
    rgba[arr < 0.05, 3] = 0
    return Image.fromarray(rgba, mode="RGBA")


def _radial_fallback_grid(mm: float) -> np.ndarray:
    """Soft center-weighted blob when multi-point sampling fails."""
    yy, xx = np.mgrid[0:_GRID_N, 0:_GRID_N]
    cy = (_GRID_N - 1) / 2.0
    cx = (_GRID_N - 1) / 2.0
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    falloff = np.clip(1.0 - dist / (0.75 * _GRID_N), 0.15, 1.0)
    return falloff * max(float(mm), 0.2)


def ensure_precip_overlay(force: bool = False) -> dict[str, Any]:
    cache_path = _cache_dir() / _FILENAME
    meta_path = _cache_dir() / _META
    now = time.time()
    if not force and cache_path.is_file() and meta_path.is_file():
        try:
            expires_at = float(meta_path.read_text(encoding="utf-8").splitlines()[0])
            if now < expires_at:
                version = int(cache_path.stat().st_mtime)
                return {
                    "success": True,
                    "url": f"/static/weather_cache/{_FILENAME}?v={version}",
                    "source": "open-meteo",
                    "cached": True,
                    "style": _STYLE_VERSION,
                }
        except Exception:
            pass

    err = None
    try:
        _lons, _lats, grid = _sample_grid()
    except Exception as exc:
        err = str(exc)
        stats = fetch_mauritius_precip_stats(force=False)
        grid = _radial_fallback_grid(float(stats.get("mm_3h") or stats.get("mm") or 0.5))

    try:
        im = _render_precip_overlay(grid)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        cache_path.write_bytes(buf.getvalue())
        meta_path.write_text(
            f"{now + _CACHE_TTL_SEC}\n{_STYLE_VERSION}\n",
            encoding="utf-8",
        )
        version = int(cache_path.stat().st_mtime)
        out = {
            "success": True,
            "url": f"/static/weather_cache/{_FILENAME}?v={version}",
            "source": "open-meteo",
            "cached": False,
            "style": _STYLE_VERSION,
        }
        if err:
            out["error"] = err
            out["fallback"] = "radial"
        return out
    except Exception as exc:
        if cache_path.is_file():
            version = int(cache_path.stat().st_mtime)
            return {
                "success": True,
                "url": f"/static/weather_cache/{_FILENAME}?v={version}",
                "source": "open-meteo",
                "cached": True,
                "stale": True,
                "error": str(exc),
                "style": _STYLE_VERSION,
            }
        return {"success": False, "url": None, "error": str(exc)}
