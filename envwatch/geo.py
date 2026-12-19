"""Deterministic site grids, AOI masks and block iteration.

The site GeoBox is snapped to a fixed UTM grid, so the baseline and every monthly
product share exactly the same pixel grid. That lets us read a baseline block by
simple window offsets (no reprojection) and lets users swipe/stack months directly.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Iterator

import numpy as np
from odc.geo.geobox import GeoBox
from odc.geo.geom import Geometry
from rasterio.features import geometry_mask
from shapely.geometry import shape, mapping
from shapely.ops import unary_union


def utm_epsg(lon: float, lat: float) -> int:
    zone = int((lon + 180) // 6) + 1
    return (32600 if lat >= 0 else 32700) + zone


@lru_cache(maxsize=64)
def read_aoi(path: str) -> Geometry:
    """Load an AOI (GeoJSON or GeoParquet, any CRS) as a single EPSG:4326 geometry."""
    import geopandas as gpd
    gdf = gpd.read_parquet(path) if path.endswith(".parquet") else gpd.read_file(path)
    if gdf.crs is None:
        gdf = gdf.set_crs(4326)
    gdf = gdf.to_crs(4326)
    geom = unary_union([g for g in gdf.geometry if g is not None]).buffer(0)
    return Geometry(mapping(geom), crs="EPSG:4326")


def site_grid(aoi_4326: Geometry, resolution: float) -> tuple[GeoBox, Geometry]:
    c = aoi_4326.centroid.coords[0]
    crs = f"EPSG:{utm_epsg(c[0], c[1])}"
    aoi = aoi_4326.to_crs(crs)
    # anchor defaults to pixel-edge alignment at multiples of the resolution -> stable grid
    gbox = GeoBox.from_geopolygon(aoi, resolution=resolution, crs=crs)
    return gbox, aoi


def aoi_mask(gbox: GeoBox, aoi: Geometry) -> np.ndarray:
    """True inside the AOI."""
    geom = aoi.to_crs(gbox.crs).geom
    return geometry_mask([geom], out_shape=tuple(gbox.shape), transform=gbox.affine,
                         invert=True, all_touched=False)


def iter_blocks(gbox: GeoBox, block: int) -> Iterator[tuple[slice, slice, GeoBox]]:
    ny, nx = gbox.shape
    for y0 in range(0, ny, block):
        for x0 in range(0, nx, block):
            ys, xs = slice(y0, min(y0 + block, ny)), slice(x0, min(x0 + block, nx))
            yield ys, xs, gbox[ys, xs]


def footprint(item_geometry: dict, crs) -> Geometry:
    return Geometry(item_geometry, crs="EPSG:4326").to_crs(crs)


def intersects(item_geometry: dict, gbox: GeoBox) -> bool:
    return footprint(item_geometry, gbox.crs).intersects(gbox.extent)
