# SRawFujiLUT

![Sample Image](docs/resources/sample_images.jpg)
*Sample image, Copyright ©2026*

A Repository for the aim to implement Fujifilm film LUTs on Raw files from other brand. This is done via the F-Log2 -> BT.709 -> TIFF, for which Fuji provided as an open sourced LUT for the GFX Eterna Cameras.

My work mainly focuses on porting a the RAW files from a static image to F-Log2 (Technical spec and forward function, see [docs/docs/resources/F-Log2_DataSheet_E_Ver.1.1.pdf](docs/resources/F-Log2_DataSheet_E_Ver.1.1.pdf)). To accomplish this we first have to reverse the RAW file back to Scene-Linear reflectance, which are easily obtainable in a camera pipeline, but not so easy in post. This involves calibrating the White Balance, cap highlight & shaddow, linearise gammat and so on. After that the F-Log2 transform & F-Log2 -> LUT port follows a simple matrix multiplication.

Note: In the decoding, Adobe DNG converter is prefered, as it gives you better result than LibRAW

What have been done so far:
1. Implemented Sony ARAW -> ... -> 3D LUT -> TIFF (& jpg for previews) pipeline
2. Fully modulised access and APIs
3. Full CLI backend for further development
4. Native Adobe DNG Converter (CLI) & LibRaw support, fall back to LibRaw if no ADNG is found
5. Support to MacOS (Not tested for other OS, MIGHT work as well, might come across path pharsing issue)
6. Capture One support via Apple script, the returned TIFF need to be imported manually into C1
7. Interactive Web UI with Live View (1:10 convoluted preview image visible on the page), integrated 18% grey level calibration with a grey card etc.

TODO:
1. Native Swift/Objective-C based Capture One plugin via SDK, including automatic feed back to the current catalogue as variant
2. Following (1), improve the UI design
3. Support to other output format (PSD, DNG, PNG etc.)
4. Support for other types of RAW files
5. Support for video raws (e.g. S-Log3 -> F-Log2 -> 3DLUT)

---

Sony raw (ARW) → scene-linear reflectance in F-Gamut → Fujifilm F-Log2 → Fujifilm 3D LUT
(e.g. `FLog2_to_REALA-ACE.cube`) → 16-bit TIFF with ICC + copied metadata, optionally a
scene-referred linear DNG.

```
ARW ─LibRaw─▶ WB'd camera RGB ─M─▶ F-Gamut linear ─×k─▶ reflectance ─F-Log2─▶ CV/1023 ─.cube─▶ BT.709 display
     (black, white level,      (camera→XYZ→     (k = 0.18/grey·2^EV)     (Fujifilm data sheet)  (tetrahedral)
      demosaic, no matrix)      Bradford→BT.2020)
```

## Install

```bash
python -m pip install -e ".[test]"     # numpy, rawpy, tifffile, colour-science, pillow (+ pytest)
```
Optional external tools: **exiftool** (metadata copy) and **Adobe DNG Converter** (ForwardMatrix colour).

## Usage

| ![C1 interface](docs/resources/c1_usage.png) | ![HTML UI](docs/resources/html_ui.png) |
|:---:|:---:|
| *Capture One interface* | *HTML UI with live view* |


```bash
# 1. calibrate once per camera (and ideally per ISO): spot-metered grey card, 0 EV
srawfujilut measure card.ARW --roi 0.4,0.4,0.6,0.6 --adobe-dng "/Applications/Adobe DNG Converter.app"
#    -> use --grey 0.1xxxx

# 2. process
srawfujilut process DSC*.ARW --cube FLog2_to_REALA-ACE.cube --grey 0.1xxxx \
    --adobe-dng "/Applications/Adobe DNG Converter.app" --keep-dng dng_cache \
    -o rendered --flog2 --scene-dng

# quick look: 1:5 preview JPEG, every intermediate deleted afterwards
srawfujilut process DSC01234.ARW --cube FLog2_to_REALA-ACE.cube --grey 0.1xxxx --preview
srawfujilut process DSC01234.ARW --cube FLog2_to_REALA-ACE.cube --preview 8   # 1:8

# inspect the colour profile Adobe wrote for the camera
srawfujilut inspect-dng dng_cache/DSC01234.dng
```

### `--preview [N]`

