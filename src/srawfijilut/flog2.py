"""Fujifilm F-Log2 transfer function.

Constants and formula from the Fujifilm F-Log2 data sheet and the GFX ETERNA white
paper (identical for F-Log2 C). Input is scene-linear *reflection* (18 % grey = 0.18),
output is the normalised 10-bit code value CV/1023 (18 % -> 400, 90 % -> 570).
"""
from __future__ import annotations

import numpy as np

FLOG2 = dict(a=5.555556, b=0.064829, c=0.245281, d=0.384316,
             e=8.799461, f=0.092864, cut1=0.000889, cut2=0.100686685370811)


def flog2_encode(reflectance, clip: bool = True):
    k = FLOG2
    r = np.asarray(reflectance, dtype=np.float64)
    lin = k["e"] * r + k["f"]
    log = k["c"] * np.log10(np.maximum(k["a"] * r + k["b"], 1e-10)) + k["d"]
    out = np.where(r >= k["cut1"], log, lin)
    return np.clip(out, 0.0, 1.0) if clip else out


def flog2_decode(code_value):
    k = FLOG2
    v = np.asarray(code_value, dtype=np.float64)
    return np.where(v >= k["cut2"],
                    10 ** ((v - k["d"]) / k["c"]) / k["a"] - k["b"] / k["a"],
                    (v - k["f"]) / k["e"])


#: Highest reflectance F-Log2 can encode (CV = 1.0): ~58.25, i.e. +8.34 EV over 18 % grey
FLOG2_MAX_REFLECTANCE = float(flog2_decode(1.0))
