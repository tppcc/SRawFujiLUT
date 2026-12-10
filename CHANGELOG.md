# Changelog

## 0.3.0 – 2026-12-10
### Added
- `srawfujilut.bridge` and `srawfujilut bridge {serve,call}`: JSON contract for front ends.
  Options are generated from the CLI's argparse definition; requests are executed by parsing
  the equivalent CLI arguments with the same parser. Ops: `hello`, `schema`, `default_state`,
  `camera_profiles`, `list_luts`, `layout`, `validate`, `command`, `process`,
  `build_camera_profile`, `cancel`, `quit`. Protocol version 1.
- `srawfujilut panel`: local HTML control panel (LUT directory + dropdown, camera profile
  with `--grey`, a tick box per option, Process with progress/cancel, Build Camera Profile
  pop-up), persisted settings, localhost-only with per-launch token, idle exit.
- `capture_one/`: AppleScript launcher for Capture One's Scripts menu and Open With, with
  `install.sh`.
- `docs/NATIVE_PLUGIN_SPEC.md`: requirements and API standards for the native Capture One
  plugin (pending the macOS Plugin SDK).
- Live view: `preview.LiveView` (1:10 by default, frames in `/tmp`, decode + colour solve
  cached per raw and colour settings, so LUT/grey/EV/gamma changes only re-run stages 2-6),
  bridge op `live_view`, and a Live view block with an on/off switch in the panel.
- `pipeline.lut_suffix()`; `render_and_write(..., write=False)` computes without writing.

### Changed
- **Preview file name** now carries the LUT suffix like the TIFF:
  `<stem><suffix>_preview.jpg`, i.e. `<stem>_<LUT title>_preview.jpg` by default, `--suffix`
  when given (was always `<stem>_preview.jpg`; unchanged without a LUT or with `--suffix ""`).
- `preview()` split into shared steps (`preview_config`, `decode_subsampled`, `to_display`)
  used by `LiveView`; pixels unchanged (a test asserts live view = preview at equal settings).
- `--exiftool` has `metavar="PATH"`. No change in numerical output.

## 0.2.0 – 2026-12-10
### Added
- `--preview [N]` (default 1:5): half-size decode → box-filtered 1:N float32 TIFF of WB'd
  linear camera RGB → the rest of the routine on that TIFF → sRGB JPEG with embedded ICC,
  pixels rotated upright, metadata copied; all intermediates (including a converted Adobe
  DNG unless `--keep-dng`) deleted. `--preview-quality`, `--keep-preview-artifacts`.
- `srawfujilut.preview` module and `preview()` / `PreviewResult` public API.
- `docs/DEVELOPER_GUIDE.md`, this changelog, version-consistency test.

### Changed
- `pipeline.process` split into `solve_colour` + `render_and_write` (stages 2–6), shared by
  full processing and preview. No change in numerical output.
- `DecodedRaw.full_size` records the full-resolution size.
- Pillow is now a runtime dependency (JPEG writing).
- Real-raw test environment variables renamed to `SRAWFUJILUT_TEST_RAW` / `SRAWFUJILUT_ADOBE_DNG`.

## Rename (commit bf3a807, no version bump)
- Package renamed to SRawFujiLUT (import name `srawfujilut`, command `srawfujilut`).

## 0.1.0
- Initial package: LibRaw decode, LibRaw/ForwardMatrix/Adobe DNG Converter colour,
  F-Log2, tetrahedral .cube, TIFF + ICC, LinearRaw DNG, exiftool metadata, CLI, tests.
