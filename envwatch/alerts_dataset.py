"""One compacted, spatially sorted GeoParquet of all sites' change patches per month, for map queries:

    alerts/year=YYYY/month=MM/alerts.parquet

The per-site patch files stay the source of truth; this is a read index rebuilt from the month's current STAC
items after each run. Rebuilding a whole month is idempotent, has one writer (the run's parent process) and
never touches other months. Rows are ordered along a Hilbert curve so row-group statistics prune well."""
from __future__ import annotations

import io
import json
import logging
import re

import geopandas as gpd
import pandas as pd

from .storage import Storage

log = logging.getLogger("envwatch.alerts")

ROW_GROUP = 2000
WORLD = (-180.0, -90.0, 180.0, 90.0)


def partition_key(period: str) -> str:
    return f"alerts/year={period[:4]}/month={period[5:7]}/alerts.parquet"


def item_keys(storage: Storage, period: str | None = None) -> list[str]:
    pattern = re.compile(rf"_({re.escape(period) if period else r'\d{4}-\d{2}'})\.json$")
    return [k for k in storage.list_keys("stac/") if pattern.search(k)]


def periods(storage: Storage) -> list[str]:
    return sorted({k[-12:-5] for k in item_keys(storage)})


def build_month(storage: Storage, period: str) -> int:
    """Rewrite the month's partition; returns the number of alerts in it."""
    frames = []
    for key in item_keys(storage, period):
        item = json.loads(storage.get_bytes(key))
        href = item.get("assets", {}).get("patches", {}).get("href")
        if not href:                       # no baseline: index stored without change detection
            continue
        gdf = gpd.read_parquet(io.BytesIO(storage.get_bytes(storage.key_of(href))))
        if gdf.empty:
            continue
        p = item["properties"]
        ref = p.get("envwatch:site_ref")
        frames.append(gdf.to_crs(4326).assign(
            item_id=item["id"], collection=item["collection"], run_id=p.get("envwatch:run_id") or "",
            site_id=p["envwatch:site_id"], site_name=p["envwatch:site_name"], site_type=p["envwatch:site_type"],
            site_ref=pd.array([ref] * len(gdf), dtype="Int64"), index_name=p["envwatch:index"],
            period=p["envwatch:period"]))
    if frames:
        data = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=4326)
    else:
        data = gpd.GeoDataFrame({c: [] for c in ("direction", "patch_id", "area_ha", "mean_delta", "min_delta",
                                                 "item_id", "collection", "run_id", "site_id", "site_name",
                                                 "site_type", "site_ref", "index_name", "period")},
                                geometry=[], crs=4326)
    bounds = data.geometry.bounds
    data["minx"], data["miny"], data["maxx"], data["maxy"] = (bounds[c] for c in ("minx", "miny", "maxx", "maxy"))
    centre = data.geometry.representative_point()
    data["lon"], data["lat"] = centre.x, centre.y
    if len(data):
        data = data.iloc[data.hilbert_distance(total_bounds=WORLD).argsort(kind="stable")]
    buf = io.BytesIO()
    data.to_parquet(buf, index=False, compression="zstd", row_group_size=ROW_GROUP)
    storage.put_bytes(buf.getvalue(), partition_key(period), "application/vnd.apache.parquet")
    log.info("alerts partition written", extra={"period": period, "n_alerts": len(data)})
    return len(data)
