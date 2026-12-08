"""Trou-aux-Cerfs rain → numeric cells → vector rounded markers on the Mauritius map.

Source: http://radar.metservice.intnet.mu/radar-image-viewer/
1) Read latest 40 km SURFACE-R frame
2) Quantize rain into a km grid of intensity values (0–1)
3) Redraw each cell as a smaller rounded square with gaps, fitted to the basemap
"""

from __future__ import annotations

import io
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import numpy as np
import requests
from PIL import Image, ImageFilter

from app.mauritius_map import focused_bounds, lonlat_to_xy, radar_center, target_size

_VIEWER_BASE = "http://radar.metservice.intnet.mu/radar-image-viewer/"
_JSON_URL = urljoin(_VIEWER_BASE, "radar-images.json")
_ORIGIN = "http://radar.metservice.intnet.mu"

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,image/png,image/*,*/*;q=0.8",
    "Cache-Control": "no-cache",
    "Referer": _VIEWER_BASE,
}
# Live radar refresh window
_CACHE_TTL_SEC = 10 * 60
_FREEZE_RAIN_CACHE = False
_FILENAME = "mauritius_radar_overlay.png"
_CELLS_FILENAME = "mauritius_radar_cells.json"
_META = "mauritius_radar.meta"
_PREFERRED_SITE = "trouauxcerfs40km"
_FALLBACK_SITE = "trouauxcerfs"
_PRODUCT = "SURFACE-R"
_PRODUCT_RADIUS_KM = 40.0
_STYLE_VERSION = "radar-heatmap-dbz-v15"

# Native rain cell pitch (km). MMS SRI blocks are ~1–1.5 km.
_CELL_KM = 1.25
# Soft heatmap splat size relative to cell step (sample-style wash)
_MARKER_FILL = 2.55
_HEAT_BLUR_PX = 10
_HEAT_GAIN = 1.05
# Keep typical peaks in cyan→green→yellow; orange only on the tip
_HEAT_COLOR_CEIL = 0.58


def _cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _absolute_image_url(path_or_url: str) -> str:
    if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
        return path_or_url
    if path_or_url.startswith("/"):
        return _ORIGIN + path_or_url
    return urljoin(_VIEWER_BASE, path_or_url)


def _pick_latest_frame(catalog: dict[str, Any]) -> dict[str, Any] | None:
    images = catalog.get("radarImages") or []
    if not isinstance(images, list):
        return None

    def _candidates(site_id: str) -> list[dict[str, Any]]:
        out = []
        for item in images:
            if not isinstance(item, dict):
                continue
            if item.get("radarSiteId") != site_id:
                continue
            if _PRODUCT and str(item.get("product") or "") != _PRODUCT:
                continue
            if not item.get("url"):
                continue
            out.append(item)
        return out

    for site in (_PREFERRED_SITE, _FALLBACK_SITE):
        pool = _candidates(site)
        if not pool:
            continue
        pool.sort(key=lambda it: str(it.get("datetime") or it.get("file") or ""), reverse=True)
        return pool[0]
    return None


def _estimate_circle_radius_px(rgb: np.ndarray) -> float:
    h, w = rgb.shape[:2]
    cy, cx = h / 2.0, w / 2.0
    white = (rgb[..., 0] > 245) & (rgb[..., 1] > 245) & (rgb[..., 2] > 245)
    content = ~white
    radii: list[float] = []
    for deg in range(0, 360, 6):
        rad = np.deg2rad(deg)
        dx, dy = np.cos(rad), np.sin(rad)
        last = 0.0
        for step in range(1, int(min(cx, cy))):
            x = int(round(cx + dx * step))
            y = int(round(cy + dy * step))
            if x < 0 or y < 0 or x >= w or y >= h:
                break
            if content[y, x]:
                last = float(step)
        if last > 20:
            radii.append(last)
    if not radii:
        return min(cx, cy) * 0.88
    return float(np.median(radii))


def _rain_mask(rgb: np.ndarray) -> np.ndarray:
    r = rgb[..., 0].astype(np.int16)
    g = rgb[..., 1].astype(np.int16)
    b = rgb[..., 2].astype(np.int16)
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    chroma = mx - mn
    white = (r > 245) & (g > 245) & (b > 245)
    chrome = ((mx < 120) & (chroma < 40)) | ((b > g + 20) & (g < 110) & (mx < 180) & (chroma < 90))
    topo = (
        ((g > r + 8) & (g > b + 8) & (chroma > 12) & (g > 70))
        | ((r > 140) & (g > 140) & (b < 120) & (chroma > 15))
    )
    cool = (b > 140) & (g > 120) & (b > r + 25) & (g > r + 10) & (chroma > 35) & (mx > 160)
    magenta = (r > 130) & (b > 130) & (g < r - 20) & (g < b - 15) & (chroma > 35)
    red_core = (r > 170) & (g < 100) & (b < 100) & (chroma > 50)
    return (cool | magenta | red_core) & ~white & ~chrome & ~topo


