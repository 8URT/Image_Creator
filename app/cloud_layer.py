"""SWIO cloud underlay: GFS mid/high cover → hard-edged white bands.

Raw NOMADS GRIB2 grid over the full synoptic frame, drawn like synoptic
isobars: matplotlib contourf + BoundaryNorm (antialiased=False).
"""

from __future__ import annotations

import io
import json
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests

from app.weather_synoptic import focused_bounds, target_size

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; ImageCreatorWeather/1.0)"}
_STYLE_VERSION = "gfs-nomads-midhigh-hardbands-v7"
_CACHE_TTL_SEC = 3600
_FILENAME = "cloud_overlay.png"
_META = "cloud_overlay.meta"
_GRID_JSON = "cloud_overlay_grid.json"

_NOMADS_FILTER = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"

# Whole-basin bands (soft alphas so the map stays readable)
_BAND_EDGES = [55.0, 75.0, 90.0, 100.0]
_BAND_ALPHAS = [0.12, 0.22, 0.34]


def _sample_bbox() -> tuple[float, float, float, float]:
    """Full synoptic frame (Africa → Australia), padded slightly for NOMADS ints."""
    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    return (
        float(np.floor(lon_w)),
        float(np.ceil(lon_e)),
        float(np.ceil(lat_n)),
        float(np.floor(lat_s)),
    )


def _cache_dir() -> Path:
    path = Path(__file__).resolve().parent / "static" / "weather_cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _grib_s32(buf: bytes, offset: int) -> int:
    """GRIB2 lat/lon: sign-and-magnitude int32."""
    v = int.from_bytes(buf[offset : offset + 4], "big")
    mag = v & 0x7FFFFFFF
    return -mag if (v & 0x80000000) else mag


