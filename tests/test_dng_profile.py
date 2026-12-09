"""DNG colour model against an ideal linear camera with known ground truth."""
import numpy as np
import pytest

from conftest import CAMERA_C, STD_A_xy, ideal_forward_matrix, write_profile_dng
from srawfujilut.colorimetry import (D65_xy, FGAMUT_FROM_XYZ, XYZ_to_xy, bradford, xy_to_XYZ,
                                     xy_to_cct)
from srawfujilut.dng_profile import DngColorProfile


def _scene_through_pipeline(profile, white_xy, surfaces_XYZ):
    """Simulate: camera sees surfaces lit by white_xy, as-shot WB, our matrix."""
    raw = surfaces_XYZ @ CAMERA_C.T
    neutral = CAMERA_C @ xy_to_XYZ(white_xy)
    neutral = neutral / neutral.max()
    wb = 1 / neutral
    wb = wb / wb.min()
    white_est = profile.neutral_to_xy(neutral)
    M = profile.camera_wb_to_fgamut(white_est, wb)
    return (raw * wb) @ M.T, white_est


@pytest.fixture
def surfaces():
    return np.random.default_rng(0).uniform(0.02, 0.9, (200, 3))


def test_reads_tags_back(ideal_profile_dng):
    p = DngColorProfile.from_dng(ideal_profile_dng)
    assert p.illuminants == [17, 21]
    assert p.method == "ForwardMatrix"
    assert p.unique_camera_model == "Sony ILCE-7RM3"
    assert np.abs(p.color_matrices[0] - CAMERA_C).max() < 1e-6
    assert np.abs(p.forward_matrices[1] - ideal_forward_matrix(CAMERA_C, D65_xy)).max() < 1e-6


def test_weight_is_linear_in_inverse_cct(ideal_profile_dng):
    p = DngColorProfile.from_dng(ideal_profile_dng)
    assert p.weight(D65_xy) == 0.0
    assert p.weight([0.5, 0.42]) == 1.0          # warmer than Std A -> clamp
    xy4000 = np.array([0.3805, 0.3768])
    T = xy_to_cct(xy4000)
    assert abs(p.weight(xy4000) - (1 / T - 1 / 6500) / (1 / 2850 - 1 / 6500)) < 1e-12


@pytest.mark.parametrize("white", [D65_xy, STD_A_xy, np.array([0.3805, 0.3768])])
def test_neutral_to_xy_recovers_illuminant(ideal_profile_dng, white):
    p = DngColorProfile.from_dng(ideal_profile_dng)
    n = CAMERA_C @ xy_to_XYZ(white)
    assert np.abs(p.neutral_to_xy(n / n.max()) - white).max() < 1e-6


@pytest.mark.parametrize("white", [D65_xy, STD_A_xy, np.array([0.3805, 0.3768])])
@pytest.mark.parametrize("drop_fm", [False, True])
def test_ideal_camera_gives_adapted_colorimetry(tmp_path, surfaces, white, drop_fm):
    fms = None if drop_fm else [ideal_forward_matrix(CAMERA_C, STD_A_xy),
                                ideal_forward_matrix(CAMERA_C, D65_xy)]
    path = write_profile_dng(tmp_path / "p.dng", [CAMERA_C, CAMERA_C], [17, 21], fms)
    p = DngColorProfile.from_dng(path)
    out, w = _scene_through_pipeline(p, white, surfaces)
    # ground truth: surfaces adapted scene-white -> D65, encoded in F-Gamut. Photometric
    # scale: 1.0 = the WB reference channel's raw value for the white (max camera channel)
    n_max = (CAMERA_C @ xy_to_XYZ(white)).max()
    expected = surfaces @ (FGAMUT_FROM_XYZ @ bradford(white, D65_xy)).T * n_max
    # ColorMatrix path is exact for an ideal camera at any white. The ForwardMatrix path is
    # exact at a calibration illuminant only; between them the DNG spec's blend of FM1/FM2 is
    # an approximation (checked against the spec itself in the next test). Std A is 2856 K but
    # tabulated as 2850 K -> w1 = 0.996, hence the looser bound there.
    if drop_fm or np.allclose(white, D65_xy):
        assert np.abs(out - expected).max() < 1e-5
    elif np.allclose(white, STD_A_xy):
        assert np.abs(out - expected).max() < 5e-3


def test_forward_matrix_blend_matches_dng_spec(ideal_profile_dng):
    """At 4000 K: CameraToPCS = Normalize(g FM1 + (1-g) FM2) * diag(1/neutral)."""
    from srawfujilut.colorimetry import D50_XYZ_ICC, D50_xy

    p = DngColorProfile.from_dng(ideal_profile_dng)
    W = np.array([0.3805, 0.3768])
    n = CAMERA_C @ xy_to_XYZ(W)
    n = n / n.max()
    g = p.weight(W)
    norm = lambda f: np.diag(D50_XYZ_ICC / (f @ np.ones(3))) @ f  # noqa: E731
    fm = norm(g * norm(p.forward_matrices[0]) + (1 - g) * norm(p.forward_matrices[1]))
    spec = FGAMUT_FROM_XYZ @ bradford(D50_xy, D65_xy) @ fm @ np.diag(1 / n)
    wb = (1 / n) / (1 / n).min()
    ours = p.camera_wb_to_fgamut(p.neutral_to_xy(n), wb) @ np.diag(wb)
    assert np.abs(ours / (ours @ n)[:, None] - spec / (spec @ n)[:, None]).max() < 1e-5


def test_dual_colormatrix_neutral_fixed_point(tmp_path):
    cm1 = CAMERA_C @ np.diag([1.05, 1.0, 0.92])  # deliberately illuminant-dependent
    path = write_profile_dng(tmp_path / "p.dng", [cm1, CAMERA_C], [17, 21])
    p = DngColorProfile.from_dng(path)
    n = np.array([0.55, 1.0, 0.62])
    xy = p.neutral_to_xy(n)
    back = XYZ_to_xy(np.linalg.solve(p.xyz_to_camera(xy), n))
    assert np.abs(back - xy).max() < 1e-6


def test_white_maps_to_unit_fgamut_with_calibration_and_balance(tmp_path):
    cc = [np.diag([1.02, 1.0, 0.97]), np.diag([1.01, 1.0, 0.99])]
    fms = [ideal_forward_matrix(CAMERA_C, STD_A_xy), ideal_forward_matrix(CAMERA_C, D65_xy)]
    path = write_profile_dng(tmp_path / "p.dng", [CAMERA_C, CAMERA_C], [17, 21], fms,
                             camera_calibrations=cc, analog_balance=[1.0, 1.0, 1.1])
    p = DngColorProfile.from_dng(path)
    n = np.array([0.6, 1.0, 0.7])
    white = p.neutral_to_xy(n)
    wb = 1 / n
    M = p.camera_wb_to_fgamut(white, wb / wb.min())
    assert np.allclose(M @ np.ones(3), 1.0)
