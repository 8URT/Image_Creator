"""Mauritius rainfall basemap — navy sea + land silhouette + topo contours."""

from __future__ import annotations

import io
import json
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import matplotlib
import numpy as np
import requests
from PIL import Image, ImageDraw

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

_TARGET_W = 1000
_TARGET_H = 1250
_CANVAS_ASPECT = _TARGET_W / _TARGET_H

_CENTER_LON = 57.5083
_CENTER_LAT = -20.3167

_STYLE_VERSION = "mauritius-water-shapes-v14-norulers"
_PAD_FRAC = 0.28
# 1.10 = zoom in 10% (tighter lon/lat window, same canvas)
_VIEW_ZOOM = 1.10
_DEM_ZOOM = 11
# Contour lines every 100 m; finer fill bands so the centre isn't a flat blob
_CONTOUR_INTERVAL_M = 100
_CONTOUR_MAJOR_M = 200
_SHADE_INTERVAL_M = 50

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "image/png,application/json,*/*;q=0.8",
}

# Transparent sea (tint control paints sea behind the land silhouette)
_OCEAN = (0, 0, 0, 0)
_LAND = (245, 248, 235)
_ISLET_FILL = (235, 240, 220)
# Green ramp stops (light lowland → soft highland), RGBA 0–255 / alpha 0–1
_GREEN_STOPS = (
    (210, 225, 185, 0.04),
    (175, 205, 145, 0.10),
    (145, 185, 115, 0.16),
    (120, 165, 95, 0.22),
    (95, 145, 80, 0.30),
    (75, 130, 70, 0.38),
    (60, 115, 62, 0.46),
    (48, 100, 55, 0.54),
)

# OSM water shapes (cached under static/assets) — no labels
_RESERVOIR_FILL = (70, 155, 215, 235)
_RESERVOIR_EDGE = (40, 110, 170, 200)
_RIVER_STROKE = (45, 125, 190, 220)
_CANAL_STROKE = (70, 145, 200, 180)
# Only tiny mouth snaps — long straight “ruler” extensions looked fake
_RIVER_EXTEND_MAX_KM = 0.75
_RIVER_SEA_OVERSHOOT_KM = 0.35
_RIVER_JOIN_KM = 0.18
_RIVER_MIN_POINTS = 4
_RIVER_MAX_STRAIGHTNESS = 0.985  # drop near-perfect straight stubs

# Fallback coastline if Nominatim is unavailable
_MAURITIUS_COAST = [
    (57.318, -20.015), (57.355, -19.992), (57.410, -19.975), (57.480, -19.968),
    (57.550, -19.968), (57.620, -19.978), (57.690, -20.010), (57.750, -20.055),
    (57.790, -20.110), (57.815, -20.175), (57.828, -20.245), (57.825, -20.320),
    (57.810, -20.390), (57.780, -20.450), (57.735, -20.495), (57.670, -20.525),
    (57.600, -20.535), (57.530, -20.532), (57.460, -20.518), (57.400, -20.485),
    (57.350, -20.430), (57.315, -20.365), (57.295, -20.300), (57.288, -20.235),
    (57.295, -20.170), (57.305, -20.110), (57.318, -20.015),
]

_ISLETS = [
    [(57.512, -19.942), (57.522, -19.938), (57.528, -19.945), (57.518, -19.950), (57.512, -19.942)],
]


def _island_bbox() -> tuple[float, float, float, float]:
    lons = [p[0] for p in _MAURITIUS_COAST]
    lats = [p[1] for p in _MAURITIUS_COAST]
    return min(lons), max(lons), max(lats), min(lats)


