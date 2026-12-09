"""Reading .cube 3D LUTs and applying them with tetrahedral interpolation."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np


@dataclass
class Cube3D:
    table: np.ndarray                      # (N, N, N, 3), indexed [r, g, b]
    domain_min: np.ndarray = field(default_factory=lambda: np.zeros(3))
    domain_max: np.ndarray = field(default_factory=lambda: np.ones(3))
    title: str = ""
    comments: list = field(default_factory=list)

    @property
    def size(self) -> int:
        return self.table.shape[0]

    def apply(self, rgb: np.ndarray) -> np.ndarray:
        return apply_tetrahedral(rgb, self.table, self.domain_min, self.domain_max)


def read_cube(path) -> Cube3D:
    """Parse an IRIDAS/Resolve .cube 3D LUT (red varies fastest)."""
    size, dmin, dmax, title, rows, comments = None, np.zeros(3), np.ones(3), "", [], []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            if s.startswith("#"):
                comments.append(s[1:].strip())
                continue
            key, *rest = s.split()
            K = key.upper()
            if K == "LUT_3D_SIZE":
                size = int(rest[0])
            elif K == "LUT_1D_SIZE":
                raise ValueError(f"{path}: 1D .cube LUTs are not supported")
            elif K == "DOMAIN_MIN":
                dmin = np.array(rest[:3], float)
            elif K == "DOMAIN_MAX":
                dmax = np.array(rest[:3], float)
            elif K == "LUT_3D_INPUT_RANGE":  # Resolve variant
                dmin[:], dmax[:] = float(rest[0]), float(rest[1])
            elif K == "TITLE":
                title = s[5:].strip().strip('"')
            else:
                rows.append(s)
    if size is None:
        raise ValueError(f"{path}: no LUT_3D_SIZE in header")
    data = np.array(" ".join(rows).split(), dtype=np.float64)
    if data.size != 3 * size ** 3:
        raise ValueError(f"{path}: expected {size ** 3} RGB rows for LUT_3D_SIZE {size}, "
                         f"found {data.size / 3:g}")
    if not title:
        title = next((c.split(":", 1)[1] for c in comments if c.lower().startswith("title:")),
                     Path(path).stem)
    table = data.reshape(size, size, size, 3).transpose(2, 1, 0, 3).copy()
    return Cube3D(table, dmin, dmax, title, comments)


def write_cube(path, table: np.ndarray, title: str = "", header_comments=()) -> None:
    """Write a (N,N,N,3) [r,g,b]-indexed table as .cube (used by tests and tooling)."""
    N = table.shape[0]
    lines = [f"#{c}" for c in header_comments]
    if title:
        lines.append(f'TITLE "{title}"')
    lines.append(f"LUT_3D_SIZE {N}")
    flat = table.transpose(2, 1, 0, 3).reshape(-1, 3)
    lines += [f"{r:.6f} {g:.6f} {b:.6f}" for r, g, b in flat]
    Path(path).write_text("\n".join(lines) + "\n")


def apply_tetrahedral(rgb, table, domain_min=np.zeros(3), domain_max=np.ones(3),
                      chunk: int = 1 << 21) -> np.ndarray:
    """Tetrahedral interpolation of an [r,g,b]-indexed 3D table, processed in chunks."""
    rgb = np.asarray(rgb)
    N = table.shape[0]
    flat = rgb.reshape(-1, 3)
    out = np.empty(flat.shape, dtype=np.float32)
    dmin, span = np.asarray(domain_min), np.asarray(domain_max) - np.asarray(domain_min)
    for s in range(0, flat.shape[0], chunk):
        x = np.nan_to_num((flat[s:s + chunk] - dmin) / span * (N - 1), nan=0.0)
        x = np.clip(x, 0, N - 1)
        i = np.minimum(np.floor(x).astype(np.int32), N - 2)
        f = x - i
        r, g, b = i[:, 0], i[:, 1], i[:, 2]
        fr, fg, fb = f[:, :1], f[:, 1:2], f[:, 2:]

        def C(dr, dg, db):
            return table[r + dr, g + dg, b + db]

        c000, c111 = C(0, 0, 0), C(1, 1, 1)
        cases = (
            ((fr >= fg) & (fg >= fb), lambda: (1 - fr) * c000 + (fr - fg) * C(1, 0, 0) + (fg - fb) * C(1, 1, 0) + fb * c111),
            ((fr >= fb) & (fb > fg),  lambda: (1 - fr) * c000 + (fr - fb) * C(1, 0, 0) + (fb - fg) * C(1, 0, 1) + fg * c111),
            ((fb > fr) & (fr >= fg),  lambda: (1 - fb) * c000 + (fb - fr) * C(0, 0, 1) + (fr - fg) * C(1, 0, 1) + fg * c111),
            ((fg > fr) & (fr >= fb),  lambda: (1 - fg) * c000 + (fg - fr) * C(0, 1, 0) + (fr - fb) * C(1, 1, 0) + fb * c111),
            ((fg >= fb) & (fb > fr),  lambda: (1 - fg) * c000 + (fg - fb) * C(0, 1, 0) + (fb - fr) * C(0, 1, 1) + fr * c111),
            ((fb > fg) & (fg > fr),   lambda: (1 - fb) * c000 + (fb - fg) * C(0, 0, 1) + (fg - fr) * C(0, 1, 1) + fr * c111),
        )
        res = np.empty((x.shape[0], 3))
        done = np.zeros(x.shape[0], bool)
        for m, fn in cases:
            m = m[:, 0] & ~done
            if m.any():
                res[m] = fn()[m]
            done |= m
        out[s:s + chunk] = res
    return out.reshape(rgb.shape)
