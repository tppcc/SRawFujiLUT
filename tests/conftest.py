"""Shared fixtures: synthetic LUTs, synthetic cameras, synthetic DNGs, fake Adobe converter."""
from __future__ import annotations

import stat
import sys
import textwrap

import numpy as np
import pytest
import tifffile

from srawfijilut.colorimetry import (D50_xy, D65_xy, FGAMUT_FROM_XYZ, XYZ_FROM_FGAMUT, bradford,
                                     rgb_to_xyz_matrix, BT709_PRIMARIES, xy_to_XYZ)
from srawfijilut.flog2 import flog2_decode
from srawfijilut.writers import _srational, write_linear_dng

STD_A_xy = np.array([0.44757, 0.40745])

# A plausible, non-trivial "camera": XYZ -> camera RGB (rows = R, G, B sensitivities)
CAMERA_C = np.array([[0.62, 0.38, -0.10],
                     [-0.20, 1.10, 0.12],
                     [0.05, -0.15, 0.95]])


# ------------------------------------------------------------------ LUT fixtures
def lut_reference(logrgb: np.ndarray) -> np.ndarray:
    """A non-separable 'F-Log2/F-Gamut -> BT.709 gamma 2.4' transform for testing."""
    lin = flog2_decode(logrgb) * 0.85 / 0.9
    m = np.linalg.inv(rgb_to_xyz_matrix(BT709_PRIMARIES, D65_xy)) @ XYZ_FROM_FGAMUT
    return np.clip(lin @ m.T, 0, 1) ** (1 / 2.4)


FUJI_HEADER = ("#title:FLog2_to_TEST\n#model:GFX ETERNA 55\n#FUJIFILM Corporation\n"
               "#Gamma:F-Log2 to TEST\n#Gamut:F-Gamut to ITU-R BT.709\n#Version:1.00\n\n")


@pytest.fixture(scope="session")
def fuji_style_cube(tmp_path_factory):
    """65^3 cube with Fujifilm-style header and NO trailing newline (wc -l = 274624)."""
    N = 65
    g = np.linspace(0, 1, N)
    B, G, R = np.meshgrid(g, g, g, indexing="ij")  # red fastest in file order
    vals = lut_reference(np.stack([R, G, B], -1).reshape(-1, 3))
    body = "\n".join(f"{a:.6f} {b:.6f} {c:.6f}" for a, b, c in vals)
    p = tmp_path_factory.mktemp("lut") / "FLog2_to_TEST.cube"
    p.write_text(FUJI_HEADER + f"LUT_3D_SIZE {N}\n\n" + body)
    return p


# ------------------------------------------------------------------ DNG profiles
def ideal_forward_matrix(C: np.ndarray, white_xy) -> np.ndarray:
    """FM for an ideal linear camera C under illuminant white_xy (WB'd camera -> XYZ_D50)."""
    n = C @ xy_to_XYZ(white_xy)
    return bradford(white_xy, D50_xy) @ np.linalg.inv(C) @ np.diag(n)


def write_profile_dng(path, color_matrices, illuminants, forward_matrices=None,
                      as_shot_neutral=None, unique_model="Sony ILCE-7RM3",
                      camera_calibrations=None, analog_balance=None):
    tags = [(50706, 1, 4, (1, 4, 0, 0), True),
            (50708, 2, len(unique_model) + 1, unique_model.encode() + b"\0", True)]
    for i, (cm, il) in enumerate(zip(color_matrices, illuminants)):
        tags.append((50721 + i, 10, 9, _srational(cm), True))
        tags.append((50778 + i, 3, 1, il, True))
        if forward_matrices is not None:
            tags.append((50964 + i, 10, 9, _srational(forward_matrices[i]), True))
        if camera_calibrations is not None:
            tags.append((50723 + i, 10, 9, _srational(camera_calibrations[i]), True))
    if as_shot_neutral is not None:
        tags.append((50728, 5, 3, _srational(as_shot_neutral), True))
    if analog_balance is not None:
        tags.append((50727, 5, 3, _srational(analog_balance), True))
    tifffile.imwrite(path, np.zeros((8, 8, 3), np.uint16), photometric=34892, planarconfig="contig",
                     metadata=None, extratags=tags)
    return path