def _sample_cell(
    rgb: np.ndarray, mask: np.ndarray, x: int, y: int, rad: int = 2
) -> tuple[float, tuple[int, int, int]] | None:
    """Median MMS radar RGB + intensity score for one cell."""
    h, w = mask.shape
    x0, x1 = max(0, x - rad), min(w, x + rad + 1)
    y0, y1 = max(0, y - rad), min(h, y + rad + 1)
    patch_m = mask[y0:y1, x0:x1]
    if not np.any(patch_m):
        return None
    patch = rgb[y0:y1, x0:x1][patch_m].astype(np.float32)
    r, g, b = patch[:, 0], patch[:, 1], patch[:, 2]
    med = np.median(patch, axis=0)
    color = (int(med[0]), int(med[1]), int(med[2]))

    brightness = (r + g + b) / (3.0 * 255.0)
    blue_depth = np.clip((b - r) / 255.0, 0, 1) * (1.0 - brightness * 0.65)
    magenta = np.clip((r - g) / 255.0, 0, 1) * np.clip((b - g) / 255.0, 0, 1)
    red_core = np.clip((r - g) / 255.0, 0, 1) * np.clip((r - b) / 255.0, 0, 1)
    score = 0.25 + 0.55 * blue_depth + 0.85 * magenta + 1.0 * red_core
    pale = (brightness > 0.72) & ((b - r) > 40)
    score = np.where(pale, np.minimum(score, 0.35), score)
    intensity = float(np.clip(np.median(score), 0.05, 1.0))
    return intensity, color


# Sample dBZ-style ramp: indigo → blue → cyan → green → yellow → orange → red → magenta
_LEGEND_STOPS = [
    (0.00, (40, 30, 120, 200)),
    (0.18, (30, 90, 210, 210)),
    (0.32, (20, 180, 210, 215)),
    (0.48, (40, 190, 80, 220)),
    (0.62, (200, 220, 40, 225)),
    (0.76, (250, 160, 30, 230)),
    (0.88, (235, 55, 45, 235)),
    (1.00, (180, 30, 160, 240)),
]


def _intensity_to_rgb(t: float) -> tuple[int, int, int]:
    """RGB from the sample dBZ gradient."""
    t = float(np.clip(t, 0.0, 1.0))
    rgb = _LEGEND_STOPS[0][1][:3]
    for j in range(len(_LEGEND_STOPS) - 1):
        t0, c0 = _LEGEND_STOPS[j]
        t1, c1 = _LEGEND_STOPS[j + 1]
        if t <= t1 or j == len(_LEGEND_STOPS) - 2:
            local = 0.0 if t1 <= t0 else (t - t0) / (t1 - t0)
            local = float(np.clip(local, 0.0, 1.0))
            rgb = tuple(
                int(round(c0[k] + (c1[k] - c0[k]) * local)) for k in range(3)
            )
            break
    return int(rgb[0]), int(rgb[1]), int(rgb[2])


def _gaussian_kernel(radius: int, sigma: float | None = None) -> np.ndarray:
    r = max(1, int(radius))
    sig = float(sigma if sigma is not None else max(0.8, r / 2.2))
    yy, xx = np.mgrid[-r : r + 1, -r : r + 1]
    ker = np.exp(-(xx * xx + yy * yy) / (2.0 * sig * sig)).astype(np.float32)
    s = float(ker.sum())
    if s > 0:
        ker /= s
    return ker


