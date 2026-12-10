import colour
import numpy as np
from colour.models import log_encoding_FLog2

from srawfujilut.colorimetry import (D50_xy, D65_xy, XYZ_FROM_FGAMUT, bradford,
                                     cam_to_fgamut_from_colormatrix, xy_to_XYZ, xy_to_cct)
from srawfujilut.flog2 import FLOG2_MAX_REFLECTANCE, flog2_decode, flog2_encode


def test_flog2_matches_fujifilm_table():
    # Fujifilm white paper: 0 %, 18 %, 90 % reflection -> 10-bit CV 95, 400, 570
    assert np.round(flog2_encode([0, 0.18, 0.9]) * 1023).tolist() == [95, 400, 570]


def test_flog2_matches_colour_science_and_roundtrips():
    x = np.linspace(-0.0105, 50, 20001)
    assert np.abs(flog2_encode(x) - np.clip(log_encoding_FLog2(x), 0, 1)).max() < 1e-12
    assert np.abs(flog2_decode(flog2_encode(x)) - x).max() < 1e-10


def test_flog2_range():
    assert abs(FLOG2_MAX_REFLECTANCE - 58.2509) < 1e-3
    assert np.log2(FLOG2_MAX_REFLECTANCE / 0.18) > 8.3


def test_fgamut_is_bt2020():
    cs = colour.RGB_COLOURSPACES["ITU-R BT.2020"]
    assert np.abs(XYZ_FROM_FGAMUT - cs.matrix_RGB_to_XYZ).max() < 1e-12


def test_bradford_maps_whites_and_composes():
    A = np.array([0.44757, 0.40745])
    assert np.allclose(bradford(D65_xy, D50_xy) @ xy_to_XYZ(D65_xy), xy_to_XYZ(D50_xy))
    assert np.allclose(bradford(D50_xy, D65_xy) @ bradford(A, D50_xy), bradford(A, D65_xy))


def test_cct():
    assert abs(xy_to_cct(D65_xy) - 6504) < 2
    assert abs(xy_to_cct([0.44757, 0.40745]) - 2856) < 2


def test_colormatrix_path_preserves_neutral():
    C = np.array([[0.7, 0.3, -0.1], [-0.2, 1.1, 0.1], [0.05, -0.15, 0.9]])
    M = cam_to_fgamut_from_colormatrix(C)
    assert np.allclose(M @ np.ones(3), 1.0)


def test_version_consistency():
    import re
    from pathlib import Path

    import srawfujilut

    toml = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert re.search(r'^version = "([^"]+)"', toml, re.M).group(1) == srawfujilut.__version__
