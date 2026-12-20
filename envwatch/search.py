"""STAC search: ONE paginated request per run for every tile in the registry,
cached to disk so retries and re-runs never hit the remote API again."""
from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pystac
from tenacity import retry, stop_after_attempt, wait_exponential

from .providers import Provider

log = logging.getLogger("envwatch.search")

# Items per page; pagination still returns every match. Earth Search fails a large page with
# "Internal server error": 500 items is over the size its API can return, 250 is already 5 MB.
PAGE_SIZE = 100


@retry(stop=stop_after_attempt(4), wait=wait_exponential(multiplier=2, max=30), reraise=True)
def _search(provider: Provider, tiles: list[str], start: datetime, end: datetime,
            max_cloud: float) -> list[dict]:
    from pystac_client import Client
    client = Client.open(provider.url)
    values = [provider.tile_value(t) for t in tiles]
    search = client.search(
        collections=[provider.collection],
        datetime=f"{start:%Y-%m-%dT%H:%M:%SZ}/{end:%Y-%m-%dT%H:%M:%SZ}",
        query={provider.tile_property: {"in": values}, "eo:cloud_cover": {"lt": max_cloud}},
        limit=PAGE_SIZE,
    )
    return [i for i in search.items_as_dicts()]


def dedupe(items: list[pystac.Item], provider: Provider) -> list[pystac.Item]:
    """Earth Search can hold reprocessed duplicates (…_0_L2A, …_1_L2A).
    Keep the newest processing per (tile, acquisition minute)."""
    best: dict[tuple, pystac.Item] = {}
    for it in items:
        key = (provider.tile_of(it), it.datetime.strftime("%Y%m%dT%H%M"))
        rank = (it.properties.get("s2:processing_baseline", ""), it.properties.get("updated", ""), it.id)
        cur = best.get(key)
        if cur is None or rank > (cur.properties.get("s2:processing_baseline", ""),
                                  cur.properties.get("updated", ""), cur.id):
            best[key] = it
    return sorted(best.values(), key=lambda i: i.datetime)


def search_items(provider: Provider, tiles: list[str], start: datetime, end: datetime,
                 max_cloud: float, cache_dir: Path, refresh: bool = False) -> dict[str, list[pystac.Item]]:
    """Returns {tile_code: [items sorted by time]}. Cached per (provider, tiles, period)."""
    tiles = sorted(set(tiles))
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(",".join(tiles).encode()).hexdigest()[:10]   # stable across processes
    tag = f"{provider.name}_{start:%Y%m%d}_{end:%Y%m%d}_{digest}.json"
    cache = cache_dir / tag
    if cache.exists() and not refresh:
        raw = json.loads(cache.read_text())
        log.info("stac search cache hit", extra={"cache": str(cache), "n_items": len(raw)})
    else:
        raw = _search(provider, tiles, start, end, max_cloud)
        cache.write_text(json.dumps(raw))
        log.info("stac search", extra={"n_items": len(raw), "n_tiles": len(tiles)})
    items = dedupe([pystac.Item.from_dict(d) for d in raw], provider)
    by_tile: dict[str, list[pystac.Item]] = defaultdict(list)
    wanted = set(tiles)
    for it in items:
        t = provider.tile_of(it)
        if t in wanted:           # guard in case the server ignored the tile filter
            by_tile[t].append(it)
    return dict(by_tile)
