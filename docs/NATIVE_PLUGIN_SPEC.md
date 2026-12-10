# SRawFujiLUT – Native Capture One Plugin: Design Requirements and API Standards

Status: **specification, implementation blocked on the macOS Plugin SDK** (developer-portal
sign-up). Everything on the package side that the plugin needs already exists and is tested:
the JSON bridge (`srawfujilut.bridge`, protocol v1) and a reference front end built on it
(`srawfujilut.panel`, the HTML panel). The native plugin is a third front end on the same
contract; it must not add pipeline logic of its own.

Read with: [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md) (package internals) and
`src/srawfujilut/bridge.py` (the contract's source of truth; its docstrings win over this
document if they ever disagree, and this document is then fixed).

Requirement keywords: **MUST** / **SHOULD** / **MAY** as in RFC 2119.

---

## 1. Goals and non-goals

Goals
* Run the SRawFujiLUT pipeline on the **original raw files** of the images selected in
  Capture One, with the same controls as the HTML panel, without leaving Capture One.
* Keep the plugin **thin**: Capture One UI ↔ bridge protocol. Any option the CLI gains
  appears in the plugin without a plugin release.
* Identical results to the command line: the bridge turns the settings into CLI arguments
  and parses them with the CLI's own parser, so this is guaranteed as long as the plugin
  never builds arguments itself.

Non-goals
* No colour science, LUT parsing, option lists or argument building in native code.
* No embedding of Python in the plugin process (no libpython, no PyObjC bridge): Python runs
  as a child process.
* No processing of Capture One's *rendered* output (Edit With / Publish deliver processed
  variants, not scene-referred raw data; see §4.4).

## 2. Architecture

```
Capture One ──SDK──▶ native plugin (Swift)                       Python (user's interpreter)
                     ├─ PluginEntry     SDK protocols only        srawfujilut bridge serve
                     ├─ LayoutRenderer  layout JSON → SDK items ◀─┤  layout / validate / command
                     ├─ SettingsStore   flat state dict on disk    │  process / build_camera_profile
                     └─ BridgeClient    NDJSON over stdin/stdout ──┘  (same code as CLI + panel)
```

* **BridgeClient** (no SDK imports): spawns `PYTHON -m srawfujilut bridge serve`, keeps it
  alive for the plugin's lifetime, sends requests, routes events by `id`. Unit-testable
  against the real bridge without Capture One.
* **LayoutRenderer** (SDK types only, no I/O): maps the bridge's layout to SDK settings
  items (§5) and SDK values back to bridge state values.
* **SettingsStore**: persists the flat state dictionary (§6.4).
* **PluginEntry**: the SDK protocol conformances; contains only dispatch.

Rule: a pipeline option name (`--flog2`, `ev`, …) MUST NOT appear in native source. A
build-time test SHOULD grep for every flag in `bridge.schema()` and fail if found (the HTML
panel has the same test: `tests/test_panel.py::test_page_is_generic`).

## 3. Functional requirements

| id | requirement |
|---|---|
| FR-1 | **LUT directory**: text input (str) holding a directory path. A folder chooser MAY be offered in addition (SDK `FileItem`, `IsFolderSelector`), its value written back as the same string. Changing it re-requests the layout. |
| FR-2 | **LUT dropdown**: lists the `.cube` files directly inside FR-1's directory (case-insensitive extension; no recursion; dot-files such as macOS `._*` excluded), sorted by name, exactly as returned by the bridge. Entries whose header declares a non-F-Log2/F-Gamut input are marked and fail validation. An unknown or empty choice falls back to the first file. |
| FR-3 | **Camera profile dropdown**: entries from the bridge (`camera_profiles`); today only **Others**. With Others, a text input `--grey` is shown; **empty means no `--grey` flag at all** (the CLI default 10/78 applies). A named profile supplies its grey and hides the input. Adding profiles is a package change (`bridge.CAMERA_PROFILES`), never a plugin change. |
| FR-4 | **Option tick boxes**: one per CLI option the bridge reports, grouped as reported, titled with the flag (`--scene-dng`), help text as informative text. Options that take a value get a text input placed directly after (or, if the SDK allows, next to) their tick box, prefilled with the CLI default. Options with an optional value (`--adobe-dng`, `--preview`) show the placeholder meaning of "empty". |
| FR-5 | **Process**: runs the pipeline on the selected raws with the current settings; shows progress per file; can be cancelled between files; reports per-file success/failure and output paths. One failing file does not stop the batch. |
| FR-6 | **Build Camera Profile**: measures the grey card (`--roi`, colour options) in the selected raw(s) and shows a **pop-up** with the bridge's `message` text verbatim, plus actions *Use this grey* (applies `state_update`: profile = Others, grey = value) and *Close*. |
| FR-7 | **Validation before running**: the bridge's `validate` errors are shown on the offending item (by `key`); a run does not start while errors exist. |
| FR-8 | **Transparency**: the equivalent command line (`command` op) is visible (informative text or a label) and written to the plugin log for every run. |
| FR-9 | **Persistence**: all settings survive Capture One restarts (§6.4). |
| FR-10 | **Diagnostics**: missing Python/package, protocol mismatch, missing exiftool or Adobe DNG Converter (from `hello`) are reported in the settings pane with a fix, not as a crash. |