def _compute_focused_bounds() -> tuple[float, float, float, float, float]:
    lon_w0, lon_e0, lat_n0, lat_s0 = _island_bbox()
    lon_pad = (lon_e0 - lon_w0) * _PAD_FRAC
    lat_pad = (lat_n0 - lat_s0) * _PAD_FRAC
    lon_w = lon_w0 - lon_pad
    lon_e = lon_e0 + lon_pad
    lat_n = lat_n0 + lat_pad
    lat_s = lat_s0 - lat_pad

    width_deg = lon_e - lon_w
    height_deg = lat_n - lat_s
    target_aspect = _CANVAS_ASPECT
    current_aspect = width_deg / max(height_deg, 1e-9)
    if current_aspect < target_aspect:
        new_w = height_deg * target_aspect
        mid = (lon_w + lon_e) / 2
        lon_w, lon_e = mid - new_w / 2, mid + new_w / 2
    else:
        new_h = width_deg / target_aspect
        mid = (lat_n + lat_s) / 2
        lat_n, lat_s = mid + new_h / 2, mid - new_h / 2

    # Zoom in around the frame centre
    zoom = max(1.0, float(_VIEW_ZOOM))
    if zoom != 1.0:
        lon_mid = (lon_w + lon_e) / 2
        lat_mid = (lat_n + lat_s) / 2
        half_w = (lon_e - lon_w) / (2.0 * zoom)
        half_h = (lat_n - lat_s) / (2.0 * zoom)
        lon_w, lon_e = lon_mid - half_w, lon_mid + half_w
        lat_n, lat_s = lat_mid + half_h, lat_mid - half_h

    span_km = abs(lat_n - lat_s) * 110.574
    return lon_w, lon_e, lat_n, lat_s, span_km


_LON_W, _LON_E, _LAT_N, _LAT_S, _SPAN_KM = _compute_focused_bounds()


def target_size() -> tuple[int, int]:
    return _TARGET_W, _TARGET_H


def focused_bounds() -> tuple[float, float, float, float]:
    return _LON_W, _LON_E, _LAT_N, _LAT_S


def radar_center() -> tuple[float, float]:
    return _CENTER_LON, _CENTER_LAT


def lonlat_to_xy(
    lon: float,
    lat: float,
    width: int,
    height: int,
    bounds: tuple[float, float, float, float] | None = None,
) -> tuple[float, float]:
    lon_w, lon_e, lat_n, lat_s = bounds or focused_bounds()
    x = (lon - lon_w) / (lon_e - lon_w) * width
    y = (lat_n - lat) / (lat_n - lat_s) * height
    return x, y


def _assets_dir() -> Path:
    return Path(__file__).resolve().parent / "static" / "assets"


def basemap_path() -> Path:
    return _assets_dir() / "mauritius_rainfall_basemap.png"


def _ring_from_coords(ring_coords) -> list[tuple[float, float]]:
    pts = [(float(lon), float(lat)) for lon, lat in ring_coords]
    # Simplify ultra-dense OSM rings for crisp drawing
    if len(pts) > 1800:
        step = max(1, len(pts) // 1400)
        pts = pts[::step]
        if pts[0] != pts[-1]:
            pts.append(pts[0])
    return pts


def _polygons_from_geojson(data: dict) -> list[list[tuple[float, float]]]:
    feats = (data or {}).get("features") or []
    if not feats:
        return []
    geom = feats[0].get("geometry") or {}
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    rings: list[list[tuple[float, float]]] = []
    if gtype == "Polygon" and coords:
        rings.append(_ring_from_coords(coords[0]))
    elif gtype == "MultiPolygon":
        for poly in coords:
            if not poly or not poly[0]:
                continue
            ring = _ring_from_coords(poly[0])
            lons = [p[0] for p in ring]
            lats = [p[1] for p in ring]
            if min(lons) > 57.2 and max(lons) < 58.0 and min(lats) > -20.7 and max(lats) < -19.8:
                rings.append(ring)
    return rings


def _island_geojson_path() -> Path:
    return _assets_dir() / "mauritius_island.geojson"


def _nominatim_land_polygons() -> list[list[tuple[float, float]]]:
    """Detailed main-island outline from local cache (Nominatim fallback)."""
    path = _island_geojson_path()
    if path.is_file():
        try:
            rings = _polygons_from_geojson(json.loads(path.read_text(encoding="utf-8")))
            if rings:
                return rings
        except Exception:
            pass
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": "Ile Maurice",
                "countrycodes": "mu",
                "format": "geojson",
                "polygon_geojson": 1,
                "limit": 1,
            },
            headers=_HEADERS,
            timeout=40,
        )
        resp.raise_for_status()
        data = resp.json()
        rings = _polygons_from_geojson(data)
        if rings:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(data), encoding="utf-8")
            except Exception:
                pass
        return rings
    except Exception:
        return []


