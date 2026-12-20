"""Object storage (S3-compatible or local folder) + windowed GeoTIFF -> COG writing.

Outputs are written block-by-block to a local tiled GeoTIFF (so they never need
to be in memory whole), converted to a COG, uploaded, and the temp file deleted.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import numpy as np
import rasterio
import rasterio.shutil
from odc.geo.geobox import GeoBox

from .config import StorageCfg


class Storage:
    def put_file(self, local: Path, key: str) -> str: ...
    def exists(self, key: str) -> bool: ...
    def gdal_path(self, key: str) -> str: ...
    def href(self, key: str) -> str: ...
    def put_bytes(self, data: bytes, key: str, content_type: str = "application/json") -> str: ...
    def get_bytes(self, key: str) -> bytes: ...
    def list_keys(self, prefix: str) -> list[str]: ...

    def key_of(self, href: str) -> str:
        """The key behind an href this storage produced."""
        ...

    def gdal_env(self) -> dict[str, str]:
        return {}


class LocalStorage(Storage):
    def __init__(self, root: str):
        self.root = Path(root).resolve()

    def _p(self, key: str) -> Path:
        return self.root / key

    def put_file(self, local, key):
        dst = self._p(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(local), dst)
        return self.href(key)

    def put_bytes(self, data, key, content_type="application/json"):
        dst = self._p(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        return self.href(key)

    def exists(self, key):
        return self._p(key).exists()

    def get_bytes(self, key):
        return self._p(key).read_bytes()

    def list_keys(self, prefix):
        return sorted(str(p.relative_to(self.root)) for p in self._p(prefix).rglob("*") if p.is_file())

    def gdal_path(self, key):
        return str(self._p(key))

    def href(self, key):
        return str(self._p(key))

    def key_of(self, href):
        return Path(href).relative_to(self.root).as_posix()


class S3Storage(Storage):
    def __init__(self, cfg: StorageCfg):
        import boto3
        self.cfg = cfg
        self.bucket = cfg.bucket
        self.prefix = cfg.prefix.strip("/")
        self.s3 = boto3.client("s3", endpoint_url=cfg.endpoint_url, region_name=cfg.region)

    def _k(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def put_file(self, local, key):
        ct = "image/tiff; application=geotiff; profile=cloud-optimized" if str(local).endswith(".tif") \
            else "application/vnd.apache.parquet"
        self.s3.upload_file(str(local), self.bucket, self._k(key), ExtraArgs={"ContentType": ct})
        Path(local).unlink(missing_ok=True)
        return self.href(key)

    def put_bytes(self, data, key, content_type="application/json"):
        self.s3.put_object(Bucket=self.bucket, Key=self._k(key), Body=data, ContentType=content_type)
        return self.href(key)

    def exists(self, key):
        from botocore.exceptions import ClientError
        try:
            self.s3.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except ClientError:
            return False

    def get_bytes(self, key):
        return self.s3.get_object(Bucket=self.bucket, Key=self._k(key))["Body"].read()

    def list_keys(self, prefix):
        keys, strip = [], len(self.prefix) + 1 if self.prefix else 0
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self._k(prefix)):
            keys += [o["Key"][strip:] for o in page.get("Contents", [])]
        return sorted(keys)

    def gdal_path(self, key):
        return f"/vsis3/{self.bucket}/{self._k(key)}"

    def href(self, key):
        return f"s3://{self.bucket}/{self._k(key)}"

    def key_of(self, href):
        base = self.href("")
        if not href.startswith(base):
            raise ValueError(f"{href} is not in {base}")
        return href[len(base):]

    def gdal_env(self):
        env = {"AWS_REGION": self.cfg.region}
        if self.cfg.endpoint_url:   # MinIO / Ceph / Wasabi etc.
            ep = self.cfg.endpoint_url
            env["AWS_S3_ENDPOINT"] = ep.split("://", 1)[-1]
            env["AWS_HTTPS"] = "YES" if ep.startswith("https") else "NO"
            env["AWS_VIRTUAL_HOSTING"] = "FALSE"
        return env


def make_storage(cfg: StorageCfg) -> Storage:
    return S3Storage(cfg) if cfg.backend == "s3" else LocalStorage(cfg.local_root)


# ---------------------------------------------------------------- raster writing

class BlockWriter:
    """Tiled GeoTIFF opened for windowed writes; finalize() -> COG on disk."""

    def __init__(self, path: Path, gbox: GeoBox, dtype: str, nodata, count: int = 1,
                 band_names: list[str] | None = None):
        self.path = path
        self.dtype = dtype
        self.band_names = band_names
        path.parent.mkdir(parents=True, exist_ok=True)
        ny, nx = gbox.shape
        self.ds = rasterio.open(
            path, "w", driver="GTiff", width=nx, height=ny, count=count, dtype=dtype,
            crs=str(gbox.crs), transform=gbox.affine, nodata=nodata,
            tiled=True, blockxsize=512, blockysize=512, compress="ZSTD", BIGTIFF="IF_SAFER",
        )

    def write(self, arr: np.ndarray, ys: slice, xs: slice, band: int = 1) -> None:
        from rasterio.windows import Window
        win = Window(xs.start, ys.start, xs.stop - xs.start, ys.stop - ys.start)
        self.ds.write(arr.astype(self.dtype, copy=False), band, window=win)

    def finalize(self, cog_path: Path, categorical: bool = False) -> Path:
        if self.band_names:
            for i, n in enumerate(self.band_names, start=1):
                self.ds.set_band_description(i, n)
        self.ds.close()
        opts = dict(driver="COG", COMPRESS="DEFLATE", BLOCKSIZE=512, OVERVIEWS="AUTO",
                    RESAMPLING="NEAREST" if categorical else "AVERAGE",
                    NUM_THREADS="ALL_CPUS", BIGTIFF="IF_SAFER")
        if not categorical:
            opts["PREDICTOR"] = "YES"
        rasterio.shutil.copy(self.path, cog_path, **opts)
        os.remove(self.path)
        return cog_path