Runs the identical routine on a 1:N image (default N = 5): half-size LibRaw decode (one RGB
pixel per 2×2 Bayer quad, no demosaic) → box-filtered to 1:N → written as a float32 TIFF of
white-balanced linear camera RGB in a private work directory → the rest of the routine
(F-Gamut, reflectance, F-Log2, LUT, plus any `--flog2`/`--scene-dng` intermediates) runs on
that TIFF → the LUT result is converted to sRGB, rotated upright and saved as
`<stem><suffix>_preview.jpg` (named like the LUT TIFF: `--suffix`, default `_<LUT title>`;
sRGB ICC embedded, metadata copied) → the work directory, including a
converted Adobe DNG, is deleted. `--keep-dng DIR` still caches the DNG; `--keep-preview-artifacts`
keeps the work directory for debugging. About 7× faster than full processing on a 12 MP raw.

Python API:

```python
from srawfujilut import PipelineConfig, process
cfg = PipelineConfig(cube="FLog2_to_REALA-ACE.cube", grey=0.11, ev=2.0,
                     adobe_dng="/Applications/Adobe DNG Converter.app", write_flog2=True)
result = process("DSC01234.ARW", cfg)       # result.matrix, result.white_xy, result.outputs

from srawfujilut import preview
pv = preview("DSC01234.ARW", cfg, factor=5)  # pv.jpeg, pv.size, pv.seconds

from srawfujilut.preview import LiveView
with LiveView() as lv:                       # 1:10 frames in /tmp, decode cached per raw
    f = lv.render("DSC01234.ARW", cfg)       # f.jpeg, f.decode_cached
```

Developer documentation: [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md).

## Control panel and Capture One

```bash
srawfujilut panel DSC*.ARW          # opens the HTML panel in the browser on these files
```

The panel has the LUT directory and a dropdown of its `.cube` files, the camera profile
(*Others* + a `--grey` box: empty = no `--grey` flag), a tick box for every CLI option (with
a value box where the option takes one), **Process** (progress, cancel, per-file results
with *Reveal*) and **Build Camera Profile** (measures the grey card in `--roi` and shows the
`--grey` value in a pop-up, *Use this grey* fills it in). **Live view** (switch below the
raw-file list) shows a 1:10 quick preview of one raw with the selected LUT and re-renders as
you change settings: the decoded image is cached, so changing LUT, grey, EV or gamma takes a
fraction of a second; only colour options decode again. Frames go to `/tmp/srawfujilut_live_*`
and are deleted when the panel exits. The equivalent command line is shown live. Settings persist in `~/Library/Application Support/SRawFujiLUT/panel_state.json`.
The server listens on 127.0.0.1 only, requires a per-launch token and exits two minutes
after the tab is closed.

Capture One (macOS, no Plugin SDK needed):

```bash
SRawFujiLUT/capture_one/install.sh            # or: install.sh /path/to/venv/bin/python
```

installs **Scripts › SRawFujiLUT Panel** (runs on the raw files of the selected images;
run *Scripts › Update Script Menu* once) and `~/Applications/SRawFujiLUT Panel.app` for
*Image › Open With*. Log: `~/Library/Logs/SRawFujiLUT/panel.log`.

### Bridge for other front ends

`srawfujilut bridge serve` speaks newline-delimited JSON on stdin/stdout (`layout`,
`validate`, `command`, `process`, `build_camera_profile`, `live_view`, `cancel`, …); `srawfujilut bridge
call OP '{"…": …}'` runs one op. The panel and the planned native Capture One plugin are both
front ends of this one contract, and the option tick boxes are generated from this CLI's own
argparse definition, so new flags appear everywhere automatically. Spec for the native
plugin: [docs/NATIVE_PLUGIN_SPEC.md](docs/NATIVE_PLUGIN_SPEC.md).

## Colour sources (camera RGB → F-Gamut)

| option | matrices | white balance | notes |
|---|---|---|---|
| `--adobe-dng [PATH]` | ColorMatrix1/2 + ForwardMatrix1/2 of the converted DNG | AsShotNeutral of that DNG | most accurate; one conversion per file (`--keep-dng` caches) |
| `--profile-dng FILE` | same tags, read once from any DNG of the same camera model | each raw's as-shot WB | fast for batches |
| `--forward-matrix m11,…,m33` | one fixed ForwardMatrix (D50) | as-shot | for custom profiles |
| *(default)* | LibRaw's built-in Adobe ColorMatrix (D65 only) | as-shot | no external tools |

The DNG path follows the DNG specification as implemented in the Adobe DNG SDK
(`dng_color_spec`): white point from AsShotNeutral by fixed-point iteration, illuminant
weighting linear in 1/CCT (Robertson), `CameraToPCS = FM · D · (AB·CC)⁻¹`
(ColorMatrix fallback when no ForwardMatrix), then Bradford PCS-D50 → D65 and XYZ → F-Gamut.
ProfileHueSatMap / LookTable / tone curve are deliberately **not** applied: they are Adobe's
rendering, and the look here comes from the Fujifilm LUT. BaselineExposure is ignored because
exposure is fixed by the grey-card calibration.

