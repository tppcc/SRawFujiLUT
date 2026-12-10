"""Raw decoding with LibRaw (rawpy) into linear, white-balanced camera RGB."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import rawpy

#: LibRaw sizes.flip -> EXIF Orientation
LIBRAW_FLIP_TO_EXIF = {0: 1, 3: 3, 5: 8, 6: 6}


@dataclass
class DecodedRaw:
    rgb: np.ndarray             # float32 (H, W, 3); 1.0 = clip of the WB-reference channel
    wb_multipliers: np.ndarray  # (3,) multipliers actually applied, min = 1
    camera_wb: np.ndarray       # (3,) as-shot multipliers stored in the file
    cam_from_xyz: np.ndarray    # (3, 3) LibRaw/Adobe ColorMatrix (XYZ_D65 -> camera); may be 0
    rgb_cam: np.ndarray         # (3, 3) LibRaw WB'd camera -> linear sRGB primaries
    black: list
    white: int
    flip: int
    make: str
    model: str
    full_size: tuple = (0, 0)   # (height, width) of the full-resolution, unrotated image

    @property
    def orientation(self) -> int:
        return LIBRAW_FLIP_TO_EXIF.get(self.flip, 1)

    @property
    def as_shot_neutral(self) -> np.ndarray:
        n = 1.0 / self.camera_wb
        return n / n.max()


def read_make_model(path) -> tuple:
    """ARW/NEF/DNG are TIFF containers: read Make/Model from IFD0."""
    import tifffile

    make, model = "Unknown", "Camera"
    try:
        with tifffile.TiffFile(path) as tf:
            tg = tf.pages[0].tags
            if "Make" in tg:
                make = str(tg["Make"].value).strip("\0 ")
            if "Model" in tg:
                model = str(tg["Model"].value).strip("\0 ")
    except Exception:
        pass
    return make, model


def _norm_min1(v) -> np.ndarray:
    v = np.asarray(v, float)[:3]
    return v / v.min()


def decode(path, demosaic: str = "AHD", half: bool = False,
           wb_multipliers: Optional[np.ndarray] = None) -> DecodedRaw:
    """Black-subtract, normalise to white level, white balance, demosaic; nothing else.

    wb_multipliers: (3,) to override the as-shot WB (e.g. 1/AsShotNeutral from a DNG).
    """
    path = Path(path)
    with rawpy.imread(str(path)) as raw:
        flip = int(raw.sizes.flip)  # read before postprocess: user_flip overwrites it
        full_size = (int(raw.sizes.height), int(raw.sizes.width))
        cam_wb = np.asarray(raw.camera_whitebalance, float)[:3]
        if not np.all(cam_wb > 0):
            cam_wb = np.asarray(raw.daylight_whitebalance, float)[:3]
        if wb_multipliers is None:
            used = _norm_min1(cam_wb)
            wb_kw = dict(use_camera_wb=True)
        else:
            used = _norm_min1(wb_multipliers)
            wb_kw = dict(user_wb=[used[0], used[1], used[2], used[1]])
        rgb16 = raw.postprocess(
            demosaic_algorithm=getattr(rawpy.DemosaicAlgorithm, demosaic),
            half_size=half,
            output_color=rawpy.ColorSpace.raw,  # camera RGB, no matrix
            gamma=(1, 1),                       # linear
            no_auto_bright=True,                # no histogram-driven scaling
            adjust_maximum_thr=0.0,             # fixed white level (no per-image maximum)
            highlight_mode=rawpy.HighlightMode.Clip,
            output_bps=16,
            user_flip=0,                        # keep sensor orientation; tag it instead
            **wb_kw,
        )
        cam_from_xyz = np.array(raw.rgb_xyz_matrix[:3], float)
        rgb_cam = np.array(raw.color_matrix[:3, :3], float)
        black, white = list(raw.black_level_per_channel), int(raw.white_level)
    make, model = read_make_model(path)
    return DecodedRaw(rgb16.astype(np.float32) / 65535.0, used, cam_wb, cam_from_xyz, rgb_cam,
                      black, white, flip, make, model, full_size)
