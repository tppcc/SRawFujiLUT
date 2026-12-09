"""Adobe DNG Converter integration (with a fake converter) and end-to-end pipeline runs."""
import json
import os
from pathlib import Path

import numpy as np
import pytest
import tifffile

from srawfujilut import adobe_dng
from srawfujilut.cli import main
from srawfujilut.flog2 import flog2_encode
from srawfujilut.pipeline import PipelineConfig, measure_grey, process

GREY = 10 / 78


# ------------------------------------------------------------------ converter wrapper
def test_resolve_macos_app_bundle(tmp_path):
    app = tmp_path / "Adobe DNG Converter.app"
    binary = app / adobe_dng.MAC_BUNDLE_BINARY
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    assert adobe_dng.resolve_converter(app) == binary.resolve()
    with pytest.raises(adobe_dng.AdobeDngError):
        adobe_dng.resolve_converter(tmp_path / "nope")


def test_convert_uses_absolute_paths_and_creates_outdir(fake_converter, fgamut_camera_profile,
                                                        fgamut_scene, tmp_path, monkeypatch):
    exe, logf = fake_converter
    monkeypatch.setenv("FAKE_DNG_TEMPLATE", str(fgamut_camera_profile))
    monkeypatch.chdir(fgamut_scene[0].parent)
    out = adobe_dng.convert(Path(fgamut_scene[0].name), exe, out_dir="rel_out")
    args = json.loads(logf.read_text())
    assert args[:2] == list(adobe_dng.DEFAULT_OPTIONS)
    assert Path(args[args.index("-d") + 1]).is_absolute() and Path(args[-1]).is_absolute()
    assert out.is_file() and out.name == "scene.dng" and out.parent.name == "rel_out"


def test_convert_waits_for_late_writer(fake_converter, fgamut_camera_profile, fgamut_scene,
                                       tmp_path, monkeypatch):
    exe, _ = fake_converter
    monkeypatch.setenv("FAKE_DNG_TEMPLATE", str(fgamut_camera_profile))
    monkeypatch.setenv("FAKE_DNG_MODE", "delayed")
    out = adobe_dng.convert(fgamut_scene[0], exe, out_dir=tmp_path / "late", timeout=20)
    assert out.is_file()


def test_silent_failure_raises(fake_converter, fgamut_camera_profile, fgamut_scene, tmp_path,
                               monkeypatch):
    exe, _ = fake_converter
    monkeypatch.setenv("FAKE_DNG_TEMPLATE", str(fgamut_camera_profile))
    monkeypatch.setenv("FAKE_DNG_MODE", "silent")
    with pytest.raises(adobe_dng.AdobeDngError, match="produced no valid DNG"):
        adobe_dng.convert(fgamut_scene[0], exe, out_dir=tmp_path / "x", timeout=1.5)


# ------------------------------------------------------------------ pipeline
def _patch(img, sl=(slice(25, 35), slice(40, 50))):
    return np.median(img[sl].reshape(-1, 3), axis=0)


@pytest.mark.parametrize("source", ["libraw", "adobe-dng", "profile-dng"])
def test_pipeline_end_to_end(source, fgamut_scene, fgamut_camera_profile, fake_converter,
                             fuji_style_cube, tmp_path, monkeypatch):
    raw, truth = fgamut_scene
    exe, _ = fake_converter
    monkeypatch.setenv("FAKE_DNG_TEMPLATE", str(fgamut_camera_profile))
    cfg = PipelineConfig(cube=str(fuji_style_cube), grey=GREY, out_dir=str(tmp_path / "out"),
                         write_flog2=True, write_scene_dng=True, copy_metadata=False,
                         adobe_dng=str(exe) if source == "adobe-dng" else None,
                         profile_dng=str(fgamut_camera_profile) if source == "profile-dng" else None)
    res = process(raw, cfg)
    assert res.matrix_source.lower().startswith(
        {"libraw": "libraw", "adobe-dng": "adobe", "profile-dng": "profile"}[source])
    # 'camera' == F-Gamut, so the matrix must be identity in every mode
    assert np.abs(res.matrix - np.eye(3)).max() < 2e-3
    assert abs(res.k - 0.18 / GREY) < 1e-9

    log16 = tifffile.imread(res.outputs["flog2"]) / 65535.0
    assert np.abs(_patch(log16) - flog2_encode(0.18)).max() < 2e-4          # CV 400
    red_truth = flog2_encode(truth[10, 10] * 0.18 / GREY)
    assert np.abs(log16[10, 10] - red_truth).max() < 1e-3

    lut = tifffile.TiffFile(res.outputs["lut"]).pages[0]
    assert "InterColorProfile" in lut.tags and lut.dtype == np.uint16
    from conftest import lut_reference
    assert np.abs(_patch(lut.asarray() / 65535.0) - lut_reference(flog2_encode([0.18] * 3))).max() < 2e-3

    scene = tifffile.imread(res.outputs["scene_dng"]) / 65535.0
    assert np.abs(scene - truth).max() < 2e-3


def test_measure_grey_recovers_patch(fgamut_scene):
    m = measure_grey(fgamut_scene[0], (0.45, 0.4, 0.55, 0.6))
    assert abs(m["Y"] - GREY) < 1e-3 and abs(m["ev_below_clip"] - 2.96) < 0.02


def test_cli_inspect_and_measure(fgamut_camera_profile, fgamut_scene, capsys):
    assert main(["inspect-dng", str(fgamut_camera_profile)]) == 0
    out = capsys.readouterr().out
    assert "ForwardMatrix" in out and "CCT 6504 K" in out
    assert main(["measure", str(fgamut_scene[0]), "--roi", "0.45,0.4,0.55,0.6"]) == 0
    assert "--grey 0.128" in capsys.readouterr().out


@pytest.mark.realraw
@pytest.mark.skipif(not os.environ.get("SRAWFIJILUT_TEST_RAW"), reason="SRAWFIJILUT_TEST_RAW not set")
def test_real_raw_smoke(tmp_path):
    cfg = PipelineConfig(out_dir=str(tmp_path), half=True, write_flog2=True, copy_metadata=False,
                         adobe_dng=os.environ.get("SRAWFIJILUT_ADOBE_DNG"))
    res = process(os.environ["SRAWFIJILUT_TEST_RAW"], cfg)
    assert np.allclose(res.matrix @ np.ones(3), 1.0, atol=1e-6)
    assert res.outputs["flog2"].is_file()
