"""SRawFujiLUT: Sony raw -> scene-linear reflectance (F-Gamut) -> F-Log2 -> 3D LUT.

Public API
----------
>>> from srawfujilut import PipelineConfig, process
>>> cfg = PipelineConfig(cube="FLog2_to_REALA-ACE.cube", grey=0.11)
>>> result = process("DSC01234.ARW", cfg)
"""
from .colorimetry import FGAMUT_FROM_XYZ, XYZ_FROM_FGAMUT
from .cube import Cube3D, apply_tetrahedral, read_cube
from .dng_profile import DngColorProfile
from .flog2 import flog2_decode, flog2_encode
from .pipeline import PipelineConfig, ProcessResult, measure_grey, process
from .preview import PreviewResult, preview

__version__ = "0.2.0"

__all__ = [
    "Cube3D", "DngColorProfile", "FGAMUT_FROM_XYZ", "PipelineConfig", "ProcessResult",
    "XYZ_FROM_FGAMUT", "apply_tetrahedral", "flog2_decode", "flog2_encode",
    "measure_grey", "preview", "PreviewResult", "process", "read_cube", "__version__",
]
