# SRawFujiLUT – Developer Guide

For anyone changing the code: how the pipeline is put together, the colour science and
mathematics behind every stage, the invariants each stage relies on, the front ends (bridge,
HTML panel, Capture One), how it is all tested, and how to extend it without breaking the
colour science. User-facing usage lives in the [README](../README.md); the native Capture One
plugin is specified in [NATIVE_PLUGIN_SPEC.md](NATIVE_PLUGIN_SPEC.md).

Contents

1. Setup
2. Architecture
3. Conventions (read before touching any matrix)
4. Colour science and mathematics: raw → F-Log2 → LUT
5. Module reference
6. Preview and live view
7. Front ends: bridge, HTML panel, Capture One
8. Pitfalls already found
9. Testing
10. Extending
11. Using the package as a reference model (in-camera port)
12. Git workflow and releases
13. Troubleshooting
14. References

---

## 1. Setup

```bash
git clone <repo> SRawFujiLUT && cd SRawFujiLUT
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[test]"
pytest                                   # 89 tests, ~20 s, no external files needed
```

Optional, for the paths that use them:

| tool | used by | needed for tests? |
|---|---|---|
| exiftool | `metadata.copy_metadata` | no (tests pass `copy_metadata=False`) |
| Adobe DNG Converter | `adobe_dng`, `--adobe-dng` | no (a fake converter is used) |
| a real raw file | `test_real_raw_smoke` | opt-in via env vars |
| a browser | `srawfujilut panel` | no (server tests use `http.client`) |
| Capture One (macOS) | `capture_one/` launcher | no (not testable outside macOS) |

```bash
SRAWFUJILUT_TEST_RAW=/path/DSC01234.ARW \
SRAWFUJILUT_ADOBE_DNG="/Applications/Adobe DNG Converter.app" pytest -m realraw

srawfujilut panel testing/_DSC0127.ARW        # HTML panel on a raw
capture_one/install.sh                         # Capture One Scripts menu + Open With app
```

Lint before committing: `python -m pyflakes src tests`.

---

## 2. Architecture

```
  Capture One ─AppleScript─┐        any script / native plugin (planned)
                           ▼                     │ NDJSON on stdin/stdout
  panel.html ◀─HTTP─▶ panel.py ──────▶ bridge.py ◀┘   (front-end contract, §7)
                                        │  state → CLI argv → cli.build_parser → cli._config
                    cli.py ─────────────┤  (argparse -> PipelineConfig)
                                        ▼
         ┌──────────────────────────────┴──────────────────────┐
     pipeline.py                                          preview.py
  solve_colour(), render_and_write(),             preview(): 1:N JPEG, files removed
  process(), measure_grey(), lut_suffix()         LiveView: 1:10 frames, decode cached
         │
  ┌──────┼───────────┬──────────────┬───────────┬──────────┬──────────┐
decode  dng_profile  adobe_dng     flog2       cube       writers   metadata
(LibRaw) (DNG maths) (converter    (OETF)    (.cube,     (TIFF,    (exiftool)
         │            subprocess)             tetrahedral) LinearRaw DNG)
         └──────── colorimetry (primaries, Bradford, CCT, matrices) ── icc
```

Dependency rule: arrows only point down. `colorimetry`, `flog2`, `cube`, `icc` are pure
NumPy maths with no I/O and must stay that way so they can be unit-tested and reused (for
example as a reference model, §11). Everything that touches files or subprocesses sits in
`decode`, `adobe_dng`, `writers`, `metadata`; orchestration sits in `pipeline` and `preview`.
Front ends sit above the CLI and reach the pipeline only through `bridge`.

### 2.1 Stages and array contracts

All image arrays are `float32`, shape `(H, W, 3)`, in **sensor orientation** (never
rotated) until the very last step of a preview / live-view JPEG. Orientation travels as the
EXIF value `DecodedRaw.orientation` and is written as a tag.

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
  and copy the two caches across (see `preview.preview_config`).
* `DecodedRaw`: stage-1 pixels plus everything LibRaw knew: WB multipliers actually applied,
  as-shot WB, `cam_from_xyz`, `rgb_cam`, levels, flip, make/model, full size.
* `ColourSolution`: decoded raw + the 3×3 matrix `M` + its provenance (`source`, scene white
  `white_xy`, `cct`, `profile`).
* `ProcessResult` / `PreviewResult` / `LiveFrame`: what callers and tests inspect.
* Bridge **state**: a flat `{key: value}` dict (`lut_dir`, `lut`, `camera_profile`, `grey`,
  `opt.<dest>`, `opt.<dest>.value`); the only thing front ends store (§7.1).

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
   which is what makes `--grey` independent of the colour source (proof in §4.3.6). A new
   colour source that breaks this silently changes everyone's exposure calibration.
4. **D50.** The PCS white is the ICC value XYZ (0.9642, 1, 0.8249); `D50_xy` = (0.345703,
   0.358539) is *derived from it*, not the rounded (0.3457, 0.3585). With the rounded value the
   ForwardMatrix path is off by ~1e-4, which the ideal-camera test catches.
5. **Chromatic adaptation** is Bradford everywhere (`colorimetry.bradford`). Two Bradford
   steps through D50 compose exactly to one direct step; a test asserts this.
6. **LUT tables** are stored `[r, g, b]`-indexed with shape `(N, N, N, 3)`. The .cube file
   order (red fastest) is converted once in `read_cube`/`write_cube`.
7. **No hidden scaling in LibRaw.** `decode` sets `no_auto_bright=True`,
   `adjust_maximum_thr=0`, `gamma=(1,1)`, `output_color=raw`, `user_flip=0`. Each of these
   prevents a per-image or non-linear change that would invalidate calibration. Do not remove
   any of them.
8. **Units in this document.** Linear values are fractions (1.0 = full scale), F-Log2 values
   are given as 10-bit code values CV = 1023·V, display values as fractions of full scale
   or in 8-bit units (/255) where stated.

---

## 4. Colour science and mathematics: raw → F-Log2 → LUT

### 4.1 The whole chain in one line

For a pixel with raw sensor values $d$ (per CFA channel, after demosaic):