Adobe DNG Converter CLI notes handled by `srawfujilut.adobe_dng`: fully qualified paths,
output directory must exist, silent failures (detected and reported), possible early
return on Windows (we wait until the DNG exists, is size-stable and parses). Options used:
`-c -p0`. Default locations searched for `--adobe-dng` without a value:
`/Applications/Adobe DNG Converter.app`, `C:\Program Files\Adobe\Adobe DNG Converter\Adobe DNG Converter.exe`.
On Linux point `--adobe-dng` at a wrapper script that runs the Windows build through wine.

## Exposure → reflectance

F-Log2 takes reflectance (18 % grey = 0.18). Raw data only becomes reflectance with one
anchor: `--grey` = F-Gamut linear value of a correctly metered 18 % card (1.0 = clip of the
WB-reference channel). Default 10/78 = 0.128 is the ISO 12232 saturation-ISO placement
(grey 2.96 EV below clip); Sony rates ISO via SOS/REI, so measure it. F-Log2 encodes up to
reflectance 58.25 (+8.3 EV over grey), so for more highlight room shoot at negative
compensation and restore with `--ev`, the same trick as Fujifilm's high minimum F-Log2 ISO.

## Outputs

* `<stem>_<LUT title>.tif` – LUT result, 16-bit, ICC with BT.709 primaries and pure gamma
  (`--gamma`, default 2.4 ≈ BT.1886). Display-referred: keep it in TIFF, not DNG.
* `<stem>_FLog2.tif` (`--flog2`) – F-Log2/F-Gamut code values for grading elsewhere.
* `<stem><suffix>_preview.jpg` (`--preview`) – 1:N sRGB JPEG; the only file a preview leaves
  (e.g. `DSC01234_FLog2_to_ETERNA_preview.jpg`; `--suffix ""` gives `DSC01234_preview.jpg`).
* `<stem>_FGamut_linear.dng` (`--scene-dng`) – LinearRaw DNG of linear F-Gamut
  (ColorMatrix1 = XYZ→BT.2020, D65), readable by raw converters.

Metadata (EXIF, XMP, IPTC, GPS, MakerNotes) is copied with exiftool; Orientation is written
to match the stored (unrotated) pixels.

## Layout

```
src/srawfujilut/
  colorimetry.py  primaries, Bradford, CCT, LibRaw/ForwardMatrix → F-Gamut
  dng_profile.py  DNG colour tags + DNG-spec camera→PCS (dual illuminant)
  adobe_dng.py    Adobe DNG Converter CLI wrapper
  decode.py       LibRaw decode to linear WB'd camera RGB
  flog2.py        F-Log2 encode/decode
  cube.py         .cube reader/writer, tetrahedral interpolation
  icc.py          ICC v2 matrix/TRC profile
  writers.py      TIFF and LinearRaw DNG
  metadata.py     exiftool metadata copy
  pipeline.py     PipelineConfig, process(), render_and_write(), measure_grey()
  preview.py      --preview: subsampled TIFF -> rest of routine -> JPEG, cleanup
  bridge.py       JSON front-end contract: layout, validate, process, grey-card measure
  panel.py/.html  local HTML control panel on top of the bridge
  cli.py          `srawfujilut` command
capture_one/      Capture One Scripts-menu / Open With launcher for the panel (macOS)
tests/            pytest suite (synthetic cameras, fake Adobe converter, end-to-end)
```

## Tests

```bash
pytest                                              # synthetic, no external files needed
SRAWFUJILUT_TEST_RAW=/path/DSC.ARW SRAWFUJILUT_ADOBE_DNG="/Applications/Adobe DNG Converter.app" pytest
```

The suite checks F-Log2 against Fujifilm's table and colour-science, LUT axis order and
interpolation against colour-science, the ICC profile through LittleCMS, the DNG colour model
against an ideal linear camera with known ground truth and against the DNG-spec formula, the
converter wrapper with a fake converter (absolute paths, late writes, silent failures), and
the full pipeline end to end.

## Limitations

* A 3×3 matrix cannot make a Sony sensor colorimetric; saturated colours carry residual
  error, and the Fujifilm LUT was tuned on Fujifilm cameras. The result approximates the look.
* Between the two calibration illuminants the DNG ForwardMatrix blend is itself an
  approximation (exact at the calibration illuminants).
* Lens corrections (vignetting, distortion, CA) stored in the maker notes are not applied;
  vignetting biases reflectance off-axis.
* Use uncompressed ARW where possible; Sony's lossy compressed mode produces edge artefacts.
