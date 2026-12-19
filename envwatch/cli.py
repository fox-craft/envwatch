"""envwatch command line.

  envwatch run       [--period 2026-11] [--site kakamega ...] [--workers 2] [--force] [--inline]
  envwatch baseline  --site kakamega --season dry|wet|all [--index EVI] [--force]
  envwatch registry  --grid s2_grid.parquet [--write]
  envwatch status    [--run RUN_ID]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from .config import Settings, load_sites


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="envwatch")
    ap.add_argument("--config", default="config/settings.yaml")
    ap.add_argument("--sites", default="config/sites.yaml")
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

    a = ap.parse_args(argv)
    settings = Settings.load(a.config)
    sites = load_sites(a.sites)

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