@pytest.fixture
def ideal_profile_dng(tmp_path):
    """Dual-illuminant (Std A / D65) profile of CAMERA_C with ForwardMatrices, D65 as-shot."""
    fms = [ideal_forward_matrix(CAMERA_C, STD_A_xy), ideal_forward_matrix(CAMERA_C, D65_xy)]
    n = CAMERA_C @ xy_to_XYZ(D65_xy)
    return write_profile_dng(tmp_path / "profile.dng", [CAMERA_C, CAMERA_C], [17, 21], fms, n / n.max())


# ------------------------------------------------------------------ synthetic "raw"
@pytest.fixture
def fgamut_scene(tmp_path):
    """LinearRaw DNG whose pixels are linear F-Gamut: LibRaw 'camera RGB' == F-Gamut.

    Centre patch = neutral 10/78 (ISO 12232 grey), plus a red and a blue patch.
    """
    H, W = 60, 90
    img = np.tile(np.linspace(0.01, 0.9, W, dtype=np.float32)[None, :, None], (H, 1, 3))
    img[20:40, 35:55] = 10 / 78
    img[5:15, 5:20] = (0.30, 0.08, 0.05)
    img[45:55, 70:85] = (0.04, 0.06, 0.25)
    path = tmp_path / "scene.dng"
    write_linear_dng(path, img, 1, "SRawFijiLUT", "Synthetic", "test")  # unknown model: LibRaw must use the DNG ColorMatrix
    return path, img


@pytest.fixture
def fgamut_camera_profile(tmp_path):
    """Profile DNG describing the F-Gamut 'camera' of fgamut_scene (C = XYZ -> F-Gamut)."""
    C = FGAMUT_FROM_XYZ
    fms = [ideal_forward_matrix(C, STD_A_xy), ideal_forward_matrix(C, D65_xy)]
    return write_profile_dng(tmp_path / "template.dng", [C, C], [17, 21], fms, [1, 1, 1],
                             unique_model="SRawFijiLUT Synthetic")


# ------------------------------------------------------------------ fake converter
FAKE_CONVERTER = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, shutil, subprocess, sys
    args = sys.argv[1:]
    log = os.environ.get("FAKE_DNG_LOG")
    if log:
        json.dump(args, open(log, "w"))
    out_dir = args[args.index("-d") + 1]
    name = args[args.index("-o") + 1]
    src = args[-1]
    mode = os.environ.get("FAKE_DNG_MODE", "ok")
    if not (os.path.isabs(out_dir) and os.path.isabs(src) and os.path.isdir(out_dir)):
        sys.exit(0)  # real converter fails silently on relative paths / missing dir
    target = os.path.join(out_dir, name)
    template = os.environ["FAKE_DNG_TEMPLATE"]
    if mode == "silent":
        sys.exit(0)
    if mode == "delayed":  # return immediately, write later (Windows GUI-subsystem behaviour)
        subprocess.Popen([sys.executable, "-c",
            "import time, shutil, sys; time.sleep(1.0); shutil.copy(sys.argv[1], sys.argv[2])",
            template, target])
        sys.exit(0)
    shutil.copy(template, target)
""")


@pytest.fixture
def fake_converter(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "Adobe DNG Converter"
    exe.parent.mkdir()
    exe.write_text(FAKE_CONVERTER)
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    logf = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_DNG_LOG", str(logf))
    return exe, logf


def pytest_configure(config):
    config.addinivalue_line("markers", "realraw: needs SRAWFIJILUT_TEST_RAW=/path/to/file.ARW")
