# SRawFujiLUT – Developer Guide

For anyone changing the code: how the pipeline is put together, the invariants every stage
relies on, how it is tested, and how to extend it without breaking the colour science.
User-facing usage lives in the [README](../README.md).

---

## 1. Setup

```bash
git clone <repo> SRawFujiLUT && cd SRawFujiLUT
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[test]"
pytest                                   # ~50 tests, < 10 s, no external files needed
```

Optional, for the paths that use them:

| tool | used by | needed for tests? |
|---|---|---|
| exiftool | `metadata.copy_metadata` | no (tests pass `copy_metadata=False`) |
| Adobe DNG Converter | `adobe_dng`, `--adobe-dng` | no (a fake converter is used) |
| a real raw file | `test_real_raw_smoke` | opt-in via env vars |

```bash
SRAWFUJILUT_TEST_RAW=/path/DSC01234.ARW \
SRAWFUJILUT_ADOBE_DNG="/Applications/Adobe DNG Converter.app" pytest -m realraw
```

Lint before committing: `python -m pyflakes src tests`.

---

## 2. Architecture

```
                    cli.py  (argparse -> PipelineConfig)
                      │
         ┌────────────┴─────────────┐
     pipeline.py                 preview.py
  process(), measure_grey()   preview(): subsample -> render_and_write -> JPEG
  solve_colour(), render_and_write()
         │
  ┌──────┼───────────┬──────────────┬───────────┬──────────┬──────────┐
decode  dng_profile  adobe_dng     flog2       cube       writers   metadata
(LibRaw) (DNG maths) (converter    (OETF)    (.cube,     (TIFF,    (exiftool)
         │            subprocess)             tetrahedral) LinearRaw DNG)
         └──────── colorimetry (primaries, Bradford, CCT, matrices) ── icc
```

Dependency rule: arrows only point down. `colorimetry`, `flog2`, `cube`, `icc` are pure
NumPy maths with no I/O and must stay that way so they can be unit-tested and reused (for
example as a reference model, §9). Everything that touches files or subprocesses sits in
`decode`, `adobe_dng`, `writers`, `metadata`; orchestration sits in `pipeline` and `preview`.

### 2.1 Stages and array contracts

All image arrays are `float32`, shape `(H, W, 3)`, in **sensor orientation** (never
rotated) until the very last step of a preview JPEG. Orientation travels as the EXIF value
`DecodedRaw.orientation` and is written as a tag.

| stage | produced by | content | scale / range |
|---|---|---|---|
| 1 | `decode.decode` | white-balanced linear camera RGB | 1.0 = sensor clip of the WB-reference channel (multiplier 1); highlights clipped |
| 2 | `cam @ M.T` | linear F-Gamut (BT.2020 primaries, D65) | same photometric scale as stage 1; WB'd neutral → (1,1,1) exactly |
| 3 | `× k`, `k = 0.18/grey·2^EV` | scene-linear reflectance | 18 % metered grey = 0.18 |
| 4 | `flog2.flog2_encode` | F-Log2 code value | CV/1023, full range, clipped to [0, 1] |
| 5 | `Cube3D.apply` | display-referred BT.709 | pure power gamma `cfg.gamma` (2.4 ≈ BT.1886) |
| 6 | `writers`, `preview.write_jpeg` | files | uint16 TIFF + ICC, LinearRaw DNG, 8-bit sRGB JPEG |

`pipeline.render_and_write()` implements stages 2–6 and is the **single code path** shared by
full processing, preview and live view (`write=False`: same arrays, no files). If you change
a stage, change it there; never fork it. A new `PipelineConfig` field that changes the decoded
or colour-solved image must be added to `LiveView.COLOUR_FIELDS`, or live view will reuse a
stale decode.

### 2.2 Data objects

* `PipelineConfig`: every user option; caches the parsed LUT (`_cube`) and profile DNG
  (`_profile`) so batch runs parse them once. Use `dataclasses.replace` to derive a variant
  and copy the two caches across (see `preview.preview`).
* `DecodedRaw`: stage-1 pixels plus everything LibRaw knew: WB multipliers actually applied,
  as-shot WB, `cam_from_xyz`, `rgb_cam`, levels, flip, make/model, full size.
* `ColourSolution`: decoded raw + the 3×3 matrix `M` + its provenance (`source`, scene white
  `white_xy`, `cct`, `profile`).
* `ProcessResult` / `PreviewResult`: what callers and tests inspect.

