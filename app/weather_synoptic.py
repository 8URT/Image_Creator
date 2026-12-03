"""SWIO synoptic: permanent basemap + daily isobars from free SYNOP/METAR obs."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont
from scipy.interpolate import RBFInterpolator

# Full-canvas 1000×1250 with true equirectangular aspect (no stretch).
# Frame is chosen so Mauritius stays at the same screen anchor (~x 375).
_TARGET_W = 1000
_TARGET_H = 1250
_CANVAS_ASPECT = _TARGET_W / _TARGET_H  # 0.8 = lon_span / lat_span

_MU_LON = 57.55
_MU_LAT = -20.25
_MU_X_FRAC = 0.375  # previous horizontal position on the Post
_MU_Y_FRAC = 0.58

_LON_SPAN = 110.0
_LAT_SPAN = _LON_SPAN / _CANVAS_ASPECT  # 137.5°
_LON_W = _MU_LON - _MU_X_FRAC * _LON_SPAN
_LON_E = _LON_W + _LON_SPAN
_LAT_N = _MU_LAT + _MU_Y_FRAC * _LAT_SPAN
_LAT_S = _LAT_N - _LAT_SPAN

_LAND_GEOJSON_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/"
    "master/geojson/ne_110m_land.geojson"
)

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ImageCreatorWeather/1.0)"}
_SYNOPTIC_STYLE_VERSION = "obs-isobars-fullcanvas-v10"

# Single place label (fixed geographic position)
_MAURITIUS_LABEL = ("Maurice", _MU_LON, _MU_LAT, 22, 10, 8)


def target_size() -> tuple[int, int]:
    """Full social canvas size (1000×1250), aspect-matched to lon/lat spans."""
    return _TARGET_W, _TARGET_H

# Ogimet WMO blocks (SYNOP)
_OGIMET_WMO: list[str] = [
    # Mascarenes / Seychelles
    "61990", "61988", "61980", "61976", "63971", "63980",
    # Madagascar
    "67009", "67012", "67025", "67027", "67083", "67095", "67143", "67157", "67197",
    # East Africa
    "63740", "63741", "63985", "63894", "63971",
    "67774", "67964", "68110",
    # Arabian Sea / India / Sri Lanka
    "43003", "43014", "43192", "43279", "43346", "43466",
    # SE Asia / Indonesia rim
    "48615", "48647", "96035", "96935",
    # Australia NW
    "94294", "94312", "94332",
    # South Africa / Mozambique Channel west
    "68816", "68842", "67297",
]

# IEM ASOS / METAR ICAO (archived METARs)
_IEM_ICAO: list[str] = [
    "FIMP", "FIMR", "FMEE", "FMMI", "FMNM", "FMSD", "FMML", "FMMT", "FMCZ",
    "FSSD", "FJDG",
    "HKJK", "HTDA", "FMMI",
    "VOMM", "VABB", "VOBL", "VCBI",
    "WSSS", "WIII", "WRRR",
    "YPPH", "YPDN",
    "FAOR", "FALE",
]

def focused_bounds() -> tuple[float, float, float, float]:
    return _LON_W, _LON_E, _LAT_N, _LAT_S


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


def _cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def basemap_path() -> Path:
    return _assets_dir() / "weather_synoptic_basemap.png"


def _land_geojson_cache_path() -> Path:
    return _cache_dir() / "ne_110m_land.geojson"


def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def _draw_mauritius_label(draw: ImageDraw.ImageDraw, width: int, height: int) -> None:
    name, lon, lat, size, dx, dy = _MAURITIUS_LABEL
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    if lon < lon_w or lon > lon_e or lat > lat_n or lat < lat_s:
        return
    x, y = lonlat_to_xy(lon, lat, width, height)
    r = 3
    # Match Weather Maker day-temp yellow
    draw.ellipse((x - r, y - r, x + r, y + r), fill=(245, 197, 24, 255))
    draw.text((x + dx, y + dy), name, font=_load_font(size), fill=(255, 255, 255, 255))


def _ensure_land_geojson() -> dict[str, Any]:
    cache = _land_geojson_cache_path()
    if cache.is_file() and cache.stat().st_size > 1000:
        return json.loads(cache.read_text(encoding="utf-8"))
    resp = requests.get(_LAND_GEOJSON_URL, timeout=60, headers=_HEADERS)
    resp.raise_for_status()
    cache.write_bytes(resp.content)
    return resp.json()


def _iter_polygons(geom: dict[str, Any]):
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if gtype == "Polygon":
        yield coords
    elif gtype == "MultiPolygon":
        for poly in coords or []:
            yield poly


def _ring_to_pixels(ring: list, width: int, height: int, bounds: tuple[float, float, float, float]):
    return [lonlat_to_xy(float(p[0]), float(p[1]), width, height, bounds) for p in ring if p and len(p) >= 2]


def _polygon_bbox_overlaps(poly: list, bounds: tuple[float, float, float, float]) -> bool:
    lon_w, lon_e, lat_n, lat_s = bounds
    xs, ys = [], []
    for ring in poly:
        for pair in ring:
            if pair and len(pair) >= 2:
                xs.append(float(pair[0]))
                ys.append(float(pair[1]))
    if not xs:
        return False
    return not (max(xs) < lon_w or min(xs) > lon_e or max(ys) < lat_s or min(ys) > lat_n)


def build_synoptic_basemap(width: int | None = None, height: int | None = None) -> Image.Image:
    tw, th = target_size()
    if width is None:
        width = tw
    if height is None:
        height = th
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    bounds = focused_bounds()
    im = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)
    try:
        geo = _ensure_land_geojson()
    except Exception:
        geo = {"features": []}
    for feature in geo.get("features") or []:
        geom = feature.get("geometry") or {}
        for poly in _iter_polygons(geom):
            if not poly or not _polygon_bbox_overlaps(poly, bounds):
                continue
            exterior = _ring_to_pixels(poly[0], width, height, bounds)
            if len(exterior) < 3:
                continue
            draw.polygon(exterior, fill=(255, 255, 255, 48), outline=(255, 255, 255, 200))
            for hole in poly[1:]:
                hole_pts = _ring_to_pixels(hole, width, height, bounds)
                if len(hole_pts) >= 3:
                    draw.polygon(hole_pts, fill=(0, 0, 0, 0))
    return im


def ensure_synoptic_basemap(width: int, height: int, force: bool = False) -> Image.Image:
    path = basemap_path()
    if not force and path.is_file():
        with Image.open(path) as existing:
            if existing.size == (width, height):
                return existing.convert("RGBA")
    basemap = build_synoptic_basemap(width=width, height=height)
    path.parent.mkdir(parents=True, exist_ok=True)
    basemap.save(path, format="PNG", optimize=True)
    return basemap


# --- Observations -----------------------------------------------------------

def _parse_synop_mslp(aaxx: str) -> float | None:
    """Extract MSLP hPa from AAXX SYNOP (4PPPP group)."""
    tokens = re.findall(r"\b4\d{4}\b", aaxx)
    if not tokens:
        return None
    # Prefer last 4-group in section 1 (before 333/555)
    cut = aaxx
    for marker in (" 333", " 555"):
        idx = cut.find(marker)
        if idx > 0:
            cut = cut[:idx]
    tokens = re.findall(r"\b4\d{4}\b", cut) or tokens
    pppp = int(tokens[-1][1:])
    if pppp < 5000:
        return 1000.0 + pppp / 10.0
    return pppp / 10.0


def _alti_inhg_to_hpa(alti: float) -> float:
    return float(alti) * 33.8639


def _fetch_one_ogimet_synop(
    wmo: str,
    begin_s: str,
    end_s: str,
    wmo_coords: dict[str, tuple[float, float]],
) -> dict[str, Any] | None:
    try:
        resp = requests.get(
            "https://www.ogimet.com/cgi-bin/getsynop",
            params={"block": wmo, "begin": begin_s, "end": end_s},
            timeout=20,
            headers=_HEADERS,
        )
        resp.raise_for_status()
    except Exception:
        return None
    latest = None
    for line in resp.text.strip().splitlines():
        parts = line.split(",", 6)
        if len(parts) < 7 or parts[0].strip() != wmo:
            continue
        try:
            dt = datetime(
                int(parts[1]), int(parts[2]), int(parts[3]),
                int(parts[4]), int(parts[5]), tzinfo=timezone.utc,
            )
        except Exception:
            continue
        mslp = _parse_synop_mslp(parts[6])
        if mslp is None or mslp < 950 or mslp > 1055:
            continue
        if latest is None or dt > latest["time"]:
            lon, lat = wmo_coords.get(wmo, (None, None))
            latest = {
                "id": wmo,
                "source": "ogimet",
                "time": dt,
                "lon": lon,
                "lat": lat,
                "mslp": mslp,
            }
    if latest and latest["lon"] is not None:
        return latest
    return None


def fetch_ogimet_synop_pressures(hours: int = 8) -> list[dict[str, Any]]:
    """Latest SYNOP MSLP from Ogimet for regional WMO stations."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    end = datetime.now(timezone.utc)
    begin = end - timedelta(hours=hours)
    begin_s = begin.strftime("%Y%m%d%H%M")
    end_s = end.strftime("%Y%m%d%H%M")
    wmo_coords = {
        "61990": (57.68, -20.43),
        "61988": (56.83, -16.45),
        "61980": (55.53, -20.89),
        "61976": (55.48, -20.89),
        "67009": (49.29, -12.35),
        "67012": (48.4, -13.6),
        "67019": (48.2, -14.6),
        "67025": (49.8, -17.1),
        "67027": (49.4, -18.1),
        "67037": (48.5, -18.8),
        "67045": (47.0, -16.8),
        "67067": (44.3, -20.3),
        "67073": (44.5, -23.4),
        "67083": (47.48, -18.80),
        "67095": (46.96, -25.04),
        "67113": (47.0, -21.5),
        "67137": (48.0, -21.0),
        "67143": (48.3, -22.8),
        "67157": (47.6, -22.4),
        "67197": (44.5, -25.0),
        "63971": (55.5, -4.7),
        "63980": (55.5, -4.7),
    }
    out: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(_fetch_one_ogimet_synop, wmo, begin_s, end_s, wmo_coords)
            for wmo in _OGIMET_WMO
        ]
        for fut in as_completed(futures):
            row = fut.result()
            if row:
                out.append(row)
    return out


