"""Move finished results to another envwatch (laptop -> server) without reprocessing.

`export` writes a folder: the stored objects under their bucket keys, plus the monthly statistics rows.
`import` uploads them, restores the statistics (so the server does not redo those months), registers the
STAC items and rebuilds the alert partitions."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import alerts_dataset
from .catalog import register
from .config import Settings
from .db import DB
from .indices import INDICES
from .storage import make_storage

_PERIOD = re.compile(r"_(\d{4}-\d{2})\.(tif|parquet|json)$")


def _selected(key: str, sites: set[str], periods: set[str] | None) -> bool:
    parts = key.split("/")
    if parts[0] in ("baselines", "sites") and len(parts) > 2:
        site = parts[1]
    elif parts[0] == "stac":
        site = re.sub(r"_[a-z0-9]+_\d{4}-\d{2}\.json$", "", parts[-1])
    else:
        return False
    match = _PERIOD.search(key)                      # baselines carry no month: always included
    return site in sites and (periods is None or match is None or match.group(1) in periods)


def export_results(settings: Settings, out: Path, site_ids: list[str], periods: list[str] | None,
                   register_uri: str | None) -> int:
    storage = make_storage(settings.storage)
    wanted_periods = set(periods) if periods else None
    keys = [k for prefix in ("baselines/", "sites/", "stac/") for k in storage.list_keys(prefix)
            if _selected(k, set(site_ids), wanted_periods)]
    if register_uri and register_uri.startswith("s3://"):
        keys.append(storage.key_of(register_uri))
    for key in keys:
        path = out / "objects" / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(storage.get_bytes(key))
    rows = DB(settings.db_url).stats_rows(site_ids, periods)
    out.mkdir(parents=True, exist_ok=True)
    (out / "stats.json").write_text(json.dumps(rows, default=str))
    print(f"exported {len(keys)} objects and {len(rows)} statistics rows to {out}")
    return 0


def import_results(settings: Settings, source: Path) -> int:
    root = source / "objects"
    if not root.is_dir():
        raise SystemExit(f"{source} is not an export folder (no objects/ inside)")
    storage = make_storage(settings.storage)
    items, months, n = [], set(), 0
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        key = path.relative_to(root).as_posix()
        data = path.read_bytes()
        kind = {".tif": "image/tiff; application=geotiff; profile=cloud-optimized",
                ".parquet": "application/vnd.apache.parquet"}.get(path.suffix, "application/json")
        storage.put_bytes(data, key, kind)
        n += 1
        if key.startswith("stac/"):
            item = json.loads(data)
            items.append(item)
            months.add(item["properties"]["envwatch:period"])
    rows = json.loads((source / "stats.json").read_text()) if (source / "stats.json").exists() else []
    DB(settings.db_url).upsert_stats([{k: v for k, v in r.items() if k != "updated_at"} for r in rows])
    failed = register(settings.stac_api_url, items, {k: v.description for k, v in INDICES.items()})
    for period in sorted(months):
        alerts_dataset.build_month(storage, period)
    print(f"imported {n} objects, {len(rows)} statistics rows; registered {len(items) - failed} of {len(items)} items")
    return 1 if failed else 0
