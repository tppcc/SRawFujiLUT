"""--preview: subsampled TIFF after decode, rest of routine, artifacts removed, JPEG out;
LiveView: the same routine in memory with a decode cache."""
import tempfile

import colour
import numpy as np
import pytest
import tifffile
from PIL import Image

from conftest import lut_reference
from srawfujilut.cli import main
from srawfujilut.flog2 import flog2_encode
from srawfujilut.pipeline import PipelineConfig, output_paths
from srawfujilut.preview import (LIVE_FACTOR, LiveView, apply_orientation, default_live_root,
                                 display_to_srgb, preview, subsample)
from srawfujilut.writers import write_linear_dng

GREY = 10 / 78


@pytest.fixture
def private_tmp(tmp_path, monkeypatch):
    """Route tempfile.mkdtemp into a directory we can inspect for leftovers."""
    d = tmp_path / "systemp"
    d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


def _expected_grey_srgb():
    return display_to_srgb(lut_reference(flog2_encode(np.full((1, 3), 0.18))), 2.4)[0]


# ------------------------------------------------------------------ helpers
def test_subsample_is_area_average():
    a = np.arange(100 * 150 * 3, dtype=np.float32).reshape(100, 150, 3)
    out = subsample(a, 5)
    assert out.shape == (20, 30, 3)
    ref = a.reshape(20, 5, 30, 5, 3).mean(axis=(1, 3))
    assert np.allclose(out, ref, rtol=1e-5)
    assert subsample(a, 1).shape == a.shape


def test_display_to_srgb_matches_colour():
    x = np.linspace(0, 1, 257)
    assert np.allclose(display_to_srgb(x, 2.4), colour.cctf_encoding(x ** 2.4, "sRGB"), atol=1e-7)


@pytest.mark.parametrize("o,shape", [(1, (2, 3)), (3, (2, 3)), (6, (3, 2)), (8, (3, 2))])
def test_apply_orientation_shapes(o, shape):
    a = np.arange(6).reshape(2, 3)
    assert apply_orientation(a, o).shape == shape
    if o == 6:  # 90 deg clockwise: top-left goes to top-right
        assert apply_orientation(a, 6)[0, -1] == a[0, 0]


# ------------------------------------------------------------------ end to end
def test_preview_end_to_end_and_cleanup(fgamut_scene, fuji_style_cube, tmp_path, private_tmp):
    raw, _ = fgamut_scene
    out = tmp_path / "out"
    cfg = PipelineConfig(cube=str(fuji_style_cube), grey=GREY, out_dir=str(out),
                         write_flog2=True, write_scene_dng=True, copy_metadata=False)
    r = preview(raw, cfg, factor=5)
    assert r.jpeg.name == "scene_FLog2_to_TEST_preview.jpg" and r.artifacts_dir is None
    assert sorted(p.name for p in out.iterdir()) == [r.jpeg.name]            # nothing else
    assert list(private_tmp.iterdir()) == []                                # work dir removed
    img = Image.open(r.jpeg)
    assert img.size == (18, 12) and r.size == (12, 18)
    assert img.info.get("icc_profile")
    px = np.asarray(img)[6, 9] / 255.0           # inside the 18 % grey patch
    assert np.abs(px - _expected_grey_srgb()).max() < 3 / 255


def test_preview_keep_artifacts_shows_intermediates(fgamut_scene, fuji_style_cube, tmp_path):
    cfg = PipelineConfig(cube=str(fuji_style_cube), grey=GREY, out_dir=str(tmp_path / "o"),
                         write_flog2=True, copy_metadata=False)
    r = preview(fgamut_scene[0], cfg, factor=5, keep_artifacts=True)
    names = sorted(p.name for p in r.artifacts_dir.iterdir())
    assert names == ["scene_FLog2.tif", "scene_FLog2_to_TEST.tif", "scene_cam_1to5.tif"]
    cam = tifffile.imread(r.artifacts_dir / "scene_cam_1to5.tif")
    assert cam.dtype == np.float32 and cam.shape == (12, 18, 3)
    assert abs(np.median(cam[5:8, 8:11]) - GREY) < 1e-3     # linear, WB'd, not yet scaled


def test_preview_applies_orientation(tmp_path, fuji_style_cube):
    img = np.full((60, 90, 3), 0.05, np.float32)
    img[:10, :10] = 0.6                                   # bright top-left marker
    raw = tmp_path / "rot.dng"
    write_linear_dng(raw, img, 6, "SRawFujiLUT", "Synthetic")   # 90 deg CW
    r = preview(raw, PipelineConfig(cube=str(fuji_style_cube), grey=GREY, copy_metadata=False,
                                    out_dir=str(tmp_path)), factor=5)
    a = np.asarray(Image.open(r.jpeg)).mean(-1)
    assert a.shape == (18, 12)
    assert a[0, -1] > a[-1, 0] + 50                       # marker moved to top-right


