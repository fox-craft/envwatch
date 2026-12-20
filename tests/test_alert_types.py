import geopandas as gpd
import numpy as np
from shapely.geometry import box

from envwatch.alert_types import classify_patches, detection_pixels, previous_period, revision
from envwatch.change import LOSS, extract_patches
from envwatch.config import Settings

RULES = Settings.load("config/settings.yaml").alert_types


def patches(*rows):
    return gpd.GeoDataFrame([{"direction": d, "area_ha": a, **extra} for d, a, _, extra in rows],
                            geometry=[box(x, 0, x + 1, 1) for _, _, x, _ in rows], crs=4326)


def test_forest_loss_follows_the_area_bands_and_ignores_gain():
    out = classify_patches(patches(*[("loss", a, i * 2, {}) for i, a in enumerate((1.99, 2, 5, 10, 25))],
                                   ("gain", 30, 20, {})), RULES, "forest", "EVI")
    assert list(out.severity) == [None, "LOW", "MEDIUM", "HIGH", "CRITICAL", None]
    assert list(out.alert_type) == [None] + ["forest_loss"] * 4 + [None]
    assert len(out) == 6                       # nothing is removed


def test_wetlands_start_smaller_and_detection_follows():
    out = classify_patches(patches(("loss", 0.1, 0, {})), RULES, "wetland", "MNDWI")
    assert list(out.severity) == ["LOW"]
    assert detection_pixels(RULES, "wetland", "MNDWI", 30, 0.01) == 10
    assert detection_pixels(RULES, "forest", "EVI", 50, 0.01) == 50


def test_vegetation_decline_needs_two_months_in_the_same_place():
    now = patches(("loss", 3, 0, {"decline_pct": 35.0}), ("loss", 3, 10, {"decline_pct": 55.0}))
    before = patches(("loss", 3, 0.5, {"decline_pct": 25.0}))
    assert list(classify_patches(now, RULES, "forest", "NDVI").severity) == [None, None]
    assert list(classify_patches(now, RULES, "forest", "NDVI", previous=before).severity) == ["MEDIUM", None]


def test_water_body_change_is_a_share_of_the_water_body():
    now = patches(("loss", 8, 0, {}), ("loss", 4, 10, {}))                 # 12 % of 100 ha
    before = patches(("loss", 6, 0, {}))                                   # 6 %
    out = classify_patches(now, RULES, "waterbody", "MNDWI", 100, before, 100)
    assert list(out.severity) == ["MEDIUM", None]


def test_relative_decline_is_recorded_per_patch():
    cls = np.zeros((20, 20), np.uint8)
    cls[2:12, 2:12] = LOSS
    delta = np.where(cls == LOSS, -0.2, 0.0).astype(np.float32)
    index = np.where(cls == LOSS, 0.6, 0.8).astype(np.float32)
    from affine import Affine
    gdf = extract_patches(cls, delta, Affine(10, 0, 500000, 0, -10, 0), "EPSG:32636", 50, 0.01, index)
    assert gdf.decline_pct.round().tolist() == [25]


def test_revision_and_previous_month():
    assert revision(RULES) == revision(RULES) and len(revision(RULES)) == 8
    assert previous_period("2026-01") == "2025-12"