---

## 3. Conventions (read before touching any matrix)

1. **Matrix naming.** `A_FROM_B` / `a_from_b` maps B → A. Apply to images as
   `img @ M.T` (pixels are row vectors). DNG `ColorMatrix` is **XYZ → camera**
   (`cam_from_xyz`); DNG `ForwardMatrix` is **WB'd camera → XYZ(D50)**.
2. **Which camera values a matrix expects.** `M` (everything returned by `solve_colour`)
   acts on **white-balanced** camera RGB as LibRaw delivers it (`raw × multipliers`, min
   multiplier = 1). `DngColorProfile.camera_to_pcs` acts on **un-balanced** raw values, as in
   the DNG spec; `camera_wb_to_fgamut` bridges the two with `diag(1/multipliers)`.
3. **Neutral invariant.** Every path ends in `colorimetry.normalise_neutral`, so WB'd
   (1,1,1) → F-Gamut (1,1,1). This keeps stage 1 and stage 2 on the same photometric scale,
   which is what makes `--grey` independent of the colour source. A new colour source that
   breaks this silently changes everyone's exposure calibration.
4. **D50.** The PCS white is the ICC value XYZ (0.9642, 1, 0.8249); `D50_xy` is *derived from
   it*, not the rounded (0.3457, 0.3585). With the rounded value the ForwardMatrix path is off
   by ~1e-4, which the ideal-camera test catches.
5. **Chromatic adaptation** is Bradford everywhere (`colorimetry.bradford`). Two Bradford
   steps through D50 compose exactly to one direct step; a test asserts this.
6. **LUT tables** are stored `[r, g, b]`-indexed with shape `(N, N, N, 3)`. The .cube file
   order (red fastest) is converted once in `read_cube`/`write_cube`.
7. **No hidden scaling in LibRaw.** `decode` sets `no_auto_bright=True`,
   `adjust_maximum_thr=0`, `gamma=(1,1)`, `output_color=raw`, `user_flip=0`. Each of these
   prevents a per-image or non-linear change that would invalidate calibration. Do not remove
   any of them.

---

## 4. Module reference

| module | key API | notes |
|---|---|---|
| `colorimetry` | `rgb_to_xyz_matrix`, `bradford`, `xy_to_cct`, `cam_to_fgamut_from_colormatrix / _rgbcam / _forwardmatrix`, `normalise_neutral` | CCT is Robertson 1968 (via colour-science), as in the DNG SDK |
| `flog2` | `flog2_encode`, `flog2_decode`, `FLOG2_MAX_REFLECTANCE` | constants from the Fujifilm F-Log2 data sheet / GFX ETERNA white paper |
| `cube` | `read_cube`, `write_cube`, `Cube3D.apply`, `apply_tetrahedral` | validates row count = N³; NaN-safe; chunked (2²¹ px) to bound memory |
| `icc` | `make_icc(primaries, white, gamma)` | ICC v2 matrix/TRC, 4096-point TRC, colorants Bradford-adapted to D50 |
| `decode` | `decode(path, demosaic, half, wb_multipliers)`, `read_make_model` | reads `sizes.flip` *before* `postprocess` |
| `dng_profile` | `DngColorProfile.from_dng`, `.neutral_to_xy`, `.weight`, `.camera_to_pcs`, `.camera_wb_to_fgamut`, `.describe` | DNG spec ch. 6 / Adobe DNG SDK `dng_color_spec` |
| `adobe_dng` | `resolve_converter`, `convert`, `converted_dng` (context manager) | handles the converter's CLI quirks (§6) |
| `writers` | `write_tiff`, `write_linear_dng`, `to_uint16` | LinearRaw needs `planarconfig="contig"` |
| `metadata` | `copy_metadata`, `exiftool_command` | excludes Orientation, thumbnails, ColorSpace |
| `pipeline` | `PipelineConfig`, `solve_colour`, `render_and_write`, `process`, `measure_grey`, `output_paths` | colour priority: forward-matrix > adobe-dng > profile-dng > LibRaw |
| `preview` | `preview`, `LiveView`, `preview_config`, `decode_subsampled`, `to_display`, `subsample`, `display_to_srgb`, `apply_orientation`, `write_jpeg` | work dir via `tempfile.mkdtemp`, removed in `finally`; `LiveView` caches decode per (file, mtime, size, factor, colour fields) and calls `render_and_write(write=False)`; JPEG name `<stem><lut_suffix>_preview.jpg` |
| `bridge` | `option_specs`, `layout`, `validate`, `build_argv`, `process`, `build_camera_profile`, `serve`, `handle` | front-end contract, §12; never builds a `PipelineConfig` except through `cli._config` |
| `panel` | `PanelApp`, `serve_panel` (+ `panel.html`) | localhost HTTP transport of the bridge for the HTML panel |
| `cli` | `main`, `build_parser` | subcommands `process`, `measure`, `inspect-dng`, `bridge`, `panel` |

