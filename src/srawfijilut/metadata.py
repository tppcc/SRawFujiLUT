"""Copy EXIF / XMP / IPTC / GPS / MakerNotes from the source raw with exiftool."""
from __future__ import annotations

import logging
import shutil
import subprocess

log = logging.getLogger(__name__)

EXCLUDE = ("--Orientation",       # written by us to match the stored pixel orientation
           "--ThumbnailImage", "--PreviewImage", "--JpgFromRaw",
           "--ColorSpace")        # EXIF ColorSpace=sRGB would contradict the embedded ICC


def exiftool_command(src, dst, exiftool: str = "exiftool") -> list:
    return [exiftool, "-overwrite_original", "-P", "-TagsFromFile", str(src),
            "-exif:all", "-xmp:all", "-iptc:all", "-gps:all", "-makernotes:all",
            *EXCLUDE, str(dst)]


def copy_metadata(src, dst, exiftool: str | None = None) -> bool:
    exe = exiftool or shutil.which("exiftool")
    if exe is None:
        log.warning("exiftool not found - metadata not copied. Command would be:\n  %s",
                    " ".join(exiftool_command(src, dst)))
        return False
    r = subprocess.run(exiftool_command(src, dst, exe), capture_output=True, text=True)
    if r.returncode != 0:
        log.warning("exiftool failed on %s: %s", dst, r.stderr.strip())
        return False
    log.info("metadata copied -> %s", dst)
    return True