def fetch_iem_metar_pressures(hours: int = 8) -> list[dict[str, Any]]:
    """Latest METAR MSLP/altimeter from Iowa Environmental Mesonet."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    station_q = "&".join(f"station={s}" for s in _IEM_ICAO)
    q = (
        f"{station_q}&data=mslp&data=alti"
        f"&year1={start.year}&month1={start.month}&day1={start.day}&hour1={start.hour}"
        f"&year2={end.year}&month2={end.month}&day2={end.day}&hour2={end.hour}"
        f"&tz=UTC&format=onlycomma&latlon=yes&elev=no&missing=null&trace=null"
        f"&direct=no&report_type=3"
    )
    try:
        resp = requests.get(
            "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?" + q,
            timeout=60,
            headers=_HEADERS,
        )
        resp.raise_for_status()
    except Exception:
        return []

    latest_by_station: dict[str, dict[str, Any]] = {}
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        station = (row.get("station") or "").strip()
        if not station:
            continue
        try:
            lon = float(row["lon"])
            lat = float(row["lat"])
            valid = datetime.fromisoformat(row["valid"].replace(" ", "T")).replace(tzinfo=timezone.utc)
        except Exception:
            continue
        mslp = None
        raw_mslp = (row.get("mslp") or "").strip()
        raw_alti = (row.get("alti") or "").strip()
        if raw_mslp and raw_mslp.lower() != "null":
            try:
                mslp = float(raw_mslp)
                # IEM sometimes stores hPa already; values ~1000. If ~30, treat as inHg mistake
                if 20 < mslp < 40:
                    mslp = _alti_inhg_to_hpa(mslp)
            except Exception:
                mslp = None
        if mslp is None and raw_alti and raw_alti.lower() != "null":
            try:
                mslp = _alti_inhg_to_hpa(float(raw_alti))
            except Exception:
                continue
        if mslp is None or mslp < 950 or mslp > 1055:
            continue
        prev = latest_by_station.get(station)
        if prev is None or valid > prev["time"]:
            latest_by_station[station] = {
                "id": station,
                "source": "iem",
                "time": valid,
                "lon": lon,
                "lat": lat,
                "mslp": mslp,
            }
    return list(latest_by_station.values())


def collect_surface_pressure_obs() -> list[dict[str, Any]]:
    """Merge Ogimet SYNOP + IEM METAR; prefer denser coverage, dedupe by proximity."""
    obs = fetch_ogimet_synop_pressures() + fetch_iem_metar_pressures()
    # Keep points inside / near chart frame
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    filtered = []
    for o in obs:
        if o["lon"] is None or o["lat"] is None:
            continue
        if o["lon"] < lon_w - 2 or o["lon"] > lon_e + 2:
            continue
        if o["lat"] > lat_n + 2 or o["lat"] < lat_s - 2:
            continue
        filtered.append(o)

    # Dedupe near-duplicates (same airport via WMO+ICAO): keep newer
    filtered.sort(key=lambda o: o["time"], reverse=True)
    kept: list[dict[str, Any]] = []
    for o in filtered:
        too_close = False
        for k in kept:
            dlon = (o["lon"] - k["lon"]) * 111 * max(0.2, abs(np.cos(np.radians(o["lat"]))))
            dlat = (o["lat"] - k["lat"]) * 111
            if (dlon * dlon + dlat * dlat) ** 0.5 < 40:  # km
                too_close = True
                break
        if not too_close:
            kept.append(o)
    return kept


# --- Plotting ---------------------------------------------------------------

def _plot_isobar_overlay(obs: list[dict[str, Any]], width: int, height: int) -> Image.Image:
    """Interpolate MSLP: black pressure heatmap + white isobars/H/L."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap

    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    lons = np.array([o["lon"] for o in obs], dtype=float)
    lats = np.array([o["lat"] for o in obs], dtype=float)
    vals = np.array([o["mslp"] for o in obs], dtype=float)

    fig = plt.figure(figsize=(width / 100, height / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(lon_w, lon_e)
    ax.set_ylim(lat_s, lat_n)
    ax.axis("off")
    fig.patch.set_alpha(0.0)
    ax.patch.set_alpha(0.0)

    if len(obs) >= 4:
        grid_lon = np.linspace(lon_w, lon_e, 160)
        grid_lat = np.linspace(lat_s, lat_n, 200)
        gx, gy = np.meshgrid(grid_lon, grid_lat)
        pts = np.column_stack([lons, lats])
        rbf = RBFInterpolator(pts, vals, kernel="thin_plate_spline", smoothing=0.6)
        query = np.column_stack([gx.ravel(), gy.ravel()])
        gz = rbf(query).reshape(gx.shape)

        z_lo = float(np.nanpercentile(gz, 15))
        z_hi = float(np.nanpercentile(gz, 85))
        if z_hi <= z_lo:
            z_lo = float(np.nanmin(gz))
            z_hi = float(np.nanmax(gz))
            if z_hi <= z_lo:
                z_hi = z_lo + 1.0
        # Dark bands, hard edges — no soft gradient between zones
        band_edges = np.linspace(z_lo, z_hi, 5)  # 4 sharp zones
        band_colors = [
            (0.0, 0.0, 0.0, 0.00),
            (0.0, 0.0, 0.0, 0.22),
            (0.0, 0.0, 0.0, 0.48),
            (0.0, 0.0, 0.0, 0.72),
        ]
        band_cmap = ListedColormap(band_colors)
        band_norm = BoundaryNorm(band_edges, band_cmap.N, clip=True)
        ax.contourf(
            gx, gy, np.clip(gz, z_lo, z_hi),
            levels=band_edges,
            cmap=band_cmap,
            norm=band_norm,
            antialiased=False,
            zorder=1,
        )

        levels = np.arange(996, 1036, 4)
        cs = ax.contour(
            gx, gy, gz,
            levels=levels,
            colors="white",
            linewidths=1.6,
            alpha=0.95,
            zorder=2,
        )
        labels = ax.clabel(cs, inline=True, fontsize=9, fmt="%d")
        for lbl in labels:
            lbl.set_color("white")
            lbl.set_path_effects([])
            lbl.set_zorder(3)

        margin = 8
        inner = gz[margin:-margin, margin:-margin]
        if inner.size:
            iy, ix = np.unravel_index(np.argmax(inner), inner.shape)
            jy, jx = np.unravel_index(np.argmin(inner), inner.shape)
            h_lon, h_lat = grid_lon[ix + margin], grid_lat[iy + margin]
            l_lon, l_lat = grid_lon[jx + margin], grid_lat[jy + margin]
            ax.text(
                h_lon, h_lat, "H", color="white", fontsize=28, fontweight="bold",
                ha="center", va="center", zorder=4,
            )
            ax.text(
                l_lon, l_lat, "L", color="white", fontsize=28, fontweight="bold",
                ha="center", va="center", zorder=4,
            )

    ax.scatter(lons, lats, s=12, c="white", alpha=0.55, zorder=5)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100, transparent=True, pad_inches=0)
    plt.close(fig)
    buf.seek(0)
    return Image.open(buf).convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)