---

## 5. The colour maths in one place

**Exposure anchor (stage 3).** ISO 12232 saturation-based speed: `S = 78 / H_sat`, metered
exposure `H_m = 10 / S` ⇒ metered grey sits at `10/78 = 0.128` of clip (−2.96 EV), i.e. clip
≈ 141 % reflectance. That is only the default; Sony rates ISO via SOS/REI, so users measure
`grey` with `srawfujilut measure`. F-Log2 encodes reflectance up to 58.25 (+8.34 EV).

**DNG colour model** (`dng_profile.py`), following the Adobe DNG SDK:

```
XYZtoCamera(w)   = AB · CC(w) · CM(w)          CC, CM blended with weight g(w)
g(w)             = (1/T(w) − 1/T_hi) / (1/T_lo − 1/T_hi), clamped to [0,1]
                   T from Robertson CCT; illuminant temperatures from the SDK table (Std A = 2850 K)
white from neutral n:  w ← xy( XYZtoCamera(w)⁻¹ · n ), iterate from D50 (≤ 30 passes)
ForwardMatrix path:    CameraToPCS = FM(w) · diag(1/refWhite) · (AB·CC)⁻¹
                       FM normalised so FM·1 = PCS white (before and after blending)
ColorMatrix path:      CameraToPCS = [ XYZtoCamera(w) · CA(D50→w) / scale ]⁻¹
M (WB'd → F-Gamut) = normalise_neutral( FGAMUT_FROM_XYZ · CA(D50→D65) · CameraToPCS · diag(1/mult) )
```

Not applied, on purpose: ProfileHueSatMap, ProfileLookTable, ProfileToneCurve (Adobe's
rendering) and BaselineExposure (exposure comes from `grey`). DNG 1.6 third illuminant is
detected and reported, not used.

**Known model limit.** Between the two calibration illuminants the linear FM blend is an
approximation even for a perfect camera. On the synthetic camera in the tests it deviates by
up to ~4.5 % at 4000 K while matching the spec formula to 5e-7. The ColorMatrix path is exact
for an ideal camera at any white. Keep both behaviours, since they are what the spec defines.

---

## 6. Pitfalls already found (and where they are handled)

| symptom | cause | handled in |
|---|---|---|
| Orientation always 1 | LibRaw overwrites `sizes.flip` with `user_flip` during `postprocess` | `decode`: read flip first |
| Exposure differs between images of the same scene | LibRaw `adjust_maximum_thr` (default 0.75) rescales to the per-image maximum | `decode`: `adjust_maximum_thr=0` |
| NaN matrix / LUT crash on DNG inputs | `rgb_xyz_matrix` is all zeros for LinearRaw DNGs | `pipeline.solve_colour`: fall back to `rgb_cam`; `apply_tetrahedral`: `nan_to_num` |
| DNG's own ColorMatrix ignored | LibRaw substitutes its built-in table when Make/Model match a known camera | tests use an unknown model; use `--profile-dng/--adobe-dng` to be explicit |
| LinearRaw DNG written as 2844 pages | tifffile treats non-RGB photometric as greyscale stack | `writers`: `planarconfig="contig"` |
| ForwardMatrix path off by 1e-4 | rounded D50 xy ≠ ICC PCS white | `colorimetry.D50_xy` derived from `D50_XYZ_ICC` |
| `wc -l` shows 274 624 rows for a 65³ LUT | last line has no trailing newline | `read_cube` counts values, not lines |
| Adobe converter produces nothing, exit 0 | relative paths, missing output dir, unsupported camera | `adobe_dng.convert`: absolute paths, `mkdir`, raises `AdobeDngError` with diagnostics |
| Adobe converter returns before writing (Windows) | GUI-subsystem executable | `adobe_dng._wait_for_dng`: size-stable + parses as DNG |
| Re-run writes `NAME_1.dng` | converter never overwrites | `convert`: reuse valid file or delete stale one first |
| tifffile "reading value from closed file" | tag values read after the file closed | `DngColorProfile.from_dng` copies values inside the `with` block |

