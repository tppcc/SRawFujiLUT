"""Run Adobe DNG Converter from the command line.

Known behaviour of the converter's CLI (Adobe "DNG Converter Command Line" notes and
user reports) that this module defends against:

* input file and output directory must be fully qualified paths;
* the output directory must already exist, otherwise it fails silently;
* unsupported cameras / bad paths fail silently, sometimes with exit code 0;
* on Windows, started from an interactive prompt, it can return before the file is
  written - so we wait until the DNG exists, its size is stable and it parses;
* re-running into a directory that already holds NAME.dng produces NAME_1.dng.

Options used by default: ``-c`` (lossless compressed, keeps the CFA data) and ``-p0``
(no JPEG preview, faster). Only the colour tags are read from the result.
"""
from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

MAC_BUNDLE_BINARY = Path("Contents/MacOS/Adobe DNG Converter")
DEFAULT_LOCATIONS = (
    Path("/Applications/Adobe DNG Converter.app") / MAC_BUNDLE_BINARY,
    Path(r"C:\Program Files\Adobe\Adobe DNG Converter\Adobe DNG Converter.exe"),
    Path(r"C:\Program Files\Adobe DNG Converter.exe"),
    Path(r"C:\Program Files (x86)\Adobe\Adobe DNG Converter.exe"),
)
DEFAULT_OPTIONS = ("-c", "-p0")


class AdobeDngError(RuntimeError):
    pass


def resolve_converter(path=None) -> Path:
    """Locate the converter executable. Accepts the binary, a macOS .app bundle or 'auto'."""
    if path in (None, "", "auto"):
        for cand in DEFAULT_LOCATIONS:
            if cand.is_file():
                return cand
        which = shutil.which("Adobe DNG Converter") or shutil.which("dngconverter")
        if which:
            return Path(which)
        raise AdobeDngError("Adobe DNG Converter not found in default locations; "
                            "pass its path with --adobe-dng PATH")
    p = Path(path).expanduser()
    if p.suffix == ".app" or (p.is_dir() and (p / MAC_BUNDLE_BINARY).is_file()):
        p = p / MAC_BUNDLE_BINARY
    if not p.is_file():
        raise AdobeDngError(f"Adobe DNG Converter executable not found: {p}")
    return p.resolve()


def build_command(exe, raw: Path, out_dir: Path, out_name: str, options=DEFAULT_OPTIONS) -> list:
    # options must precede the file name; every path fully qualified
    return [str(exe), *options, "-d", str(out_dir), "-o", out_name, str(raw)]


def _is_complete_dng(path: Path) -> bool:
    try:
        import tifffile

        with tifffile.TiffFile(path) as tf:
            return tf.pages[0].tags.get(50706) is not None  # DNGVersion
    except Exception:
        return False


def _wait_for_dng(path: Path, timeout: float, poll: float) -> bool:
    deadline, last = time.monotonic() + timeout, -1
    while time.monotonic() < deadline:
        if path.is_file():
            size = path.stat().st_size
            if size > 0 and size == last and _is_complete_dng(path):
                return True
            last = size
        time.sleep(poll)
    return path.is_file() and _is_complete_dng(path)


def convert(raw, converter=None, out_dir=None, options=DEFAULT_OPTIONS, timeout: float = 300.0,
            poll: float = 0.25, reuse: bool = True) -> Path:
    """Convert one raw file to DNG; returns the DNG path."""
    exe = resolve_converter(converter)
    raw = Path(raw).expanduser().resolve(strict=True)
    out_dir = Path(out_dir if out_dir is not None else raw.parent).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{raw.stem}.dng"
    if target.exists():
        if reuse and _is_complete_dng(target):
            log.info("reusing existing DNG %s", target)
            return target
        target.unlink()
    cmd = build_command(exe, raw, out_dir, target.name, options)
    log.debug("running %s", cmd)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise AdobeDngError(f"Adobe DNG Converter timed out after {timeout:.0f} s") from e
    if not _wait_for_dng(target, timeout, poll):
        raise AdobeDngError(
            f"Adobe DNG Converter produced no valid DNG at {target}\n"
            f"  command : {cmd}\n  exit    : {proc.returncode}\n"
            f"  stdout  : {proc.stdout.strip()[-500:]}\n  stderr  : {proc.stderr.strip()[-500:]}\n"
            "  hints   : is this camera supported by your converter version? "
            "is the output directory writable?")
    return target


@contextlib.contextmanager
def converted_dng(raw, converter=None, keep_dir=None, **kw):
    """Context manager: yields a converted DNG; deletes it afterwards unless keep_dir is set."""
    if keep_dir is not None:
        yield convert(raw, converter, out_dir=keep_dir, **kw)
        return
    with tempfile.TemporaryDirectory(prefix="srawfujilut_dng_") as tmp:
        yield convert(raw, converter, out_dir=tmp, reuse=False, **kw)
