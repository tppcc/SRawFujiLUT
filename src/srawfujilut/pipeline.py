"""End-to-end processing: raw -> F-Gamut -> reflectance -> F-Log2 -> LUT -> files."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

from . import adobe_dng
from .colorimetry import (XYZ_FROM_FGAMUT, cam_to_fgamut_from_colormatrix,
                          cam_to_fgamut_from_forwardmatrix, cam_to_fgamut_from_rgbcam, xy_to_cct)
from .cube import Cube3D, read_cube
from .decode import DecodedRaw, decode
from .dng_profile import DngColorProfile
from .flog2 import flog2_encode
from .icc import make_icc
from .metadata import copy_metadata
from .writers import write_linear_dng, write_tiff

log = logging.getLogger(__name__)

#: ISO 12232 saturation-based ISO: metered 18 % grey sits at 10/78 of clip (-2.96 EV)
ISO12232_GREY = 10.0 / 78.0
SOFTWARE = "SRawFujiLUT"


@dataclass
class PipelineConfig:
    cube: Optional[str] = None            # .cube 3D LUT with F-Log2 / F-Gamut input
    grey: float = ISO12232_GREY           # stage-2 value of a metered 18 % grey card
    ev: float = 0.0                       # extra exposure (stops)
    # colour: priority forward_matrix > adobe_dng > profile_dng > LibRaw ColorMatrix
    adobe_dng: Optional[str] = None       # converter path, .app bundle, or "auto"
    profile_dng: Optional[str] = None     # existing DNG of the same camera model
    keep_dng_dir: Optional[str] = None    # keep/reuse converted DNGs here
    forward_matrix: Optional[Sequence[float]] = None  # explicit 9 values (D50)
    gamma: float = 2.4                    # display gamma of output ICC (BT.1886 ~ 2.4)
    demosaic: str = "AHD"
    half: bool = False
    out_dir: Optional[str] = None         # default: next to the input
    suffix: Optional[str] = None          # default: "_<LUT title>"
    write_lut: bool = True
    write_flog2: bool = False
    write_scene_dng: bool = False
    copy_metadata: bool = True
    exiftool: Optional[str] = None
    _cube: Optional[Cube3D] = field(default=None, init=False, repr=False)
    _profile: Optional[DngColorProfile] = field(default=None, init=False, repr=False)

    def get_cube(self) -> Optional[Cube3D]:
        if self.cube and self._cube is None:
            self._cube = read_cube(self.cube)
        return self._cube

    def get_profile_dng(self) -> Optional[DngColorProfile]:
        if self.profile_dng and self._profile is None:
            self._profile = DngColorProfile.from_dng(self.profile_dng)
        return self._profile

    @property
    def colour_source(self) -> str:
        if self.forward_matrix is not None:
            return "forward-matrix"
        if self.adobe_dng:
            return "adobe-dng"
        if self.profile_dng:
            return "profile-dng"
        return "libraw"


@dataclass
class ColourSolution:
    decoded: DecodedRaw
    matrix: np.ndarray
    source: str
    white_xy: Optional[np.ndarray] = None
    cct: Optional[float] = None
    profile: Optional[DngColorProfile] = None


@dataclass
class ProcessResult:
    input: Path
    matrix: np.ndarray
    matrix_source: str
    white_xy: Optional[np.ndarray]
    cct: Optional[float]
    k: float
    outputs: dict = field(default_factory=dict)


def _check_model(profile: DngColorProfile, make: str, model: str) -> None:
    ucm = profile.unique_camera_model.lower()
    if model and model.lower() not in ucm and ucm not in f"{make} {model}".lower():
        log.warning("profile DNG is for '%s' but the raw is '%s %s'",
                    profile.unique_camera_model, make, model)


def _from_profile(profile, raw_path, cfg, neutral_from_dng: bool, label: str) -> ColourSolution:
    if neutral_from_dng and profile.as_shot_neutral is not None:
        neutral = profile.as_shot_neutral
        decoded = decode(raw_path, cfg.demosaic, cfg.half, wb_multipliers=1.0 / neutral)
    else:
        decoded = decode(raw_path, cfg.demosaic, cfg.half)
        neutral = decoded.as_shot_neutral
    _check_model(profile, decoded.make, decoded.model)
    white = profile.neutral_to_xy(neutral)
    M = profile.camera_wb_to_fgamut(white, decoded.wb_multipliers)
    return ColourSolution(decoded, M, f"{label} ({profile.method}, "
                                      f"w1={profile.weight(white):.3f})",
                          white, xy_to_cct(white), profile)


def solve_colour(raw_path, cfg: PipelineConfig) -> ColourSolution:
    """Decode the raw and derive the WB'd-camera -> F-Gamut matrix per the configuration."""
    src = cfg.colour_source
    if src == "forward-matrix":
        decoded = decode(raw_path, cfg.demosaic, cfg.half)
        fm = np.asarray(cfg.forward_matrix, float).reshape(3, 3)
        return ColourSolution(decoded, cam_to_fgamut_from_forwardmatrix(fm), "explicit ForwardMatrix")
    if src == "adobe-dng":
        with adobe_dng.converted_dng(raw_path, cfg.adobe_dng, keep_dir=cfg.keep_dng_dir) as dng:
            log.info("Adobe DNG Converter -> %s", dng)
            profile = DngColorProfile.from_dng(dng)
        return _from_profile(profile, raw_path, cfg, True, "Adobe DNG Converter")
    if src == "profile-dng":
        return _from_profile(cfg.get_profile_dng(), raw_path, cfg, False,
                             f"profile DNG {Path(cfg.profile_dng).name}")
    decoded = decode(raw_path, cfg.demosaic, cfg.half)
    if np.abs(decoded.cam_from_xyz).sum() > 0:
        return ColourSolution(decoded, cam_to_fgamut_from_colormatrix(decoded.cam_from_xyz),
                              "LibRaw ColorMatrix (D65)")
    return ColourSolution(decoded, cam_to_fgamut_from_rgbcam(decoded.rgb_cam),
                          "LibRaw rgb_cam (D65)")


