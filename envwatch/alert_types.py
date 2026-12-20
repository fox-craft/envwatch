"""Which change patches are alerts, and how severe (NEMA's triggers and thresholds, `alert_types` in settings).

Detection is left as it is: every patch is kept in the patch file. This only labels each one with `alert_type`
and `severity` (empty when it is not an alert), so thresholds can be changed and applied to existing results
(`envwatch recalibrate`) without reading imagery again."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict

LEVELS = ("low", "medium", "high", "critical")
MEASURES = ("area_ha", "site_percent", "decline_percent")


def revision(alert_types: dict) -> str:
    """Changes whenever the rules change, so readers of the patch files know to read them again."""
    text = json.dumps({k: asdict(v) for k, v in alert_types.items()}, sort_keys=True)
    return hashlib.sha1(text.encode()).hexdigest()[:8]


def rules_for(alert_types: dict, site_type: str, index: str) -> list[tuple[str, object]]:
    return [(name, rule) for name, rule in alert_types.items()
            if site_type in rule.site_types and index in rule.indices]


def detection_pixels(alert_types: dict, site_type: str, index: str, mmu_pixels: int, pixel_area_ha: float) -> int:
    """The smallest patch to extract: the change rule's, or less where an alert type starts smaller."""
    areas = [r.severity["low"] if r.measure == "area_ha" else r.min_area_ha
             for _, r in rules_for(alert_types, site_type, index)]
    wanted = [max(1, math.ceil(a / pixel_area_ha - 1e-9)) for a in areas if a]
    return min([mmu_pixels, *wanted])


def severity_of(rule, value: float) -> str | None:
    if value is None or math.isnan(value):
        return None
    reached = [level for level in LEVELS if value >= rule.severity[level]]
    return reached[-1].upper() if reached else None


def _values(rule, patches, aoi_area_ha: float | None):
    """The number each patch is judged by; None where it cannot be judged."""
    wanted = patches.direction.isin(rule.directions)
    if rule.measure == "area_ha":
        values = patches.area_ha
    elif rule.measure == "site_percent":          # one figure for the site, per direction of change
        totals = patches.groupby("direction").area_ha.sum()
        values = patches.direction.map(totals) / aoi_area_ha * 100 if aoi_area_ha else patches.area_ha * math.nan
    elif "decline_pct" in patches.columns:
        values = patches.decline_pct.where(patches.area_ha >= (rule.min_area_ha or 0))
    else:                                         # detected before the relative decline was recorded
        values = patches.area_ha * math.nan
    return [severity_of(rule, v) if ok else None for v, ok in zip(values, wanted)]


def classify_patches(patches, alert_types: dict, site_type: str, index: str, aoi_area_ha: float | None = None,
                     previous=None, previous_aoi_area_ha: float | None = None):
    """A copy of `patches` with `alert_type` and `severity` columns. `previous` is last month's patch file:
    types that need two periods only raise an alert where the change was already there."""
    out = patches.copy()
    types: list[str | None] = [None] * len(out)
    levels: list[str | None] = [None] * len(out)
    if len(out):
        for name, rule in rules_for(alert_types, site_type, index):
            found = _values(rule, out, aoi_area_ha)
            if rule.periods > 1:
                found = _persisting(rule, out, found, previous, previous_aoi_area_ha)
            for i, level in enumerate(found):
                if level and types[i] is None:
                    types[i], levels[i] = name, level
    import pandas as pd
    out["alert_type"] = pd.Series(types, index=out.index, dtype=object)      # keep empty as null, not NaN
    out["severity"] = pd.Series(levels, index=out.index, dtype=object)
    return out


def _persisting(rule, patches, found, previous, previous_aoi_area_ha):
    if previous is None or not len(previous):
        return [None] * len(found)
    before = previous[[level is not None for level in _values(rule, previous, previous_aoi_area_ha)]]
    return [level if level and ((before.direction == p.direction) & before.intersects(p.geometry)).any() else None
            for level, p in zip(found, patches.itertuples())]


def previous_period(period: str) -> str:
    y, m = map(int, period.split("-"))
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