---

## 7. Testing

Principle: **every numerical claim is checked against something independent**, such as a
published table, colour-science, LittleCMS, a closed-form ground truth or the spec formula,
not against a previous run of our own code.

| file | what it proves |
|---|---|
| `test_flog2_colorimetry.py` | F-Log2 = Fujifilm table (CV 95/400/570) and colour-science to 1e-12; BT.2020 matrix; Bradford composition; CCT |
| `test_cube_icc.py` | .cube parsing incl. Fujifilm header and missing final newline; axis order (exact at nodes with a non-separable LUT); tetrahedral = colour-science to 1e-6; identity LUT keeps neutrals neutral; ICC → sRGB via LittleCMS within 1/255 |
| `test_dng_profile.py` | tag round trip; 1/CCT weighting; NeutralToXY recovers the illuminant; ideal linear camera gives exactly the Bradford-adapted colorimetry (ColorMatrix path anywhere, FM path at calibration illuminants); FM blend = spec formula; AB/CC handled |
| `test_adobe_dng_and_pipeline.py` | converter wrapper (absolute paths, `.app` bundles, late writer, silent failure); full pipeline in all three colour modes on a synthetic scene; `measure`; CLI |
| `test_preview.py` | box subsampling = block mean; sRGB conversion; orientation; preview leaves exactly one JPEG and no temp dirs (also with `--adobe-dng`); kept artifacts are what we claim; grey patch value in the JPEG; JPEG name = LUT TIFF stem + `_preview`; live view = preview pixels, decode cached for LUT-side changes, re-decoded for colour changes, old frames and the directory removed |

Key fixtures (`tests/conftest.py`):

* `fgamut_scene`: a LinearRaw DNG whose pixels *are* linear F-Gamut, with an unknown
  camera model. LibRaw's "camera RGB" is then F-Gamut, so every colour path must give
  `M ≈ I` and the grey patch must land on CV 400. This is the end-to-end oracle.
* `CAMERA_C`, `ideal_forward_matrix`, `write_profile_dng`: synthetic linear camera and DNG
  profiles with known truth.
* `fuji_style_cube`: 65³ LUT with Fujifilm's header and no trailing newline, built from
  `lut_reference` (F-Log2 decode → F-Gamut→BT.709 → gamma 1/2.4).
* `fake_converter`: an executable script that mimics Adobe DNG Converter's CLI, including
  silent failure (`FAKE_DNG_MODE=silent`) and late writes (`FAKE_DNG_MODE=delayed`). It
  records its argv to `FAKE_DNG_LOG`.
* `private_tmp` (in `test_preview.py`): redirects `tempfile` so leftovers can be asserted.

Tolerances: 1e-6…1e-12 for pure maths, 2e-3 for anything through uint16 files, 3/255 for
JPEG. Loosen a tolerance only with a comment that explains the physical or numerical reason.

---

## 8. Extending

**A new colour source** (e.g. a ColorChecker-fitted matrix, a DCP):
1. Add the field to `PipelineConfig` and to `colour_source` priority.
2. Add a branch in `solve_colour` that returns a `ColourSolution` whose `matrix` acts on
   WB'd camera RGB and passes through `normalise_neutral`.
3. Add CLI flags in `cli._colour_args` and map them in `cli._config`.
4. Test with `CAMERA_C`: build the input from known XYZ and assert the F-Gamut output.

**A new LUT format** (CLF, .3dl): parse into `Cube3D` (`[r,g,b]` table + domain) in `cube.py`;
nothing downstream changes. Add a node-exactness test like `test_axis_order_exact_at_nodes`.

**A new output** (EXR, HEIF): add a writer in `writers.py`, a path in `output_paths`, a
`write_*` flag in `PipelineConfig`, and the call in `render_and_write`, so preview picks it
up automatically (as a temporary artifact).

**A new CLI option:** config field → `build_parser` → `_config` → README → test through `main([...])`.
It then appears in the panel (and any bridge front end) by itself. Use `type=float/int` and a
`metavar` of `DIR`/`PATH`/`FILE` where it applies: the bridge reads them to pick the input
kind. Options with `nargs="+"`/`"*"` are not supported by the bridge yet (it raises).

---

## 9. Using the package as a reference model (in-camera port)