def extract_rain_cells(im: Image.Image) -> tuple[list[dict[str, float]], float]:
    """Quantize MMS rain pixels into cells with lon/lat + native radar RGB."""
    rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
    src_h, src_w = rgb.shape[:2]
    radius_px = _estimate_circle_radius_px(rgb)
    km_per_px = _PRODUCT_RADIUS_KM / max(radius_px, 1.0)
    cx = (src_w - 1) / 2.0
    cy = (src_h - 1) / 2.0
    clon, clat = radar_center()
    mask = _rain_mask(rgb)

    # Detect native block pitch from rain runs (fallback to _CELL_KM)
    cell_km = _CELL_KM
    try:
        ys, xs = np.where(mask)
        if len(xs) > 80:
            runs = []
            for y in np.unique(ys)[::2]:
                row = mask[y]
                i = 0
                while i < src_w:
                    if not row[i]:
                        i += 1
                        continue
                    j = i
                    while j < src_w and row[j]:
                        j += 1
                    if 4 <= (j - i) <= 40:
                        runs.append(j - i)
                    i = j
            if runs:
                pitch_px = float(np.median(runs))
                cell_km = float(np.clip(pitch_px * km_per_px, 0.8, 2.5))
    except Exception:
        pass

    half = _PRODUCT_RADIUS_KM
    n = int(np.floor(half / cell_km))
    cells: list[dict[str, float]] = []
    mean_lat = np.deg2rad(clat)
    for iy in range(-n, n + 1):
        for ix in range(-n, n + 1):
            dx_km = ix * cell_km
            dy_km = iy * cell_km
            if (dx_km * dx_km + dy_km * dy_km) ** 0.5 > _PRODUCT_RADIUS_KM * 0.98:
                continue
            sx = int(round(cx + dx_km / km_per_px))
            sy = int(round(cy - dy_km / km_per_px))
            if sx < 0 or sy < 0 or sx >= src_w or sy >= src_h:
                continue
            sampled = _sample_cell(
                rgb, mask, sx, sy, rad=max(1, int(round(0.35 * cell_km / km_per_px)))
            )
            if sampled is None:
                continue
            intensity, (cr, cg, cb) = sampled
            lon = clon + dx_km / (111.320 * np.cos(mean_lat))
            lat = clat + dy_km / 110.574
            cells.append({
                "lon": round(float(lon), 5),
                "lat": round(float(lat), 5),
                "intensity": round(float(intensity), 3),
                "r": cr,
                "g": cg,
                "b": cb,
                "dx_km": round(float(dx_km), 3),
                "dy_km": round(float(dy_km), 3),
            })
    return cells, cell_km


def legend_stops() -> list[dict[str, Any]]:
    """Public legend metadata for the UI color bar (sample dBZ ramp)."""
    # Tick labels spaced like the sample bar
    labels = ["0", "20", "30", "40", "50", "60"]
    tick_t = [0.00, 0.18, 0.32, 0.48, 0.76, 1.00]
    out = []
    for t, label in zip(tick_t, labels):
        rgb = _intensity_to_rgb(t)
        out.append({"t": t, "rgb": list(rgb), "label": label})
    return out


def render_vector_rain_overlay(cells: list[dict[str, float]], cell_km: float | None = None) -> Image.Image:
    """Soft sample-style heatmap: dBZ gradient with feathered blobs."""
    tw, th = target_size()
    bounds = focused_bounds()
    im = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    if not cells:
        return im

    step = cell_km or _CELL_KM
    _, y0 = lonlat_to_xy((bounds[0] + bounds[1]) / 2, (bounds[2] + bounds[3]) / 2, tw, th, bounds)
    _, y1 = lonlat_to_xy(
        (bounds[0] + bounds[1]) / 2,
        (bounds[2] + bounds[3]) / 2 + (step / 110.574),
        tw, th, bounds,
    )
    step_px = abs(y1 - y0)
    splat_r = max(6, int(round(step_px * _MARKER_FILL * 0.55)))
    kernel = _gaussian_kernel(splat_r)
    field = np.zeros((th, tw), dtype=np.float32)

    for cell in cells:
        x, y = lonlat_to_xy(cell["lon"], cell["lat"], tw, th, bounds)
        cx, cy = int(round(x)), int(round(y))
        if cx < -splat_r or cy < -splat_r or cx > tw + splat_r or cy > th + splat_r:
            continue
        weight = float(np.clip(cell.get("intensity") or 0.35, 0.05, 1.0))
        # Stronger cores for heavier rain
        weight = weight ** 0.85
        x0, y0b = cx - splat_r, cy - splat_r
        x1, y1b = cx + splat_r + 1, cy + splat_r + 1
        fx0, fy0 = max(0, x0), max(0, y0b)
        fx1, fy1 = min(tw, x1), min(th, y1b)
        kx0, ky0 = fx0 - x0, fy0 - y0b
        kx1, ky1 = kx0 + (fx1 - fx0), ky0 + (fy1 - fy0)
        if fx1 <= fx0 or fy1 <= fy0:
            continue
        field[fy0:fy1, fx0:fx1] += kernel[ky0:ky1, kx0:kx1] * weight

    if float(field.max()) <= 1e-8:
        return im

    # Normalize so most mass stays cool; only peaks push toward yellow
    pos = field[field > 0]
    ref = float(np.percentile(pos, 94)) if pos.size else float(field.max())
    field = np.clip(field * (_HEAT_GAIN / max(ref, 1e-6)), 0.0, 1.0)
    # Soft curve: expand low/mid blues-greens, compress orange tip
    field = np.power(field, 0.78)

    # Colorize + soft alpha (feathered wash; indigo fringe → yellow core)
    lut_r = np.zeros(256, dtype=np.uint8)
    lut_g = np.zeros(256, dtype=np.uint8)
    lut_b = np.zeros(256, dtype=np.uint8)
    for i in range(256):
        r, g, b = _intensity_to_rgb((i / 255.0) * _HEAT_COLOR_CEIL)
        lut_r[i], lut_g[i], lut_b[i] = r, g, b
    idx = (field * 255.0).astype(np.uint8)
    alpha = np.clip(18.0 + np.power(field, 0.85) * 195.0, 0, 210).astype(np.uint8)
    alpha[field < 0.025] = 0

    rgba = np.zeros((th, tw, 4), dtype=np.uint8)
    rgba[..., 0] = lut_r[idx]
    rgba[..., 1] = lut_g[idx]
    rgba[..., 2] = lut_b[idx]
    rgba[..., 3] = alpha
    im = Image.fromarray(rgba, mode="RGBA")
    if _HEAT_BLUR_PX > 0:
        im = im.filter(ImageFilter.GaussianBlur(radius=_HEAT_BLUR_PX))
    return im


