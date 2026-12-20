"""The site register: one GeoParquet in object storage, one row per site.

Columns: site_id, name, type, ref, tiles (list of MGRS codes), seasons (optional JSON), geometry (EPSG:4326).
`sites-publish` builds it from a boundary file; every run reads it, so no tile lookup ever needs a STAC search."""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import geopandas as gpd
import pandas as pd

from .config import Settings, Site
from .tiles import complete_tiles


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "site"


def _s3(settings: Settings, uri: str):
    import boto3
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    client = boto3.client("s3", endpoint_url=settings.storage.endpoint_url, region_name=settings.storage.region)
    return client, bucket, key


def _read(settings: Settings, uri: str) -> gpd.GeoDataFrame:
    if not uri.startswith("s3://"):
        return gpd.read_parquet(uri)
    client, bucket, key = _s3(settings, uri)
    try:
        body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except client.exceptions.NoSuchKey:
        raise SystemExit(f"No site register at {uri}. Create it with `envwatch sites-publish`.")
    return gpd.read_parquet(io.BytesIO(body))


def _write(settings: Settings, gdf: gpd.GeoDataFrame, uri: str) -> None:
    buf = io.BytesIO()
    gdf.to_parquet(buf)
    if uri.startswith("s3://"):
        client, bucket, key = _s3(settings, uri)
        client.put_object(Bucket=bucket, Key=key, Body=buf.getvalue(), ContentType="application/vnd.apache.parquet")
    else:
        Path(uri).parent.mkdir(parents=True, exist_ok=True)
        Path(uri).write_bytes(buf.getvalue())


def load_register(settings: Settings, uri: str) -> list[Site]:
    """Sites from the register; each boundary is cached under work_dir for the rest of the pipeline."""
    cache = (Path(settings.work_dir) / "sites").resolve()
    cache.mkdir(parents=True, exist_ok=True)
    gdf = _read(settings, uri)
    sites = []
    for i, row in enumerate(gdf.itertuples(index=False)):
        aoi = cache / f"{row.site_id}.geojson"
        aoi.write_text(gdf.iloc[[i]][["geometry"]].to_json())
        seasons = getattr(row, "seasons", None)
        sites.append(Site(
            id=row.site_id, name=row.name, type=row.type, aoi=str(aoi), tiles=[str(t) for t in row.tiles],
            ref=None if pd.isna(row.ref) else int(row.ref),
            seasons=json.loads(seasons) if isinstance(seasons, str) and seasons else None))
    return sites


def publish(settings: Settings, source: str, uri: str, name_field: str, ref_field: str | None,
            tiles_field: str, site_type: str) -> None:
    """Replace the register with the sites in `source`. Tile codes are taken from `tiles_field` and checked
    against each boundary; missing ones are computed from the MGRS grid."""
    if site_type not in settings.site_types:
        raise SystemExit(f"Unknown site type {site_type!r}; options: {list(settings.site_types)}")
    gdf = gpd.read_parquet(source) if source.endswith(".parquet") else gpd.read_file(source)
    missing = [f for f in (name_field, ref_field) if f and f not in gdf.columns]
    if missing:
        raise SystemExit(f"No field {missing} in {source}; fields: {[c for c in gdf.columns if c != 'geometry']}")
    gdf = gdf.set_crs(4326) if gdf.crs is None else gdf.to_crs(4326)

    rows, seen = [], set()
    for n, rec in enumerate(gdf.to_dict("records")):
        name = str(rec.get(name_field) or f"site {n}")
        ref = int(rec[ref_field]) if ref_field else None
        site_id = _slug(name)
        if site_id in seen:
            site_id = f"{site_id}_{ref if ref is not None else n}"
        seen.add(site_id)
        stored = [t for t in str(rec.get(tiles_field) or "").replace(";", ",").split(",") if t.strip()]
        stored = [t.strip().upper().removeprefix("MGRS-") for t in stored]
        tiles, share = complete_tiles(rec["geometry"], stored)
        note = ""
        if stored and set(tiles) != set(stored):
            note = f"  (stored codes covered only {share:.0%}; added {sorted(set(tiles) - set(stored))})"
        print(f"{site_id}: {tiles}{note}")
        rows.append({"site_id": site_id, "name": name, "type": site_type, "ref": ref, "tiles": tiles,
                     "seasons": None, "geometry": rec["geometry"]})
    register = gpd.GeoDataFrame(rows, crs=4326)
    register["ref"] = register["ref"].astype("Int64")
    _write(settings, register, uri)
    print(f"{len(register)} site(s) published to {uri}")
