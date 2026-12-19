"""STAC provider definitions. Swap providers without touching the pipeline.

Earth Search (AWS us-west-2) is the default. Planetary Computer (Azure West
Europe) is often lower-latency from East Africa; benchmark both from where you run.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import pystac


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    collection: str
    tile_property: str
    tile_value: Callable[[str], str]           # "36NYF" -> value stored in the property
    bands: dict[str, str] = field(default_factory=dict)  # common name -> asset key
    signed: bool = False                        # needs URL signing (Planetary Computer)

    def tile_of(self, item: pystac.Item) -> str:
        v = str(item.properties.get(self.tile_property, ""))
        return v.upper().removeprefix("MGRS-")

    def patch_url(self):
        if not self.signed:
            return None
        import planetary_computer  # optional dependency
        return planetary_computer.sign


EARTH_SEARCH = Provider(
    name="earth-search",
    url="https://earth-search.aws.element84.com/v1",
    collection="sentinel-2-c1-l2a",
    tile_property="grid:code",
    tile_value=lambda t: f"MGRS-{t}",
    bands={"blue": "blue", "green": "green", "red": "red", "nir": "nir",
           "swir16": "swir16", "swir22": "swir22", "scl": "scl"},
)

PLANETARY_COMPUTER = Provider(
    name="planetary-computer",
    url="https://planetarycomputer.microsoft.com/api/stac/v1",
    collection="sentinel-2-l2a",
    tile_property="s2:mgrs_tile",
    tile_value=lambda t: t,
    bands={"blue": "B02", "green": "B03", "red": "B04", "nir": "B08",
           "swir16": "B11", "swir22": "B12", "scl": "SCL"},
    signed=True,
)

PROVIDERS = {p.name: p for p in (EARTH_SEARCH, PLANETARY_COMPUTER)}


def get_provider(name: str) -> Provider:
    try:
        return PROVIDERS[name]
    except KeyError:
        raise ValueError(f"Unknown provider {name!r}; options: {list(PROVIDERS)}")


def reflectance_scale_offset(item: pystac.Item, asset_key: str) -> tuple[float, float]:
    """DN -> surface reflectance. Prefer the item's own raster metadata; otherwise
    apply the ESA rule (processing baseline >= 04.00 carries a -1000 DN offset)."""
    asset = item.assets.get(asset_key)
    if asset is not None:
        for key in ("raster:bands", "bands"):
            bands = asset.extra_fields.get(key)
            if bands and isinstance(bands, list) and "scale" in bands[0]:
                return float(bands[0].get("scale", 1e-4)), float(bands[0].get("offset", 0.0))
    try:
        pb = float(item.properties.get("s2:processing_baseline", "0"))
    except ValueError:
        pb = 0.0
    return 1e-4, (-0.1 if pb >= 4.0 else 0.0)