def lut_suffix(cfg: PipelineConfig) -> str:
    """File-name suffix of LUT results: ``cfg.suffix`` if given, else ``_<LUT title>``
    (sanitised), else "" when there is no LUT. Shared by the TIFF and the preview JPEG."""
    if cfg.suffix is not None:
        return cfg.suffix
    cube = cfg.get_cube()
    return "_" + "".join(c if c.isalnum() or c in "-_" else "_" for c in cube.title) if cube else ""


def output_paths(raw_path: Path, cfg: PipelineConfig) -> dict:
    out_dir = Path(cfg.out_dir) if cfg.out_dir else raw_path.parent
    stem = raw_path.stem
    return dict(lut=out_dir / f"{stem}{lut_suffix(cfg)}.tif", flog2=out_dir / f"{stem}_FLog2.tif",
                scene_dng=out_dir / f"{stem}_FGamut_linear.dng")


def reflectance_scale(cfg: PipelineConfig) -> float:
    """k such that a metered 18 % grey card (stage-2 value cfg.grey) becomes 0.18."""
    return 0.18 / cfg.grey * 2.0 ** cfg.ev


def log_colour(sol: ColourSolution) -> None:
    d = sol.decoded
    log.info("      %s; WB multipliers %s", sol.source, np.round(d.wb_multipliers, 4))
    if sol.white_xy is not None:
        log.info("      scene white xy %s, CCT %.0f K", np.round(sol.white_xy, 4), sol.cct)
    log.debug("      M =\n%s", np.array2string(sol.matrix, precision=4, suppress_small=True))


