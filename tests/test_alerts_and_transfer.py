import json
from pathlib import Path

import geopandas as gpd
from shapely.geometry import box

from envwatch import alerts_dataset
from envwatch.config import Settings
from envwatch.db import DB
from envwatch.storage import make_storage
from envwatch.transfer import export_results, import_results


def _settings(root: Path) -> Settings:
    s = Settings.load(Path(__file__).parents[1] / "config" / "settings.yaml")
    s.storage.backend, s.storage.local_root = "local", str(root / "data")
    s.db_url, s.stac_api_url = f"sqlite:///{root}/envwatch.db", None
    root.mkdir(parents=True, exist_ok=True)
    return s


def _seed(settings: Settings, site: str, period: str):
    storage = make_storage(settings.storage)
    patches = gpd.GeoDataFrame({"direction": ["loss", "gain"], "patch_id": [1, 2], "area_ha": [3.0, 1.0],
                                "mean_delta": [-0.2, 0.2], "min_delta": [-0.3, 0.1]},
                               geometry=[box(30, 0, 30.001, 0.001), box(30.01, 0, 30.011, 0.001)], crs=4326)
    key = f"sites/{site}/alerts/{period[:4]}/{site}_evi_patches_{period}.parquet"
    tmp = Path(settings.storage.local_root).parent / "p.parquet"
    patches.to_parquet(tmp)
    href = storage.put_file(tmp, key)
    item = {"id": f"{site}_evi_{period}", "collection": "envwatch-evi-monthly",
            "properties": {"envwatch:period": period, "envwatch:site_id": site, "envwatch:site_name": site,
                           "envwatch:site_type": "forest", "envwatch:index": "EVI", "envwatch:site_ref": 7,
                           "envwatch:run_id": "r1"},
            "assets": {"patches": {"href": href}}}
    if storage.__class__.__name__ == "LocalStorage":
        item["assets"]["patches"]["href"] = str(Path(settings.storage.local_root).resolve() / key)
    storage.put_bytes(json.dumps(item).encode(), f"stac/envwatch-evi-monthly/{item['id']}.json")
    DB(settings.db_url).upsert_stats([{"site_id": site, "period": period, "index_name": "EVI", "loss_ha": 3.0}])


def test_month_partition_holds_every_site(tmp_path: Path):
    s = _settings(tmp_path)
    _seed(s, "a_forest", "2026-07")
    _seed(s, "b_forest", "2026-07")
    _seed(s, "a_forest", "2026-06")
    storage = make_storage(s.storage)
    assert alerts_dataset.periods(storage) == ["2026-06", "2026-07"]
    assert alerts_dataset.build_month(storage, "2026-07") == 4
    data = gpd.read_parquet(Path(s.storage.local_root) / alerts_dataset.partition_key("2026-07"))
    assert set(data.site_id) == {"a_forest", "b_forest"} and set(data.period) == {"2026-07"}


def test_export_then_import_selected_site(tmp_path: Path):
    src = _settings(tmp_path / "laptop")
    _seed(src, "a_forest", "2026-07")
    _seed(src, "b_forest", "2026-07")
    export_results(src, tmp_path / "bundle", ["a_forest"], None, None)
    assert not list((tmp_path / "bundle").rglob("b_forest*"))
    dst = _settings(tmp_path / "server")
    # hrefs in a local-folder store are absolute paths; S3 hrefs (the deployed case) need no rewrite
    for item in (tmp_path / "bundle" / "objects" / "stac").rglob("*.json"):
        item.write_text(item.read_text().replace(str(tmp_path / "laptop"), str(tmp_path / "server")))
    assert import_results(dst, tmp_path / "bundle") == 0
    assert DB(dst.db_url).done("a_forest", "2026-07") and not DB(dst.db_url).done("b_forest", "2026-07")
    assert (Path(dst.storage.local_root) / alerts_dataset.partition_key("2026-07")).exists()
