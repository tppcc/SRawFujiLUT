"""Command line interface: ``srawfujilut {process,measure,inspect-dng,bridge,panel}``."""
from __future__ import annotations

import argparse
import logging
import sys

import numpy as np

from . import __version__
from .pipeline import ISO12232_GREY, PipelineConfig, measure_grey, process

EPILOG = """\
colour sources (highest priority first)
  --forward-matrix  9 values      fixed DNG ForwardMatrix (D50)
  --adobe-dng [PATH]              run Adobe DNG Converter on each raw, read ColorMatrix1/2 +
                                  ForwardMatrix1/2 + AsShotNeutral, interpolate per DNG spec
  --profile-dng FILE              read the matrices once from an existing DNG of the same
                                  camera model; white balance from each raw
  (default)                       LibRaw's built-in Adobe ColorMatrix (D65 only)

examples
  srawfujilut measure card.ARW --roi 0.4,0.4,0.6,0.6 --adobe-dng "/Applications/Adobe DNG Converter.app"
  srawfujilut process DSC01234.ARW --cube FLog2_to_REALA-ACE.cube --preview      # 1:5 JPEG
  srawfujilut process *.ARW --cube FLog2_to_REALA-ACE.cube --grey 0.11 --ev 2 \\
      --adobe-dng "/Applications/Adobe DNG Converter.app" --keep-dng dng_cache --flog2
"""


def _colour_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("colour (camera RGB -> F-Gamut)")
    g.add_argument("--adobe-dng", nargs="?", const="auto", metavar="PATH",
                   help="Adobe DNG Converter binary or .app bundle; no value = default location")
    g.add_argument("--keep-dng", metavar="DIR",
                   help="keep (and reuse) converted DNGs in DIR instead of a temp dir")
    g.add_argument("--profile-dng", metavar="FILE",
                   help="take ColorMatrix/ForwardMatrix from this DNG (same camera model)")
    g.add_argument("--forward-matrix", metavar="m11,...,m33",
                   help="explicit 9-value ForwardMatrix (D50)")
    g.add_argument("--demosaic", default="AHD",
                   help="LibRaw demosaic algorithm (AHD, DHT, AAHD, DCB, VNG, PPG, LINEAR)")
    g.add_argument("--half", action="store_true", help="half-size decode (fast preview)")