def _lonlat_to_webmerc_px(lon: float, lat: float, zoom: int) -> tuple[float, float]:
    n = 2.0 ** zoom
    x = (lon + 180.0) / 360.0 * n * 256.0
    lat_c = min(max(lat, -85.05112878), 85.05112878)
    sin_lat = math.sin(math.radians(lat_c))
    y = (0.5 - math.log((1 + sin_lat) / (1 - sin_lat)) / (4 * math.pi)) * n * 256.0
    return x, y


def _fetch_terrarium_tile(z: int, x: int, y: int) -> Image.Image | None:
    url = f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=20)
        if resp.status_code != 200 or len(resp.content) < 400:
            return None
        return Image.open(io.BytesIO(resp.content)).convert("RGB")
    except Exception:
        return None


def _terrarium_to_elev(tile: Image.Image) -> np.ndarray:
    arr = np.asarray(tile, dtype=np.float32)
    return arr[..., 0] * 256.0 + arr[..., 1] + arr[..., 2] / 256.0 - 32768.0


def _fetch_elevation_grid(width: int, height: int) -> np.ndarray | None:
    """Stitch Terrarium DEM over focused_bounds, resampled to canvas size."""
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    zoom = _DEM_ZOOM
    x0, y0 = _lonlat_to_webmerc_px(lon_w, lat_n, zoom)
    x1, y1 = _lonlat_to_webmerc_px(lon_e, lat_s, zoom)
    if x1 <= x0 or y1 <= y0:
        return None

    tile_x0 = int(math.floor(x0 / 256.0))
    tile_y0 = int(math.floor(y0 / 256.0))
    tile_x1 = int(math.floor((x1 - 1) / 256.0))
    tile_y1 = int(math.floor((y1 - 1) / 256.0))
    cols = tile_x1 - tile_x0 + 1
    rows = tile_y1 - tile_y0 + 1
    if cols <= 0 or rows <= 0 or cols * rows > 64:
        return None

    mosaic = np.zeros((rows * 256, cols * 256), dtype=np.float32)
    got = 0
    jobs = [
        (tx, ty)
        for ty in range(tile_y0, tile_y1 + 1)
        for tx in range(tile_x0, tile_x1 + 1)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_fetch_terrarium_tile, zoom, tx, ty): (tx, ty) for tx, ty in jobs}
        for fut in as_completed(futures):
            tx, ty = futures[fut]
            tile = fut.result()
            if tile is None:
                continue
            elev = _terrarium_to_elev(tile)
            mosaic[
                (ty - tile_y0) * 256 : (ty - tile_y0 + 1) * 256,
                (tx - tile_x0) * 256 : (tx - tile_x0 + 1) * 256,
            ] = elev
            got += 1
    if got < max(1, (cols * rows) // 3):
        return None

    left = int(round(x0 - tile_x0 * 256))
    top = int(round(y0 - tile_y0 * 256))
    right = int(round(x1 - tile_x0 * 256))
    bottom = int(round(y1 - tile_y0 * 256))
    left = max(0, min(left, mosaic.shape[1] - 2))
    top = max(0, min(top, mosaic.shape[0] - 2))
    right = max(left + 2, min(right, mosaic.shape[1]))
    bottom = max(top + 2, min(bottom, mosaic.shape[0]))
    cropped = mosaic[top:bottom, left:right]
    # Resize elev grid to canvas with PIL
    elev_im = Image.fromarray(cropped, mode="F")
    elev_im = elev_im.resize((width, height), Image.Resampling.BILINEAR)
    return np.asarray(elev_im, dtype=np.float32)


def _interp_green_ramp(n: int) -> list[tuple[float, float, float, float]]:
    """Build n RGBA colors (0–1) along _GREEN_STOPS."""
    stops = np.asarray(_GREEN_STOPS, dtype=np.float64)
    if n <= 1:
        c = stops[-1]
        return [(c[0] / 255.0, c[1] / 255.0, c[2] / 255.0, float(c[3]))]
    xs = np.linspace(0.0, 1.0, len(stops))
    ts = np.linspace(0.0, 1.0, n)
    out: list[tuple[float, float, float, float]] = []
    for t in ts:
        rgb = [float(np.interp(t, xs, stops[:, i])) for i in range(3)]
        a = float(np.interp(t, xs, stops[:, 3]))
        out.append((rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0, a))
    return out


def _draw_synoptic_elev_shading(
    im: Image.Image,
    land_mask: Image.Image,
    elev: np.ndarray,
) -> None:
    """Elevation as green hard bands (fine steps) + 100 m contour lines."""
    from matplotlib.colors import BoundaryNorm, ListedColormap

    h, w = elev.shape
    land = np.asarray(land_mask.convert("L")) > 128
    z = elev.astype(np.float32).copy()
    z[~land] = np.nan
    finite = z[np.isfinite(z)]
    if finite.size < 50:
        return

    # Wide window so central highlands keep steps (not one flat top band)
    z_lo = max(0.0, float(np.nanpercentile(finite, 2)))
    z_hi = float(np.nanpercentile(finite, 99.5))
    if z_hi <= z_lo + _SHADE_INTERVAL_M:
        z_hi = z_lo + _SHADE_INTERVAL_M * 4

    edge0 = math.floor(z_lo / _SHADE_INTERVAL_M) * _SHADE_INTERVAL_M
    edge1 = math.ceil(z_hi / _SHADE_INTERVAL_M) * _SHADE_INTERVAL_M
    band_edges = list(np.arange(edge0, edge1 + 0.1, _SHADE_INTERVAL_M))
    if len(band_edges) < 3:
        band_edges = list(np.linspace(z_lo, z_hi, 6))
    n_bands = len(band_edges) - 1
    band_colors = _interp_green_ramp(n_bands)
    band_cmap = ListedColormap(band_colors)
    band_norm = BoundaryNorm(band_edges, band_cmap.N, clip=True)

    line_start = math.ceil(max(0.0, z_lo) / _CONTOUR_INTERVAL_M) * _CONTOUR_INTERVAL_M
    line_levels = list(np.arange(line_start, z_hi + 0.1, _CONTOUR_INTERVAL_M))

    # Plot in pixel coords so overlay lines up 1:1 (NEAREST keeps hard edges)
    xs = np.arange(w)
    ys = np.arange(h)
    fig = plt.figure(figsize=(w / 100.0, h / 100.0), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, w - 1)
    ax.set_ylim(h - 1, 0)  # image y down
    ax.axis("off")
    fig.patch.set_alpha(0.0)
    ax.patch.set_alpha(0.0)

    z_plot = np.where(land, np.clip(z, band_edges[0], band_edges[-1]), np.nan)
    try:
        ax.contourf(
            xs,
            ys,
            z_plot,
            levels=band_edges,
            cmap=band_cmap,
            norm=band_norm,
            antialiased=False,
            zorder=1,
        )
        if line_levels:
            ax.contour(
                xs,
                ys,
                z_plot,
                levels=line_levels,
                colors="#eef6e6",
                linewidths=1.25,
                alpha=0.88,
                zorder=2,
            )
    except Exception:
        plt.close(fig)
        return

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100, transparent=True, pad_inches=0)
    plt.close(fig)
    buf.seek(0)
    overlay = Image.open(buf).convert("RGBA").resize((w, h), Image.Resampling.NEAREST)

    # Clip overlay strictly to land silhouette
    oarr = np.asarray(overlay).copy()
    oarr[~land, 3] = 0
    im.alpha_composite(Image.fromarray(oarr, mode="RGBA"))


