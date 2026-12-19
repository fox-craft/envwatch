"""Streaming statistics: updated block by block, so the full raster never has
to sit in memory just to compute site-level numbers."""
from __future__ import annotations

import numpy as np

from .change import GAIN, LOSS, NO_OBS, STABLE

BINS = np.linspace(-1.0, 1.5, 501, dtype=np.float64)


class StreamingStats:
    def __init__(self) -> None:
        self.aoi_px = 0
        self.valid_px = 0
        self.s = 0.0
        self.ss = 0.0
        self.hist = np.zeros(len(BINS) - 1, np.int64)
        self.base_s = 0.0
        self.base_n = 0
        self.delta_s = 0.0
        self.delta_n = 0
        self.counts = {STABLE: 0, LOSS: 0, GAIN: 0, NO_OBS: 0}
        self.has_change = False

    def update(self, aoi: np.ndarray, index: np.ndarray, base_median: np.ndarray | None = None,
               delta: np.ndarray | None = None, cls: np.ndarray | None = None) -> None:
        self.aoi_px += int(aoi.sum())
        v = index[aoi]
        v = v[np.isfinite(v)].astype(np.float64)
        self.valid_px += v.size
        self.s += float(v.sum())
        self.ss += float((v * v).sum())
        self.hist += np.histogram(v, bins=BINS)[0]
        if base_median is not None:
            b = base_median[aoi]
            b = b[np.isfinite(b)]
            self.base_s += float(b.sum(dtype=np.float64))
            self.base_n += b.size
        if delta is not None:
            d = delta[aoi]
            d = d[np.isfinite(d)]
            self.delta_s += float(d.sum(dtype=np.float64))
            self.delta_n += d.size
        if cls is not None:
            self.has_change = True
            bc = np.bincount(cls.ravel(), minlength=5)
            for k in self.counts:
                self.counts[k] += int(bc[k])

    def _pct(self, q: float) -> float | None:
        total = self.hist.sum()
        if total == 0:
            return None
        cdf = np.cumsum(self.hist) / total
        i = int(np.searchsorted(cdf, q))
        return float((BINS[i] + BINS[min(i + 1, len(BINS) - 1)]) / 2)

    def result(self, pixel_area_ha: float) -> dict:
        n = self.valid_px
        mean = self.s / n if n else None
        std = (max(self.ss / n - mean * mean, 0.0) ** 0.5) if n else None
        out = {
            "aoi_area_ha": round(self.aoi_px * pixel_area_ha, 2),
            "valid_pct": round(100 * n / self.aoi_px, 2) if self.aoi_px else 0.0,
            "mean": mean, "std": std,
            "p10": self._pct(0.10), "p50": self._pct(0.50), "p90": self._pct(0.90),
            "baseline_mean": self.base_s / self.base_n if self.base_n else None,
            "delta_mean": self.delta_s / self.delta_n if self.delta_n else None,
        }
        if self.has_change:
            obs = self.counts[STABLE] + self.counts[LOSS] + self.counts[GAIN]
            out.update({
                "loss_ha": round(self.counts[LOSS] * pixel_area_ha, 3),
                "gain_ha": round(self.counts[GAIN] * pixel_area_ha, 3),
                "loss_pct_of_observed": round(100 * self.counts[LOSS] / obs, 4) if obs else None,
                "no_obs_ha": round(self.counts[NO_OBS] * pixel_area_ha, 2),
            })
        return out