$$
\underbrace{\mathbf{c}=\mathrm{clip}\!\left(\mathbf{m}\odot\frac{d-b}{w-b}\right)}_{\text{1: WB'd camera RGB}}
\;\to\;
\underbrace{\mathbf{f}=M\,\mathbf{c}}_{\text{2: F-Gamut linear}}
\;\to\;
\underbrace{\boldsymbol\rho=k\,\mathbf{f},\;k=\tfrac{0.18}{g}2^{\mathrm{EV}}}_{\text{3: reflectance}}
\;\to\;
\underbrace{\mathbf{v}=\mathrm{FLog2}(\boldsymbol\rho)}_{\text{4: code value}}
\;\to\;
\underbrace{\mathbf{o}=\mathrm{LUT}(\mathbf{v})}_{\text{5: display BT.709}}
\;\to\;
\underbrace{\mathrm{round}(65535\,\mathbf{o})}_{\text{6: file}}
$$

$b, w$ black and white level, $\mathbf{m}$ white-balance multipliers (min 1), $M$ the 3×3
camera → F-Gamut matrix (§4.3), $g$ the measured grey (`--grey`), EV the exposure offset
(`--ev`). Stages 2–4 are a per-pixel 3×3 matrix, a scalar and a 1D curve; stage 5 is a full
3D function that carries the Fujifilm "look". Everything before the LUT is colorimetry,
everything inside the LUT is rendering.

Why this structure: Fujifilm's LUTs (`FLog2_to_<look>.cube`) are defined on **F-Log2 /
F-Gamut** input. To use them on a Sony raw, the Sony data must be turned into exactly the
signal a Fujifilm camera would have recorded for the same scene: the right primaries
(F-Gamut), the right white (D65 neutral), the right exposure anchor (18 % grey → CV 400) and
the right transfer function (F-Log2). Stages 1–4 build that signal; stage 5 is Fujifilm's.

### 4.2 Stage 1 – raw decode (`decode.py`)

LibRaw (`rawpy.postprocess`) is used only as a demosaicer with every automatic step turned off:

| setting | effect | why |
|---|---|---|
| `output_color=raw` | no colour matrix: output is camera RGB | the matrix is ours (§4.3) |
| `gamma=(1, 1)` | linear output | everything downstream assumes linear |
| `no_auto_bright=True` | no histogram-based brightening | would make exposure image-dependent |
| `adjust_maximum_thr=0` | white level = the file's nominal white | LibRaw's default 0.75 rescales to the per-image maximum |
| `highlight_mode=Clip` | values clipped at 1.0 after WB | clipped highlights stay neutral |
| `user_flip=0` | pixels stay in sensor orientation | orientation written as a tag |
| `use_camera_wb` / `user_wb` | as-shot multipliers, or 1/AsShotNeutral from a DNG | |

The result is $\mathbf{c} = \mathrm{clip}(\mathbf{m}\odot(d-b)/(w-b), 0, 1)$ with the
multipliers normalised so that $\min(\mathbf{m}) = 1$. The channel with multiplier 1 (green on
practically every camera) maps its sensor saturation exactly to 1.0, so **1.0 means "sensor
clip of the WB-reference channel"**. Channels with $m > 1$ reach 1.0 at a raw value of
$1/m$ and are clipped there: this discards the top $\log_2 m$ stops of red/blue raw data
(typically 1–1.2 stops) in exchange for neutral rather than magenta highlights.

**Half-size decode** (`half=True`, used by preview and live view for 1:N ≥ 1:2): each 2×2 Bayer
quad becomes one RGB pixel (the two greens averaged), no demosaic. The preview then box-filters
by the remaining factor `factor · W_half / W_full` (≈ factor/2), so a 1:10 preview of an
A7R III raw (7952×5304) is ≈ 795×530.

### 4.3 Stage 2 – camera RGB → F-Gamut (`colorimetry.py`, `dng_profile.py`)

#### 4.3.1 RGB colour spaces as matrices

An RGB space with primaries $(x_r,y_r), (x_g,y_g), (x_b,y_b)$ and white $(x_w, y_w)$ has the
normalised primary matrix (SMPTE RP 177, `rgb_to_xyz_matrix`):

$$
P = \begin{bmatrix} X_r & X_g & X_b\\ Y_r & Y_g & Y_b\\ Z_r & Z_g & Z_b\end{bmatrix},\quad
X=\tfrac{x}{y},\;Y=1,\;Z=\tfrac{1-x-y}{y};\qquad
\mathbf{s}=P^{-1}\mathbf{W},\qquad \mathrm{NPM}=P\,\mathrm{diag}(\mathbf{s})
$$

so that RGB (1,1,1) maps to the white with $Y=1$. **F-Gamut** has the ITU-R BT.2020
primaries R (0.708, 0.292), G (0.170, 0.797), B (0.131, 0.046) and D65 white (0.3127, 0.3290)
(Fujifilm F-Log2 data sheet):

```
XYZ_FROM_FGAMUT = [[0.636958  0.144617  0.168881]      FGAMUT_FROM_XYZ = [[ 1.716651 -0.355671 -0.253366]
                   [0.262700  0.677998  0.059302]                         [-0.666684  1.616481  0.015769]
                   [0.000000  0.028073  1.060985]]                        [ 0.017640 -0.042771  0.942103]]
```

The middle row is the luminance weighting $Y = 0.2627R + 0.6780G + 0.0593B$ (the BT.2020
luma coefficients); it sums to 1, which matters for §4.3.6.

#### 4.3.2 Chromatic adaptation (Bradford)

A white seen under illuminant $s$ is mapped to white under $d$ by von Kries scaling in the
Bradford "cone" space:

$$
\mathrm{CA}(s\to d)=B^{-1}\,\mathrm{diag}\!\left(\frac{B\,\mathbf{W}_d}{B\,\mathbf{W}_s}\right)B,\qquad
B=\begin{bmatrix}0.8951&0.2664&-0.1614\\-0.7502&1.7135&0.0367\\0.0389&-0.0685&1.0296\end{bmatrix}
$$

Used for D50 (DNG/ICC profile connection space) → D65 (F-Gamut white), and for the ICC
colorants (§4.7). `bradford(D50_xy, D65_xy)` = `[[0.955513 -0.023073 0.063309] [-0.028325
1.009943 0.021054] [0.012329 -0.020535 1.330714]]`.

#### 4.3.3 The four colour sources

Priority `--forward-matrix` > `--adobe-dng` > `--profile-dng` > LibRaw (`pipeline.solve_colour`).
All four return $M$ acting on WB'd camera RGB and satisfying $M\mathbf{1}=\mathbf{1}$.

**(a) LibRaw ColorMatrix (default).** LibRaw carries Adobe's single D65 `ColorMatrix`
$C$ (XYZ → camera) for every supported camera. As in dcraw:

$$
A = C\cdot\mathrm{XYZ\_FROM\_FGAMUT},\qquad A_{ij}\leftarrow A_{ij}\Big/\sum_j A_{ij},\qquad M=A^{-1}
$$

$A$ maps F-Gamut → camera; normalising its rows makes F-Gamut white (1,1,1) land on camera
(1,1,1), i.e. on the white-balanced neutral. The as-shot white balance (a von Kries scaling in
*camera* space) therefore acts as the chromatic adaptation from the scene illuminant to D65.
Exact at D65, approximate elsewhere; no external tools needed.

**(b) LibRaw `rgb_cam` fallback.** For files with no `cam_xyz` (LinearRaw DNGs report zeros):
$M = \mathrm{normalise}(\mathrm{FGAMUT\_FROM\_XYZ}\cdot\mathrm{NPM}_{709,D65}\cdot\mathrm{rgb\_cam})$.

**(c) One fixed ForwardMatrix** $F$ (WB'd camera → XYZ D50), e.g. from a custom profile:
$M = \mathrm{normalise}(\mathrm{FGAMUT\_FROM\_XYZ}\cdot\mathrm{CA}(D50\to D65)\cdot F)$.

**(d) DNG dual-illuminant profile** (`--adobe-dng` converts each raw with Adobe DNG Converter
and reads its tags; `--profile-dng` reads them once from any DNG of the same model). This is
the most accurate source and follows DNG spec ch. 6 as implemented by the Adobe DNG SDK
(`dng_color_spec`); §4.3.4.

#### 4.3.4 DNG colour model in detail (`dng_profile.py`)

Tags: `ColorMatrix1/2` ($C_1, C_2$: XYZ → camera at calibration illuminants 1/2, usually
Standard A = 2850 K and D65 = 6500 K), `ForwardMatrix1/2` ($F_1, F_2$), `CameraCalibration1/2`
($CC_i$, default I), `AnalogBalance` ($AB$, default I), `AsShotNeutral` ($\mathbf{n}$).

1. **Interpolation weight**, linear in inverse CCT (Robertson 1968 CCT, as the SDK):
   $$g(w)=\mathrm{clamp}_{[0,1]}\frac{1/T(w)-1/T_\mathrm{hi}}{1/T_\mathrm{lo}-1/T_\mathrm{hi}},\qquad
   X(w)=g\,X_\mathrm{lo}+(1-g)\,X_\mathrm{hi}\ \text{for } X\in\{C, CC, F\}$$
2. **XYZ → camera at white $w$**: $\mathrm{XYZtoCamera}(w)=AB\cdot CC(w)\cdot C(w)$.
3. **Scene white from the neutral** (`neutral_to_xy`, SDK *NeutralToXY*): fixed-point
   iteration from D50, $w \leftarrow xy\big(\mathrm{XYZtoCamera}(w)^{-1}\mathbf{n}\big)$, until the
   change is < 1e-7 (≤ 30 passes, midpoint on oscillation). The weight depends on $w$ and $w$
   on the weight, hence the iteration.
4. **ForwardMatrix path** (preferred whenever both FMs exist). Each FM is first normalised so
   that camera (1,1,1) maps to the PCS white, $F\leftarrow\mathrm{diag}(\mathbf{W}_{D50}/F\mathbf{1})F$,
   blended, and normalised again. With the camera-space white
   $\mathbf{r} = (AB\cdot CC)^{-1}\,\mathrm{norm}_\infty(\mathrm{XYZtoCamera}(w)\,\mathbf{W}_w)$:
   $$\mathrm{CameraToPCS}=F(w)\,\mathrm{diag}(1/\mathbf{r})\,(AB\cdot CC(w))^{-1}$$
5. **ColorMatrix fallback**: $\mathrm{PCStoCamera}=\mathrm{XYZtoCamera}(w)\cdot\mathrm{CA}(D50\to w)$,
   scaled so $\max(\mathrm{PCStoCamera}\cdot\mathbf{W}_{D50})=1$; CameraToPCS is its inverse.
6. **To F-Gamut, on LibRaw's WB'd values** (LibRaw multiplies raw by $\mathbf{m}$, the DNG
   matrices expect un-balanced raw):
   $$M=\mathrm{normalise}\big(\mathrm{FGAMUT\_FROM\_XYZ}\cdot\mathrm{CA}(D50\to D65)\cdot\mathrm{CameraToPCS}\cdot\mathrm{diag}(1/\mathbf{m})\big)$$

Not applied, on purpose: `ProfileHueSatMap`, `ProfileLookTable`, `ProfileToneCurve` (Adobe's
rendering; the look comes from the Fujifilm LUT) and `BaselineExposure` (exposure comes from
`grey`). The DNG 1.6 third illuminant is detected and reported, not used.

**Known model limit.** Between the two calibration illuminants the linear FM blend is an
approximation even for a perfect camera: on the synthetic camera in the tests it deviates by
up to ~4.5 % at 4000 K while matching the spec formula to 5e-7. The ColorMatrix path is exact
for an ideal camera at any white. Keep both behaviours: they are what the spec defines and
what Adobe's own raw converter computes.

#### 4.3.5 What a 3×3 matrix can and cannot do

A camera is colorimetric only if its spectral sensitivities are a linear combination of the
CIE colour-matching functions (Luther–Ives condition). No Bayer sensor meets it, so any 3×3
$M$ is a least-squares compromise: neutrals and moderately saturated colours are accurate,
highly saturated and narrow-band colours (LEDs, neon, some flowers) carry residual error.
Matrices fitted per illuminant (the dual-illuminant DNG path) reduce the error away from D65.
A LUT-based or spectral camera model would be the next step (§10).

#### 4.3.6 Why `--grey` does not depend on the colour source

Every $M$ satisfies $M\mathbf{1}=\mathbf{1}$ (`normalise_neutral`: $M \leftarrow M/(M\mathbf{1})$ row-wise).
A neutral stage-1 pixel $\mathbf{c}=(v,v,v)$ therefore becomes $\mathbf{f}=(v,v,v)$ with
luminance $Y=(0.2627+0.6780+0.0593)\,v=v$. The grey card's value is the same number in
stage 1, in stage 2 and in $Y$, whichever colour source produced $M$: one calibration per
camera (and ISO), not per colour source.

### 4.4 Stage 3 – exposure → scene reflectance

F-Log2 is defined on **scene reflectance** (a perfect 18 % grey card = 0.18). Raw data has no
absolute scale, so one anchor is needed: $g$ = the stage-2 value of a correctly metered 18 %
card. Then

$$k=\frac{0.18}{g}\,2^{\mathrm{EV}},\qquad \boldsymbol\rho=k\,\mathbf{f},\qquad
\rho_\mathrm{clip}=k\ \text{(sensor clip in reflectance)}$$

**Default $g$ (ISO 12232).** Saturation-based ISO speed is $S_\mathrm{sat}=78/H_\mathrm{sat}$
and a reflected-light meter places a metered (18 %) subject at exposure $H_m = 10/S$. Hence
$H_m/H_\mathrm{sat}=10/78=0.1282$: metered grey sits 2.96 EV below clip, and clip corresponds to
reflectance $0.18/0.1282=1.40$. Sony specifies ISO by SOS/REI, not saturation, so the real
value differs per camera and ISO; measure it.

**Measuring $g$** (`measure_grey`, *Build Camera Profile*): shoot a grey card filling the
centre at metered exposure (0 EV), take the per-channel **median** of stage 2 over the ROI
(default the central 20 % × 20 %, `--roi`), and $g = Y$ of that median. The median rejects
dust and specular spots; a warning is raised if > 0.1 % of ROI pixels have any channel ≥ 0.999
(clipped card, value too low).

**Highlight headroom.** F-Log2 encodes up to $\rho = 58.25$ (+8.34 EV over grey); the sensor
clips at $\rho = k$. With the default $g$:

| `--ev` | sensor clip reflectance | EV over grey | F-Log2 CV at clip |
|---|---|---|---|
| 0 | 1.40 | +2.96 | 618 |
| +1 | 2.81 | +3.96 | 693 |
| +2 | 5.62 | +4.96 | 768 |
| +3 | 11.2 | +5.96 | 844 |
| +4 | 22.5 | +6.96 | 919 |
| +5 | 44.9 | +7.96 | 995 |

`--ev` multiplies the image; it does not create information. Its use is the Fujifilm practice
behind F-Log2's high minimum ISO: **under-expose in camera by N stops to protect highlights,
then restore with `--ev +N`**. Shadows then sit N stops lower on the sensor (more noise),
highlights gain N stops. §4.8 shows why this matters for the Fujifilm LUTs.

### 4.5 Stage 4 – F-Log2 (`flog2.py`)

<img src="resources/flog2.png" alt="Fujifilm F-Log2 Curve" style="width: 60%;">

Fujifilm F-Log2 (data sheet; identical constants for F-Log2 C), input reflectance $\rho$,
output $V = \mathrm{CV}/1023$:

$$
V=\begin{cases} c\,\log_{10}(a\rho+b)+d & \rho\ge \mathrm{cut}_1\\ e\,\rho+f & \rho<\mathrm{cut}_1\end{cases}
\qquad
\rho=\begin{cases}\big(10^{(V-d)/c}-b\big)/a & V\ge \mathrm{cut}_2\\ (V-f)/e & V<\mathrm{cut}_2\end{cases}
$$

| a | b | c | d | e | f | cut₁ | cut₂ |
|---|---|---|---|---|---|---|---|
| 5.555556 | 0.064829 | 0.245281 | 0.384316 | 8.799461 | 0.092864 | 0.000889 | 0.100686685 |

* The two branches meet at $\mathrm{cut}_1$ (0.10068672 vs 0.10068669, difference 4e-8), and
  $\mathrm{cut}_2 = V(\mathrm{cut}_1)$, so encode and decode are inverse to 1e-12 (tested).
* The linear toe below $\mathrm{cut}_1$ (7.7 EV below grey) avoids $\log$ of near-zero values
  and keeps noise around black linear.

Reference values (tested against Fujifilm's table):

| reflectance | 0 | 0.18 | 0.90 | 1.0 | 58.25 (max) |
|---|---|---|---|---|---|
| CV (10-bit) | 95.0 | 400.0 | 570.0 | 581.3 | 1023 |

**Code values per stop.** In the log segment
$\dfrac{d\,\mathrm{CV}}{d\,\mathrm{EV}} = 1023\,c\,\log_{10}2\cdot\dfrac{a\rho}{a\rho+b}$, approaching
$1023\,c\,\log_{10}2 = 75.5$ CV/stop for bright tones: 34.9 at 1 % reflectance, 70.9 at 18 %,
74.7 at 100 %, 75.4 at 10× grey. Each stop gets nearly the same number of code values: that is
the point of a log encoding (perceptually even quantisation, ~16 stops in 10 bits). Values are
clipped to [0, 1] after encoding; reflectance above 58.25 is lost.

### 4.6 Stage 5 – the 3D LUT (`cube.py`)

| ![ETERNA_BB](resources/eterna_bb.png) | ![Astia](resources/astia.png) |
|:---:|:---:|
| *Eterna BB* | *Astia* |

#### 4.6.1 What the Fujifilm LUTs contain

`FLog2_to_<look>.cube` maps **F-Log2 / F-Gamut** code values to **display-referred BT.709**
code values. It contains the complete rendering of a film simulation: tone curve (contrast,
shoulder, toe), gamut mapping from F-Gamut into BT.709, and the look's colour changes (hue
shifts, saturation, split toning). The output is encoded for a ~2.4 display gamma
(BT.1886-like), which is why the TIFF is tagged with an ICC profile of BT.709 primaries and a
pure 2.4 power curve (§4.7). Measured on the GFX ETERNA 55 v1.10 set (65³):

| look | 18 % grey (CV 400) → | rel. display luminance of grey | zero reflectance (CV 95) → | output reaches 1.0 at CV |
|---|---|---|---|---|
| ETERNA | 0.460 | 15.5 % | 0.006 | 875 |
| REALA ACE | 0.456 | 15.2 % | 0.000 | (max 0.998) |
| PROVIA | 0.458 | 15.4 % | 0.000 | 875 |
| CLASSIC CHROME | 0.460 | 15.5 % | 0.000 | 876 |
| ACROS | 0.451 | 14.8 % | 0.000 | 872 |
| Velvia | 0.466 | 16.0 % | 0.000 | 859 |

Display white is reached around CV 860–876, i.e. at scene reflectance ≈ 15 (**+6.4 EV over
grey**). Neutrals stay neutral: along the grey axis the max channel spread is 0 for all looks
except REALA ACE (0.002), whose table itself is very slightly non-neutral.

**Header and compatibility.** Fujifilm writes `#title:`, `#Gamma:F-Log2 to <look>`,
`#Gamut:F-Gamut to ITU-R BT.709`. The bridge parses the text before " to " and rejects LUTs
whose input is not F-Log2 / F-Gamut. F-Log2 C LUTs (`FLog2C_to_*`) have the same curve but
**F-Gamut C** primaries, and F-Log LUTs a different curve: feeding them this pipeline's signal
gives wrong colours and tones.

#### 4.6.2 The .cube format and indexing

```
#comments …                    TITLE "…" (optional)
LUT_3D_SIZE N                  DOMAIN_MIN / DOMAIN_MAX (optional, default 0 / 1)
r g b                          N³ rows, RED varies fastest: row = i_r + N·i_g + N²·i_b
```

`read_cube` reshapes the rows to `(N, N, N, 3)` indexed `[b, g, r]` and transposes once to
`[r, g, b]`. It counts values rather than lines (Fujifilm files have no final newline) and
validates the count against N³. The input coordinate of a channel value $v$ is
$x = \mathrm{clamp}\big((v-v_\mathrm{min})/(v_\mathrm{max}-v_\mathrm{min})\cdot(N-1),\,0,\,N-1\big)$;
for the Fujifilm files the domain is [0, 1] = CV 0…1023, so node spacing is 1023/64 ≈ 16 CV
(65³) or 32 CV (33³), about 0.2 or 0.4 stops of scene range.

#### 4.6.3 Tetrahedral interpolation

With $\mathbf{i}=\lfloor\mathbf{x}\rfloor$ (at most $N-2$) and fractions
$\mathbf{f} = \mathbf{x}-\mathbf{i} = (f_r, f_g, f_b)$, the cell's corners are
$C_{\delta_r\delta_g\delta_b}=T[i_r+\delta_r,\,i_g+\delta_g,\,i_b+\delta_b]$. The cube is split
into six tetrahedra, one per ordering of the fractions, all sharing the main diagonal
$C_{000}$–$C_{111}$. For $f_r\ge f_g\ge f_b$:

$$\mathbf{o}=(1-f_r)\,C_{000}+(f_r-f_g)\,C_{100}+(f_g-f_b)\,C_{110}+f_b\,C_{111}$$

and analogously for the other five orderings (`apply_tetrahedral`, cases in order
r≥g≥b, r≥b>g, b>r≥g, g>r≥b, g≥b>r, b>g>r). The weights are non-negative and sum to 1: they are
the barycentric coordinates of $\mathbf{x}$ in its tetrahedron.

Why tetrahedral rather than trilinear:

* **Neutral axis.** On the grey axis $f_r=f_g=f_b=t$ the formula reduces to
  $(1-t)C_{000}+tC_{111}$: grey is interpolated only from grey nodes, so a neutral input can
  never pick up a colour cast from off-axis nodes. Trilinear mixes all 8 corners.
* Four table reads instead of eight, and C⁰-continuous across cells.
* It is what Resolve, OCIO and camera LUT engines use, so results match those tools.

Measured on the Fujifilm 65³ LUTs with 200 000 realistic inputs (F-Log2 of reflectances
2⁻⁷…2⁸ × grey, random chroma), trilinear vs tetrahedral differs by p99 0.15–1.7/255 and up to
13/255 (Velvia) in the most saturated colours: the choice is visible.

The implementation is vectorised, processes 2²¹ pixels per chunk to bound memory, maps NaN to
0 (LinearRaw DNG inputs can produce them) and clamps out-of-domain values to the table edge.

#### 4.6.4 Grid size: 33³ vs 65³

Same 200 000 realistic inputs, |33³ − 65³| in 8-bit units (max channel):

| look | p99 | max |
|---|---|---|
| ACROS | 0.61 | 1.1 |
| ETERNA | 1.8 | 11.5 |
| CLASSIC CHROME | 1.9 | 15.3 |
| REALA ACE | 2.7 | 19.2 |
| PROVIA | 3.0 | 22.0 |
| Velvia | 4.5 | 25.7 |

Use the 65³ files for final renders. 33³ is a reasonable size for an on-device LUT (§11) for
the gentle looks; the saturated looks show visible errors in saturated colours.

### 4.7 Stage 6 – output encoding (`writers.py`, `icc.py`, `preview.py`)

* **TIFF**: `round(clip(o, 0, 1)·65535)` as uint16, zlib, with an embedded ICC v2 display
  profile: colorants $= \mathrm{CA}(D65\to D50)\cdot\mathrm{NPM}_{709,D65}$ (ICC requires
  colorants relative to the D50 PCS), media white D50, identical 4096-point TRCs $v^{\gamma}$
  ($\gamma$ = `--gamma`, default 2.4). Verified through LittleCMS to within 1/255 of a direct
  sRGB conversion.
* **Preview / live-view JPEG**: display value → linear $L=\mathrm{clip}(o)^{\gamma}$ → sRGB
  (IEC 61966-2-1): $12.92L$ for $L\le0.0031308$, else $1.055L^{1/2.4}-0.055$; then rotated
  upright, 8-bit, sRGB ICC embedded, 4:4:4 chroma at quality ≥ 90.
* **`--flog2` TIFF**: stage-4 code values, no ICC (they are not display values).
* **`--scene-dng`**: LinearRaw DNG of **stage 2** (F-Gamut linear, before $k$) with
  `ColorMatrix1 = FGAMUT_FROM_XYZ`, `CalibrationIlluminant1 = D65`, `AsShotNeutral = (1,1,1)`,
  `WhiteLevel = 65535` (= 1.0 = sensor clip). Any raw converter reads it colorimetrically.
  Negative (out-of-F-Gamut) values clip to 0.

### 4.8 Practical consequence: highlights vs the LUT's expectations

The Fujifilm looks place display white at ≈ +6.4 EV over grey (§4.6.1). With the default grey
and `--ev 0`, the A7R III's sensor clip is only +2.96 EV over grey (CV 618), and the LUTs
render that clip point well below white (65³ LUTs, output on the grey axis; in brackets the
relative display luminance value^2.4):

| `--ev` | clip CV | ETERNA | REALA ACE | PROVIA | Velvia | ACROS |
|---|---|---|---|---|---|---|
| 0 | 618 | 0.844 (66 %) | 0.890 (76 %) | 0.862 (70 %) | 0.866 (71 %) | 0.874 (72 %) |
| +1 | 693 | 0.896 (77 %) | 0.934 (85 %) | 0.908 (79 %) | 0.928 (84 %) | 0.924 (83 %) |
| +2 | 768 | 0.942 (87 %) | 0.970 (93 %) | 0.950 (88 %) | 0.969 (93 %) | 0.960 (91 %) |
| +3 | 844 | 0.986 (97 %) | 0.995 (99 %) | 0.989 (97 %) | 0.995 (99 %) | 0.993 (98 %) |

So at `--ev 0`, blown highlights (sky, specular light) render as **light grey rather than
white** and the image looks flat in the top end. This is the LUT behaving as designed for a
sensor with more highlight range. Remedies, best first:

1. Shoot at −2…−3 EV compensation (or meter so highlights are protected) and process with
   `--ev +2…+3`: real highlight detail fills the LUT's shoulder.
2. Measure the real grey for the camera/ISO (`measure` / *Build Camera Profile*): Sony rates
   ISO by SOS/REI, so the real headroom can differ from the ISO 12232 default in either
   direction; a measured grey also moves the clip point in the table above.
3. Accept it for low-contrast scenes where nothing clips.

### 4.9 Error budget and limitations

| source | size | where it shows |
|---|---|---|
| 3×3 camera matrix (Luther condition) | small for neutrals, larger for saturated/narrow-band colours | saturated colours, artificial light |
| FM interpolation between illuminants | up to a few % at mixed light (spec-inherent) | 3500–5000 K scenes |
| LUT tuned on Fujifilm sensors | look is approximated, not reproduced | subtle hue differences |
| 33³ vs 65³ grid | p99 0.6–4.5/255 | saturated colours (§4.6.4) |
| uint16 output | 1.5e-5 per step | none in practice |
| clipping in WB (§4.2) | top ~1 stop of red/blue raw data | coloured highlights |
| lens corrections not applied | vignetting biases reflectance off-axis | corners, grey-card measurement off-centre |
| lossy compressed ARW | edge artefacts | high-contrast edges |

---

## 5. Module reference

| module | key API | notes |
|---|---|---|
| `colorimetry` | `rgb_to_xyz_matrix`, `bradford`, `xy_to_cct`, `cam_to_fgamut_from_colormatrix / _rgbcam / _forwardmatrix`, `normalise_neutral`, `XYZ_FROM_FGAMUT`, `FGAMUT_FROM_XYZ` | CCT is Robertson 1968 (via colour-science), as in the DNG SDK |
| `flog2` | `flog2_encode`, `flog2_decode`, `FLOG2`, `FLOG2_MAX_REFLECTANCE` | constants from the Fujifilm F-Log2 data sheet / GFX ETERNA white paper |
| `cube` | `read_cube`, `write_cube`, `Cube3D.apply`, `apply_tetrahedral` | validates row count = N³; NaN-safe; chunked (2²¹ px) to bound memory |
| `icc` | `make_icc(primaries, white, gamma)` | ICC v2 matrix/TRC, 4096-point TRC, colorants Bradford-adapted to D50 |
| `decode` | `decode(path, demosaic, half, wb_multipliers)`, `read_make_model` | reads `sizes.flip` *before* `postprocess` |
| `dng_profile` | `DngColorProfile.from_dng`, `.neutral_to_xy`, `.weight`, `.camera_to_pcs`, `.camera_wb_to_fgamut`, `.describe` | DNG spec ch. 6 / Adobe DNG SDK `dng_color_spec` |
| `adobe_dng` | `resolve_converter`, `convert`, `converted_dng` (context manager) | handles the converter's CLI quirks (§8) |
| `writers` | `write_tiff`, `write_linear_dng`, `to_uint16` | LinearRaw needs `planarconfig="contig"` |
| `metadata` | `copy_metadata`, `exiftool_command` | excludes Orientation, thumbnails, ColorSpace |
| `pipeline` | `PipelineConfig`, `solve_colour`, `render_and_write(…, write=True)`, `process`, `measure_grey`, `output_paths`, `lut_suffix`, `reflectance_scale` | colour priority: forward-matrix > adobe-dng > profile-dng > LibRaw |
| `preview` | `preview`, `preview_path`, `LiveView`, `LiveFrame`, `preview_config`, `decode_subsampled`, `to_display`, `subsample`, `display_to_srgb`, `apply_orientation`, `write_jpeg`, `default_live_root` | §6 |
| `bridge` | `option_specs`, `schema`, `layout`, `validate`, `build_argv`, `command_line`, `process`, `build_camera_profile`, `live_view`, `serve`, `handle`, `CAMERA_PROFILES` | front-end contract, §7.1; never builds a `PipelineConfig` except through `cli._config` |
| `panel` | `PanelApp`, `serve_panel`, `config_dir` (+ `panel.html`) | localhost HTTP transport of the bridge for the HTML panel, §7.2 |
| `cli` | `main`, `build_parser` | subcommands `process`, `measure`, `inspect-dng`, `bridge`, `panel` |
| `capture_one/` | `SRawFujiLUT Panel.applescript`, `install.sh` | macOS launcher, §7.3 (not Python) |

---

## 6. Preview and live view (`preview.py`)

Both run the normal routine on a subsampled image; they differ in what they keep.

```
preview_config(cfg, N, work)      half-size decode for N ≥ 2; converted DNG into work dir
decode_subsampled(raw, fast, N)   decode + solve_colour + box filter to 1:N of full size
  preview():  → float32 TIFF in a private work dir → read back → render_and_write (writes any
              requested intermediates into the work dir) → to_display → JPEG next to the raw
              (or --out-dir) → copy metadata → work dir deleted
  LiveView:   → cache (sol, cam) → render_and_write(write=False) → to_display → JPEG in /tmp
to_display(lut, logimg, γ, orient) LUT result → sRGB, rotated upright (no LUT: flat F-Log2)
```

**Naming.** The preview is named like the LUT TIFF plus `_preview`:
`<stem><suffix>_preview.jpg`, where `<suffix>` = `pipeline.lut_suffix(cfg)` = `--suffix` if
given, else `_<LUT title>` (non-alphanumerics → `_`), else "" without a LUT. Example:
`DSC01234_FLog2_to_ETERNA_preview.jpg`. The suffix is used verbatim (`--suffix _v2` →
`DSC01234_v2_preview.jpg`), exactly as for the TIFF.

**LiveView** (default 1:10, quality 90):

* Directory: `tempfile.mkdtemp(prefix="srawfujilut_live_<pid>_", dir="/tmp")` (`/tmp` where it
  exists, else the system temp dir). `close()` removes it; the bridge registers `close` with
  `atexit` and the panel calls `bridge.close_live()` when its server stops.
* Decode cache (LRU, 4 entries) keyed by `(resolved path, mtime_ns, size, factor,
  COLOUR_FIELDS)` with `COLOUR_FIELDS = (adobe_dng, profile_dng, forward_matrix, demosaic,
  keep_dng_dir)`. A change of LUT, grey, EV or gamma re-runs only stages 2–6 (measured 0.04 s
  vs 0.2 s for a cold render of a 2400×1600 test raw); a colour-field change or a modified raw
  file decodes again.
* Each render writes a new `<stem><suffix>_live_<n:05d>.jpg` and deletes the previous frame of
  that raw: a new name means the browser never shows a cached old frame, and `/tmp` holds at
  most one frame per raw. `frame_path(name)` returns only current frames (used to serve them).
* Thread-safe (one lock); `test_live_view_matches_preview_and_caches_decode` asserts the live
  frame is pixel-identical to `preview()` at the same factor and quality.

---

## 7. Front ends: bridge, HTML panel, Capture One

```
panel.html ──HTTP (token, NDJSON)──▶ panel.py ─┐
native C1 plugin (planned) ──stdin/stdout NDJSON──▶ bridge.serve ─┤──▶ bridge ops ──▶ cli.build_parser
any script ──srawfujilut bridge call OP──────────────────────────┘        + cli._config + pipeline/preview
Capture One Scripts menu / Open With ──AppleScript──▶ srawfujilut panel <raws>
```

### 7.1 The bridge contract (`bridge.py`)

Rules that keep every front end identical to the CLI:

* **No option knowledge outside `cli.py`.** `option_specs()` walks the `process` and `measure`
  subparsers: `store_true` → *flag*, `nargs="?"` → *optional_value* (with `const`), otherwise
  *value*; `type=float/int` and `metavar` `DIR`/`PATH`/`FILE` pick the value type. `layout()`
  turns them into a tick box + value box each, grouped by argparse group.
  `tests/test_panel.py::test_page_is_generic` fails if a flag name appears in `panel.html`.
* **Execution goes through the CLI parser.** `build_argv(state)` → `cli.build_parser().parse_args`
  → `cli._config`. `test_state_gives_same_config_as_command_line` asserts the printed command
  reproduces the same `PipelineConfig`. Values are passed as `--flag=value` so negative numbers
  (`--ev=-1`) parse; argparse errors become `BridgeError` with the offending state key.
* **Grey.** Camera profile *Others* + empty grey box = **no `--grey` flag** (parser default
  10/78 applies); a number in (0, 1] → `--grey=<value>`. Named profiles live in
  `bridge.CAMERA_PROFILES` (`CameraProfile(id, label, grey, note)`) and supply their grey.
* **LUT directory.** `list_luts()`: `.cube` files directly in the folder (case-insensitive,
  no recursion), dot-files (macOS `._*`) skipped, sorted by name, header-only read (title,
  size, Gamma/Gamut input) with a compatibility flag (§4.6.1).

State keys: `lut_dir`, `lut` (file name in `lut_dir`, or absolute path), `camera_profile`,
`grey`, `opt.<dest>` (bool), `opt.<dest>.value` (text, ignored while unticked). Unknown keys are
round-tripped untouched.

Operations (Python functions and protocol ops):

| op | params | returns |
|---|---|---|
| `hello` | – | protocol, version, python, exiftool, adobe_dng_converter |
| `schema` | – | option specs, camera profiles, actions, key names |
| `default_state` | – | full state with value boxes prefilled from CLI defaults |
| `camera_profiles` | – | profiles + `others` |
| `list_luts` | `directory` | LUT entries with compatibility |
| `layout` | `state` | groups of items (`text` / `list` / `bool` / `button` / `label`; `refresh`, `inline_with`, `hint`, `placeholder`) |
| `validate` | `state`, `action`, `inputs` | `[{key, message}]` |
| `command` | `state`, `inputs`, `action` | equivalent `srawfujilut …` command |
| `process` | `state`, `inputs` | per-file results, `command`, `failed`, `cancelled`, `message` |
| `build_camera_profile` | `state`, `inputs` | measurements, `grey`, pop-up `message`, `state_update` |
| `live_view` | `state`, `input`, `factor` | frame path/name, size, seconds, `decode_cached`, lut, grey, ev |
| `cancel` / `quit` | – | – |

**Protocol** (`srawfujilut bridge serve`, version `PROTOCOL_VERSION = 1`): newline-delimited
JSON. Request `{"id", "op", "params"}`; replies are `progress` / `log` events then exactly one
`result` (`ok` + `data`, or `ok: false` + `error{type, message, key}`). stdout carries
protocol lines only: `_protocol_stdout` moves fd 1 to stderr for stray prints and child
processes. Requests run in order; `cancel` is read by a separate stdin thread, acknowledged
at once and stops the running batch before its next file; a cancel sent before a run never
hits it. `srawfujilut bridge call OP '{…}'` runs one op. Log events carry only the running
request's own records (`_EventLog` filters by thread), so a live-view render in another
thread never appears in a Process log. Breaking changes bump `PROTOCOL_VERSION` (spec §6.5).

### 7.2 The HTML panel (`panel.py`, `panel.html`)

`srawfujilut panel [RAW …] [--inputs-file F] [--port 0] [--no-browser] [--idle-timeout 120]`
starts a `ThreadingHTTPServer` on 127.0.0.1 (random port) and opens
`http://127.0.0.1:<port>/#token=<random>` (the token is in the fragment, so it is never sent
in a request line or logged).

| route | auth | purpose |
|---|---|---|
| `GET /` | Host check | the page |
| `GET /live/<name>?t=<token>` | token in query (an `<img>` cannot send headers) | current live frame only (`bridge.live_frame`), else 404 |
| `POST /api/session` | `X-Panel-Token` | inputs, saved state, `hello` |
| `POST /api/state` | token | persist state (atomic write) |
| `POST /api/inputs` | token | replace the file list (deduplicated, absolute) |
| `POST /api/call` | token | any bridge op, streamed as NDJSON; `process`/`build_camera_profile` hold a run lock (409 if busy) |
| `POST /api/cancel`, `/api/heartbeat`, `/api/reveal` | token | cancel run, keep-alive, reveal file in Finder |

Security: binds to 127.0.0.1 only, Host header must be `127.0.0.1:<port>` or
`localhost:<port>` (DNS rebinding), per-launch token compared in constant time, request bodies
capped at 4 MB, `nosniff` on every response. Lifecycle: the page sends a heartbeat every 20 s;
the server exits when the page has not been seen for `--idle-timeout` seconds and no run is in
progress, then deletes the live-view directory. Settings persist in
`~/Library/Application Support/SRawFujiLUT/panel_state.json` (override with
`SRAWFUJILUT_CONFIG_DIR`).

The page is a renderer: it calls `layout`, draws groups as cards (tick box + value box on one
row; focusing a value box ticks its box), re-requests the layout when an item with
`refresh: true` changes, shows `command` live, runs `validate` before actions and marks errors
on the item named by `key`. Blocks that are panel-only (not from `layout`):

* **Raw files** – the session's inputs, add/remove.
* **Live view** (below Raw files) – switch, file chooser, frame. Any state change schedules a
  render (350 ms debounce); one request is in flight at a time and changes during a render
  coalesce into one follow-up render. The frame is preloaded before it replaces the old one;
  the block takes the frame's own aspect ratio (`--ar` = width/height, landscape, portrait,
  square, pano), capped at 70 % of the window height and centred.
* **Run** – progress bar, per-file results with *Reveal*, log; **Build Camera Profile** opens a
  modal with the bridge's `message`, *Use this grey* applies `state_update`.

### 7.3 Capture One integration (`capture_one/`)

`SRawFujiLUT Panel.applescript` has two entry points: `on run` (Capture One **Scripts** menu)
asks Capture One for `selected variants`, takes each variant's `parent image` file as a POSIX
path (deduplicated); `on open` (droplet, for **Image › Open With**) takes the files it is
given. Both call `launchPanel`, which runs `nohup <python> -m srawfujilut panel <paths…> &`
with the user's `PATH` and logs to `~/Library/Logs/SRawFujiLUT/panel.log`, so Capture One is
not blocked.

`install.sh [python]` finds a Python that can import `srawfujilut.panel` (`.venv` of the repo,
then `python3`, `python`), keeps a venv's `bin/python` symlink unresolved, fills `@PYTHON@`
and `@PATH@` (AppleScript-escaped, PATH extended with `/opt/homebrew/bin:/usr/local/bin` for
exiftool) and compiles the script twice with `osacompile`:
`~/Library/Scripts/Capture One Scripts/SRawFujiLUT Panel.scpt` and
`~/Applications/SRawFujiLUT Panel.app`. Capture One needs *Scripts › Update Script Menu* once;
macOS asks once for Automation permission. This works on originals (raw), which is what the
pipeline needs; *Edit With*/*Publish* would hand over Capture One's rendered output.

The native plugin that will replace the AppleScript once the macOS Plugin SDK is available is
specified in [NATIVE_PLUGIN_SPEC.md](NATIVE_PLUGIN_SPEC.md); it is another front end of §7.1.

---

## 8. Pitfalls already found (and where they are handled)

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
| Preview ignored `--suffix` / LUT title | preview built its own name | `pipeline.lut_suffix` shared by TIFF and preview |
| LUT dropdown lists `._FLog2_….cube` | macOS AppleDouble files on external / network drives | `bridge.list_luts` skips dot-files |
| `--ev -1` from the panel fails to parse | argparse reads `-1` as an option | bridge passes `--flag=value` |
| JSON protocol corrupted by a stray print / child output | both share fd 1 | `bridge._protocol_stdout` |
| Cancel sent between two runs cancels the next one | shared cancel flag | reader thread clears the flag when it queues a run |
| Process log shows live-view lines | one logger, two threads | `_EventLog` filters by thread |
| Live view shows an old frame | browser cache of a reused file name | new file name per render |
| Live view stays on an old colour solution | decode cache keyed too narrowly | key includes `COLOUR_FIELDS`, mtime and size |
| `do shell script` cannot find exiftool / python | minimal PATH in AppleScript | `install.sh` bakes the user's PATH + Homebrew dirs |
| F-Log2C / F-Log LUT gives wrong colours | different input gamut / curve | `bridge.lut_info` compatibility check, validation error |

---

## 9. Testing

Principle: **every numerical claim is checked against something independent**, such as a
published table, colour-science, LittleCMS, a closed-form ground truth or the spec formula,
not against a previous run of our own code.

| file | what it proves |
|---|---|
| `test_flog2_colorimetry.py` | F-Log2 = Fujifilm table (CV 95/400/570) and colour-science to 1e-12; BT.2020 matrix; Bradford composition; CCT |
| `test_cube_icc.py` | .cube parsing incl. Fujifilm header and missing final newline; axis order (exact at nodes with a non-separable LUT); tetrahedral = colour-science to 1e-6; identity LUT keeps neutrals neutral; ICC → sRGB via LittleCMS within 1/255 |
| `test_dng_profile.py` | tag round trip; 1/CCT weighting; NeutralToXY recovers the illuminant; ideal linear camera gives exactly the Bradford-adapted colorimetry (ColorMatrix path anywhere, FM path at calibration illuminants); FM blend = spec formula; AB/CC handled |
| `test_adobe_dng_and_pipeline.py` | converter wrapper (absolute paths, `.app` bundles, late writer, silent failure); full pipeline in all three colour modes on a synthetic scene; `measure`; CLI |
| `test_preview.py` | box subsampling = block mean; sRGB conversion; orientation; preview leaves exactly one JPEG and no temp dirs (also with `--adobe-dng`); kept artifacts are what we claim; grey patch value in the JPEG; JPEG name = LUT TIFF stem + `_preview` (default, `--suffix`, empty suffix, no LUT, CLI); live view = preview pixels, decode cached for LUT-side changes, re-decoded for colour changes, old frames and the directory removed |
| `test_bridge.py` | schema = every argparse option; default state; LUT listing (`._` files, upper-case `.CUBE`, F-Log2C header, no recursion); grey (empty → no flag, invalid values, named profiles); state → CLI equivalence incl. negative values and paths with spaces; validation keys; layout structure; process = direct pipeline output bytes; preview; cancel; Build Camera Profile grey within 1e-3 of truth; serve protocol (ordering, errors, quit, cancel during a run); stdout purity of `bridge call` |
| `test_panel.py` | page contains no option names; Host and token checks; session/state round trip; NDJSON streaming of process; one run at a time (409); idle exit; live frames served with token only, replaced frames 404, path traversal 404, directory under `/tmp` removed on close |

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
* `lut_dir` (in `test_bridge.py`), `panel` (in `test_panel.py`): a LUT folder with traps, and a
  live panel server on a random port.

Tolerances: 1e-6…1e-12 for pure maths, 2e-3 for anything through uint16 files, 3/255 for
JPEG. Loosen a tolerance only with a comment that explains the physical or numerical reason.

Not covered by automated tests (check by hand on macOS): the AppleScript and `install.sh`,
the browser page itself (exercised with Playwright during development: layout, validation,
process, pop-up, live view with landscape/portrait/square/pano frames, phone width).

---

## 10. Extending

**A new colour source** (e.g. a ColorChecker-fitted matrix, a DCP, a spectral model):
1. Add the field to `PipelineConfig` and to `colour_source` priority.
2. Add a branch in `solve_colour` that returns a `ColourSolution` whose `matrix` acts on
   WB'd camera RGB and passes through `normalise_neutral`.
3. Add CLI flags in `cli._colour_args` and map them in `cli._config` (the panel picks them up).
4. Add the field to `LiveView.COLOUR_FIELDS`.
5. Test with `CAMERA_C`: build the input from known XYZ and assert the F-Gamut output.

**A new LUT format** (CLF, .3dl): parse into `Cube3D` (`[r,g,b]` table + domain) in `cube.py`;
nothing downstream changes. Add a node-exactness test like `test_axis_order_exact_at_nodes`,
and teach `bridge.list_luts` the extension.

**A new output** (EXR, HEIF): add a writer in `writers.py`, a path in `output_paths`, a
`write_*` flag in `PipelineConfig`, and the call in `render_and_write` behind `if write`, so
preview picks it up automatically (as a temporary artifact) and live view skips it.

**A new CLI option:** config field → `build_parser` → `_config` → README → test through
`main([...])`. It then appears in the panel (and any bridge front end) by itself. Use
`type=float/int` and a `metavar` of `DIR`/`PATH`/`FILE` where it applies: the bridge reads
them to pick the input kind. Options with `nargs="+"`/`"*"` are not supported by the bridge
yet (it raises).

**A camera profile:** measure the grey (*Build Camera Profile*, per camera and ISO) and add a
`CameraProfile("ilce7rm3_iso100", "Sony A7R III · ISO 100", <grey>, "<date, card>")` to
`bridge.CAMERA_PROFILES`. It appears in the dropdown of every front end.

**A new layout item kind or bridge op:** additive, keeps `PROTOCOL_VERSION`; front ends must
ignore unknown kinds (spec §7.5). Renaming or removing a key, field or op is breaking.

---

## 11. Using the package as a reference model (in-camera port)

The pure modules are the golden reference for a firmware implementation of the log + LUT stage:

* `flog2_encode` gives the exact curve; tabulate it at the camera's bit depth and compare
  with `flog2_decode` round trips to bound quantisation error (§4.5 gives ~70 CV/stop at
  grey in 10 bits).
* `read_cube` + `apply_tetrahedral` give the reference rendering. To size a smaller
  on-device LUT, resample the 65³ table to 17³/33³ with `apply_tetrahedral` on a grid,
  then measure the error against the 65³ result on realistic inputs as in §4.6.4.
* `solve_colour(...).matrix` is the 3×3 to bake in for a given profile and white balance;
  `reflectance_scale(cfg)` is the gain $k$.
* `--flog2` TIFFs give per-image reference frames for comparing a device's output.

---

## 12. Git workflow and releases

* `main` stays green: run `pytest` and `pyflakes` before every commit.
* One logical change per commit; imperative subject line ≤ 72 chars, body says *why*.
* Feature work on a branch (`feature/<name>`), merged when tests pass.
* Version lives in **two places**: `pyproject.toml` and `src/srawfujilut/__init__.py`
  (`test_version_consistency` fails if they differ). Bump both, add a `CHANGELOG.md` entry
  with the same number, commit, then `git tag -a vX.Y.Z -m "..."`.
* Semantic versioning: a change in numerical output (matrix, curve, LUT interpolation,
  default `grey`) or in output file names is at least a minor bump and must be called out in
  the changelog, because it changes users' images or scripts. A breaking bridge change bumps
  `PROTOCOL_VERSION` too.
* Never commit image data; `.gitignore` excludes raw, DNG, TIFF and .cube files.

---

## 13. Troubleshooting

| message / symptom | meaning / fix |
|---|---|
| `expected 274625 RGB rows for LUT_3D_SIZE 65, found …` | truncated or corrupt .cube |
| `Adobe DNG Converter produced no valid DNG` | camera unsupported by that converter version, unwritable output dir, or wrong binary; run the printed command by hand |
| `profile DNG is for 'X' but the raw is 'Y'` | `--profile-dng` from another camera model; matrices will be wrong |
| `exiftool not found - metadata not copied` | install exiftool or pass `--exiftool PATH`; the printed command can be run later |
| preview looks flat/grey | no `--cube` given: the preview shows the F-Log2 signal itself |
| highlights render light grey instead of white | expected at `--ev 0` (§4.8): under-expose in camera and use `--ev +2…+3`, or measure the real grey |
| grey card measures with `WARNING … clipped` | card overexposed; remeasure at lower exposure |
| `… input F-Log2C / F-GamutC - this pipeline feeds F-Log2 / F-Gamut` | wrong LUT family; use the `F-Log2` folder |
| panel: "The panel server has stopped" | idle timeout or crash; relaunch from Capture One; see `~/Library/Logs/SRawFujiLUT/panel.log` |
| panel: 409 "a run is already in progress" | one Process / Build Camera Profile at a time; wait or cancel |
| Capture One: script missing from the Scripts menu | *Scripts › Update Script Menu*; re-run `install.sh` |
| Capture One: nothing happens | macOS Automation permission denied (System Settings › Privacy & Security › Automation), or wrong Python baked in: re-run `install.sh /path/to/python` |

---

## 14. References

* Fujifilm: *F-Log2 Data Sheet* and *GFX ETERNA 55 F-Log2 / F-Log2 C* white paper (curve
  constants, F-Gamut primaries); *F-Log2 LUT overview* (Ver. 2.1E, shipped with the LUTs).
* Adobe: *Digital Negative (DNG) Specification* 1.4–1.7, ch. 6 "Mapping Camera Color Space to
  CIE XYZ Space"; DNG SDK `dng_color_spec.cpp`, `dng_camera_profile.cpp`.
* ISO 12232:2019, *Photography – Digital still cameras – Determination of exposure index, ISO
  speed ratings, standard output sensitivity, and recommended exposure index*.
* ITU-R BT.2020 (F-Gamut primaries, luma weights), BT.709 (output primaries), BT.1886
  (display gamma); IEC 61966-2-1 (sRGB); ICC.1:2001-04 (ICC v2 profiles).
* SMPTE RP 177-1993, *Derivation of Basic Television Color Equations* (normalised primary matrix).
* K. M. Lam (1985) / Hunt & Pointer: Bradford chromatic adaptation transform.
* A. R. Robertson (1968), "Computation of correlated color temperature and distribution
  temperature", JOSA 58 (11).
* J. M. Kasson, S. I. Nin, W. Plouffe, J. L. Hafner (1995), "Performing color space conversions
  with three-dimensional linear interpolation", J. Electronic Imaging 4 (3) (tetrahedral
  interpolation).
* R. Luther (1927) / H. E. Ives (1915): the colorimetric (Luther–Ives) condition for camera
  sensitivities.
* D. Coffin, *dcraw* / LibRaw (`cam_xyz_coeff`, highlight clipping, half-size decode).
