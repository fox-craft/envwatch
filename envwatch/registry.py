"""Build the site -> Sentinel-2 tile registry offline from the MGRS tiling grid.

Adjacent S2 tiles overlap by ~10 km, so an AOI near a tile edge is often
fully inside two tiles. We keep the *minimum* set of tiles that covers the AOI
(greedy set cover), which directly cuts scenes searched and bytes read.

Grid source: ESA's Sentinel-2 tiling grid KML, converted once to GeoParquet:
  ogr2ogr -f Parquet s2_grid.parquet S2A_OPER_GIP_TILPAR_MPC__20151209T095117_V20150622T000000_21000101T000000_B00.kml
(the tile code is in the `Name` field)."""
from __future__ import annotations

import geopandas as gpd
from shapely.ops import unary_union

from .geo import read_aoi, utm_epsg


def tiles_for_aoi(aoi_path: str, grid: gpd.GeoDataFrame, name_col: str = "Name",
                  min_cover: float = 0.995) -> list[dict]:
    aoi = read_aoi(aoi_path)
    c = aoi.centroid.coords[0]
    epsg = utm_epsg(c[0], c[1])
    aoi_m = gpd.GeoSeries([aoi.geom], crs=4326).to_crs(epsg).iloc[0]
    cands = grid[grid.intersects(aoi.geom)].to_crs(epsg)
    pieces = {r[name_col]: r.geometry.intersection(aoi_m) for _, r in cands.iterrows()}
    total = aoi_m.area
    chosen, covered = [], None
    while pieces:
        def gain(t):
            g = pieces[t]
            return (g.difference(covered).area if covered is not None else g.area)
        best = max(pieces, key=gain)
        g = gain(best)
        if g / total < 0.001:
            break
        chosen.append({"tile": best, "aoi_share": round(pieces[best].area / total, 4)})
        covered = pieces[best] if covered is None else unary_union([covered, pieces[best]])
        del pieces[best]
        if covered.area / total >= min_cover:
            break
    return chosen
