"""Synthetic Sentinel-2 so the whole pipeline can be tested offline.

Every scene is a uniform dense forest, except:
  * scenes after 2026-10-01 have a 500 m x 500 m clearing (25 ha) at CLEARING_XY;
  * scenes whose id contains 'cloudy' have a big cloud over the AOI's west half.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pystac

CLEARING_XY = (705_000.0, 30_000.0)   # UTM 36N metres, inside the test AOI
AOI = {"type": "Polygon", "coordinates": [[[34.82, 0.22], [34.95, 0.22], [34.95, 0.34],
                                           [34.82, 0.34], [34.82, 0.22]]]}
TILE_FOOT = {"type": "Polygon", "coordinates": [[[34.3, -0.2], [35.3, -0.2], [35.3, 0.8],
                                                 [34.3, 0.8], [34.3, -0.2]]]}


def make_item(tile: str, dt: datetime, cloud: float, tag: str = "") -> pystac.Item:
    it = pystac.Item(id=f"S2A_{tile}_{dt:%Y%m%d}_0_L2A{tag}", geometry=TILE_FOOT,
                     bbox=[34.3, -0.2, 35.3, 0.8], datetime=dt,
                     properties={"eo:cloud_cover": cloud, "grid:code": f"MGRS-{tile}",
                                 "s2:processing_baseline": "05.10"})
    for b in ("blue", "green", "red", "nir", "swir16", "swir22", "scl"):
        it.add_asset(b, pystac.Asset(href=f"https://example.invalid/{b}.tif",
                                     extra_fields={"raster:bands": [{"scale": 0.0001, "offset": -0.1}]}))
    return it


def fake_load(item, provider, bands, gbox, threads=1):
    ny, nx = gbox.shape
    a = gbox.affine
    xs = a.c + a.a * (np.arange(nx) + 0.5)
    ys = a.f + a.e * (np.arange(ny) + 0.5)
    X, Y = np.meshgrid(xs, ys)
    rng = np.random.default_rng(abs(hash((item.id, ny, nx))) % 2**32)
    noise = rng.normal(0, 60, (ny, nx))
    # forest reflectance (+0.1 offset baked into DN): blue .03, green .06, red .03, nir .35, swir .15/.08
    dn = {"blue": 1300, "green": 1600, "red": 1300, "nir": 4500, "swir16": 2500, "swir22": 1800}
    cleared = (item.datetime.replace(tzinfo=None) >= datetime(2026, 10, 1)) & \
              (np.abs(X - CLEARING_XY[0]) < 250) & (np.abs(Y - CLEARING_XY[1]) < 250)
    out = {}
    for b in bands:
        if b == "scl":
            scl = np.full((ny, nx), 4, np.uint8)
            if "cloudy" in item.id:
                scl[X < CLEARING_XY[0] - 1000] = 9
            out[b] = scl
            continue
        arr = dn[b] + noise
        if b in ("nir",):
            arr = np.where(cleared, 2700 + noise, arr)     # bare soil: nir .17
        if b in ("red", "swir22"):
            arr = np.where(cleared, (2900 if b == "red" else 3600) + noise, arr)
        out[b] = np.clip(arr, 1, 65535).astype(np.uint16)
    return out