## 4. Capture One SDK mapping

The names below are from the **Windows** SDK (`PhaseOne.Plugin.dll`, inspected 2026-12-10)
and two open-source plugins built on it (C1Border, PostCapture). The macOS SDK exposes the
same model to Objective-C/Swift (the Windows enum members carry Objective-C style names such
as `OpenWithPluginRoleOpenOriginal`, `COProcessFileFormatJPEG`). **Every name MUST be checked
against the macOS headers before coding; record the mapping in §10.**

Verified Windows API surface used here:

| SDK type | members relevant to us |
|---|---|
| `ISettingsPlugin` | `IEnumerable<ElementsGroup> GetSettings()`, `bool UpdateSettings(string key, object value)` (return true → Capture One calls `GetSettings` again), `bool HandleEvent(SettingsEvent, Item)` (`SettingsEvent.ButtonClick`) |
| `IOpenWithPlugin` | `IEnumerable<PluginAction> GetOpenWithActions(IDictionary<string,int> info, OpenWithPluginRole role)`, `PluginActionOpenWithResult StartOpenWithTask(FileHandlingPluginTask, ReportProgress)` |
| `IFileHandlingPlugin` | `IEnumerable<FileHandlingPluginTask> GetTasks(PluginAction, IEnumerable<string> files)` |
| `IActionSettings` | `GetSettings(PluginAction, IDictionary<string,object> current)`, `UpdateSettings(action, current, key, value)`, `ValidationResult ValidateSettings(action, settings)` |
| `OpenWithPluginRole` | `OpenOriginal`, `PostProcessInDocument`, `PostProcessOutput` |
| settings items | `ElementsGroup(id, title, Element[])`, `ItemsGroup(id, title, Item[])`, `TextItem`, `ListItem` (+ `ListOption(id, title)`), `BoolItem`, `ButtonItem`, `LabelItem`, `FileItem` (`IsFolderSelector`, `AllowedFileTypes`, `InitialDirectory`, `Placeholder`), `PasswordItem`, `MultipleListItem`, `Separator`; all have `Id`, `Title`, `InformativeText` |
| results / errors | `PluginActionOpenWithResult`, `ValidationResult.AddError(key, message)`, `PluginException(message)`, `PluginOperationCancelled` |
| progress | `delegate bool ReportProgress(int done, int total, string message)`; returning **true means cancel** |
| task | `FileHandlingPluginTask.Files`, `PluginTask.Settings`, `.Environment` (`PluginTaskTemporaryFolder`, `PluginTaskDestinationFolder`, `PluginTaskExecutingDocumentType` = Catalog / Session) |
| packaging | `manifest.xml` (`id`, `name`, `description`, `manufacturer`, `entryPoint`, `version`, `supportUrl`), bundle `.coplugin`, installed from *Preferences › Plugins › +* |

### 4.1 Settings pane (`ISettingsPlugin`) – the form

* `GetSettings()` → bridge `layout(state)` → LayoutRenderer (§5). The pane holds FR-1…FR-4
  and the two buttons.
* `UpdateSettings(key, value)` → `state[key] = bridge_value(value)`; persist; return the
  layout item's `refresh` flag (true for LUT directory and camera profile).
* `HandleEvent(ButtonClick, item)`: `process` / `build_camera_profile` run on the **current
  file selection** (§4.2). If the settings pane has no access to the selection (expected),
  the buttons act on the files of the most recent Open With invocation and say so in their
  informative text; if there were none, show "Select raws and use Image › Open With ›
  SRawFujiLUT" instead of running.

### 4.2 Running on the selection (`IOpenWithPlugin`)

