"""STAC metadata for our OWN outputs, so every monthly layer is discoverable by
site, index and date (static JSON in the bucket + optional local STAC API)."""
from __future__ import annotations

import calendar
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime

log = logging.getLogger("envwatch.catalog")


def collection_id(index_name: str) -> str:
    return f"envwatch-{index_name.lower()}-monthly"


def monthly_item(site, index_name: str, period: str, season: str, bbox_4326, geom_4326,
                 scene_dt: datetime | None, assets: dict[str, dict], stats: dict, epsg: int,
                 shape: tuple[int, int], transform, run_id: str | None = None) -> dict:
    y, m = map(int, period.split("-"))
    dt = (scene_dt or datetime(y, m, 15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "type": "Feature", "stac_version": "1.0.0",
        "stac_extensions": ["https://stac-extensions.github.io/projection/v1.1.0/schema.json"],
        "id": f"{site.id}_{index_name.lower()}_{period}",
        "collection": collection_id(index_name),
        "bbox": list(bbox_4326), "geometry": geom_4326,
        "properties": {
            "datetime": dt,
            "start_datetime": f"{y:04d}-{m:02d}-01T00:00:00Z",
            "end_datetime": f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}T23:59:59Z",
            "envwatch:run_id": run_id, "envwatch:site_ref": site.ref,
            "envwatch:site_id": site.id, "envwatch:site_name": site.name,
            "envwatch:site_type": site.type, "envwatch:index": index_name,
            "envwatch:period": period, "envwatch:season": season,
            **{f"envwatch:{k}": v for k, v in stats.items() if isinstance(v, (int, float)) or v is None},
            "proj:epsg": epsg, "proj:shape": list(shape), "proj:transform": list(transform)[:6],
        },
        "assets": assets,
        "links": [],
    }


def collection(index_name: str, description: str) -> dict:
    return {
        "type": "Collection", "stac_version": "1.0.0", "id": collection_id(index_name),
        "description": f"Monthly {index_name} per monitored site. {description}",
        "license": "proprietary",
        "extent": {"spatial": {"bbox": [[-180, -90, 180, 90]]},
                   "temporal": {"interval": [["2015-06-23T00:00:00Z", None]]}},
        "links": [],
    }


def _post(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=20).status
    except urllib.error.HTTPError as e:
        return e.code


def register(stac_api_url: str | None, items: list[dict], descriptions: dict[str, str]) -> int:
    """Push items to a stac-fastapi (pgstac) instance with transactions enabled.
    409 (already exists) -> PUT to update. Returns the number of items that could not be registered;
    they stay in the bucket, so `envwatch reindex` can register them later."""
    if not stac_api_url or not items:
        return 0
    base = stac_api_url.rstrip("/")
    failed = 0
    try:
        for cid in {i["collection"] for i in items}:
            idx = cid.split("-")[1].upper()
            _post(f"{base}/collections", collection(idx, descriptions.get(idx, "")))
        for it in items:
            code = _post(f"{base}/collections/{it['collection']}/items", it)
            if code == 409:
                req = urllib.request.Request(f"{base}/collections/{it['collection']}/items/{it['id']}",
                                             data=json.dumps(it).encode(), method="PUT",
                                             headers={"Content-Type": "application/json"})
                code = urllib.request.urlopen(req, timeout=20).status
            if code >= 300:
                failed += 1
                log.warning("stac insert failed", extra={"item": it["id"], "status": code})
    except OSError as e:          # API down or unreachable: never fail a finished run over the catalogue
        log.warning("stac api unreachable", extra={"url": base, "err": str(e)})
        return len(items)
    return failed