def render_and_write(cam_rgb: np.ndarray, sol: ColourSolution, raw_path: Path,
                     cfg: PipelineConfig, paths: dict, write: bool = True) -> tuple:
    """Stages 2-6 on WB'd camera RGB: F-Gamut, reflectance, F-Log2, LUT, files.

    Shared by :func:`process` (full resolution), :func:`srawfujilut.preview.preview`
    (subsampled) and :class:`srawfujilut.preview.LiveView` (``write=False``: identical
    arrays, no files). Returns (outputs dict, k, LUT output array or None, F-Log2 array).
    """
    d = sol.decoded
    fg = cam_rgb @ sol.matrix.T.astype(np.float32)
    k = reflectance_scale(cfg)
    log.info("[3]   reflectance scale k = %.4f; sensor clip = reflectance %.3f (%+.2f EV over grey)",
             k, k, np.log2(k / 0.18))
    if write:
        for p in paths.values():
            p.parent.mkdir(parents=True, exist_ok=True)
    outputs = {}

    if write and cfg.write_scene_dng:
        write_linear_dng(paths["scene_dng"], fg, d.orientation, d.make, d.model, SOFTWARE)
        outputs["scene_dng"] = paths["scene_dng"]

    log.info("[4]   F-Log2 encode")
    logimg = flog2_encode(fg * np.float32(k)).astype(np.float32)
    del fg
    if write and cfg.write_flog2:
        write_tiff(paths["flog2"], logimg, None, d.orientation, SOFTWARE,
                   "F-Log2 / F-Gamut, CV/1023", d.make, d.model)
        outputs["flog2"] = paths["flog2"]

    out = None
    cube = cfg.get_cube()
    if cube is not None and cfg.write_lut:
        log.info("[5]   LUT %s (%d^3, tetrahedral)", cube.title, cube.size)
        out = cube.apply(logimg)
        if write:
            desc = (f"{cube.title}; colour={sol.source}; grey={cfg.grey:.4f}; "
                    f"ev={cfg.ev:+.2f}; display gamma {cfg.gamma:g}")
            write_tiff(paths["lut"], out, make_icc(gamma=cfg.gamma), d.orientation, SOFTWARE,
                       desc, d.make, d.model)
            outputs["lut"] = paths["lut"]
    return outputs, k, out, logimg


def process(raw_path, cfg: PipelineConfig) -> ProcessResult:
    raw_path = Path(raw_path)
    log.info("[1-2] decode + colour: %s", raw_path.name)
    sol = solve_colour(raw_path, cfg)
    log_colour(sol)
    cam, sol.decoded.rgb = sol.decoded.rgb, None  # drop the reference: one full-size copy only
    outputs, k, _, _ = render_and_write(cam, sol, raw_path, cfg, output_paths(raw_path, cfg))
    if cfg.copy_metadata:
        for p in outputs.values():
            copy_metadata(raw_path, p, cfg.exiftool)
    for kind, p in outputs.items():
        log.info("[6]   wrote %-9s %s", kind, p)
    return ProcessResult(raw_path, sol.matrix, sol.source, sol.white_xy, sol.cct, k, outputs)


def measure_grey(raw_path, roi=(0.4, 0.4, 0.6, 0.6), cfg: Optional[PipelineConfig] = None) -> dict:
    """Median stage-2 (F-Gamut linear) value in a ROI given as fractions x0,y0,x1,y1."""
    cfg = cfg or PipelineConfig()
    sol = solve_colour(Path(raw_path), cfg)
    fg = sol.decoded.rgb @ sol.matrix.T.astype(np.float32)
    H, W = fg.shape[:2]
    x0, y0, x1, y1 = roi
    patch = fg[int(y0 * H):int(y1 * H), int(x0 * W):int(x1 * W)].reshape(-1, 3)
    med = np.median(patch, axis=0)
    Y = float(XYZ_FROM_FGAMUT[1] @ med)
    clipped = float(np.mean(patch.max(axis=1) >= 0.999))
    return dict(rgb=med, Y=Y, ev_below_clip=float(np.log2(1.0 / Y)) if Y > 0 else float("inf"),
                clipped_fraction=clipped, colour=sol.source)
