"""Apply the current alert types to results already in storage. No imagery is read and no patch is removed:
only the `alert_type` and `severity` columns of each patch file, and two properties of its STAC item, change."""
from __future__ import annotations

import io
import json
import logging

from .alert_types import classify_patches, previous_period, revision
from .alerts_dataset import build_month, item_keys
from .catalog import register
from .config import Settings
from .indices import INDICES
from .storage import Storage

log = logging.getLogger("envwatch.recalibrate")


def _patches(storage: Storage, item: dict):
    import geopandas as gpd
    return gpd.read_parquet(io.BytesIO(storage.get_bytes(storage.key_of(item["assets"]["patches"]["href"]))))


def recalibrate(settings: Settings, storage: Storage, sites: list[str] | None = None,
                periods: list[str] | None = None) -> dict:
    items = {}
    for key in item_keys(storage):
        item = json.loads(storage.get_bytes(key))
        p = item["properties"]
        if item.get("assets", {}).get("patches"):
            items[(p["envwatch:site_id"], p["envwatch:index"], p["envwatch:period"])] = (key, item)

    rev = revision(settings.alert_types)
    changed, summary = [], {"items": 0, "patches": 0, "alerts": 0}
    for (site, index, period), (key, item) in sorted(items.items(), key=lambda kv: (kv[0][2], kv[0])):
        if (sites and site not in sites) or (periods and period not in periods):
            continue
        p = item["properties"]
        before = items.get((site, index, previous_period(period)))
        out = classify_patches(
            _patches(storage, item), settings.alert_types, p["envwatch:site_type"], index, p.get("envwatch:aoi_area_ha"),
            _patches(storage, before[1]) if before else None,
            before[1]["properties"].get("envwatch:aoi_area_ha") if before else None)
        buf = io.BytesIO()
        out.to_parquet(buf, index=False)
        storage.put_bytes(buf.getvalue(), storage.key_of(item["assets"]["patches"]["href"]),
                          "application/vnd.apache.parquet")
        n = int(out.alert_type.notna().sum())
        p["envwatch:n_alerts"], p["envwatch:alerts_rev"] = n, rev
        storage.put_bytes(json.dumps(item).encode(), key)
        changed.append(item)
        summary = {"items": summary["items"] + 1, "patches": summary["patches"] + len(out),
                   "alerts": summary["alerts"] + n}
        log.info("recalibrated", extra={"item": item["id"], "n_patches": len(out), "n_alerts": n})

    register(settings.stac_api_url, changed, {k: v.description for k, v in INDICES.items()})
    for period in sorted({i["properties"]["envwatch:period"] for i in changed}):
        build_month(storage, period)
    return summary