def test_preview_with_adobe_dng_leaves_no_dng(fgamut_scene, fgamut_camera_profile, fake_converter,
                                              fuji_style_cube, tmp_path, private_tmp, monkeypatch):
    exe, _ = fake_converter
    monkeypatch.setenv("FAKE_DNG_TEMPLATE", str(fgamut_camera_profile))
    out = tmp_path / "out"
    r = preview(fgamut_scene[0], PipelineConfig(cube=str(fuji_style_cube), grey=GREY,
                                                adobe_dng=str(exe), out_dir=str(out),
                                                copy_metadata=False))
    assert r.matrix_source.startswith("Adobe DNG Converter")
    assert sorted(p.name for p in out.iterdir()) == ["scene_FLog2_to_TEST_preview.jpg"]
    assert list(private_tmp.iterdir()) == []


def test_preview_without_lut_shows_log(fgamut_scene, tmp_path):
    r = preview(fgamut_scene[0], PipelineConfig(grey=GREY, out_dir=str(tmp_path),
                                                copy_metadata=False))
    px = np.asarray(Image.open(r.jpeg))[6, 9] / 255.0
    assert np.abs(px - flog2_encode(0.18)).max() < 3 / 255    # CV 400/1023 shown flat


def test_cli_preview(fgamut_scene, fuji_style_cube, tmp_path, capsys):
    rc = main(["process", str(fgamut_scene[0]), "--cube", str(fuji_style_cube), "--grey",
               str(GREY), "-o", str(tmp_path / "cli"), "--no-metadata", "--preview"])
    assert rc == 0
    assert "scene_FLog2_to_TEST_preview.jpg  (18x12" in capsys.readouterr().out
    assert sorted(p.name for p in (tmp_path / "cli").iterdir()) == [
        "scene_FLog2_to_TEST_preview.jpg"]


@pytest.mark.parametrize("suffix,name", [(None, "scene_FLog2_to_TEST_preview.jpg"),
                                         ("_v2", "scene_v2_preview.jpg"),
                                         ("", "scene_preview.jpg")])
def test_preview_name_follows_lut_suffix(fgamut_scene, fuji_style_cube, tmp_path, suffix, name):
    """The JPEG is named like the LUT TIFF, plus _preview: <stem><suffix>_preview.jpg."""
    cfg = PipelineConfig(cube=str(fuji_style_cube), grey=GREY, out_dir=str(tmp_path),
                         suffix=suffix, copy_metadata=False)
    r = preview(fgamut_scene[0], cfg, factor=5)
    assert r.jpeg.name == name
    assert r.jpeg.name == output_paths(fgamut_scene[0], cfg)["lut"].stem + "_preview.jpg"


def test_cli_preview_suffix(fgamut_scene, fuji_style_cube, tmp_path):
    out = tmp_path / "cli"
    assert main(["process", str(fgamut_scene[0]), "--cube", str(fuji_style_cube), "-o",
                 str(out), "--no-metadata", "--preview", "--suffix", "_ETERNA"]) == 0
    assert [p.name for p in out.iterdir()] == ["scene_ETERNA_preview.jpg"]


def test_preview_without_lut_keeps_plain_name(fgamut_scene, tmp_path):
    r = preview(fgamut_scene[0], PipelineConfig(grey=GREY, out_dir=str(tmp_path),
                                                copy_metadata=False))
    assert r.jpeg.name == "scene_preview.jpg"


# ------------------------------------------------------------------ live view
def test_live_view_matches_preview_and_caches_decode(fgamut_scene, fuji_style_cube, tmp_path):
    raw = fgamut_scene[0]
    cfg = PipelineConfig(cube=str(fuji_style_cube), grey=GREY, out_dir=str(tmp_path / "pv"),
                         copy_metadata=False)
    with LiveView(root=tmp_path, factor=5) as lv:
        assert lv.dir.parent == tmp_path and lv.dir.name.startswith("srawfujilut_live_")
        f1 = lv.render(raw, cfg)
        assert not f1.decode_cached and f1.size == (12, 18)
        assert f1.jpeg.name.startswith("scene_FLog2_to_TEST_live_")
        # same routine as --preview: identical pixels at the same factor and quality
        pv = preview(raw, cfg, factor=5, quality=lv.quality)
        assert np.array_equal(np.asarray(Image.open(f1.jpeg)), np.asarray(Image.open(pv.jpeg)))
        # LUT-side change: decode reused, previous frame replaced, picture changes
        f2 = lv.render(raw, PipelineConfig(cube=str(fuji_style_cube), grey=GREY, ev=1.0,
                                           copy_metadata=False))
        assert f2.decode_cached and f2.jpeg != f1.jpeg and not f1.jpeg.exists()
        assert [p.name for p in lv.dir.iterdir()] == [f2.jpeg.name]
        assert np.asarray(Image.open(f2.jpeg)).mean() > np.asarray(Image.open(pv.jpeg)).mean()
        assert lv.frame_path(f2.jpeg.name) == f2.jpeg and lv.frame_path(f1.jpeg.name) is None
        assert lv.frame_path("../x.jpg") is None
        # colour-side change: decoded again
        f3 = lv.render(raw, PipelineConfig(cube=str(fuji_style_cube), grey=GREY, demosaic="VNG",
                                           copy_metadata=False))
        assert not f3.decode_cached
        live_dir = lv.dir
    assert not live_dir.exists()                       # close() removes everything


def test_live_view_default_factor_and_root():
    assert LIVE_FACTOR == 10
    with LiveView() as lv:
        assert lv.factor == 10 and str(lv.dir).startswith(str(default_live_root()))
    assert str(default_live_root()) in ("/tmp", tempfile.gettempdir())

