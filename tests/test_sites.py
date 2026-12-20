from pathlib import Path

import geopandas as gpd
from shapely.geometry import box

from envwatch.config import Settings
from envwatch.sites import load_register, publish
from envwatch.tiles import complete_tiles, footprint


def test_footprint_matches_known_tiles():
    assert footprint("36NWK") == (32636, box(500_000, 390_200, 609_800, 500_000))
    assert footprint("MGRS-35MRV") == (32735, box(800_000, 9_890_200, 909_800, 10_000_000))


def test_missing_tile_is_added():
    site = box(33.9, 3.8, 34.1, 3.9)          # straddles the eastern edge of 36NWK
    codes, share = complete_tiles(site, ["36NWK"])
    assert codes == ["36NWK", "36NXK"] and share < 0.999
    assert complete_tiles(site, codes)[0] == codes


def test_publish_then_load(tmp_path: Path):
    source = tmp_path / "forests.geojson"
    gpd.GeoDataFrame({"NAME": ["Kalinzu Forest"], "FID": [638], "grid_codes": ["35MRV"]},
                     geometry=[box(30.05, -0.45, 30.15, -0.35)], crs=4326).to_file(source, driver="GeoJSON")
    settings = Settings.load(Path(__file__).parents[1] / "config" / "settings.yaml")
    settings.work_dir = str(tmp_path / "work")
    uri = str(tmp_path / "register.parquet")
    publish(settings, str(source), uri, "NAME", "FID", "grid_codes", "forest")
    [site] = load_register(settings, uri)
    assert (site.id, site.ref, site.tiles, site.seasons) == ("kalinzu_forest", 638, ["35MRV"], None)
    assert Path(site.aoi).exists()
