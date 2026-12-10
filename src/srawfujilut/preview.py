"""Quick preview: raw -> 1:N subsampled linear TIFF -> rest of the routine -> JPEG.

1. decode (LibRaw half-size when N >= 2: one RGB pixel per 2x2 Bayer quad, no demosaic)
   and solve the colour matrix exactly as :func:`srawfujilut.pipeline.process` does;
2. box-filter down to 1:N of the full sensor resolution and write that as a float32 TIFF
   of WB'd linear camera RGB into a private work directory;
3. read the TIFF back and run stages 2-6 (F-Gamut, reflectance, F-Log2, LUT, writers) on it
   via the same :func:`render_and_write` used by full processing, writing any requested
   intermediates into the work directory;
4. convert the display-referred LUT result to sRGB, apply the EXIF orientation to the
   pixels and save ``<stem>_preview.jpg``;
5. delete the work directory (all artifacts, including a converted Adobe DNG unless
   ``keep_dng_dir`` is set) - unless ``keep_artifacts`` is requested for debugging.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import tifffile

from .metadata import copy_metadata
from .pipeline import PipelineConfig, log_colour, output_paths, render_and_write, solve_colour

log = logging.getLogger(__name__)

DEFAULT_FACTOR = 5.0


@dataclass
class PreviewResult:
    jpeg: Path
    size: tuple                 # (height, width) of the JPEG as stored (after orientation)
    factor: float               # requested subsampling relative to the full sensor image
    seconds: float
    matrix_source: str
    artifacts_dir: Optional[Path] = None  # only when keep_artifacts=True


# ------------------------------------------------------------------ image helpers
def subsample(rgb: np.ndarray, factor: float) -> np.ndarray:
    """Area-average (box filter) downsampling by ``factor`` (>1) of the given array."""
    if factor <= 1.0:
        return np.ascontiguousarray(rgb, dtype=np.float32)
    from PIL import Image

    H, W = rgb.shape[:2]
    size = (max(1, round(W / factor)), max(1, round(H / factor)))
    chans = [np.asarray(Image.fromarray(np.ascontiguousarray(rgb[..., c], np.float32), "F")
                        .resize(size, Image.BOX)) for c in range(3)]
    return np.stack(chans, -1).astype(np.float32)


def display_to_srgb(img01: np.ndarray, gamma: float) -> np.ndarray:
    """BT.709-primaries pure-gamma display signal -> sRGB-encoded (same primaries)."""
    lin = np.clip(img01, 0.0, 1.0) ** gamma
    return np.where(lin <= 0.0031308, 12.92 * lin, 1.055 * np.power(lin, 1 / 2.4) - 0.055)


def apply_orientation(img: np.ndarray, orientation: int) -> np.ndarray:
    """Rotate/flip pixels so the image displays upright without an Orientation tag."""
    ops = {1: lambda a: a, 2: lambda a: a[:, ::-1], 3: lambda a: a[::-1, ::-1],
           4: lambda a: a[::-1], 5: lambda a: np.swapaxes(a, 0, 1),
           6: lambda a: np.rot90(a, -1), 7: lambda a: np.rot90(a, 1)[::-1],
           8: lambda a: np.rot90(a, 1)}
    return np.ascontiguousarray(ops.get(orientation, ops[1])(img))


def write_jpeg(path, srgb01: np.ndarray, quality: int = 90) -> None:
    from PIL import Image, ImageCms

    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    arr = np.round(np.clip(srgb01, 0, 1) * 255).astype(np.uint8)
    Image.fromarray(arr, "RGB").save(path, "JPEG", quality=quality, icc_profile=icc,
                                     subsampling=0 if quality >= 90 else 2, optimize=True)


# ------------------------------------------------------------------ preview
def preview(raw_path, cfg: PipelineConfig, factor: float = DEFAULT_FACTOR, quality: int = 90,
            keep_artifacts: bool = False) -> PreviewResult:
    if factor < 1:
        raise ValueError("preview factor must be >= 1 (1:N subsampling)")
    t0 = time.perf_counter()
    raw_path = Path(raw_path)
    out_dir = Path(cfg.out_dir) if cfg.out_dir else raw_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    jpeg = out_dir / f"{raw_path.stem}_preview.jpg"
    work = Path(tempfile.mkdtemp(prefix="srawfujilut_preview_"))
    try:
        # fast config: half-size decode; converted DNG lands in the work dir unless cached
        fast = dataclasses.replace(cfg, half=cfg.half or factor >= 2, out_dir=str(work),
                                   keep_dng_dir=cfg.keep_dng_dir or (str(work / "dng")
                                                                     if cfg.adobe_dng else None))
        fast._cube, fast._profile = cfg.get_cube(), cfg.get_profile_dng()

        log.info("[1]   preview 1:%g - decode %s%s", factor, raw_path.name,
                 " (half-size)" if fast.half else "")
        sol = solve_colour(raw_path, fast)
        log_colour(sol)
        d = sol.decoded
        full_w = d.full_size[1] or d.rgb.shape[1]
        remaining = factor * d.rgb.shape[1] / full_w  # what is left after half-size decode
        cam_tif = work / f"{raw_path.stem}_cam_1to{factor:g}.tif"
        tifffile.imwrite(cam_tif, subsample(d.rgb, remaining), photometric="rgb", metadata=None,
                         description=json.dumps(dict(stage="WB'd linear camera RGB",
                                                     factor=factor, source=str(raw_path))))
        d.rgb = None
        cam = tifffile.imread(cam_tif)
        log.info("      subsampled TIFF %dx%d -> %s", cam.shape[1], cam.shape[0], cam_tif.name)

        paths = {k: work / p.name for k, p in output_paths(raw_path, fast).items()}
        outputs, _, lut, logimg = render_and_write(cam, sol, raw_path, fast, paths)
        if lut is not None:
            srgb = display_to_srgb(lut, cfg.gamma)
        else:
            log.warning("      no LUT given: preview shows the flat F-Log2 signal")
            srgb = logimg
        srgb = apply_orientation(srgb, d.orientation)
        write_jpeg(jpeg, srgb, quality)
        if cfg.copy_metadata:
            copy_metadata(raw_path, jpeg, cfg.exiftool)
        log.info("[6]   preview %dx%d -> %s (%d intermediate file(s) in work dir)",
                 srgb.shape[1], srgb.shape[0], jpeg, len(outputs) + 1)
        return PreviewResult(jpeg, srgb.shape[:2], factor, time.perf_counter() - t0, sol.source,
                             work if keep_artifacts else None)
    finally:
        if keep_artifacts:
            log.info("      artifacts kept in %s", work)
        else:
            shutil.rmtree(work, ignore_errors=True)