def _decode_grib2_latlon_simple(data: bytes) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Decode a single GRIB2 message: regular lat/lon + simple packing (templates 3.0 / 5.0)."""
    if data[:4] != b"GRIB":
        raise ValueError("Not a GRIB message")

    # Walk sections
    pos = 16
    sec3 = sec5 = sec7 = None
    sec3_len = sec5_len = sec7_len = 0
    while pos < len(data) - 4 and data[pos : pos + 4] != b"7777":
        seclen = int.from_bytes(data[pos : pos + 4], "big")
        secnum = data[pos + 4]
        if seclen < 5:
            raise ValueError("Invalid GRIB section length")
        if secnum == 3:
            sec3, sec3_len = pos, seclen
        elif secnum == 5:
            sec5, sec5_len = pos, seclen
        elif secnum == 7:
            sec7, sec7_len = pos, seclen
        pos += seclen

    if sec3 is None or sec5 is None or sec7 is None:
        raise ValueError("GRIB missing required sections")

    s3 = data[sec3 : sec3 + sec3_len]
    template3 = int.from_bytes(s3[12:14], "big")
    if template3 != 0:
        raise ValueError(f"Unsupported grid template {template3}")
    ni = int.from_bytes(s3[30:34], "big")
    nj = int.from_bytes(s3[34:38], "big")
    lat1 = _grib_s32(s3, 46) / 1e6
    lon1 = _grib_s32(s3, 50) / 1e6
    lat2 = _grib_s32(s3, 55) / 1e6
    lon2 = _grib_s32(s3, 59) / 1e6

    s5 = data[sec5 : sec5 + sec5_len]
    template5 = int.from_bytes(s5[9:11], "big")
    if template5 != 0:
        raise ValueError(f"Unsupported data template {template5}")
    nvals = int.from_bytes(s5[5:9], "big")
    ref = struct.unpack(">f", s5[11:15])[0]
    bin_scale = struct.unpack(">h", s5[15:17])[0]
    dec_scale = struct.unpack(">h", s5[17:19])[0]
    nbits = s5[19]
    if nbits <= 0 or nvals != ni * nj:
        raise ValueError(f"Unexpected GRIB packing nbits={nbits} nvals={nvals} ni*nj={ni*nj}")

    payload = data[sec7 + 5 : sec7 + sec7_len]
    unpacked = np.unpackbits(np.frombuffer(payload, dtype=np.uint8))
    needed = nvals * nbits
    if unpacked.size < needed:
        raise ValueError("GRIB data section truncated")
    bits = unpacked[:needed].reshape(nvals, nbits)
    weights = 1 << np.arange(nbits - 1, -1, -1)
    raw = bits.dot(weights).astype(float)
    values = (ref + raw * (2.0**bin_scale)) / (10.0**dec_scale)
    grid = values.reshape(nj, ni)

    lats = np.linspace(lat1, lat2, nj)
    lons = np.linspace(lon1, lon2, ni)
    return grid, lons, lats


def _nomads_candidates() -> list[tuple[str, str]]:
    """Recent GFS date/cycle pairs to try (UTC)."""
    now = datetime.now(timezone.utc)
    out: list[tuple[str, str]] = []
    # Analysis lags ~4–5h; prefer older cycles first within today
    for day_off in range(0, 3):
        day = (now - timedelta(days=day_off)).strftime("%Y%m%d")
        cycles = ["18", "12", "06", "00"]
        if day_off == 0:
            hour = now.hour
            cycles = [c for c in cycles if int(c) <= hour - 4] or ["00"]
        for cyc in cycles:
            out.append((day, cyc))
    return out


def _fetch_nomads_cloud_field(var: str, level_param: str) -> tuple[np.ndarray, np.ndarray, np.ndarray, str]:
    """Download one GFS cloud field GRIB subset; return grid, lons, lats, source label."""
    lon_w, lon_e, lat_n, lat_s = _sample_bbox()
    last_err: Exception | None = None
    for day, cyc in _nomads_candidates():
        params = {
            "file": f"gfs.t{cyc}z.pgrb2.0p25.f000",
            level_param: "on",
            f"var_{var}": "on",
            "subregion": "",
            "leftlon": str(int(lon_w)),
            "rightlon": str(int(lon_e)),
            "toplat": str(int(lat_n)),
            "bottomlat": str(int(lat_s)),
            "dir": f"/gfs.{day}/{cyc}/atmos",
        }
        try:
            r = requests.get(
                _NOMADS_FILTER, params=params, headers=_HEADERS, timeout=(20, 90)
            )
            if r.status_code != 200 or not r.content.startswith(b"GRIB"):
                last_err = RuntimeError(
                    f"NOMADS {var} {day}/{cyc}: HTTP {r.status_code} ({len(r.content)} bytes)"
                )
                continue
            grid, lons, lats = _decode_grib2_latlon_simple(r.content)
            label = f"NOMADS GFS 0.25° {var} {day} {cyc}Z f000"
            return grid, lons, lats, label
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"NOMADS fetch failed: {last_err}")


def fetch_cloud_cover_grid(force: bool = False) -> dict[str, Any]:
    """Fetch GFS mid+high cloud cover; return {lons, lats, cover, source, ...}."""
    cache_path = _cache_dir() / _GRID_JSON
    now = time.time()
    if not force and cache_path.is_file():
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                payload.get("style") == _STYLE_VERSION
                and float(payload.get("expires_at", 0)) > now
                and payload.get("cover")
            ):
                return payload
        except Exception:
            pass

    high, lons_h, lats_h, src_h = _fetch_nomads_cloud_field("HCDC", "lev_high_cloud_layer")
    mid, lons_m, lats_m, src_m = _fetch_nomads_cloud_field("MCDC", "lev_middle_cloud_layer")

    if high.shape == mid.shape and np.allclose(lons_h, lons_m) and np.allclose(lats_h, lats_m):
        mid_a = mid
        lons, lats = lons_h, lats_h
    else:
        mid_a = np.empty_like(high)
        for j, lat in enumerate(lats_h):
            j2 = int(np.argmin(np.abs(lats_m - lat)))
            for i, lon in enumerate(lons_h):
                i2 = int(np.argmin(np.abs(lons_m - lon)))
                mid_a[j, i] = mid[j2, i2]
        lons, lats = lons_h, lats_h

    cover = np.clip(
        np.nan_to_num(high, nan=0.0) + 0.35 * np.nan_to_num(mid_a, nan=0.0),
        0.0,
        100.0,
    )
    payload = {
        "lons": np.asarray(lons, dtype=float).tolist(),
        "lats": np.asarray(lats, dtype=float).tolist(),
        "cover": cover.tolist(),
        "source": f"{src_h} + MCDC",
        "source_url": _NOMADS_FILTER,
        "fetched_at": now,
        "expires_at": now + _CACHE_TTL_SEC,
        "style": _STYLE_VERSION,
    }
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def _plot_cloud_overlay(
    cover: np.ndarray, lons: list[float], lats: list[float], width: int, height: int
) -> Any:
    """Hard-edged white cloud bands on full synoptic frame (transparent elsewhere)."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap
    from PIL import Image

    lon_w, lon_e, lat_n, lat_s = focused_bounds()
    gx, gy = np.meshgrid(np.asarray(lons, dtype=float), np.asarray(lats, dtype=float))
    gz = np.asarray(cover, dtype=float)

    fig = plt.figure(figsize=(width / 100, height / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(lon_w, lon_e)
    ax.set_ylim(lat_s, lat_n)
    ax.axis("off")
    fig.patch.set_alpha(0.0)
    ax.patch.set_alpha(0.0)

    if float(np.nanmax(gz)) >= _BAND_EDGES[0]:
        edges = [0.0] + _BAND_EDGES
        colors = [
            (1.0, 1.0, 1.0, 0.00),
            (1.0, 1.0, 1.0, _BAND_ALPHAS[0]),
            (1.0, 1.0, 1.0, _BAND_ALPHAS[1]),
            (1.0, 1.0, 1.0, _BAND_ALPHAS[2]),
        ]
        cmap = ListedColormap(colors)
        norm = BoundaryNorm(edges, cmap.N, clip=True)
        ax.contourf(
            gx,
            gy,
            np.clip(gz, 0, 100),
            levels=edges,
            cmap=cmap,
            norm=norm,
            antialiased=False,
            zorder=1,
        )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100, transparent=True, pad_inches=0)
    plt.close(fig)
    buf.seek(0)
    # NEAREST keeps hard band edges crisp after resize
    return Image.open(buf).convert("RGBA").resize((width, height), Image.Resampling.NEAREST)


def prepare_cloud_overlay_png(force: bool = False) -> tuple[bytes, dict[str, Any]]:
    """Build transparent cloud PNG aligned to synoptic canvas."""
    grid = fetch_cloud_cover_grid(force=force)
    width, height = target_size()
    img = _plot_cloud_overlay(
        np.asarray(grid["cover"], dtype=float),
        grid["lons"],
        grid["lats"],
        width,
        height,
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), {
        "source": grid.get("source"),
        "source_url": grid.get("source_url"),
        "style": _STYLE_VERSION,
        "points": len(grid["lons"]) * len(grid["lats"]),
    }


def ensure_cloud_overlay(force: bool = False) -> dict[str, Any]:
    """Cache-first cloud overlay PNG for the cyclone map."""
    cache_path = _cache_dir() / _FILENAME
    meta_path = _cache_dir() / _META
    now = time.time()

    if not force and cache_path.is_file() and meta_path.is_file():
        try:
            meta_raw = meta_path.read_text(encoding="utf-8").strip().split("\n")
            expires_at = float(meta_raw[0])
            source = meta_raw[1] if len(meta_raw) > 1 else ""
            style_ver = meta_raw[2] if len(meta_raw) > 2 else ""
            if expires_at > now and style_ver == _STYLE_VERSION:
                version = int(cache_path.stat().st_mtime)
                return {
                    "success": True,
                    "url": f"/static/weather_cache/{_FILENAME}?v={version}",
                    "source": source,
                    "version": version,
                    "cached": True,
                    "stale": False,
                    "error": None,
                }
        except Exception:
            pass

    try:
        png_bytes, info = prepare_cloud_overlay_png(force=force)
        source = info.get("source") or "NOMADS GFS"
        cache_path.write_bytes(png_bytes)
        meta_path.write_text(
            f"{now + _CACHE_TTL_SEC}\n{source}\n{_STYLE_VERSION}\n",
            encoding="utf-8",
        )
        version = int(cache_path.stat().st_mtime)
        return {
            "success": True,
            "url": f"/static/weather_cache/{_FILENAME}?v={version}",
            "source": source,
            "version": version,
            "cached": False,
            "stale": False,
            "error": None,
        }
    except Exception as exc:
        if cache_path.is_file():
            version = int(cache_path.stat().st_mtime)
            return {
                "success": True,
                "url": f"/static/weather_cache/{_FILENAME}?v={version}",
                "source": "",
                "version": version,
                "cached": True,
                "stale": True,
                "error": str(exc),
            }
        return {
            "success": False,
            "url": None,
            "source": None,
            "version": None,
            "cached": False,
            "stale": False,
            "error": str(exc),
        }
