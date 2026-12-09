"""Primaries, white points, chromatic adaptation and camera -> F-Gamut matrices."""
from __future__ import annotations

import numpy as np

D65_xy = np.array([0.3127, 0.3290])
#: ICC / DNG profile connection space white (D50) as XYZ, as fixed in ICC.1
D50_XYZ_ICC = np.array([0.9642, 1.0, 0.8249])
#: D50 chromaticity *of the PCS white* (0.34570, 0.35854), so ForwardMatrix output and the
#: D50 -> D65 adaptation share exactly the same white
D50_xy = D50_XYZ_ICC[:2] / D50_XYZ_ICC.sum()

#: F-Gamut (F-Log / F-Log2) = ITU-R BT.2020 primaries, D65 white (Fujifilm white paper)
FGAMUT_PRIMARIES = np.array([[0.708, 0.292], [0.170, 0.797], [0.131, 0.046]])
BT709_PRIMARIES = np.array([[0.640, 0.330], [0.300, 0.600], [0.150, 0.060]])

BRADFORD = np.array([[0.8951, 0.2664, -0.1614],
                     [-0.7502, 1.7135, 0.0367],
                     [0.0389, -0.0685, 1.0296]])


def xy_to_XYZ(xy) -> np.ndarray:
    x, y = np.asarray(xy, float)
    return np.array([x / y, 1.0, (1.0 - x - y) / y])


def XYZ_to_xy(XYZ) -> np.ndarray:
    XYZ = np.asarray(XYZ, float)
    return XYZ[:2] / XYZ.sum()


def rgb_to_xyz_matrix(primaries, white_xy) -> np.ndarray:
    """Normalised primary matrix (SMPTE RP 177): linear RGB -> XYZ, white -> Y = 1."""
    P = np.stack([xy_to_XYZ(p) for p in primaries], axis=1)
    S = np.linalg.solve(P, xy_to_XYZ(white_xy))
    return P * S


def bradford(src_xy, dst_xy) -> np.ndarray:
    """Bradford chromatic adaptation matrix (XYZ_src -> XYZ_dst)."""
    s = BRADFORD @ xy_to_XYZ(src_xy)
    d = BRADFORD @ xy_to_XYZ(dst_xy)
    return np.linalg.inv(BRADFORD) @ np.diag(d / s) @ BRADFORD


def xy_to_cct(xy) -> float:
    """Correlated colour temperature (Robertson 1968, as used by the DNG SDK)."""
    import colour
    from colour.temperature import uv_to_CCT_Robertson1968

    return float(uv_to_CCT_Robertson1968(colour.xy_to_UCS_uv(np.asarray(xy, float)))[0])


XYZ_FROM_FGAMUT = rgb_to_xyz_matrix(FGAMUT_PRIMARIES, D65_xy)
FGAMUT_FROM_XYZ = np.linalg.inv(XYZ_FROM_FGAMUT)


def normalise_neutral(M: np.ndarray) -> np.ndarray:
    """Scale rows so that WB'd camera (1,1,1) maps exactly to F-Gamut (1,1,1)."""
    return M / (M @ np.ones(3))[:, None]


def cam_to_fgamut_from_colormatrix(cam_from_xyz: np.ndarray) -> np.ndarray:
    """dcraw / LibRaw method with a single Adobe-style ColorMatrix (XYZ_D65 -> camera).

    The as-shot white balance (von Kries scaling in camera RGB) acts as the chromatic
    adaptation: WB'd neutral maps to the D65 white of F-Gamut.
    """
    cam_from_fg = cam_from_xyz @ XYZ_FROM_FGAMUT
    cam_from_fg = cam_from_fg / cam_from_fg.sum(axis=1, keepdims=True)
    return np.linalg.inv(cam_from_fg)


def cam_to_fgamut_from_rgbcam(rgb_cam: np.ndarray) -> np.ndarray:
    """From LibRaw's rgb_cam (WB'd camera -> linear sRGB/BT.709, D65).

    Fallback for files where LibRaw exposes no cam_xyz (e.g. LinearRaw DNGs).
    """
    xyz_from_709 = rgb_to_xyz_matrix(BT709_PRIMARIES, D65_xy)
    return normalise_neutral(FGAMUT_FROM_XYZ @ xyz_from_709 @ np.asarray(rgb_cam)[:3, :3])


def cam_to_fgamut_from_forwardmatrix(fm_d50: np.ndarray) -> np.ndarray:
    """One fixed DNG ForwardMatrix (WB'd camera -> XYZ_D50) -> Bradford -> F-Gamut."""
    return normalise_neutral(FGAMUT_FROM_XYZ @ bradford(D50_xy, D65_xy) @ np.asarray(fm_d50))
