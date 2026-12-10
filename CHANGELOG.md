# Changelog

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
