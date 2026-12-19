"""Scene selection by *AOI-level* clear area, not tile-level cloud cover.

eo:cloud_cover describes the whole 110 km tile; a 20 % cloudy tile can still be
fully clear over your forest (or vice versa). So for the top-K candidates per
tile we read the SCL band at 60 m over the AOI only (a few hundred KB) and then
pick scenes greedily by how many *new* clear AOI pixels each adds. This gives
"best image per tile", then fills remaining cloud holes from the next-best scenes.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
import pystac
from odc.geo.geobox import GeoBox
from odc.geo.geom import Geometry

from .config import RunCfg
from .geo import aoi_mask, intersects, site_grid
from .masking import clear_mask
from .providers import Provider

log = logging.getLogger("envwatch.selection")


@dataclass
class Candidate:
    item: pystac.Item
    tile: str
    clear: np.ndarray          # bool, on the coarse selection grid, AOI pixels only
    clear_fraction: float      # of the whole AOI
    age_days: float            # days before the period end


@dataclass
class Selection:
    items: list[pystac.Item]
    window_days: int
    expected_clear_fraction: float
    details: list[dict]


def _evaluate(item: pystac.Item, tile: str, provider: Provider, gbox: GeoBox,
              aoi: np.ndarray, cfg: RunCfg, end: datetime, loader) -> Candidate | None:
    if not intersects(item.geometry, gbox):
        return None
    scl = loader(item, provider, ["scl"], gbox, cfg.read_threads)["scl"]
    clear = clear_mask(scl, cfg.valid_scl, dilate_px=0) & aoi
    n_aoi = max(int(aoi.sum()), 1)
    age = (end - item.datetime.replace(tzinfo=None)).total_seconds() / 86400
    return Candidate(item, tile, clear, float(clear.sum()) / n_aoi, max(age, 0.0))


def select_scenes(items_by_tile: dict[str, list[pystac.Item]], site_tiles: list[str],
                  aoi_4326: Geometry, provider: Provider, cfg: RunCfg, end: datetime,
                  loader) -> Selection | None:
    gbox, aoi_geom = site_grid(aoi_4326, cfg.selection_resolution)
    aoi = aoi_mask(gbox, aoi_geom)
    n_aoi = max(int(aoi.sum()), 1)
    evaluated: dict[str, Candidate | None] = {}

    def candidates(window: int) -> list[Candidate]:
        start = end - timedelta(days=window)
        out: list[Candidate] = []
        for tile in site_tiles:
            pool = [i for i in items_by_tile.get(tile, [])
                    if start <= i.datetime.replace(tzinfo=None) <= end]
            pool.sort(key=lambda i: i.properties.get("eo:cloud_cover", 100))
            for it in pool[: cfg.candidates_per_tile]:
                if it.id not in evaluated:
                    evaluated[it.id] = _evaluate(it, tile, provider, gbox, aoi, cfg, end, loader)
                if evaluated[it.id] is not None:
                    out.append(evaluated[it.id])
        return out

    def greedy(cands: list[Candidate], covered: np.ndarray, max_items: int, window: int):
        """Greedy max-coverage with a recency bonus."""
        chosen: list[Candidate] = []
        remaining = list(cands)
        while remaining and len(chosen) < max_items and covered.sum() / n_aoi < 0.995:
            def gain(c: Candidate) -> float:
                new = float((c.clear & ~covered).sum()) / n_aoi
                recency = 1.0 - min(c.age_days / max(window, 1), 1.0)
                return new * (1 - cfg.recency_weight) + (cfg.recency_weight * recency if new > 0 else 0)
            best = max(remaining, key=gain)
            if float((best.clear & ~covered).sum()) / n_aoi < 0.005:   # adds < 0.5 % of AOI
                break
            chosen.append(best)
            covered = covered | best.clear
            remaining.remove(best)
        return chosen, covered

    windows = [cfg.window_days, *cfg.fallback_window_days]
    for window in windows:
        cands = candidates(window)
        if not cands:
            log.info("no candidates", extra={"window_days": window})
            continue
        chosen, covered = greedy(cands, np.zeros_like(aoi), len(site_tiles) + cfg.gap_fill_extra_items, window)
        frac = float(covered.sum()) / n_aoi
        if frac < cfg.min_aoi_clear_fraction and window != windows[-1]:
            log.info("window too cloudy, widening", extra={"window_days": window, "clear": round(frac, 3)})
            continue
        # Fill remaining cloud holes from earlier in the month (primary scenes stay recent)
        n_extra = len(site_tiles) + cfg.gap_fill_extra_items - len(chosen)
        if frac < 0.995 and n_extra > 0 and cfg.gap_fill_window_days > window:
            ids = {c.item.id for c in chosen}
            pool = [c for c in candidates(cfg.gap_fill_window_days) if c.item.id not in ids]
            more, covered = greedy(pool, covered, n_extra, cfg.gap_fill_window_days)
            chosen += more
            frac = float(covered.sum()) / n_aoi
        details = [{"id": c.item.id, "tile": c.tile, "datetime": c.item.datetime.isoformat(),
                    "scene_cloud": c.item.properties.get("eo:cloud_cover"),
                    "aoi_clear": round(c.clear_fraction, 3)} for c in chosen]
        return Selection([c.item for c in chosen], window, frac, details)
    return None
