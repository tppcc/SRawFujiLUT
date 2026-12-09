"""16-bit TIFF and LinearRaw DNG writers."""
from __future__ import annotations

import numpy as np
import tifffile

from .colorimetry import FGAMUT_FROM_XYZ


def _ascii(code: int, s: str):
    b = s.encode("ascii", "replace") + b"\0"
    return (code, 2, len(b), b, True)


def _srational(vals, den: int = 1_000_000) -> list:
    out = []
    for v in np.ravel(vals):
        out += [int(round(v * den)), den]
    return out


def to_uint16(img01) -> np.ndarray:
    return np.round(np.clip(img01, 0.0, 1.0) * 65535).astype(np.uint16)


def write_tiff(path, img01, icc: bytes | None = None, orientation: int = 1,
               software: str = "SRawFujiLUT", description: str = "",
               make: str = "", model: str = "") -> None:
    extra = [(274, 3, 1, orientation, True)]
    if make:
        extra.append(_ascii(271, make))
    if model:
        extra.append(_ascii(272, model))
    tifffile.imwrite(path, to_uint16(img01), photometric="rgb", compression="zlib",
                     iccprofile=icc, metadata=None, software=software,
                     description=description or None, extratags=extra)


def write_linear_dng(path, fgamut_linear, orientation: int = 1, make: str = "Unknown",
                     model: str = "Camera", software: str = "SRawFujiLUT") -> None:
    """LinearRaw DNG of linear F-Gamut (D65); 1.0 = WhiteLevel = sensor clip.

    ColorMatrix1 = XYZ -> F-Gamut with D65 calibration and AsShotNeutral (1,1,1), so any
    DNG reader interprets the pixels colorimetrically. Negative (out-of-gamut) values clip.
    """
    tags = [
        (50706, 1, 4, (1, 4, 0, 0), True),                    # DNGVersion
        (50707, 1, 4, (1, 1, 0, 0), True),                    # DNGBackwardVersion
        _ascii(50708, f"{make} {model} (F-Gamut linear)"),    # UniqueCameraModel
        (50721, 10, 9, _srational(FGAMUT_FROM_XYZ), True),    # ColorMatrix1
        (50778, 3, 1, 21, True),                              # CalibrationIlluminant1 = D65
        (50728, 5, 3, [1, 1, 1, 1, 1, 1], True),              # AsShotNeutral
        (50714, 3, 1, 0, True),                               # BlackLevel
        (50717, 3, 1, 65535, True),                           # WhiteLevel
        (50730, 10, 1, [0, 1], True),                         # BaselineExposure
        (274, 3, 1, orientation, True),
        _ascii(271, make), _ascii(272, model),
    ]
    tifffile.imwrite(path, to_uint16(fgamut_linear), photometric=34892, planarconfig="contig",
                     compression=None, metadata=None, software=software, subfiletype=0,
                     extratags=tags)
