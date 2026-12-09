"""Minimal ICC v2 matrix/TRC display profile writer."""
from __future__ import annotations

import datetime as _dt
import struct

import numpy as np

from .colorimetry import BT709_PRIMARIES, D50_XYZ_ICC, D50_xy, D65_xy, bradford, rgb_to_xyz_matrix


def _s15f16(v: float) -> bytes:
    return struct.pack(">i", int(round(v * 65536)))


def _xyz_tag(v) -> bytes:
    return b"XYZ " + b"\0" * 4 + b"".join(_s15f16(c) for c in v)


def _desc_tag(text: str) -> bytes:
    a = text.encode("ascii", "replace") + b"\0"
    return b"desc" + b"\0" * 4 + struct.pack(">I", len(a)) + a + b"\0" * 8 + b"\0" * 3 + b"\0" * 67


def make_icc(primaries=BT709_PRIMARIES, white_xy=D65_xy, gamma: float = 2.4,
             name: str | None = None, trc_points: int = 4096) -> bytes:
    """RGB display profile: given primaries/white, pure power-law TRC (default BT.1886-like 2.4)."""
    name = name or f"BT.709 primaries, D65, gamma {gamma:g}"
    M = bradford(white_xy, D50_xy) @ rgb_to_xyz_matrix(primaries, white_xy)  # -> PCS (D50)
    curve = np.round(np.linspace(0, 1, trc_points) ** gamma * 65535).astype(">u2").tobytes()
    trc = b"curv" + b"\0" * 4 + struct.pack(">I", trc_points) + curve
    tags = [(b"desc", _desc_tag(name)),
            (b"cprt", b"text" + b"\0" * 4 + b"No copyright, use freely\0"),
            (b"wtpt", _xyz_tag(D50_XYZ_ICC)),
            (b"rXYZ", _xyz_tag(M[:, 0])), (b"gXYZ", _xyz_tag(M[:, 1])), (b"bXYZ", _xyz_tag(M[:, 2])),
            (b"rTRC", trc), (b"gTRC", trc), (b"bTRC", trc)]
    data_start = 128 + 4 + 12 * len(tags)
    table, blob, seen = b"", b"", {}
    for sig, data in tags:
        if data not in seen:  # identical TRCs share storage
            blob += b"\0" * ((-len(blob)) % 4)
            seen[data] = (data_start + len(blob), len(data))
            blob += data
        off, length = seen[data]
        table += sig + struct.pack(">II", off, length)
    body = struct.pack(">I", len(tags)) + table + blob
    now = _dt.datetime.now(_dt.timezone.utc)
    header = (struct.pack(">I", 128 + len(body)) + b"\0" * 4 + struct.pack(">I", 0x02100000)
              + b"mntrRGB XYZ " + struct.pack(">6H", now.year, now.month, now.day,
                                              now.hour, now.minute, now.second)
              + b"acsp" + b"\0" * 24 + struct.pack(">I", 0)
              + b"".join(_s15f16(c) for c in D50_XYZ_ICC) + b"\0" * 4 + b"\0" * 16 + b"\0" * 28)
    assert len(header) == 128
    return header + body