* Offer two actions, **SRawFujiLUT: Process** and **SRawFujiLUT: Build Camera Profile**,
  only for `role == OpenOriginal` and only when `info` contains a supported raw extension
  (`.arw`, `.dng`; extend with the package, not ad hoc). Never for `PostProcessOutput` /
  `PostProcessInDocument` (those deliver rendered files).
* `GetTasks` returns **one** task with all files (the bridge batches; one subprocess call).
* `StartOpenWithTask`: run `validate` (abort with `PluginException(first message)` on
  errors), then the op; forward each `progress` event to `ReportProgress(done, total,
  message)`; if it returns true send `{"op":"cancel"}`; when the result says `cancelled`,
  throw `PluginOperationCancelled`.
* Outputs land where the pipeline writes them (next to the raw, or `--out-dir`). In a
  **session** Capture One picks them up from the folder; in a **catalog** (check
  `PluginTaskExecutingDocumentType`) importing them is a follow-up (open question Q4).

### 4.3 Pop-up (FR-6)

Native modal alert (AppKit `NSAlert` on macOS, main thread) with title "Camera profile —
measured grey", the value large, the bridge `message` in a monospaced accessory view,
buttons *Use this grey* (default), *Copy --grey*, *Close*. *Use this grey* merges
`state_update` into the stored state and refreshes the pane. Plugins showing their own
windows is established practice (C1Border opens a WPF window from the plugin).

### 4.4 Why not Edit With / Publish

`IEditingPlugin` and `IPublishingPlugin` + `IVariantProcessing` receive files that Capture One
has already rendered (TIFF/JPEG/…, after its own colour and tone processing). The pipeline
needs the sensor data: F-Gamut reflectance anchored by `--grey`. Only Open With on originals
gives that.

## 5. Layout → SDK rendering rules

Input: `layout(state)` = `{"protocol": 1, "groups": [{"id", "title", "items": [item…]}]}`.

| item field | rule |
|---|---|
| `kind: text` | `TextItem(id, title)`, `Value = value`. `placeholder` → append "(empty = …)" to `InformativeText` (TextItem has no placeholder); `value_type: dir/path` MAY become `FileItem` (folder / file selector) writing back a string |
| `kind: list` | `ListItem(id, title, options.map{ListOption($0.id, $0.title)})`, `Value` = the option whose id == `value` (none if `value` absent) |
| `kind: bool` | `BoolItem(id, title, value)` |
| `kind: button` | `ButtonItem(id, title)` |
| `kind: label` | `LabelItem(id, title)`, `Value = value` |
| `hint` | `InformativeText` |
| `refresh: true` | `UpdateSettings` for this key returns true |
| `inline_with: X` | place directly after item `X` in the same `ItemsGroup` (SDK lays out vertically) |
| group | `ItemsGroup(group.id, group.title, items)`; all groups inside one `ElementsGroup("srawfujilut", "SRawFujiLUT", …)` (one tab) |
| unknown `kind` / field | ignore the item / field and log once (forward compatibility, §7.5) |

Value conversion back to the bridge: `BoolItem` → JSON bool; `TextItem` → string as typed
(never parse numbers natively; the bridge validates); `ListItem` → selected option id;
`FileItem` → array of paths is accepted as-is (the bridge takes the first element).

## 6. Bridge API standard (protocol v1)

### 6.1 Process and transport

* Launch: `<python> -m srawfujilut bridge serve`, working directory = user home, environment
  = user's `PATH` plus `/opt/homebrew/bin:/usr/local/bin` (exiftool), `PYTHONUNBUFFERED=1`.
  One long-lived process per plugin instance, started lazily, restarted once on unexpected
  exit; requests are serialised by the client.
* Framing: UTF-8 **newline-delimited JSON**, one object per line, both directions. **stdout
  carries protocol lines only** (the bridge diverts prints and child processes to stderr);
  stderr is free-form diagnostics → plugin log.
* Shutdown: send `{"op":"quit"}`, close stdin, wait 2 s, then terminate.
* `<python>`: a plugin setting "Python interpreter" (absolute path, e.g. a venv's
  `bin/python`). Validate with `hello` at start (FR-10).

### 6.2 Messages

Request: `{"id": <int|str>, "op": "<name>", "params": {…}}` – `id` is chosen by the client and
echoed in every reply line.

Replies for that id, in order: zero or more events, then exactly one result.

