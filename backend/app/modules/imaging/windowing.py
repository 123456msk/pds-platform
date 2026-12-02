"""Display CT slices with the same HU window and rounding as the reading viewer."""
import numpy as np


CT_WINDOW_WIDTH = 350
CT_WINDOW_CENTER = 75


def ct_window_grayscale(pixels, intensity: dict):
    values = np.asarray(pixels, dtype=np.float64)
    if intensity.get('space') == 'ct_raw':
        values = values * intensity.get('slope', 1) + intensity.get('intercept', 0)
    lower = CT_WINDOW_CENTER - CT_WINDOW_WIDTH / 2
    gray = np.clip((values - lower) * (255 / CT_WINDOW_WIDTH), 0, 255)
    return np.floor(np.nan_to_num(gray) + 0.5).astype(np.uint8)
