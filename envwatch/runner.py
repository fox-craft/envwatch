"""Run orchestration: one STAC search for the whole run, then sites processed
sequentially or in N isolated processes.

Why processes and not Dask/threads for sites:
  * each site runs in a fresh `spawn`ed process that exits when the site is
    done -> every byte (numpy, GDAL block cache, fragmentation) goes back to the OS;
  * a crash or OOM-kill in one site can't take down the run (we see exit code -9,
    record it, and carry on);
  * concurrency is capped by a memory estimate, not by CPU count.
Inside a site, network reads are parallelised with threads (I/O-bound)."""
from __future__ import annotations

import json
import logging
import multiprocessing as mp
import os
import socket
import sys
import time
import uuid
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path

from . import alerts_dataset
from .catalog import register
from .config import Settings, Site
from .db import DB
from .indices import INDICES
from .layout import stac_item_key
from .monitoring import bind, ping, post_json, setup_logging
from .pipeline import period_bounds, process_site
from .providers import get_provider
from .search import search_items
from .storage import make_storage

log = logging.getLogger("envwatch.runner")


def previous_month(today: date | None = None) -> str:
    first = (today or date.today()).replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def estimate_site_mem_mb(settings: Settings, site: Site) -> float:
    from .geo import read_aoi, site_grid
    cfg = settings.run
    stype = settings.site_types[site.type]
    gbox, _ = site_grid(read_aoi(site.aoi), cfg.resolution)
    n_px = gbox.shape[0] * gbox.shape[1]
    blk = min(cfg.block_size ** 2, n_px)
    n_bands = 7
    per_block = blk * (n_bands * 2 + n_bands * 4 + len(stype.indices) * 4 * 5)
    patches = n_px * (1 + 4 + 4 + 4) if stype.change_indices else 0   # class, delta, labels
    return 450 + 256 + (per_block + patches) / 1e6                       # interpreter+libs, GDAL cache


