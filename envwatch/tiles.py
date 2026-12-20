"""Sentinel-2 tile footprints computed from the MGRS code itself (no grid file, no STAC search).

Used to check that the tile codes stored with a site really cover its boundary: a missing code would
silently leave part of the site without imagery."""
from __future__ import annotations

import geopandas as gpd
from shapely.geometry import box
from shapely.ops import unary_union

from .geo import utm_epsg

_COLUMNS = ("STUVWXYZ", "ABCDEFGH", "JKLMNPQR")   # indexed by zone % 3
_ROWS = "ABCDEFGHJKLMNPQRSTUV"
_BANDS = "CDEFGHJKLMNPQRSTUVWX"                   # 8 degrees each, from 80 S
TILE_M = 109_800                                  # tiles overlap: 100 km square + 9.8 km east and south


def footprint(code: str) -> tuple[int, object]:
    """'36NXH' -> (EPSG code, tile polygon in that UTM zone)."""
    code = code.upper().removeprefix("MGRS-")
    zone, band, column, row = int(code[:-3]), code[-3], code[-2], code[-1]
    north = band >= "N"
    easting = (_COLUMNS[zone % 3].index(column) + 1) * 100_000
    in_cycle = (_ROWS.index(row) - (5 if zone % 2 == 0 else 0)) % 20 * 100_000
    # row letters repeat every 2000 km: take the repeat closest to the middle of the latitude band
    middle = (-80 + 8 * _BANDS.index(band) + 4) * 111_000 + (0 if north else 10_000_000)
    northing = min((in_cycle + k * 2_000_000 for k in range(5)), key=lambda n: abs(n + 50_000 - middle))
    top = northing + 100_000
    return (32600 if north else 32700) + zone, box(easting, top - TILE_M, easting + TILE_M, top)


def _in_crs(code: str, epsg: int):
    src, poly = footprint(code)
    return gpd.GeoSeries([poly.segmentize(5_000)], crs=src).to_crs(epsg).iloc[0]


def _neighbours(codes: list[str], lon: float, lat: float) -> list[str]:
    """Every code in the zone(s) around the point whose footprint could touch the site."""
    zone = int((lon + 180) // 6) + 1
    bands = {_BANDS[min(max(int((lat + d + 80) // 8), 0), 19)] for d in (-1, 0, 1)}
    zones = {zone - 1, zone, zone + 1} | {int(c[:-3]) for c in codes}
    return [f"{z:02d}{b}{c}{r}" for z in zones for b in bands for c in _COLUMNS[z % 3] for r in _ROWS]


def complete_tiles(geometry, codes: list[str], min_cover: float = 0.999) -> tuple[list[str], float]:
    """Keep the stored codes and add only what is needed to cover the boundary (EPSG:4326 geometry).
    Returns (codes, share of the site covered by the stored codes alone)."""
    lon, lat = geometry.centroid.coords[0]
    epsg = utm_epsg(lon, lat)
    aoi = gpd.GeoSeries([geometry], crs=4326).to_crs(epsg).iloc[0]
    codes = sorted({c.upper().removeprefix("MGRS-") for c in codes})
    covered = unary_union([_in_crs(c, epsg) for c in codes]) if codes else box(0, 0, 0, 0)
    stored_share = aoi.intersection(covered).area / aoi.area
    if stored_share < min_cover:
        pool = {}
        for code in _neighbours(codes, lon, lat):
            src, poly = footprint(code)
            if code not in codes and gpd.GeoSeries([poly], crs=src).to_crs(4326).iloc[0].intersects(geometry):
                pool[code] = _in_crs(code, epsg)
        while pool and aoi.intersection(covered).area / aoi.area < min_cover:
            rest = aoi.difference(covered)
            best = max(sorted(pool), key=lambda c: pool[c].intersection(rest).area)
            if pool[best].intersection(rest).area == 0:
                break
            codes.append(best)
            covered = unary_union([covered, pool.pop(best)])
    return sorted(codes), stored_share
