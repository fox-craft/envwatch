"""Monthly processing of ONE site. Memory is bounded by `block_size`, not by the
size of the forest: every block is read, computed, written to disk and freed
before the next one starts."""
from __future__ import annotations

import calendar
import gc
import io
import logging
import time
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
import pystac
import rasterio
from rasterio.windows import Window

from .alert_types import classify_patches, detection_pixels, previous_period, revision, rules_for
from .catalog import monthly_item
from .change import LOSS, classify, extract_patches
from .config import Settings, Site
from .geo import aoi_mask, intersects, iter_blocks, read_aoi, site_grid
from .indices import INDICES, bands_for
from .layout import baseline_key, monthly_keys
from .masking import clear_mask
from .monitoring import StepTracker, bind, format_exc, peak_rss_mb
from .providers import get_provider
from .reader import configure_gdal, get_loader, to_reflectance
from .selection import select_scenes
from .stats import StreamingStats
from .storage import BlockWriter, make_storage

log = logging.getLogger("envwatch.pipeline")


def period_bounds(period: str) -> tuple[datetime, datetime]:
    y, m = map(int, period.split("-"))
    last = calendar.monthrange(y, m)[1]
    return datetime(y, m, 1), datetime(y, m, last, 23, 59, 59)


class BaselineReader:
    """Reads baseline windows. Same grid as the site (by construction) -> plain
    window offsets; falls back to an on-the-fly warp if someone changed the grid."""

    def __init__(self, path: str, gbox):
        self.ds = rasterio.open(path)
        self.vrt = None
        same = (self.ds.crs == rasterio.crs.CRS.from_user_input(str(gbox.crs))
                and self.ds.transform.almost_equals(gbox.affine)
                and (self.ds.height, self.ds.width) == tuple(gbox.shape))
        if not same:
            from rasterio.vrt import WarpedVRT
            log.warning("baseline grid differs from site grid; warping", extra={"path": path})
            self.vrt = WarpedVRT(self.ds, crs=str(gbox.crs), transform=gbox.affine,
                                 width=gbox.shape[1], height=gbox.shape[0])

    def read(self, ys: slice, xs: slice) -> tuple[np.ndarray, np.ndarray]:
        src = self.vrt or self.ds
        win = Window(xs.start, ys.start, xs.stop - xs.start, ys.stop - ys.start)
        arr = src.read([1, 2], window=win, out_dtype="float32")
        return arr[0], arr[1]

    def close(self):
        if self.vrt:
            self.vrt.close()
        self.ds.close()


