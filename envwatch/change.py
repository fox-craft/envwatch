"""Change classification against a seasonal baseline + patch (alert) extraction."""
from __future__ import annotations

import numpy as np
from scipy import ndimage

from .config import ChangeRule

OUTSIDE, STABLE, LOSS, GAIN, NO_OBS = 0, 1, 2, 3, 4
CLASS_NAMES = {OUTSIDE: "outside", STABLE: "stable", LOSS: "loss", GAIN: "gain", NO_OBS: "no_observation"}


def classify(index: np.ndarray, base_median: np.ndarray, base_std: np.ndarray,
             aoi: np.ndarray, rule: ChangeRule) -> tuple[np.ndarray, np.ndarray]:
    """Returns (delta float32, class uint8). A pixel is LOSS only if it fails BOTH
    an absolute test and a robust z-score test -> fewer false alarms in pixels
    that naturally vary a lot (e.g. seasonal grassland inside a forest AOI)."""
    with np.errstate(invalid="ignore"):
        delta = (index - base_median).astype(np.float32, copy=False)
        z = delta / np.maximum(base_std, np.float32(rule.min_std))
        cls = np.zeros(index.shape, np.uint8)
        cls[aoi] = NO_OBS
        obs = aoi & np.isfinite(delta)
        cls[obs] = STABLE
        cls[obs & (delta <= -rule.abs_threshold) & (z <= -rule.z_threshold)] = LOSS
        cls[obs & (delta >= rule.abs_threshold) & (z >= rule.z_threshold)] = GAIN
    delta[~aoi] = np.nan
    return delta, cls


def extract_patches(cls: np.ndarray, delta: np.ndarray, transform, crs, mmu_pixels: int,
                    pixel_area_ha: float, index: np.ndarray | None = None):
    """Connected change regions >= MMU, as a GeoDataFrame in EPSG:4326. With `index` (this month's values) each
    patch also records how far it fell relative to the baseline, `decline_pct`."""
    import geopandas as gpd
    from rasterio.features import shapes
    from shapely.geometry import shape

    rows, geoms = [], []
    eight = np.ones((3, 3), bool)
    for code in (LOSS, GAIN):
        m = cls == code
        if not m.any():
            continue
        lab, n = ndimage.label(m, structure=eight)
        sizes = np.bincount(lab.ravel())
        keep = sizes >= mmu_pixels
        keep[0] = False
        ids = np.nonzero(keep)[0]
        if ids.size == 0:
            continue
        lab[~keep[lab]] = 0
        means = dict(zip(ids.tolist(), ndimage.mean(np.nan_to_num(delta), lab, ids).tolist()))
        mins = dict(zip(ids.tolist(), ndimage.minimum(np.nan_to_num(delta), lab, ids).tolist()))
        for geom, val in shapes(lab.astype(np.int32), mask=lab > 0, transform=transform,
                                connectivity=8):
            pid = int(val)
            geoms.append(shape(geom))
            rows.append({"direction": CLASS_NAMES[code], "patch_id": pid,
                         "pixels": int(sizes[pid]), "area_ha": round(sizes[pid] * pixel_area_ha, 3),
                         "mean_delta": round(means[pid], 4), "min_delta": round(mins[pid], 4)})
        if index is not None:
            base = dict(zip(ids.tolist(), ndimage.mean(np.nan_to_num(index - delta), lab, ids).tolist()))
            for row in rows:
                pid = row["patch_id"]
                if row["direction"] == CLASS_NAMES[code]:
                    row["decline_pct"] = round(-row["mean_delta"] / base[pid] * 100, 2) if base[pid] > 0.05 else None
        del lab
    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs=crs) if rows else \
        gpd.GeoDataFrame({"direction": [], "patch_id": [], "pixels": [], "area_ha": [],
                          "mean_delta": [], "min_delta": []}, geometry=[], crs=crs)
    if len(gdf):
        # a label can yield several polygons (e.g. diagonal touches) -> dissolve per patch
        gdf = gdf.dissolve(by=["direction", "patch_id"], as_index=False, aggfunc="first")
    return gdf.to_crs(4326)
