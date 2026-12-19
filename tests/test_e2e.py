import json
import os
import sys
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
import yaml

sys.path.insert(0, str(Path(__file__).parent))
from fake import AOI, make_item  # noqa: E402

os.environ["ENVWATCH_LOADER"] = "fake:fake_load"
os.environ["PYTHONPATH"] = str(Path(__file__).parent) + os.pathsep + os.environ.get("PYTHONPATH", "")

from envwatch import runner  # noqa: E402
from envwatch.baseline import build_baseline  # noqa: E402
from envwatch.config import Settings, load_sites  # noqa: E402
from envwatch.db import DB  # noqa: E402


def setup(tmp: Path, workers=1, block=512):
    (tmp / "aoi").mkdir(parents=True, exist_ok=True)
    (tmp / "aoi" / "test.geojson").write_text(json.dumps(
        {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {}, "geometry": AOI}]}))
    sites = [{"id": f"forest{i}", "name": f"Forest {i}", "type": "forest", "aoi": "aoi/test.geojson",
              "tiles": ["36NYF"]} for i in range(3)]
    (tmp / "sites.yaml").write_text(yaml.safe_dump({"sites": sites}))
    cfg = yaml.safe_load(Path("config/settings.yaml").read_text())
    cfg.update(db_url=f"sqlite:///{tmp}/t.db", work_dir=str(tmp / "work"))
    cfg["storage"].update(backend="local", local_root=str(tmp / "data"))
    cfg["run"].update(block_size=block, workers=workers)
    (tmp / "settings.yaml").write_text(yaml.safe_dump(cfg))
    return Settings.load(tmp / "settings.yaml"), load_sites(tmp / "sites.yaml")


def baseline_items():
    items = []
    for y in (2022, 2023, 2024):
        for m, d in ((7, 5), (8, 9), (9, 13)):
            items.append(make_item("36NYF", datetime(y, m, d, 8), 5.0))
    return {"36NYF": items}


def month_items():
    return {"36NYF": [make_item("36NYF", datetime(2026, 11, 22, 8), 10.0),
                      make_item("36NYF", datetime(2026, 11, 27, 8), 30.0, tag="_cloudy"),
                      make_item("36NYF", datetime(2026, 11, 2, 8), 2.0)]}


def run(tmp: Path, inline: bool, workers: int):
    settings, sites = setup(tmp, workers)
    settings.seasons = {"dry": [7, 8, 9, 11], "wet": [1, 2, 3, 4, 5, 6, 10, 12]}
    for s in sites:
        r = build_baseline(settings, s, "dry", items_by_tile=baseline_items())
        assert r["status"] == "ok", r
    runner.search_items = lambda *a, **k: month_items()
    rc = runner.run_month(settings, sites, "2026-11", inline=inline, workers=workers)
    return rc, settings, sites


def check(tmp, settings):
    db = DB(settings.db_url)
    run = db.recent_runs(1)[0]
    sr = db.site_runs_for(run["run_id"])
    print(json.dumps([{k: r[k] for k in ("site_id", "status", "seconds", "peak_rss_mb", "error")} for r in sr],
                     default=str))
    with db.engine.connect() as c:
        rows = [dict(r._mapping) for r in c.exec_driver_sql("select * from site_monthly_stats")]
    evi = [r for r in rows if r["index_name"] == "EVI"]
    for r in evi:
        print({k: r[k] for k in ("site_id", "mean", "baseline_mean", "loss_ha", "gain_ha",
                                 "n_loss_patches", "largest_loss_patch_ha", "valid_pct", "scene_dates")})
        assert 20 <= r["loss_ha"] <= 30, r["loss_ha"]          # the 25 ha clearing
        assert r["n_loss_patches"] == 1
        assert r["gain_ha"] < 1
    cog = Path(settings.storage.local_root) / "sites/forest0/evi/2026/forest0_evi_2026-11.tif"
    with rasterio.open(cog) as ds:
        assert ds.overviews(1), "COG should have overviews"
        print("COG", ds.shape, ds.dtypes, ds.crs, ds.overviews(1))
    p = gpd.read_parquet(Path(settings.storage.local_root) /
                         "sites/forest0/alerts/2026/forest0_evi_patches_2026-11.parquet")
    print(p.drop(columns="geometry"))
    assert (Path(settings.storage.local_root) / "stac/envwatch-evi-monthly/forest0_evi_2026-11.json").exists()


def test_inline(tmp_path):
    rc, settings, _ = run(tmp_path, inline=True, workers=1)
    assert rc == 0
    check(tmp_path, settings)


def test_spawned_workers(tmp_path):
    rc, settings, _ = run(tmp_path, inline=False, workers=2)
    assert rc == 0
    check(tmp_path, settings)