def plan_workers(settings: Settings, sites: list[Site], requested: int | None) -> int:
    want = requested or settings.run.workers
    est = max(estimate_site_mem_mb(settings, s) for s in sites)
    by_mem = int(settings.run.memory_budget_gb * 1024 // est)
    w = max(1, min(want, by_mem, os.cpu_count() or 1, len(sites)))
    log.info("worker plan", extra={"requested": want, "est_site_mb": round(est), "workers": w,
                                   "budget_gb": settings.run.memory_budget_gb})
    return w


def _worker(settings: Settings, site: Site, period: str, items: dict, run_id: str,
            result_path: str, log_file: str) -> None:
    setup_logging(Path(log_file))
    r = process_site(settings, site, period, items, run_id)
    tmp = Path(result_path + ".part")
    tmp.write_text(json.dumps(r, default=str))
    tmp.rename(result_path)          # atomic: parent never reads half a file


def run_month(settings: Settings, sites: list[Site], period: str | None = None,
              workers: int | None = None, force: bool = False, inline: bool = False) -> int:
    period = period or previous_month()
    run_id = f"{period}-{uuid.uuid4().hex[:8]}"
    work = Path(settings.work_dir)
    log_file = work / "logs" / f"run_{run_id}.jsonl"
    setup_logging(log_file)
    bind(run_id=run_id, period=period)
    db = DB(settings.db_url)
    storage = make_storage(settings.storage)
    provider = get_provider(settings.provider)
    ping(settings.healthcheck_url, "/start")
    db.start_run(run_id, "monthly", period, len(sites), socket.gethostname(),
                 {"run": asdict(settings.run), "provider": settings.provider})
    t0 = time.perf_counter()

    todo = [s for s in sites if force or not db.done(s.id, period)]
    for s in sites:
        if s not in todo:
            db.record_site(run_id, {"site_id": s.id, "status": "skipped", "error": "already processed"})
    log.info("run start", extra={"n_sites": len(sites), "n_todo": len(todo)})

    # ONE remote search for every tile of every site, whole month (window logic is local)
    start, end = period_bounds(period)
    by_tile = search_items(provider, [t for s in todo for t in s.tiles], start, end,
                           settings.run.max_scene_cloud, work / "stac_cache")
    tasks = [(s, {t: [i.to_dict() for i in by_tile.get(t, [])] for t in s.tiles}) for s in todo]

    n_ok = n_failed = 0
    stac_items: list[dict] = []
    alerts: list[dict] = []

    def handle(r: dict):
        nonlocal n_ok, n_failed
        ok = r["status"] in ("ok", "no_baseline", "no_scenes")
        n_ok += ok
        n_failed += not ok
        db.record_site(run_id, r)
        if r.get("stats_rows"):
            db.upsert_stats(r["stats_rows"])
        for it in r.get("stac_items", []):
            storage.put_bytes(json.dumps(it).encode(), stac_item_key(it["collection"], it["id"]))
            stac_items.append(it)
        for row in r.get("stats_rows", []):
            if (row.get("loss_ha") or 0) >= settings.alert_min_loss_ha:
                alerts.append({k: row.get(k) for k in ("site_id", "period", "index_name", "loss_ha",
                                                        "n_loss_patches", "largest_loss_patch_ha")})
        log.info("site finished", extra={"site": r["site_id"], "status": r["status"],
                                         "seconds": r.get("seconds"), "peak_rss_mb": r.get("peak_rss_mb"),
                                         "failed_step": r.get("failed_step"), "error": r.get("error")})

    if inline or not settings.run.isolate_sites:
        for site, items in tasks:
            handle(process_site(settings, site, period, items, run_id))
    elif tasks:
        n_workers = plan_workers(settings, [s for s, _ in tasks], workers)
        ctx = mp.get_context("spawn")
        res_dir = work / "results" / run_id
        res_dir.mkdir(parents=True, exist_ok=True)
        pending, running = list(tasks), {}
        while pending or running:
            while pending and len(running) < n_workers:
                site, items = pending.pop(0)
                rp = res_dir / f"{site.id}.json"
                p = ctx.Process(target=_worker, name=f"site-{site.id}",
                                args=(settings, site, period, items, run_id, str(rp), str(log_file)))
                p.start()
                running[site.id] = (p, time.monotonic(), rp)
            for sid, (p, ts, rp) in list(running.items()):
                if p.is_alive():
                    if time.monotonic() - ts > settings.run.site_timeout_s:
                        p.terminate()
                        p.join(10)
                        handle({"site_id": sid, "status": "timeout",
                                "error": f"exceeded {settings.run.site_timeout_s}s"})
                        del running[sid]
                    continue
                p.join()
                if rp.exists():
                    handle(json.loads(rp.read_text()))
                else:
                    hint = " (killed: likely out of memory)" if p.exitcode in (-9, 137) else ""
                    handle({"site_id": sid, "status": "crashed", "error": f"exit code {p.exitcode}{hint}"})
                del running[sid]
            time.sleep(0.2)

    register(settings.stac_api_url, stac_items, {k: v.description for k, v in INDICES.items()})
    if stac_items:
        try:                       # a read index only: `envwatch alerts-index` rebuilds it
            alerts_dataset.build_month(storage, period)
        except Exception:
            log.exception("alerts partition not written", extra={"period": period})
    status = db.finish_run(run_id, n_ok, n_failed)
    secs = round(time.perf_counter() - t0, 1)
    summary = {"run_id": run_id, "status": status, "ok": n_ok, "failed": n_failed, "seconds": secs,
               "alerts": alerts}
    (work / "logs" / f"run_{run_id}_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    log.info("run done", extra=summary)
    if alerts:
        post_json(settings.alert_webhook, {"text": f"envwatch {period}: change detected at "
                                                   f"{len(alerts)} site/index pairs", "alerts": alerts})
    ping(settings.healthcheck_url, "" if n_failed == 0 else "/fail", json.dumps(summary, default=str))
    return 0 if n_failed == 0 else 1