def _load_geojson_features(filename: str) -> list[dict]:
    path = _assets_dir() / filename
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        feats = data.get("features") or []
        return [f for f in feats if isinstance(f, dict)]
    except Exception:
        return []


def _coords_to_xy(
    coords,
    width: int,
    height: int,
    bounds: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for pair in coords or []:
        if not pair or len(pair) < 2:
            continue
        lon, lat = float(pair[0]), float(pair[1])
        pts.append(lonlat_to_xy(lon, lat, width, height, bounds))
    return pts


def _haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _coast_sample_points(rings: list[list[tuple[float, float]]]) -> list[tuple[float, float]]:
    """Densify coastline rings for nearest-mouth snapping."""
    out: list[tuple[float, float]] = []
    for ring in rings:
        if len(ring) < 2:
            continue
        for i in range(len(ring) - 1):
            lon0, lat0 = ring[i]
            lon1, lat1 = ring[i + 1]
            out.append((lon0, lat0))
            seg_km = _haversine_km(lon0, lat0, lon1, lat1)
            steps = max(1, int(math.ceil(seg_km / 0.35)))
            for s in range(1, steps):
                t = s / steps
                out.append((lon0 + (lon1 - lon0) * t, lat0 + (lat1 - lat0) * t))
        out.append(ring[-1])
    return out


def _nearest_coast(
    lon: float,
    lat: float,
    coast: list[tuple[float, float]],
) -> tuple[tuple[float, float], float]:
    best = coast[0]
    best_d = 1e9
    for clon, clat in coast:
        d = _haversine_km(lon, lat, clon, clat)
        if d < best_d:
            best_d = d
            best = (clon, clat)
    return best, best_d


def _line_path_km(line: list[list[float]]) -> float:
    total = 0.0
    for i in range(len(line) - 1):
        total += _haversine_km(line[i][0], line[i][1], line[i + 1][0], line[i + 1][1])
    return total


def _line_straightness(line: list[list[float]]) -> float:
    if len(line) < 2:
        return 0.0
    chord = _haversine_km(line[0][0], line[0][1], line[-1][0], line[-1][1])
    path = _line_path_km(line)
    return chord / path if path > 1e-6 else 0.0


def _extend_river_to_sea(
    coords: list,
    coast: list[tuple[float, float]],
) -> list[list[float]]:
    """Tiny near-shore snap only — never draw long straight rulers to the coast."""
    if not coords or len(coords) < 2 or not coast:
        return [[float(p[0]), float(p[1])] for p in coords or []]

    line = [[float(p[0]), float(p[1])] for p in coords]
    start = line[0]
    end = line[-1]
    c0, d0 = _nearest_coast(start[0], start[1], coast)
    c1, d1 = _nearest_coast(end[0], end[1], coast)
    if d0 <= d1:
        mouth_idx = 0
        coast_pt, dist = c0, d0
        inward = line[min(1, len(line) - 1)]
        tip = start
    else:
        mouth_idx = -1
        coast_pt, dist = c1, d1
        inward = line[max(0, len(line) - 2)]
        tip = end

    # Only finish mouths that already almost reach the shore
    if dist > _RIVER_EXTEND_MAX_KM:
        return line

    vx, vy = coast_pt[0] - inward[0], coast_pt[1] - inward[1]
    sx, sy = tip[0] - inward[0], tip[1] - inward[1]
    denom = (math.hypot(vx, vy) * math.hypot(sx, sy)) or 1.0
    align = (vx * sx + vy * sy) / denom
    if align < 0.15:
        return line

    clon, clat = coast_pt
    norm = math.hypot(vx, vy) or 1.0
    deg = _RIVER_SEA_OVERSHOOT_KM / 110.574
    sea_pt = [clon + (vx / norm) * deg, clat + (vy / norm) * deg]
    if mouth_idx == 0:
        return [sea_pt, [clon, clat]] + line
    return line + [[clon, clat], sea_pt]


def _collect_river_lines() -> list[tuple[list[list[float]], str]]:
    """Load river/canal linestrings and greedily join near-touching segments."""
    raw: list[tuple[list[list[float]], str]] = []
    for feat in _load_geojson_features("mauritius_rivers.geojson"):
        geom = feat.get("geometry") or {}
        props = feat.get("properties") or {}
        ww = str(props.get("waterway") or "river")
        # Skip drainage ditches — they often render as long straight rulers
        if ww in ("ditch", "drain"):
            continue
        gtype = geom.get("type")
        parts = []
        if gtype == "LineString":
            parts = [geom.get("coordinates") or []]
        elif gtype == "MultiLineString":
            parts = geom.get("coordinates") or []
        for part in parts:
            if not part or len(part) < _RIVER_MIN_POINTS:
                continue
            line = [[float(p[0]), float(p[1])] for p in part]
            path_km = _line_path_km(line)
            straight = _line_straightness(line)
            # Drop tiny or ruler-like stubs
            if path_km < 0.35:
                continue
            if straight >= _RIVER_MAX_STRAIGHTNESS and path_km > 1.0:
                continue
            if straight >= 0.995 and len(line) <= 6:
                continue
            raw.append((line, ww))

    # Greedy join: stitch segments whose ends fall within _RIVER_JOIN_KM
    used = [False] * len(raw)
    joined: list[tuple[list[list[float]], str]] = []
    for i, (line_i, ww_i) in enumerate(raw):
        if used[i]:
            continue
        used[i] = True
        acc = list(line_i)
        ww = ww_i
        changed = True
        while changed:
            changed = False
            for j, (line_j, ww_j) in enumerate(raw):
                if used[j]:
                    continue
                a0, a1 = acc[0], acc[-1]
                b0, b1 = line_j[0], line_j[-1]
                d_a1_b0 = _haversine_km(a1[0], a1[1], b0[0], b0[1])
                d_a1_b1 = _haversine_km(a1[0], a1[1], b1[0], b1[1])
                d_a0_b1 = _haversine_km(a0[0], a0[1], b1[0], b1[1])
                d_a0_b0 = _haversine_km(a0[0], a0[1], b0[0], b0[1])
                thr = _RIVER_JOIN_KM
                if d_a1_b0 <= thr:
                    acc = acc + line_j[1:]
                elif d_a1_b1 <= thr:
                    acc = acc + list(reversed(line_j[:-1]))
                elif d_a0_b1 <= thr:
                    acc = line_j[:-1] + acc
                elif d_a0_b0 <= thr:
                    acc = list(reversed(line_j[1:])) + acc
                else:
                    continue
                used[j] = True
                if ww_j == "river":
                    ww = "river"
                changed = True
        joined.append((acc, ww))
    return joined


def _draw_water_shapes(
    im: Image.Image,
    width: int,
    height: int,
    bounds: tuple[float, float, float, float],
    land_rings: list[list[tuple[float, float]]] | None = None,
) -> None:
    """Draw real OSM reservoir polygons + fine river lines reaching the sea."""
    coast = _coast_sample_points(land_rings or [_MAURITIUS_COAST])

    # Draw rivers on a 2× layer then downscale → visually finer than 1px strokes
    scale = 2
    rw, rh = width * scale, height * scale
    river_layer = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(river_layer)
    for line, ww in _collect_river_lines():
        coords = _extend_river_to_sea(line, coast)
        pts = _coords_to_xy(coords, rw, rh, bounds)
        if len(pts) < 2:
            continue
        stroke = _CANAL_STROKE if ww == "canal" else _RIVER_STROKE
        rdraw.line(pts, fill=stroke, width=1)
    river_layer = river_layer.resize((width, height), Image.Resampling.LANCZOS)
    im.alpha_composite(river_layer)

    draw = ImageDraw.Draw(im)
    for feat in _load_geojson_features("mauritius_reservoirs.geojson"):
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        exteriors: list = []
        if gtype == "Polygon":
            coords = geom.get("coordinates") or []
            if coords:
                exteriors.append(coords[0])
        elif gtype == "MultiPolygon":
            for poly in geom.get("coordinates") or []:
                if poly and poly[0]:
                    exteriors.append(poly[0])
        else:
            continue
        for ring in exteriors:
            pts = _coords_to_xy(ring, width, height, bounds)
            if len(pts) >= 3:
                draw.polygon(pts, fill=_RESERVOIR_FILL, outline=_RESERVOIR_EDGE)


def build_mauritius_basemap(width: int | None = None, height: int | None = None) -> Image.Image:
    """Cream Mauritius silhouette + topo shading + reservoirs/rivers."""
    tw, th = target_size()
    width = width or tw
    height = height or th
    bounds = focused_bounds()

    im = Image.new("RGBA", (width, height), _OCEAN)
    draw = ImageDraw.Draw(im)
    land_mask = Image.new("L", (width, height), 0)
    mask_draw = ImageDraw.Draw(land_mask)

    rings = _nominatim_land_polygons() or [_MAURITIUS_COAST]
    for ring in rings:
        pts = [lonlat_to_xy(lon, lat, width, height, bounds) for lon, lat in ring]
        if len(pts) >= 3:
            draw.polygon(pts, fill=(*_LAND, 255))
            mask_draw.polygon(pts, fill=255)

    for ring in _ISLETS:
        pts = [lonlat_to_xy(lon, lat, width, height, bounds) for lon, lat in ring]
        if len(pts) >= 3:
            draw.polygon(pts, fill=(*_ISLET_FILL, 255))
            mask_draw.polygon(pts, fill=255)

    try:
        elev = _fetch_elevation_grid(width, height)
        if elev is not None:
            _draw_synoptic_elev_shading(im, land_mask, elev)
    except Exception:
        pass

    try:
        _draw_water_shapes(im, width, height, bounds, land_rings=rings)
    except Exception:
        pass

    return im


def ensure_mauritius_basemap(force: bool = False) -> dict[str, Any]:
    tw, th = target_size()
    path = basemap_path()
    meta_path = path.with_suffix(".meta")
    if not force and path.is_file() and meta_path.is_file():
        try:
            meta = meta_path.read_text(encoding="utf-8").strip().splitlines()
            if meta and meta[0] == _STYLE_VERSION:
                with Image.open(path) as existing:
                    if existing.size == (tw, th):
                        version = int(path.stat().st_mtime)
                        return {
                            "success": True,
                            "url": f"/static/assets/mauritius_rainfall_basemap.png?v={version}",
                            "bounds": {
                                "lon_w": _LON_W,
                                "lon_e": _LON_E,
                                "lat_n": _LAT_N,
                                "lat_s": _LAT_S,
                                "center_lon": (_LON_W + _LON_E) / 2,
                                "center_lat": (_LAT_N + _LAT_S) / 2,
                                "span_km": _SPAN_KM,
                            },
                            "style": _STYLE_VERSION,
                            "cached": True,
                        }
        except Exception:
            pass

    basemap = build_mauritius_basemap(tw, th)
    path.parent.mkdir(parents=True, exist_ok=True)
    basemap.save(path, format="PNG", optimize=True)
    meta_path.write_text(f"{_STYLE_VERSION}\n", encoding="utf-8")
    version = int(path.stat().st_mtime)
    return {
        "success": True,
        "url": f"/static/assets/mauritius_rainfall_basemap.png?v={version}",
        "bounds": {
            "lon_w": _LON_W,
            "lon_e": _LON_E,
            "lat_n": _LAT_N,
            "lat_s": _LAT_S,
            "center_lon": (_LON_W + _LON_E) / 2,
            "center_lat": (_LAT_N + _LAT_S) / 2,
            "span_km": _SPAN_KM,
        },
        "style": _STYLE_VERSION,
        "cached": False,
    }
