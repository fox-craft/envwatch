from __future__ import annotations

import numpy as np
from scipy import ndimage


def clear_mask(scl: np.ndarray, valid_classes: list[int], dilate_px: int = 0) -> np.ndarray:
    """True where the SCL says the pixel is usable. Cloud/shadow is dilated to
    catch the soft edges SCL tends to miss."""
    clear = np.isin(scl, valid_classes)
    if dilate_px > 0:
        bad = (~clear) & (scl != 0)            # don't grow from outside-swath nodata
        bad = ndimage.binary_dilation(bad, iterations=dilate_px)
        clear &= ~bad
    return clear