def _load_cached_cells() -> tuple[list[dict[str, float]], float, dict[str, Any]] | None:
    cells_path = _cache_dir() / _CELLS_FILENAME
    if not cells_path.is_file():
        return None
    try:
        data = json.loads(cells_path.read_text(encoding="utf-8"))
        cells = data.get("cells") or []
        if not isinstance(cells, list) or not cells:
            return None
        cell_km = float(data.get("cell_km") or _CELL_KM)
        return cells, cell_km, data if isinstance(data, dict) else {}
    except Exception:
        return None


def _write_overlay_from_cells(
    cells: list[dict[str, float]],
    cell_km: float,
    *,
    meta_extra: dict[str, Any] | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    cache_path = _cache_dir() / _FILENAME
    cells_path = _cache_dir() / _CELLS_FILENAME
    meta_path = _cache_dir() / _META
    now = time.time()
    out = render_vector_rain_overlay(cells, cell_km=cell_km)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(cache_path, format="PNG", optimize=True)
    payload = {
        "style": _STYLE_VERSION,
        "cell_km": cell_km,
        "marker_fill": _MARKER_FILL,
        "count": len(cells),
        "datetime": (meta_extra or {}).get("datetime"),
        "cells": cells,
    }
    if meta_extra:
        for k in ("datetime", "radar_site_id", "source_url"):
            if meta_extra.get(k) is not None:
                payload[k] = meta_extra.get(k)
    cells_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    dt = payload.get("datetime") or ""
    site = payload.get("radar_site_id") or ""
    url = source_url or payload.get("source_url") or "cached-cells"
    meta_path.write_text(
        (
            f"{now + _CACHE_TTL_SEC}\n"
            f"{_STYLE_VERSION}\n"
            f"{url}\n"
            f"{dt}\n"
            f"{site}\n"
            f"{datetime.now(timezone.utc).isoformat()}\n"
            f"cells={len(cells)}\n"
        ),
        encoding="utf-8",
    )
    version = int(cache_path.stat().st_mtime)
    return {
        "success": True,
        "url": f"/static/weather_cache/{_FILENAME}?v={version}",
        "cells_url": f"/static/weather_cache/{_CELLS_FILENAME}?v={version}",
        "cell_count": len(cells),
        "source": "trou-aux-cerfs",
        "source_url": url,
        "viewer": _VIEWER_BASE,
        "datetime": dt or None,
        "radar_site_id": site or None,
        "cached": True,
        "style": _STYLE_VERSION,
    }


def ensure_radar_overlay(force: bool = False) -> dict[str, Any]:
    cache_path = _cache_dir() / _FILENAME
    cells_path = _cache_dir() / _CELLS_FILENAME
    meta_path = _cache_dir() / _META
    now = time.time()

    # Prefer frozen / cached rain cells — re-render only when style changes
    cached = _load_cached_cells()
    if cached is not None and (_FREEZE_RAIN_CACHE or not force):
        cells, cell_km, data = cached
        style_ok = False
        expires_ok = True
        if meta_path.is_file() and cache_path.is_file():
            try:
                lines = meta_path.read_text(encoding="utf-8").splitlines()
                expires_at = float(lines[0])
                style_ok = any(line.strip() == _STYLE_VERSION for line in lines[1:6])
                expires_ok = now < expires_at
            except Exception:
                style_ok = False
        if style_ok and expires_ok and cache_path.is_file() and not force:
            version = int(cache_path.stat().st_mtime)
            return {
                "success": True,
                "url": f"/static/weather_cache/{_FILENAME}?v={version}",
                "cells_url": f"/static/weather_cache/{_CELLS_FILENAME}?v={version}",
                "cell_count": len(cells),
                "source": "trou-aux-cerfs",
                "viewer": _VIEWER_BASE,
                "datetime": data.get("datetime"),
                "cached": True,
                "style": _STYLE_VERSION,
            }
        # Style change or soft refresh: redraw from cells, no MMS hit
        result = _write_overlay_from_cells(
            cells,
            cell_km,
            meta_extra={
                "datetime": data.get("datetime"),
                "radar_site_id": data.get("radar_site_id"),
                "source_url": data.get("source_url"),
            },
        )
        result["cached"] = True
        result["from_cells"] = True
        return result

    if not force and cache_path.is_file() and meta_path.is_file():
        try:
            lines = meta_path.read_text(encoding="utf-8").splitlines()
            expires_at = float(lines[0])
            style_ok = any(line.strip() == _STYLE_VERSION for line in lines[1:6])
            if now < expires_at and style_ok:
                version = int(cache_path.stat().st_mtime)
                return {
                    "success": True,
                    "url": f"/static/weather_cache/{_FILENAME}?v={version}",
                    "cells_url": f"/static/weather_cache/{_CELLS_FILENAME}?v={version}",
                    "source": "trou-aux-cerfs",
                    "viewer": _VIEWER_BASE,
                    "cached": True,
                    "style": _STYLE_VERSION,
                }
        except Exception:
            pass

    last_err = "Radar catalog unavailable"
    try:
        cat_resp = requests.get(_JSON_URL, headers=_HEADERS, timeout=15, allow_redirects=True)
        cat_resp.raise_for_status()
        catalog = cat_resp.json()
        frame = _pick_latest_frame(catalog if isinstance(catalog, dict) else {})
        if not frame:
            raise RuntimeError("No Trou-aux-Cerfs frames in radar-images.json")
        img_url = _absolute_image_url(str(frame["url"]))
        img_resp = requests.get(img_url, headers=_HEADERS, timeout=25, allow_redirects=True)
        img_resp.raise_for_status()
        ctype = (img_resp.headers.get("Content-Type") or "").lower()
        if "image" not in ctype and not img_url.lower().endswith((".png", ".jpg", ".gif")):
            raise RuntimeError(f"{img_url} → not an image ({ctype})")
        im = Image.open(io.BytesIO(img_resp.content))
        cells, cell_km = extract_rain_cells(im)
        result = _write_overlay_from_cells(
            cells,
            cell_km,
            meta_extra={
                "datetime": frame.get("datetime"),
                "radar_site_id": frame.get("radarSiteId"),
                "source_url": img_url,
            },
            source_url=img_url,
        )
        result["cached"] = False
        return result
    except Exception as exc:
        last_err = str(exc)

    if cached is not None:
        cells, cell_km, data = cached
        result = _write_overlay_from_cells(
            cells,
            cell_km,
            meta_extra={
                "datetime": data.get("datetime"),
                "radar_site_id": data.get("radar_site_id"),
                "source_url": data.get("source_url"),
            },
        )
        result["stale"] = True
        result["error"] = last_err
        return result

    if cache_path.is_file():
        version = int(cache_path.stat().st_mtime)
        return {
            "success": True,
            "url": f"/static/weather_cache/{_FILENAME}?v={version}",
            "cells_url": f"/static/weather_cache/{_CELLS_FILENAME}?v={version}" if cells_path.is_file() else None,
            "source": "trou-aux-cerfs",
            "viewer": _VIEWER_BASE,
            "cached": True,
            "stale": True,
            "error": last_err,
            "style": _STYLE_VERSION,
        }
    return {
        "success": False,
        "url": None,
        "error": last_err or "Trou-aux-Cerfs radar unavailable",
        "viewer": _VIEWER_BASE,
    }
