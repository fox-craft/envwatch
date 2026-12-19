"""One-off seasonal baselines: per-pixel median and robust spread of the index
over several years of clear observations in the season's months.

Memory per block = n_dates x block^2 x 4 bytes per change index
(40 dates x 1024^2 x 4 B = 168 MB). Lower baseline.block_size if needed."""
from __future__ import annotations

import gc
import logging
import time
import warnings
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
import pystac

from .config import Settings, Site
from .geo import aoi_mask, intersects, iter_blocks, read_aoi, site_grid
from .indices import INDICES, bands_for
from .layout import baseline_key
from .masking import clear_mask
from .monitoring import StepTracker, bind, peak_rss_mb
from .providers import get_provider
from .reader import configure_gdal, get_loader, to_reflectance
from .search import search_items
from .storage import BlockWriter, make_storage

log = logging.getLogger("envwatch.baseline")


def pick_dates(items_by_tile: dict[str, list[pystac.Item]], months: list[int], per_year: int
               ) -> list[tuple[str, list[pystac.Item]]]:
    """Group scenes by acquisition date (tiles of one date mosaic together),
    keep the clearest `per_year` dates per season-year."""
    by_date: dict[str, list[pystac.Item]] = defaultdict(list)
    for items in items_by_tile.values():
        for it in items:
            if it.datetime.month in months:
                by_date[it.datetime.strftime("%Y-%m-%d")].append(it)
    by_year: dict[int, list] = defaultdict(list)
    for d, its in by_date.items():
        cc = float(np.mean([i.properties.get("eo:cloud_cover", 100) for i in its]))
        by_year[int(d[:4])].append((cc, d, sorted(its, key=lambda i: i.properties.get("eo:cloud_cover", 100))))
    chosen = []
    for y in sorted(by_year):
        chosen += [(d, its) for _, d, its in sorted(by_year[y])[:per_year]]
    return sorted(chosen)


def build_baseline(settings: Settings, site: Site, season: str, index_names: list[str] | None = None,
                   loader=None, items_by_tile: dict | None = None, force: bool = False) -> dict:
    t0 = time.perf_counter()
    bind(site_id=site.id, season=season, kind="baseline")
    tracker = StepTracker(log)
    provider = get_provider(settings.provider)
    storage = make_storage(settings.storage)
    configure_gdal(storage.gdal_env())
    loader = loader or get_loader()
    bl, cfg = settings.baseline, settings.run
    indices = index_names or settings.site_types[site.type].change_indices
    todo = [i for i in indices if force or not storage.exists(baseline_key(site.id, i, season))]
    if not todo:
        log.info("baselines exist; skipping (use --force to rebuild)")
        return {"site_id": site.id, "season": season, "status": "skipped"}
    months = (site.seasons or settings.seasons)[season]

    with tracker.step("search"):
        if items_by_tile is None:
            items_by_tile = search_items(provider, site.tiles, datetime(min(bl.years), 1, 1),
                                         datetime(max(bl.years), 12, 31, 23, 59, 59), bl.max_scene_cloud,
                                         Path(settings.work_dir) / "stac_cache")
        dates = pick_dates(items_by_tile, months, bl.max_dates_per_year)
    if not dates:
        raise RuntimeError(f"No scenes for {site.id} {season} baseline")
    log.info("baseline dates", extra={"n_dates": len(dates), "first": dates[0][0], "last": dates[-1][0]})

    tmp = Path(settings.work_dir) / "tmp" / f"baseline_{site.id}_{season}"
    tmp.mkdir(parents=True, exist_ok=True)
    gbox, aoi_geom = site_grid(read_aoi(site.aoi), cfg.resolution)
    spectral = bands_for(todo)
    bands = spectral + ["scl"]
    writers = {i: BlockWriter(tmp / f"{i}.tif", gbox, "float32", np.nan, count=3,
                              band_names=["median", "robust_std", "count"]) for i in todo}
    n = len(dates)
    with tracker.step("blocks"):
        for ys, xs, bg in iter_blocks(gbox, bl.block_size):
            aoi_b = aoi_mask(bg, aoi_geom)
            shape = tuple(bg.shape)
            if not aoi_b.any():
                empty = np.full(shape, np.nan, np.float32)
                for i in todo:
                    for band in (1, 2, 3):
                        writers[i].write(empty, ys, xs, band)
                continue
            stack = {i: np.full((n, *shape), np.nan, np.float32) for i in todo}
            for di, (_, its) in enumerate(dates):
                for item in its:
                    if not intersects(item.geometry, bg):
                        continue
                    raw = loader(item, provider, bands, bg, cfg.read_threads)
                    clear = clear_mask(raw["scl"], cfg.valid_scl, cfg.cloud_dilate_px) & aoi_b
                    if clear.any():
                        refl = {b: to_reflectance(item, provider, b, raw[b]) for b in spectral}
                        for i in todo:
                            v = INDICES[i].fn(refl)
                            layer = stack[i][di]
                            fill = clear & np.isnan(layer) & np.isfinite(v)
                            layer[fill] = v[fill]
                        del refl
                    del raw, clear
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)   # all-NaN pixels -> NaN, fine
                for i in todo:
                    s = stack.pop(i)
                    med = np.nanmedian(s, axis=0)
                    np.subtract(s, med, out=s)
                    np.abs(s, out=s)
                    mad = np.nanmedian(s, axis=0) * np.float32(1.4826)
                    cnt = np.isfinite(s).sum(axis=0).astype(np.float32)
                    for arr in (med, mad, cnt):
                        arr[~aoi_b] = np.nan
                    writers[i].write(med, ys, xs, 1)
                    writers[i].write(mad, ys, xs, 2)
                    writers[i].write(cnt, ys, xs, 3)
                    del s, med, mad, cnt
            gc.collect()

    out = {}
    with tracker.step("upload"):
        for i in todo:
            cog = writers[i].finalize(tmp / f"{i}_cog.tif")
            out[i] = storage.put_file(cog, baseline_key(site.id, i, season))
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    res = {"site_id": site.id, "season": season, "status": "ok", "outputs": out, "n_dates": n,
           "seconds": round(time.perf_counter() - t0, 1), "peak_rss_mb": round(peak_rss_mb(), 1),
           "timings": tracker.timings}
    log.info("baseline done", extra=res)
    return res
