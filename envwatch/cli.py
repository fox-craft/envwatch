"""envwatch command line.

  envwatch run       [--period 2026-11] [--site kakamega ...] [--workers 2] [--force] [--inline]
  envwatch baseline  --site kakamega --season dry|wet|all [--index EVI] [--force]
  envwatch sites-publish BOUNDARIES --name-field NAME [--ref-field FID]
  envwatch sites
  envwatch export DIR [--site ...] [--period ...]   /   envwatch import DIR
  envwatch alerts-index [--period ...]
  envwatch registry  --grid s2_grid.parquet [--write]
  envwatch status    [--run RUN_ID]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml

from .config import Settings, load_sites


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="envwatch")
    ap.add_argument("--config", default=os.environ.get("ENVWATCH_CONFIG") or "config/settings.yaml")
    ap.add_argument("--sites", help="use this sites.yaml instead of the site register")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="monthly change detection")
    r.add_argument("--period", help="YYYY-MM (default: previous month)")
    r.add_argument("--site", nargs="*", help="subset of site ids")
    r.add_argument("--workers", type=int)
    r.add_argument("--force", action="store_true", help="reprocess sites already done for this period")
    r.add_argument("--inline", action="store_true", help="no subprocesses (debugging)")

    b = sub.add_parser("baseline", help="build seasonal baselines (one-off)")
    b.add_argument("--site", nargs="*")
    b.add_argument("--season", default="all")
    b.add_argument("--index", nargs="*")
    b.add_argument("--force", action="store_true")

    g = sub.add_parser("registry", help="compute minimal S2 tile set per site")
    g.add_argument("--grid", required=True)
    g.add_argument("--write", action="store_true", help="update sites.yaml in place")

    s = sub.add_parser("status", help="recent runs / per-site results")
    s.add_argument("--run")

    sub.add_parser("reindex", help="register every stored STAC item with the STAC API again")

    sub.add_parser("sites", help="list the sites a run would process")

    ai = sub.add_parser("alerts-index", help="rebuild the monthly alert partitions from the stored results")
    ai.add_argument("--period", nargs="*", help="YYYY-MM months (default: all)")

    rc = sub.add_parser("recalibrate", help="apply settings' alert types to the results already stored")
    rc.add_argument("--site", nargs="*", help="subset of site ids (default: all)")
    rc.add_argument("--period", nargs="*", help="YYYY-MM months (default: all)")

    ex = sub.add_parser("export", help="write finished results to a folder, to import on another envwatch")
    ex.add_argument("out")
    ex.add_argument("--site", nargs="*", help="subset of site ids (default: all)")
    ex.add_argument("--period", nargs="*", help="YYYY-MM months (default: all); baselines are always included")

    im = sub.add_parser("import", help="load a folder written by export")
    im.add_argument("source")

    i = sub.add_parser("sites-publish", help="write the site register (GeoParquet) from a boundary file")
    i.add_argument("source", help="shapefile, GeoJSON, GeoPackage or GeoParquet, one feature per site")
    i.add_argument("--name-field", default="name")
    i.add_argument("--ref-field", help="numeric id field, published as envwatch:site_ref")
    i.add_argument("--tiles-field", default="grid_codes", help="comma-separated Sentinel-2 tile codes")
    i.add_argument("--type", default="forest", help="site type from settings.yaml")

    a = ap.parse_args(argv)
    settings = Settings.load(a.config)

    if a.cmd == "sites-publish":
        from .sites import publish
        if not settings.sites_source:
            print("sites_source (ENVWATCH_SITES_SOURCE) is not set", file=sys.stderr)
            return 2
        publish(settings, a.source, settings.sites_source, a.name_field, a.ref_field, a.tiles_field, a.type)
        return 0

    if a.cmd == "alerts-index":
        from . import alerts_dataset
        from .storage import make_storage
        storage = make_storage(settings.storage)
        for period in a.period or alerts_dataset.periods(storage):
            print(f"{period}: {alerts_dataset.build_month(storage, period)} alerts")
        return 0

    if a.cmd == "import":
        from .transfer import import_results
        return import_results(settings, Path(a.source))

    if a.cmd == "reindex":
        from .catalog import register
        from .indices import INDICES
        from .storage import make_storage
        if not settings.stac_api_url:
            print("stac_api_url (ENVWATCH_STAC_API_URL) is not set", file=sys.stderr)
            return 2
        storage = make_storage(settings.storage)
        items = [json.loads(storage.get_bytes(k)) for k in storage.list_keys("stac/") if k.endswith(".json")]
        failed = register(settings.stac_api_url, items, {k: v.description for k, v in INDICES.items()})
        print(f"registered {len(items) - failed} of {len(items)} items")
        return 1 if failed else 0

    if a.sites or not settings.sites_source or a.cmd == "registry":
        a.sites = a.sites or "config/sites.yaml"
        sites = load_sites(a.sites)
    else:
        from .sites import load_register
        sites = load_register(settings, settings.sites_source)

    if a.cmd in ("run", "baseline", "export", "recalibrate") and a.site:
        unknown = sorted(set(a.site) - {s.id for s in sites})
        if unknown:
            print(f"Unknown site id(s): {', '.join(unknown)}. List them with `envwatch sites`.", file=sys.stderr)
            return 2

    if a.cmd == "export":
        from .transfer import export_results
        ids = a.site or [s.id for s in sites]
        return export_results(settings, Path(a.out), ids, a.period, settings.sites_source)

    if a.cmd == "sites":
        for s in sites:
            print(f"{s.id:24} {s.type:10} ref={s.ref} tiles={','.join(s.tiles)}")
        return 0

    if a.cmd == "recalibrate":
        from .monitoring import setup_logging
        from .recalibrate import recalibrate
        from .storage import make_storage
        setup_logging(Path(settings.work_dir) / "logs" / "recalibrate.jsonl")
        print(json.dumps(recalibrate(settings, make_storage(settings.storage), a.site, a.period)))
        return 0

    if a.cmd == "run":
        from .runner import run_month
        sel = [x for x in sites if not a.site or x.id in a.site]
        return run_month(settings, sel, a.period, a.workers, a.force, a.inline)

    if a.cmd == "baseline":
        from .baseline import build_baseline
        from .monitoring import setup_logging
        setup_logging(Path(settings.work_dir) / "logs" / "baselines.jsonl")
        rc = 0
        for site in [x for x in sites if not a.site or x.id in a.site]:
            seasons = list((site.seasons or settings.seasons)) if a.season == "all" else [a.season]
            for season in seasons:
                try:
                    build_baseline(settings, site, season, a.index, force=a.force)
                except Exception:
                    import logging
                    logging.getLogger("envwatch.baseline").exception("baseline failed",
                                                                     extra={"site": site.id, "season": season})
                    rc = 1
        return rc

    if a.cmd == "registry":
        import geopandas as gpd
        from .registry import tiles_for_aoi
        grid = gpd.read_parquet(a.grid) if a.grid.endswith(".parquet") else gpd.read_file(a.grid)
        raw = yaml.safe_load(Path(a.sites).read_text())
        for site, d in zip(sites, raw["sites"]):
            t = tiles_for_aoi(site.aoi, grid)
            print(f"{site.id}: {t}")
            d["tiles"] = [x["tile"] for x in t]
        if a.write:
            Path(a.sites).write_text(yaml.safe_dump(raw, sort_keys=False))
        return 0

    if a.cmd == "status":
        from .db import DB
        db = DB(settings.db_url)
        rows = db.site_runs_for(a.run) if a.run else db.recent_runs()
        print(json.dumps(rows, indent=2, default=str))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
