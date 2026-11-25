"""Read b-values in the index order of the standard NIfTI's fourth dimension."""

import math


def diffusion_b_values(metadata: dict, volume_count: int) -> list[float | None] | None:
    volumes = metadata.get('volumes')
    if not isinstance(volumes, list) or len(volumes) != volume_count:
        return None
    values = {}
    for volume in volumes:
        if not isinstance(volume, dict):
            return None
        index = volume.get('index')
        if type(index) is not int or not 0 <= index < volume_count or index in values:
            return None
        value = volume.get('b_value_s_per_mm2')
        values[index] = value if type(value) in (float, int) and 0 <= value < math.inf else None
    return [values[index] for index in range(volume_count)] if any(value is not None for value in values.values()) else None
