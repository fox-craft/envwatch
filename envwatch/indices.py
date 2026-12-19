"""Spectral index registry. Inputs are float32 surface reflectance arrays."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np

Arr = np.ndarray


def _nd(a: Arr, b: Arr) -> Arr:
    with np.errstate(divide="ignore", invalid="ignore"):
        return ((a - b) / (a + b)).astype(np.float32, copy=False)


def _evi(b: dict[str, Arr]) -> Arr:
    nir, red, blue = b["nir"], b["red"], b["blue"]
    with np.errstate(divide="ignore", invalid="ignore"):
        v = 2.5 * (nir - red) / (nir + 6.0 * red - 7.5 * blue + 1.0)
    v = v.astype(np.float32, copy=False)
    np.clip(v, -1.0, 1.5, out=v)   # EVI blows up over bright/cloud-edge pixels
    return v


@dataclass(frozen=True)
class Index:
    name: str
    bands: tuple[str, ...]
    fn: Callable[[dict[str, Arr]], Arr]
    description: str


INDICES: dict[str, Index] = {i.name: i for i in [
    Index("NDVI", ("nir", "red"), lambda b: _nd(b["nir"], b["red"]), "Vegetation greenness"),
    Index("EVI", ("nir", "red", "blue"), _evi, "Vegetation, less saturated in dense canopy"),
    Index("NBR", ("nir", "swir22"), lambda b: _nd(b["nir"], b["swir22"]), "Burn / clearing"),
    Index("NDMI", ("nir", "swir16"), lambda b: _nd(b["nir"], b["swir16"]), "Canopy moisture"),
    Index("NDWI", ("green", "nir"), lambda b: _nd(b["green"], b["nir"]), "Open water (McFeeters)"),
    Index("MNDWI", ("green", "swir16"), lambda b: _nd(b["green"], b["swir16"]), "Water, robust to built-up"),
]}


def bands_for(names: list[str]) -> list[str]:
    needed: list[str] = []
    for n in names:
        for b in INDICES[n].bands:
            if b not in needed:
                needed.append(b)
    return needed
