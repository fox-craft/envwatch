"""Streaming reads of Sentinel-2 COGs straight into numpy arrays for one window.

No scene is downloaded: GDAL issues HTTP range requests for only the internal
COG tiles that overlap the requested GeoBox. No Dask: odc-stac loads eagerly
with a small thread pool (network-bound work parallelises well with threads).
"""
from __future__ import annotations

import os

import numpy as np
import pystac
from odc.geo.geobox import GeoBox

from .providers import Provider, reflectance_scale_offset

_CONFIGURED = False

GDAL_DEFAULTS = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",   # don't list S3 "directories"
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff,.TIF,.jp2",
    "GDAL_HTTP_MULTIPLEX": "YES",                   # HTTP/2 multiplexing
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",    # fewer, larger range requests
    "GDAL_HTTP_MAX_RETRY": "5",
    "GDAL_HTTP_RETRY_DELAY": "1",
    "GDAL_HTTP_TIMEOUT": "60",
    "VSI_CACHE": "TRUE",
    "VSI_CACHE_SIZE": str(64 * 1024 * 1024),        # per open file; keep modest
    "GDAL_CACHEMAX": "256",                          # MB, per process
}


def configure_gdal(extra_env: dict[str, str] | None = None) -> None:
    """Call once per process (workers call it in their entrypoint)."""
    global _CONFIGURED
    if _CONFIGURED:
        return
    for k, v in {**GDAL_DEFAULTS, **(extra_env or {})}.items():
        os.environ.setdefault(k, v)
    import odc.stac
    odc.stac.configure_rio(cloud_defaults=True, **{k: v for k, v in GDAL_DEFAULTS.items()
                                                   if k not in ("GDAL_CACHEMAX",)})
    _CONFIGURED = True


def load_item(item: pystac.Item, provider: Provider, bands: list[str], gbox: GeoBox,
              threads: int = 8) -> dict[str, np.ndarray]:
    """Return {common_band_name: uint16 array} for one item on `gbox`.
    Missing data (outside the swath) is 0, the S2 nodata value."""
    import odc.stac
    keys = [provider.bands[b] for b in bands]
    resampling = {"*": "nearest"}
    for b in ("swir16", "swir22"):            # 20 m bands -> smoother upsampling
        if b in bands:
            resampling[provider.bands[b]] = "bilinear"
    ds = odc.stac.load([item], bands=keys, geobox=gbox, resampling=resampling,
                       pool=threads, patch_url=provider.patch_url(), fail_on_error=True)
    out = {b: ds[k].values[0] for b, k in zip(bands, keys)}
    ds.close()
    return out


def to_reflectance(item: pystac.Item, provider: Provider, band: str,
                   dn: np.ndarray) -> np.ndarray:
    scale, offset = reflectance_scale_offset(item, provider.bands[band])
    out = dn.astype(np.float32)
    out *= np.float32(scale)
    out += np.float32(offset)
    out[dn == 0] = np.nan
    return out


def get_loader():
    """Loader hook. ENVWATCH_LOADER="pkg.module:function" swaps the reader
    (used by tests; also handy for a local-cache or openEO-backed reader)."""
    spec = os.environ.get("ENVWATCH_LOADER")
    if not spec:
        return load_item
    import importlib
    mod, fn = spec.split(":")
    return getattr(importlib.import_module(mod), fn)
