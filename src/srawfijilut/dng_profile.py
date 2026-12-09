"""DNG colour model: read ColorMatrix/ForwardMatrix tags and build camera -> F-Gamut.

Implements the DNG specification (1.4-1.7, chapter 6 "Mapping Camera Color Space to CIE
XYZ Space") the way the Adobe DNG SDK does it (dng_color_spec):

* white point from AsShotNeutral by fixed-point iteration over the interpolated
  ColorMatrix (NeutralToXY),
* dual-illuminant interpolation linear in inverse correlated colour temperature,
* ForwardMatrix path:   CameraToPCS = FM * D * Inverse(AB * CC)
  ColorMatrix fallback: CameraToPCS = Inverse(AB * CC * CM * CA(D50 -> white)) (scaled)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

from .colorimetry import (D50_XYZ_ICC, D50_xy, D65_xy, FGAMUT_FROM_XYZ, XYZ_to_xy, bradford,
                          normalise_neutral, xy_to_XYZ, xy_to_cct)

#: EXIF LightSource code -> temperature (K), as in the DNG SDK (dng_camera_profile.cpp)
ILLUMINANT_TEMPERATURE = {
    1: 5500.0,    # Daylight
    2: 4150.0,    # Fluorescent
    3: 2850.0,    # Tungsten
    4: 5500.0,    # Flash
    9: 5500.0,    # Fine weather
    10: 6500.0,   # Cloudy
    11: 7500.0,   # Shade
    12: 6400.0,   # Daylight fluorescent
    13: 5050.0,   # Day white fluorescent
    14: 4150.0,   # Cool white fluorescent
    15: 3525.0,   # White fluorescent
    16: 2925.0,   # Warm white fluorescent
    17: 2850.0,   # Standard light A
    18: 5500.0,   # Standard light B
    19: 6500.0,   # Standard light C
    20: 5500.0,   # D55
    21: 6500.0,   # D65
    22: 7500.0,   # D75
    23: 5000.0,   # D50
    24: 3200.0,   # ISO studio tungsten
}
ILLUMINANT_NAME = {17: "Standard A", 21: "D65", 23: "D50", 20: "D55", 22: "D75", 1: "Daylight",
                   3: "Tungsten", 24: "ISO studio tungsten"}

TAGS = dict(UniqueCameraModel=50708, ColorMatrix1=50721, ColorMatrix2=50722,
            CameraCalibration1=50723, CameraCalibration2=50724, AnalogBalance=50727,
            AsShotNeutral=50728, AsShotWhiteXY=50729, BaselineExposure=50730,
            CalibrationIlluminant1=50778, CalibrationIlluminant2=50779, ProfileName=50936,
            ForwardMatrix1=50964, ForwardMatrix2=50965, CalibrationIlluminant3=52529)


def _tag_values(tag) -> np.ndarray:
    dtype, v = tag
    arr = np.asarray(v if np.ndim(v) else [v], dtype=np.float64).ravel()
    if dtype in (5, 10):  # RATIONAL / SRATIONAL -> (num, den) pairs
        arr = arr[0::2] / arr[1::2]
    return arr


def _normalise_forward(fm: np.ndarray) -> np.ndarray:
    """Scale rows so that camera (1,1,1) maps to the PCS white (DNG SDK NormalizeForwardMatrix)."""
    return np.diag(D50_XYZ_ICC / (fm @ np.ones(3))) @ fm


@dataclass
class DngColorProfile:
    illuminants: list
    color_matrices: list
    forward_matrices: list = field(default_factory=list)
    camera_calibrations: list = field(default_factory=list)
    analog_balance: np.ndarray = field(default_factory=lambda: np.ones(3))
    as_shot_neutral: Optional[np.ndarray] = None
    as_shot_white_xy: Optional[np.ndarray] = None
    baseline_exposure: float = 0.0
    unique_camera_model: str = ""
    profile_name: str = ""
    source: str = ""
    has_third_illuminant: bool = False

    # ------------------------------------------------------------------ reading
    @classmethod
    def from_dng(cls, path) -> "DngColorProfile":
        import tifffile

        path = Path(path)
        found: dict = {}  # name -> (TIFF dtype code, value)
        with tifffile.TiffFile(path) as tf:
            for name, code in TAGS.items():
                for page in tf.pages:  # colour tags live in IFD0, but be tolerant
                    t = page.tags.get(code)
                    if t is not None:
                        found[name] = (int(t.dtype), t.value)
                        break
        if "ColorMatrix1" not in found:
            raise ValueError(f"{path}: no ColorMatrix1 - not a DNG with a camera profile")

        def mat(n):
            return _tag_values(found[n]).reshape(3, 3) if n in found else None

        def val(n, default=None):
            return _tag_values(found[n]) if n in found else default

        def text(n):
            if n not in found:
                return ""
            v = found[n][1]
            return (v.decode("latin-1") if isinstance(v, bytes) else str(v)).strip("\0 ")

        cms, fms, ccs, ills = [mat("ColorMatrix1")], [], [], [int(val("CalibrationIlluminant1", [21])[0])]
        if mat("ColorMatrix2") is not None:
            cms.append(mat("ColorMatrix2"))
            ills.append(int(val("CalibrationIlluminant2", [21])[0]))
        for i in range(1, len(cms) + 1):
            if mat(f"ForwardMatrix{i}") is not None:
                fms.append(mat(f"ForwardMatrix{i}"))
            ccs.append(mat(f"CameraCalibration{i}") if mat(f"CameraCalibration{i}") is not None else np.eye(3))
        if fms and len(fms) != len(cms):
            fms = []  # spec: ForwardMatrix must be given for every illuminant, else ignore
        be = val("BaselineExposure")
        return cls(illuminants=ills, color_matrices=cms, forward_matrices=fms,
                   camera_calibrations=ccs,
                   analog_balance=val("AnalogBalance", np.ones(3))[:3],
                   as_shot_neutral=val("AsShotNeutral")[:3] if "AsShotNeutral" in found else None,
                   as_shot_white_xy=val("AsShotWhiteXY")[:2] if "AsShotWhiteXY" in found else None,
                   baseline_exposure=float(be[0]) if be is not None else 0.0,
                   unique_camera_model=text("UniqueCameraModel"), profile_name=text("ProfileName"),
                   source=str(path), has_third_illuminant="CalibrationIlluminant3" in found)

    # ------------------------------------------------------------ interpolation
    @property
    def temperatures(self) -> list:
        return [ILLUMINANT_TEMPERATURE.get(i, 5000.0) for i in self.illuminants]

    def weight(self, white_xy) -> float:
        """Weight of illuminant 1 (DNG SDK: linear in 1/CCT, clamped to [0, 1])."""
        if len(self.illuminants) < 2:
            return 1.0
        t1, t2 = self.temperatures
        if t1 == t2:
            return 1.0
        T = xy_to_cct(white_xy)
        lo, hi = (t1, t2) if t1 < t2 else (t2, t1)
        if T <= lo:
            g_lo = 1.0
        elif T >= hi:
            g_lo = 0.0
        else:
            g_lo = (1.0 / T - 1.0 / hi) / (1.0 / lo - 1.0 / hi)
        return g_lo if t1 < t2 else 1.0 - g_lo

    @staticmethod
    def _mix(mats, g):
        return mats[0] if len(mats) == 1 else g * mats[0] + (1.0 - g) * mats[1]

    def _AB_CC(self, g) -> np.ndarray:
        return np.diag(self.analog_balance) @ self._mix(self.camera_calibrations, g)

    def xyz_to_camera(self, white_xy) -> np.ndarray:
        g = self.weight(white_xy)
        return self._AB_CC(g) @ self._mix(self.color_matrices, g)

    # --------------------------------------------------------------- white point
    def neutral_to_xy(self, neutral, max_passes: int = 30) -> np.ndarray:
        """Scene white chromaticity from a camera neutral (DNG SDK NeutralToXY)."""
        neutral = np.asarray(neutral, float)
        last = D50_xy.copy()
        for n in range(max_passes):
            nxt = XYZ_to_xy(np.linalg.solve(self.xyz_to_camera(last), neutral))
            if np.abs(nxt - last).sum() < 1e-7:
                return nxt
            if n == max_passes - 1:  # oscillating: take the midpoint
                nxt = 0.5 * (last + nxt)
            last = nxt
        return last

    def as_shot_white(self) -> Optional[np.ndarray]:
        if self.as_shot_neutral is not None:
            return self.neutral_to_xy(self.as_shot_neutral)
        return None if self.as_shot_white_xy is None else np.asarray(self.as_shot_white_xy)

    # ------------------------------------------------------------- matrices
    def camera_to_pcs(self, white_xy) -> np.ndarray:
        """Raw (non-white-balanced) camera RGB -> XYZ relative to D50 (DNG PCS)."""
        g = self.weight(white_xy)
        ab_cc = self._AB_CC(g)
        xyz_to_cam = ab_cc @ self._mix(self.color_matrices, g)
        cam_white = xyz_to_cam @ xy_to_XYZ(white_xy)
        cam_white = np.clip(cam_white / cam_white.max(), 1e-3, 1.0)
        if self.forward_matrices:
            fm = _normalise_forward(self._mix([_normalise_forward(f) for f in self.forward_matrices], g))
            ref_white = np.linalg.solve(ab_cc, cam_white)
            return fm @ np.diag(1.0 / ref_white) @ np.linalg.inv(ab_cc)
        pcs_to_cam = xyz_to_cam @ bradford(D50_xy, white_xy)
        pcs_to_cam = pcs_to_cam / (pcs_to_cam @ D50_XYZ_ICC).max()
        return np.linalg.inv(pcs_to_cam)

    def camera_wb_to_fgamut(self, white_xy, wb_multipliers) -> np.ndarray:
        """Matrix for LibRaw-style white-balanced camera RGB (raw * multipliers) -> F-Gamut.

        PCS (D50) is adapted to D65 with Bradford, so the scene white lands on F-Gamut's
        D65 neutral - the same thing a camera's own log encoding does.
        """
        M = (FGAMUT_FROM_XYZ @ bradford(D50_xy, D65_xy) @ self.camera_to_pcs(white_xy)
             @ np.diag(1.0 / np.asarray(wb_multipliers, float)[:3]))
        return normalise_neutral(M)

    @property
    def method(self) -> str:
        return "ForwardMatrix" if self.forward_matrices else "ColorMatrix"

    def describe(self) -> str:
        np.set_printoptions(precision=4, suppress=True)
        lines = [f"source              {self.source}",
                 f"UniqueCameraModel   {self.unique_camera_model}",
                 f"ProfileName         {self.profile_name or '-'}",
                 f"method              {self.method}"]
        for i, il in enumerate(self.illuminants):
            lines.append(f"illuminant {i + 1}        {il} ({ILLUMINANT_NAME.get(il, '?')}, "
                         f"{ILLUMINANT_TEMPERATURE.get(il, 5000):.0f} K)")
            lines.append(f"  ColorMatrix{i + 1}     " + str(self.color_matrices[i]).replace("\n", "\n" + " " * 20))
            if self.forward_matrices:
                lines.append(f"  ForwardMatrix{i + 1}   " + str(self.forward_matrices[i]).replace("\n", "\n" + " " * 20))
        lines.append(f"AnalogBalance       {self.analog_balance}")
        lines.append(f"AsShotNeutral       {self.as_shot_neutral}")
        lines.append(f"BaselineExposure    {self.baseline_exposure:+.3f} EV (ignored: exposure comes from --grey)")
        if self.has_third_illuminant:
            lines.append("note                DNG 1.6 third illuminant present - only 1 and 2 are used")
        return "\n".join(lines)