def prepare_observation_synoptic_png() -> tuple[bytes, dict[str, Any]]:
    """Build basemap + observation isobar overlay. Returns PNG bytes + meta."""
    obs = collect_surface_pressure_obs()
    width, height = target_size()
    basemap = ensure_synoptic_basemap(width, height, force=True)
    if len(obs) < 3:
        out = basemap.copy()
        # Maurice label drawn on canvas at 100% (map itself is 80%)
        buf = io.BytesIO()
        out.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), {
            "obs_count": len(obs),
            "source": "basemap-only",
            "style": _SYNOPTIC_STYLE_VERSION,
        }

    overlay = _plot_isobar_overlay(obs, width, height)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.alpha_composite(basemap)
    out.alpha_composite(overlay)
    # Maurice label drawn on canvas at 100% (map itself is 80%)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    sources = sorted({o["source"] for o in obs})
    return buf.getvalue(), {
        "obs_count": len(obs),
        "source": "+".join(sources),
        "stations": [o["id"] for o in obs],
        "style": _SYNOPTIC_STYLE_VERSION,
    }


def prepare_daily_synoptic_png(_mms_jpeg_bytes: bytes | None = None) -> bytes:
    """Compatibility wrapper (MMS bytes ignored — observations drive the chart)."""
    png, _meta = prepare_observation_synoptic_png()
    return png
