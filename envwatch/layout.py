"""Bucket layout. One immutable object per site / product / month.

  baselines/{site}/{site}_{index}_{season}_baseline.tif          3 bands: median, robust_std, count
  sites/{site}/{index}/{YYYY}/{site}_{index}_{YYYY-MM}.tif       monthly index (float32)
  sites/{site}/change/{YYYY}/{site}_{index}_delta_{YYYY-MM}.tif  current - baseline median
  sites/{site}/change/{YYYY}/{site}_{index}_class_{YYYY-MM}.tif  0 outside,1 stable,2 loss,3 gain,4 no obs
  sites/{site}/alerts/{YYYY}/{site}_{index}_patches_{YYYY-MM}.parquet   GeoParquet change polygons
  stac/{collection}/{item_id}.json                                static STAC items for all of the above
"""
from __future__ import annotations


def baseline_key(site_id: str, index: str, season: str) -> str:
    return f"baselines/{site_id}/{site_id}_{index.lower()}_{season}_baseline.tif"


def monthly_keys(site_id: str, index: str, period: str) -> dict[str, str]:
    y, i = period[:4], index.lower()
    b = f"sites/{site_id}"
    return {
        "index": f"{b}/{i}/{y}/{site_id}_{i}_{period}.tif",
        "delta": f"{b}/change/{y}/{site_id}_{i}_delta_{period}.tif",
        "class": f"{b}/change/{y}/{site_id}_{i}_class_{period}.tif",
        "patches": f"{b}/alerts/{y}/{site_id}_{i}_patches_{period}.parquet",
    }


def stac_item_key(collection: str, item_id: str) -> str:
    return f"stac/{collection}/{item_id}.json"