def _config(a) -> PipelineConfig:
    fm = None
    if getattr(a, "forward_matrix", None):
        fm = [float(v) for v in a.forward_matrix.split(",")]
        if len(fm) != 9:
            raise SystemExit("--forward-matrix needs 9 comma-separated values")
    return PipelineConfig(
        cube=getattr(a, "cube", None), grey=getattr(a, "grey", ISO12232_GREY),
        ev=getattr(a, "ev", 0.0), adobe_dng=a.adobe_dng, profile_dng=a.profile_dng,
        keep_dng_dir=a.keep_dng, forward_matrix=fm, gamma=getattr(a, "gamma", 2.4),
        demosaic=a.demosaic, half=a.half, out_dir=getattr(a, "out_dir", None),
        suffix=getattr(a, "suffix", None), write_flog2=getattr(a, "flog2", False),
        write_scene_dng=getattr(a, "scene_dng", False),
        copy_metadata=not getattr(a, "no_metadata", False), exiftool=getattr(a, "exiftool", None))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="srawfujilut", epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                description="Sony raw -> F-Gamut reflectance -> F-Log2 -> 3D LUT")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-v", "--verbose", action="count", default=0)
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("process", help="render raw files through F-Log2 and a .cube LUT",
                        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    pr.add_argument("inputs", nargs="+")
    pr.add_argument("--cube", help=".cube LUT with F-Log2/F-Gamut input")
    pr.add_argument("--grey", type=float, default=ISO12232_GREY,
                    help="F-Gamut linear value of a metered 18%% grey card (from 'measure'; "
                         "default 10/78 = ISO 12232)")
    pr.add_argument("--ev", type=float, default=0.0, help="exposure offset in stops")
    pr.add_argument("--gamma", type=float, default=2.4, help="display gamma of the output ICC")
    pr.add_argument("-o", "--out-dir", help="output directory (default: next to each input)")
    pr.add_argument("--suffix", help="LUT output suffix (default: _<LUT title>)")
    pr.add_argument("--flog2", action="store_true", help="also write the F-Log2 TIFF")
    pr.add_argument("--scene-dng", action="store_true", help="also write linear F-Gamut DNG")
    pr.add_argument("--no-metadata", action="store_true", help="skip exiftool metadata copy")
    pr.add_argument("--exiftool", metavar="PATH", help="path to exiftool")
    pv = pr.add_argument_group("quick preview")
    pv.add_argument("--preview", nargs="?", const=5.0, type=float, metavar="N",
                    help="fast 1:N preview (default N=5): subsampled TIFF after decoding, rest "
                         "of the routine on it, all intermediates deleted, <stem>_preview.jpg kept")
    pv.add_argument("--preview-quality", type=int, default=90, help="JPEG quality (default 90)")
    pv.add_argument("--keep-preview-artifacts", action="store_true",
                    help="debug: keep the preview work directory and report its path")
    _colour_args(pr)

    me = sub.add_parser("measure", help="measure the grey-card value for --grey")
    me.add_argument("input")
    me.add_argument("--roi", default="0.4,0.4,0.6,0.6", help="x0,y0,x1,y1 as image fractions")
    _colour_args(me)

    ins = sub.add_parser("inspect-dng", help="print a DNG's colour profile and derived matrix")
    ins.add_argument("dng")

    from .bridge import add_parser as add_bridge_parser
    from .panel import add_parser as add_panel_parser

    add_bridge_parser(sub)
    add_panel_parser(sub)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    if a.cmd == "bridge":
        from .bridge import main_bridge

        return main_bridge(a)
    if a.cmd == "panel":
        from .panel import main_panel

        return main_panel(a)
    logging.basicConfig(level=logging.DEBUG if a.verbose > 1 else logging.INFO,
                        format="%(message)s")
    np.set_printoptions(precision=5, suppress=True)

    if a.cmd == "inspect-dng":
        from .dng_profile import DngColorProfile

        prof = DngColorProfile.from_dng(a.dng)
        print(prof.describe())
        white = prof.as_shot_white()
        if white is not None:
            from .colorimetry import xy_to_cct

            wb = 1.0 / prof.as_shot_neutral
            print(f"as-shot white xy    {np.round(white, 5)}  CCT {xy_to_cct(white):.0f} K  "
                  f"weight(ill.1) {prof.weight(white):.4f}")
            print("WB'd camera -> F-Gamut\n", prof.camera_wb_to_fgamut(white, wb / wb.min()))
        return 0

    cfg = _config(a)
    if a.cmd == "measure":
        roi = tuple(float(v) for v in a.roi.split(","))
        m = measure_grey(a.input, roi, cfg)
        print(f"colour       {m['colour']}")
        print(f"median RGB   {np.round(m['rgb'], 5)}")
        print(f"Y            {m['Y']:.5f}  ({m['ev_below_clip']:.2f} EV below clip)")
        if m["clipped_fraction"] > 0.001:
            print(f"WARNING      {100 * m['clipped_fraction']:.1f} % of ROI pixels clipped")
        print(f"-> use       --grey {m['Y']:.5f}")
        return 0

    failed = 0
    for path in a.inputs:
        try:
            if a.preview is not None:
                from .preview import preview

                r = preview(path, cfg, a.preview, a.preview_quality, a.keep_preview_artifacts)
                print(f"{r.jpeg}  ({r.size[1]}x{r.size[0]}, {r.seconds:.1f} s)")
            else:
                process(path, cfg)
        except Exception as e:  # keep going in batch mode
            failed += 1
            logging.error("FAILED %s: %s", path, e)
            if a.verbose:
                logging.exception(e)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
