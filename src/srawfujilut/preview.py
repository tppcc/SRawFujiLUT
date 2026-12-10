"""Quick preview: raw -> 1:N subsampled linear TIFF -> rest of the routine -> JPEG.

1. decode (LibRaw half-size when N >= 2: one RGB pixel per 2x2 Bayer quad, no demosaic)
   and solve the colour matrix exactly as :func:`srawfujilut.pipeline.process` does;
2. box-filter down to 1:N of the full sensor resolution and write that as a float32 TIFF
   of WB'd linear camera RGB into a private work directory;
3. read the TIFF back and run stages 2-6 (F-Gamut, reflectance, F-Log2, LUT, writers) on it
   via the same :func:`render_and_write` used by full processing, writing any requested
   intermediates into the work directory;
4. convert the display-referred LUT result to sRGB, apply the EXIF orientation to the
   pixels and save ``<stem><suffix>_preview.jpg`` (``<suffix>`` as for the LUT TIFF:
   ``--suffix`` or ``_<LUT title>``);
5. delete the work directory (all artifacts, including a converted Adobe DNG unless
   ``keep_dng_dir`` is set) - unless ``keep_artifacts`` is requested for debugging.

:class:`LiveView` runs the same steps without files (step 2's TIFF and the outputs of
step 3 are skipped; the arrays are identical) and keeps the decoded, colour-solved, subsampled
image of each raw in memory, so a change of LUT, grey, EV or gamma only re-runs stages 2-6.
"""
from __future__ import annotations

import dataclasses
import itertools
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import tifffile

from .metadata import copy_metadata
from .pipeline import (PipelineConfig, log_colour, lut_suffix, output_paths, render_and_write,
                       solve_colour)

log = logging.getLogger(__name__)

DEFAULT_FACTOR = 5.0
LIVE_FACTOR = 10.0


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


# ------------------------------------------------------------------ shared steps
def preview_config(cfg: PipelineConfig, factor: float, work: Path) -> PipelineConfig:
    """Fast variant of ``cfg``: half-size decode for 1:N >= 1:2; a converted DNG lands in
    ``work`` unless the user caches it. Parsed LUT / profile DNG are carried over."""
    fast = dataclasses.replace(cfg, half=cfg.half or factor >= 2,
                               keep_dng_dir=cfg.keep_dng_dir or (str(work / "dng")
                                                                 if cfg.adobe_dng else None))
    fast._cube, fast._profile = cfg.get_cube(), cfg.get_profile_dng()
    return fast


def decode_subsampled(raw_path: Path, fast: PipelineConfig, factor: float):
    """Steps 1-2 in memory: decode + colour solve, box-filter to 1:N of the full sensor size.
    Returns (ColourSolution with ``decoded.rgb`` released, float32 WB'd camera RGB)."""
    log.info("[1]   preview 1:%g - decode %s%s", factor, raw_path.name,
             " (half-size)" if fast.half else "")
    sol = solve_colour(raw_path, fast)
    log_colour(sol)
    d = sol.decoded
    full_w = d.full_size[1] or d.rgb.shape[1]
    remaining = factor * d.rgb.shape[1] / full_w  # what is left after half-size decode
    cam = subsample(d.rgb, remaining)
    d.rgb = None
    return sol, cam


def to_display(lut: Optional[np.ndarray], logimg: np.ndarray, gamma: float,
               orientation: int) -> np.ndarray:
    """Step 4 without the file: LUT result -> sRGB, upright. No LUT: the flat F-Log2 signal."""
    if lut is not None:
        srgb = display_to_srgb(lut, gamma)
    else:
        log.warning("      no LUT given: preview shows the flat F-Log2 signal")
        srgb = logimg
    return apply_orientation(srgb, orientation)


# ------------------------------------------------------------------ preview
def preview_path(raw_path: Path, cfg: PipelineConfig) -> Path:
    out_dir = Path(cfg.out_dir) if cfg.out_dir else raw_path.parent
    return out_dir / f"{raw_path.stem}{lut_suffix(cfg)}_preview.jpg"