```json
{"id": 7, "event": "progress", "done": 0, "total": 3, "file": "/…/A.ARW", "message": "Processing A.ARW (1/3)"}
{"id": 7, "event": "log", "level": "info", "message": "[5]   LUT FLog2_to_ETERNA (65^3, tetrahedral)"}
{"id": 7, "event": "result", "ok": true, "data": {…}}
{"id": 7, "event": "result", "ok": false, "error": {"type": "BridgeError", "message": "choose a LUT", "key": "lut"}}
```

* `error.type == "BridgeError"`: user-fixable; show `message`, highlight item `key` if not
  null. Any other `type`: internal error; show message, log, keep the bridge running.
* `progress` is emitted before each file (`done` = files finished) and once at the end with
  `done == total`.

### 6.3 Operations

| op | params | data |
|---|---|---|
| `hello` | – | `protocol`, `version`, `python`, `exiftool` (path/null), `adobe_dng_converter` (path/null) |
| `schema` | – | `options[]` (id, flag, kind `flag`/`value`/`optional_value`, value_type, help, group, commands, default, const, metavar), `camera_profiles[]`, `actions[]`, `keys` |
| `default_state` | – | full state dict, value boxes prefilled with CLI defaults |
| `camera_profiles` | – | `[{id, label, grey, note}]`, last is `others` |
| `list_luts` | `directory` | `[{id, name, path, title, size, compatible (true/false/null), note}]` |
| `layout` | `state` | §5 |
| `validate` | `state`, `action` (`process`/`build_camera_profile`), `inputs` | `[{key, message}]`, empty = OK |
| `command` | `state`, `inputs`, `action` | equivalent `srawfujilut …` command line (string) |
| `process` | `state`, `inputs` | `command`, `results[]` (input, ok, outputs{kind: path}, matrix_source, seconds, error…), `ok`, `failed`, `cancelled`, `ignored_options`, `message` |
| `build_camera_profile` | `state`, `inputs` | `measurements[]`, `grey`, `message` (pop-up text), `state_update`, `ok`, `ignored_options`, `commands` |
| `live_view` | `state`, `input` (one raw path), `factor` (default 10) | `jpeg` (path in the bridge's `/tmp/srawfujilut_live_*` dir), `name`, `size`, `factor`, `seconds`, `decode_cached`, `matrix_source`, `lut`, `grey`, `ev`. Each call replaces that raw's previous frame; the directory is removed when the bridge exits. **Optional** for the native plugin (the settings pane cannot show images; a plugin window MAY) |
| `cancel` | – | `{"cancel_requested": true}` – answered immediately even during a run; the run stops before its next file. A cancel sent before a run starts does not affect it |
| `quit` | – | `null`, then the process exits |

`process` and `build_camera_profile` are the only long-running, cancellable ops.

### 6.4 State conventions

Flat `{key: value}`; this is also the persisted settings format (JSON file in
`~/Library/Application Support/SRawFujiLUT/`, shared with the HTML panel's
`panel_state.json` so both front ends see the same settings; atomic write).

| key | type | meaning |
|---|---|---|
| `lut_dir` | string | LUT directory |
| `lut` | string | file name in `lut_dir` (absolute path also accepted) |
| `camera_profile` | string | profile id, `others` |
| `grey` | string | used only with `others`; empty → no `--grey` |
| `opt.<dest>` | bool | tick box of CLI option `<dest>` (argparse dest) |
| `opt.<dest>.value` | string | its value; ignored while unticked |

Clients MUST round-trip unknown keys unchanged and MUST NOT derive meaning from key names
beyond this table.

### 6.5 Versioning and compatibility

* `PROTOCOL_VERSION` (int) changes only on **breaking** changes (renamed/removed op, field,
  key or event; changed meaning). Additive changes (new op, new optional field, new layout
  item kind, new option) keep the version.
* The plugin declares the protocol versions it supports and refuses to run (FR-10 message)
  if `hello.protocol` is not among them.
* Package releases follow the developer guide (§10 there); a protocol bump is at least a
  minor version and is called out in CHANGELOG.

## 7. Non-functional requirements

1. **Responsiveness**: never call the bridge on Capture One's main thread for `process` /
   `build_camera_profile`. `layout`/`validate`/`command` on a warm bridge take a few ms; a
   cold start (first call) ~0.3 s; time out UI calls after 5 s with a visible error.
2. **Robustness**: a crashed or missing bridge produces an error item in the settings pane,
   never a Capture One crash; restart once automatically.
3. **Security**: no network; no shell interpolation (spawn with an argument vector); paths
   passed as JSON strings, never concatenated into commands.
4. **Logging**: `~/Library/Logs/SRawFujiLUT/plugin.log` – command line of each run, bridge
   stderr, errors with request ids. No image data, no full state dumps at info level.
5. **Forward compatibility**: unknown layout kinds/fields and unknown events are ignored.
6. **Distribution (macOS)**: `.coplugin` bundle code-signed (Developer ID) and notarized;
   manifest `id` = `com.<owner>.srawfujilut`, `version` = package version it was tested with.
7. **Accessibility/localisation**: titles come from the bridge (English); the plugin adds no
   strings except its own errors.

## 8. Coding standards (native side)

* Swift (unless the macOS SDK requires Objective-C for the entry class; then a minimal ObjC
  shim forwarding to Swift).
* `BridgeClient` and the JSON models are SDK-free and covered by unit tests that run the real
  `srawfujilut bridge serve` (CI: Python + package installed). Decode JSON with `Codable`
  models that tolerate unknown fields.
* `LayoutRenderer` has a pure mapping function `(LayoutGroup) -> SDK items`, unit-tested
  against fixtures produced by `python -m srawfujilut bridge call layout`.
* One class per SDK protocol conformance; no business logic in them.
* No option names, LUT logic, grey defaults or argument building in native code (§2 rule).
* Errors: user-fixable → SDK validation / `PluginException` with the bridge message;
  internal → logged with request id, generic message to the user.

## 9. Acceptance tests

1. Fresh install, no Python configured → settings pane explains how to set it (FR-10).
2. LUT directory = `gfx-eterna-55-3d-lut-v110/65Grid/F-Log2` → dropdown lists its 12 cubes;
   pointing at `…/F-Log2C` marks them incompatible and Process is refused with that message.
3. Others + empty grey → logged command has no `--grey`; Others + `0.11` → `--grey=0.11`.
4. Tick `--ev` with `-1` → command contains `--ev=-1`; untick → value ignored.
5. A CLI option added to `cli.py` appears in the pane after restarting the bridge, with no
   plugin rebuild.
6. Open With › Process on 3 raws: progress 1/3…3/3, outputs next to the raws (or
   `--out-dir`); identical bytes to `srawfujilut process` with the logged command.
7. Cancel during file 2 → file 2 completes, file 3 not started, Capture One shows cancelled.
8. Build Camera Profile on a grey-card raw → pop-up shows the same text as the HTML panel;
   *Use this grey* sets Others + value; next Process uses it.
9. Kill the bridge process mid-session → next action restarts it or shows a clear error.
10. Settings survive a Capture One restart and are shared with the HTML panel.

## 10. Open questions (resolve with the macOS SDK)

| # | question | default if unresolved |
|---|---|---|
| Q1 | Exact macOS protocol/class names and bundle layout (Info.plist keys vs `manifest.xml`, principal class) | fill in the table below |
| Q2 | Does the settings pane get the current selection? | buttons use the last Open With files (§4.1) |
| Q3 | Can `IActionSettings` attach a settings sheet to an **Open With** action (per-run form, OK = Process)? | form lives in the settings pane only |
| Q4 | How to add outputs to a **catalog** (no folder watching): SDK import API or AppleScript `import`? | sessions only; catalog users import manually |
| Q5 | Main-thread rules for showing `NSAlert` from `HandleEvent` / `StartOpenWithTask` | dispatch to main, modal |
| Q6 | Does Capture One run plugins sandboxed (subprocess spawning, file access outside the session)? | not sandboxed (Windows plugins spawn processes) |

macOS name mapping (to be completed):

| Windows SDK | macOS SDK |
|---|---|
| `ISettingsPlugin` | ? |
| `IOpenWithPlugin` / `OpenWithPluginRoleOpenOriginal` | ? |
| `IFileHandlingPlugin.GetTasks` | ? |
| `ElementsGroup` / `ItemsGroup` / `TextItem` / `ListItem` / `BoolItem` / `ButtonItem` / `LabelItem` / `FileItem` | ? |
| `ReportProgress` | ? |
| `PluginException` / `PluginOperationCancelled` | ? |
| `manifest.xml` | ? |

## 11. Reference front end

`srawfujilut panel` (HTML) implements FR-1…FR-10 on this exact contract and is the behavioural
reference: when in doubt, the native plugin does what the panel does. Its server adds only
transport (localhost HTTP, token, NDJSON streaming of the same events); see
`src/srawfujilut/panel.py`.