def process_site(settings: Settings, site: Site, period: str, items_by_tile_raw: dict[str, list[dict]],
                 run_id: str, loader=None) -> dict:
    t_start = time.perf_counter()
    bind(run_id=run_id, site_id=site.id, period=period)
    tracker = StepTracker(log)
    result: dict = {"site_id": site.id, "status": "failed"}
    tmp = Path(settings.work_dir) / "tmp" / run_id / site.id
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        provider = get_provider(settings.provider)
        storage = make_storage(settings.storage)
        configure_gdal(storage.gdal_env())
        loader = loader or get_loader()
        cfg = settings.run
        stype = settings.site_types[site.type]
        _, end = period_bounds(period)
        season = settings.season_for(site, int(period[5:7]))

        # 1. scene selection (coarse SCL reads only) -------------------------
        with tracker.step("select"):
            items_by_tile = {t: [pystac.Item.from_dict(d) for d in v] for t, v in items_by_tile_raw.items()}
            aoi4326 = read_aoi(site.aoi)
            sel = select_scenes(items_by_tile, site.tiles, aoi4326, provider, cfg, end, loader)
        if not sel or not sel.items:
            result.update(status="no_scenes", error="no usable scene in any window")
            return result
        result["scenes"] = sel.details
        log.info("scenes selected", extra={"n": len(sel.items), "window_days": sel.window_days,
                                           "expected_clear": round(sel.expected_clear_fraction, 3)})

        # 2. grid, writers, baselines -----------------------------------------
        with tracker.step("prepare"):
            gbox, aoi_geom = site_grid(aoi4326, cfg.resolution)
            px_ha = (cfg.resolution ** 2) / 10_000
            indices = list(stype.indices)
            spectral = bands_for(indices)
            bands = spectral + ["scl"]
            baselines: dict[str, BaselineReader] = {}
            for idx in stype.change_indices:
                key = baseline_key(site.id, idx, season)
                if storage.exists(key):
                    baselines[idx] = BaselineReader(storage.gdal_path(key), gbox)
                else:
                    log.warning("baseline missing; index stored without change detection",
                                extra={"index": idx, "season": season, "key": key})
            w_idx = {i: BlockWriter(tmp / f"{i}.tif", gbox, "float32", np.nan) for i in indices}
            w_delta = {i: BlockWriter(tmp / f"{i}_delta.tif", gbox, "float32", np.nan) for i in baselines}
            w_cls = {i: BlockWriter(tmp / f"{i}_class.tif", gbox, "uint8", 0) for i in baselines}
            stats = {i: StreamingStats() for i in indices}
            log.info("grid", extra={"shape": list(gbox.shape), "crs": str(gbox.crs),
                                    "blocks": len(list(iter_blocks(gbox, cfg.block_size)))})

        # 3. block loop: read -> mask -> index -> mosaic -> change -> write -> free
        with tracker.step("blocks"):
            for ys, xs, bg in iter_blocks(gbox, cfg.block_size):
                aoi_b = aoi_mask(bg, aoi_geom)
                shape = tuple(bg.shape)
                acc = {i: np.full(shape, np.nan, np.float32) for i in indices}
                if aoi_b.any():
                    for item in sel.items:            # ordered best-first: first clear pixel wins
                        if not intersects(item.geometry, bg):
                            continue
                        raw = loader(item, provider, bands, bg, cfg.read_threads)
                        clear = clear_mask(raw["scl"], cfg.valid_scl, cfg.cloud_dilate_px) & aoi_b
                        if clear.any():
                            refl = {b: to_reflectance(item, provider, b, raw[b]) for b in spectral}
                            for i in indices:
                                v = INDICES[i].fn(refl)
                                fill = clear & np.isnan(acc[i]) & np.isfinite(v)
                                acc[i][fill] = v[fill]
                                del v, fill
                            del refl
                        del raw, clear
                        if not any((np.isnan(acc[i]) & aoi_b).any() for i in indices):
                            break                     # block fully filled -> skip gap-fill reads
                for i in indices:
                    acc[i][~aoi_b] = np.nan
                    w_idx[i].write(acc[i], ys, xs)
                    if i in baselines:
                        bmed, bstd = baselines[i].read(ys, xs)
                        delta, cls = classify(acc[i], bmed, bstd, aoi_b, settings.rule(i))
                        w_delta[i].write(delta, ys, xs)
                        w_cls[i].write(cls, ys, xs)
                        stats[i].update(aoi_b, acc[i], bmed, delta, cls)
                        del bmed, bstd, delta, cls
                    else:
                        stats[i].update(aoi_b, acc[i])
                del acc, aoi_b
                gc.collect()
            for b in baselines.values():
                b.close()

        # 4. COGs + change patches -------------------------------------------
        outputs: dict[str, dict[str, str]] = {}
        rows, items = [], []
        with tracker.step("finalize"):
            cogs = {}
            for i in indices:
                cogs[(i, "index")] = w_idx[i].finalize(tmp / f"{i}_cog.tif")
            for i in baselines:
                cogs[(i, "delta")] = w_delta[i].finalize(tmp / f"{i}_delta_cog.tif")
                cogs[(i, "class")] = w_cls[i].finalize(tmp / f"{i}_class_cog.tif", categorical=True)

        patch_info: dict[str, dict] = {}
        with tracker.step("patches"):
            for i in baselines:
                with rasterio.open(cogs[(i, "class")]) as c, rasterio.open(cogs[(i, "delta")]) as d:
                    cls_full, delta_full = c.read(1), d.read(1)
                    index_full = None
                    if any(r.measure == "decline_percent" for _, r in rules_for(settings.alert_types, site.type, i)):
                        with rasterio.open(cogs[(i, "index")]) as v:
                            index_full = v.read(1)
                    mmu = detection_pixels(settings.alert_types, site.type, i, settings.rule(i).mmu_pixels, px_ha)
                    gdf = extract_patches(cls_full, delta_full, c.transform, c.crs, mmu, px_ha, index_full)
                del cls_full, delta_full, index_full
                # NEMA triggers; types that need two months look at last month's patches
                before_key = monthly_keys(site.id, i, previous_period(period))["patches"]
                before = None
                if storage.exists(before_key):
                    before = gpd.read_parquet(io.BytesIO(storage.get_bytes(before_key)))
                aoi_ha = stats[i].result(px_ha)["aoi_area_ha"]
                gdf = classify_patches(gdf, settings.alert_types, site.type, i, aoi_ha, before, aoi_ha)
                ppath = tmp / f"{i}_patches.parquet"
                gdf.to_parquet(ppath)
                loss = gdf[gdf.direction == "loss"] if len(gdf) else gdf
                patch_info[i] = {"path": ppath, "n_loss_patches": int(len(loss)),
                                 "largest_loss_patch_ha": float(loss.area_ha.max()) if len(loss) else 0.0,
                                 "n_alerts": int(gdf.alert_type.notna().sum())}
                del gdf
                gc.collect()

        with tracker.step("upload"):
            bbox = aoi4326.boundingbox
            geom = aoi4326.json
            primary_dt = min(it.datetime for it in sel.items).replace(tzinfo=None)
            for i in indices:
                keys = monthly_keys(site.id, i, period)
                out = {"index": storage.put_file(cogs[(i, "index")], keys["index"])}
                assets = {"data": {"href": out["index"], "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                                   "roles": ["data"], "title": f"{i} {period}"}}
                if i in baselines:
                    out["delta"] = storage.put_file(cogs[(i, "delta")], keys["delta"])
                    out["class"] = storage.put_file(cogs[(i, "class")], keys["class"])
                    out["patches"] = storage.put_file(patch_info[i]["path"], keys["patches"])
                    assets["delta"] = {"href": out["delta"], "type": assets["data"]["type"], "roles": ["data"],
                                       "title": f"{i} minus {season} baseline median"}
                    assets["change_class"] = {"href": out["class"], "type": assets["data"]["type"],
                                              "roles": ["data"],
                                              "title": "0 outside, 1 stable, 2 loss, 3 gain, 4 no observation"}
                    assets["patches"] = {"href": out["patches"], "type": "application/vnd.apache.parquet",
                                         "roles": ["data"], "title": "Change polygons (GeoParquet)"}
                outputs[i] = out
                s = stats[i].result(px_ha)
                s.update({k: v for k, v in patch_info.get(i, {}).items() if k != "path"})
                rows.append({"site_id": site.id, "period": period, "index_name": i, "season": season,
                             "scene_dates": sorted({it.datetime.strftime("%Y-%m-%d") for it in sel.items}),
                             "scene_ids": [it.id for it in sel.items], "cog_href": out["index"],
                             "run_id": run_id, **s})
                item = monthly_item(site, i, period, season, bbox, geom, primary_dt, assets, s,
                                    gbox.crs.epsg, tuple(gbox.shape), gbox.affine, run_id)
                if i in baselines:
                    item["properties"]["envwatch:alerts_rev"] = revision(settings.alert_types)
                items.append(item)

        result.update(status="ok" if baselines or not stype.change_indices else "no_baseline",
                      outputs=outputs, stats_rows=rows, stac_items=items)
        return result
    except Exception as e:
        log.exception("site failed", extra={"failed_step": tracker.current})
        result.update(status="failed", failed_step=tracker.current, error=f"{type(e).__name__}: {e}",
                      traceback=format_exc())
        return result
    finally:
        result["seconds"] = round(time.perf_counter() - t_start, 2)
        result["peak_rss_mb"] = round(peak_rss_mb(), 1)
        result["timings"] = tracker.timings
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
        gc.collect()