def preview(raw_path, cfg: PipelineConfig, factor: float = DEFAULT_FACTOR, quality: int = 90,
            keep_artifacts: bool = False) -> PreviewResult:
    if factor < 1:
        raise ValueError("preview factor must be >= 1 (1:N subsampling)")
    t0 = time.perf_counter()
    raw_path = Path(raw_path)
    jpeg = preview_path(raw_path, cfg)
    jpeg.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="srawfujilut_preview_"))
    try:
        fast = dataclasses.replace(preview_config(cfg, factor, work), out_dir=str(work))
        sol, sub = decode_subsampled(raw_path, fast, factor)
        cam_tif = work / f"{raw_path.stem}_cam_1to{factor:g}.tif"
        tifffile.imwrite(cam_tif, sub, photometric="rgb", metadata=None,
                         description=json.dumps(dict(stage="WB'd linear camera RGB",
                                                     factor=factor, source=str(raw_path))))
        del sub
        cam = tifffile.imread(cam_tif)
        log.info("      subsampled TIFF %dx%d -> %s", cam.shape[1], cam.shape[0], cam_tif.name)

        paths = {k: work / p.name for k, p in output_paths(raw_path, fast).items()}
        outputs, _, lut, logimg = render_and_write(cam, sol, raw_path, fast, paths)
        srgb = to_display(lut, logimg, cfg.gamma, sol.decoded.orientation)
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


# ------------------------------------------------------------------ live view
def default_live_root() -> Path:
    """``/tmp`` where it exists (macOS, Linux), else the system temp directory."""
    return Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())


@dataclass
class LiveFrame:
    jpeg: Path
    size: tuple                 # (height, width) as stored (after orientation)
    factor: float
    seconds: float
    decode_cached: bool         # True: only stages 2-6 ran
    matrix_source: str


class LiveView:
    """Quick 1:N previews (default 1:10) for interactive use, kept in a private directory.

    The expensive part (decode, colour solve, subsample) is cached per raw file and colour
    settings (LRU, ``max_cached`` entries); LUT, ``grey``, ``ev`` and ``gamma`` changes only
    re-run :func:`render_and_write` (``write=False``). Each render writes a new JPEG
    ``<stem><suffix>_live_<n>.jpg`` (new name = no stale browser cache) and deletes the
    previous frame of that raw. Thread-safe; :meth:`close` removes the directory.
    """

    #: PipelineConfig fields that change the decoded / colour-solved image
    COLOUR_FIELDS = ("adobe_dng", "profile_dng", "forward_matrix", "demosaic", "keep_dng_dir")

    def __init__(self, root=None, factor: float = LIVE_FACTOR, quality: int = 90,
                 max_cached: int = 4):
        if factor < 1:
            raise ValueError("live view factor must be >= 1 (1:N subsampling)")
        self.factor, self.quality, self.max_cached = factor, quality, max_cached
        self.dir = Path(tempfile.mkdtemp(prefix=f"srawfujilut_live_{os.getpid()}_",
                                         dir=str(root or default_live_root())))
        self._cache: OrderedDict = OrderedDict()
        self._frames: dict = {}
        self._counter = itertools.count(1)
        self._lock = threading.Lock()

    def _key(self, raw: Path, cfg: PipelineConfig, factor: float) -> tuple:
        st = raw.stat()
        colour = tuple(tuple(v) if isinstance(v, (list, tuple)) else v
                       for v in (getattr(cfg, f) for f in self.COLOUR_FIELDS))
        return (str(raw.resolve()), st.st_mtime_ns, st.st_size, factor, colour)

    def render(self, raw_path, cfg: PipelineConfig, factor: Optional[float] = None) -> LiveFrame:
        factor = float(factor or self.factor)
        if factor < 1:
            raise ValueError("live view factor must be >= 1 (1:N subsampling)")
        raw = Path(raw_path)
        t0 = time.perf_counter()
        with self._lock:
            if not self.dir.is_dir():
                raise RuntimeError("live view is closed")
            fast = preview_config(cfg, factor, self.dir)
            key = self._key(raw, fast, factor)
            cached = key in self._cache
            if cached:
                self._cache.move_to_end(key)
                sol, cam = self._cache[key]
            else:
                sol, cam = decode_subsampled(raw, fast, factor)
                self._cache[key] = (sol, cam)
                while len(self._cache) > self.max_cached:
                    self._cache.popitem(last=False)
            _, _, lut, logimg = render_and_write(cam, sol, raw, fast, {}, write=False)
            srgb = to_display(lut, logimg, cfg.gamma, sol.decoded.orientation)
            jpeg = self.dir / f"{raw.stem}{lut_suffix(cfg)}_live_{next(self._counter):05d}.jpg"
            write_jpeg(jpeg, srgb, self.quality)
            old = self._frames.get(str(raw.resolve()))
            self._frames[str(raw.resolve())] = jpeg
            if old is not None and old != jpeg:
                old.unlink(missing_ok=True)
        return LiveFrame(jpeg, srgb.shape[:2], factor, time.perf_counter() - t0, cached,
                         sol.source)

    def frame_path(self, name: str) -> Optional[Path]:
        """The current frame called ``name`` (a bare file name), or None. For web serving."""
        with self._lock:
            for p in self._frames.values():
                if p.name == name and p.is_file():
                    return p
        return None

    def close(self) -> None:
        with self._lock:
            self._cache.clear()
            self._frames.clear()
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