The pure modules are the golden reference for a firmware implementation of the log + LUT stage:

* `flog2_encode` gives the exact curve; tabulate it at the camera's bit depth and compare
  with `flog2_decode` round trips to bound quantisation error.
* `read_cube` + `apply_tetrahedral` give the reference rendering. To size a smaller
  on-device LUT, resample the 65³ table to 17³/33³ with `apply_tetrahedral` on a grid,
  then measure the error against the 65³ result on random inputs (as `test_matches_colour_tetrahedral` does).
* `solve_colour(...).matrix` is the 3×3 to bake in for a given profile and white balance.
* `--flog2` TIFFs give per-image reference frames for comparing a device's output.

---

## 10. Git workflow and releases

* `main` stays green: run `pytest` and `pyflakes` before every commit.
* One logical change per commit; imperative subject line ≤ 72 chars, body says *why*.
* Feature work on a branch (`feature/<name>`), merged when tests pass.
* Version lives in **two places**: `pyproject.toml` and `src/srawfujilut/__init__.py`
  (`test_version_consistency` fails if they differ). Bump both, add a `CHANGELOG.md` entry,
  commit, then `git tag -a vX.Y.Z -m "..."`.
* Semantic versioning: a change in numerical output (matrix, curve, LUT interpolation,
  default `grey`) is at least a minor bump and must be called out in the changelog, because
  it changes users' images.
* Never commit image data; `.gitignore` excludes raw, DNG, TIFF and .cube files.

---

## 11. Troubleshooting

| message | meaning / fix |
|---|---|
| `expected 274625 RGB rows for LUT_3D_SIZE 65, found …` | truncated or corrupt .cube |
| `Adobe DNG Converter produced no valid DNG` | camera unsupported by that converter version, unwritable output dir, or wrong binary; run the printed command by hand |
| `profile DNG is for 'X' but the raw is 'Y'` | `--profile-dng` from another camera model; matrices will be wrong |
| `exiftool not found - metadata not copied` | install exiftool or pass `--exiftool PATH`; the printed command can be run later |
| preview looks flat/grey | no `--cube` given: the preview shows the F-Log2 signal itself |
| grey card measures with `WARNING … clipped` | card overexposed; remeasure at lower exposure |

---

## 12. Front ends: the bridge contract

```
panel.html ──HTTP (token, NDJSON)──▶ panel.py ─┐
native C1 plugin (planned) ──stdin/stdout NDJSON──▶ bridge.serve ─┤──▶ bridge ops ──▶ cli.build_parser
any script ──srawfujilut bridge call OP──────────────────────────┘        + cli._config + pipeline/preview
```

Rules that keep every front end identical to the CLI:

* **No option knowledge outside `cli.py`.** `bridge.option_specs()` walks the `process` and
  `measure` subparsers; `layout()` turns them into tick boxes + value boxes. Front ends draw
  `layout` and send back a flat state dict (`lut_dir`, `lut`, `camera_profile`, `grey`,
  `opt.<dest>`, `opt.<dest>.value`). `tests/test_panel.py::test_page_is_generic` fails if a
  flag name appears in `panel.html`.
* **Execution goes through the CLI parser.** `build_argv(state)` → `cli.build_parser().parse_args`
  → `cli._config`; `test_state_gives_same_config_as_command_line` asserts the printed
  command reproduces the same `PipelineConfig`. Values are passed as `--flag=value` so
  negative numbers parse.
* **Empty grey with profile *Others* = no `--grey` flag** (the parser default applies).
  Named camera profiles live in `bridge.CAMERA_PROFILES`.
* **Protocol hygiene.** stdout carries protocol lines only (`_protocol_stdout` moves fd 1 to
  stderr for prints and child processes); every request gets exactly one `result`; `cancel`
  is read by a separate thread and acts between files; a stale cancel never hits a later run.
* **Versioning.** `bridge.PROTOCOL_VERSION` changes only for breaking changes (see
  `NATIVE_PLUGIN_SPEC.md` §6.5).

Tests: `test_bridge.py` (schema vs argparse, LUT listing incl. `._` files and F-Log2C
headers, grey handling, CLI equivalence, validation keys, layout, end-to-end process =
direct pipeline output bytes, preview, cancel, grey-card measure, serve protocol incl.
cancel during a run, stdout purity) and `test_panel.py` (token/Host checks, NDJSON
streaming, state persistence, one run at a time, idle exit).
