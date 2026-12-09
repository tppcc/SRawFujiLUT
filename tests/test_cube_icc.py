import io

import colour
import numpy as np
import pytest

from conftest import lut_reference
from srawfujilut.cube import apply_tetrahedral, read_cube, write_cube
from srawfujilut.icc import make_icc


def test_fuji_header_and_missing_final_newline(fuji_style_cube):
    text = fuji_style_cube.read_text()
    assert text.count("\n") - text[:text.index("LUT_3D_SIZE")].count("\n") - 2 == 274624
    cube = read_cube(fuji_style_cube)
    assert cube.size == 65 and cube.table.shape == (65, 65, 65, 3)
    assert cube.title == "FLog2_to_TEST"


def test_axis_order_exact_at_nodes(fuji_style_cube):
    cube = read_cube(fuji_style_cube)
    rng = np.random.default_rng(1)
    nodes = rng.integers(0, 65, (2000, 3)) / 64.0
    assert np.abs(cube.apply(nodes) - lut_reference(nodes)).max() < 1e-6


def test_matches_colour_tetrahedral(fuji_style_cube):
    cube = read_cube(fuji_style_cube)
    pts = np.random.default_rng(2).random((100000, 3))
    ref = colour.read_LUT(str(fuji_style_cube)).apply(
        pts, interpolator=colour.algebra.table_interpolation_tetrahedral)
    assert np.abs(cube.apply(pts) - ref).max() < 1e-6


def test_identity_lut_is_exact_and_neutral_axis_stays_neutral(tmp_path):
    N = 17
    g = np.linspace(0, 1, N)
    table = np.stack(np.meshgrid(g, g, g, indexing="ij"), -1)
    write_cube(tmp_path / "id.cube", table, "identity")
    cube = read_cube(tmp_path / "id.cube")
    pts = np.random.default_rng(3).random((5000, 3))
    assert np.abs(cube.apply(pts) - pts).max() < 1e-6
    grey = np.linspace(0, 1, 101)[:, None].repeat(3, 1)
    assert np.ptp(apply_tetrahedral(grey, cube.table), axis=1).max() < 1e-7


def test_truncated_lut_raises(tmp_path):
    p = tmp_path / "bad.cube"
    p.write_text("LUT_3D_SIZE 2\n" + "0 0 0\n" * 7)
    with pytest.raises(ValueError, match="expected 8 RGB rows"):
        read_cube(p)


def test_icc_matches_analytic_via_littlecms():
    Image = pytest.importorskip("PIL.Image")
    from PIL import ImageCms

    prof = ImageCms.ImageCmsProfile(io.BytesIO(make_icc(gamma=2.4)))
    tf = ImageCms.buildTransform(prof, ImageCms.createProfile("sRGB"), "RGB", "RGB",
                                 renderingIntent=1)
    test = np.array([[200, 50, 30], [128, 128, 128], [20, 220, 90], [255, 255, 255], [60, 80, 230]],
                    np.uint8)
    got = np.array(ImageCms.applyTransform(Image.fromarray(test[None]), tf))[0].astype(int)
    exp = np.round(colour.cctf_encoding((test / 255.0) ** 2.4, "sRGB") * 255).astype(int)
    assert np.abs(got - exp).max() <= 1
