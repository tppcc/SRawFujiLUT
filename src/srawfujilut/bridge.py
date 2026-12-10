"""Front-end bridge: one JSON contract between SRawFujiLUT and any user interface.

A front end (the Capture One plugin, a web page, a script) never needs to know which options
the pipeline has. It keeps a flat *settings state* - a ``{key: value}`` dictionary, exactly
what Capture One's plugin SDK hands to a plugin - and asks the bridge for everything else:

``layout(state)``                the controls to draw (groups of text / list / bool / button /
                                 label items), already resolved for the current state
``validate(state, action)``      per-key error messages (maps to SDK ``ValidationResult``)
``command(state, inputs)``       the equivalent ``srawfujilut`` command line
``process(state, inputs)``       run the pipeline (or ``--preview``) on raw files
``build_camera_profile(...)``    measure a grey-card raw -> ``--grey`` value + pop-up text
``live_view(state, input)``      quick 1:10 preview JPEG of one raw with the current settings
                                 (decode cached between calls; frames in /tmp)

The option tick boxes are generated from the CLI's own argparse definition
(:func:`srawfujilut.cli.build_parser`), and a request is executed by turning the state into
CLI arguments and parsing them with that same parser, then :func:`srawfujilut.cli._config`.
A new CLI flag therefore appears in every front end with no front-end change, and the
plugin can never apply an option differently from the command line.

State keys
----------
``lut_dir``            directory of .cube files (str)
``lut``                file name of the chosen LUT inside ``lut_dir`` (or an absolute path)
``camera_profile``     id from :func:`camera_profiles` (``"others"`` = enter grey by hand)
``grey``               text; with ``others``, empty -> no ``--grey`` flag at all
``opt.<dest>``         tick box of CLI option ``<dest>`` (bool)
``opt.<dest>.value``   its value (text) for options that take one

Process protocol (``srawfujilut bridge serve`` / ``srawfujilut bridge call OP``)
-------------------------------------------------------------------------------
Newline-delimited JSON on stdin/stdout. Request ``{"id": 1, "op": "layout", "params": {...}}``;
replies are zero or more ``{"id": 1, "event": "progress"|"log", ...}`` lines followed by exactly
one ``{"id": 1, "event": "result", "ok": true, "data": ...}`` or
``{"id": 1, "event": "result", "ok": false, "error": {"type", "message", "key"}}``.
Nothing else is ever written to stdout (child processes and stray prints go to stderr).
"""
from __future__ import annotations

import argparse
import atexit
import contextlib
import io
import json
import logging
import os
import queue
import re
import shlex
import shutil
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

PROTOCOL_VERSION = 1

# ------------------------------------------------------------------ state keys
K_LUT_DIR = "lut_dir"
K_LUT = "lut"
K_PROFILE = "camera_profile"
K_GREY = "grey"
OPT = "opt."
VALUE = ".value"
A_PROCESS = "process"
A_BUILD_PROFILE = "build_camera_profile"
OTHERS = "others"
ACTIONS = (A_PROCESS, A_BUILD_PROFILE)
RUN_OPS = ACTIONS  # long-running ops: progress events, cancellable

#: argparse destinations that have their own control (or are not user options)
_DEDICATED = {"inputs", "input", "cube", "grey"}
_HIDDEN = {"help", "version", "verbose", "cmd"}
#: subcommands whose options are offered, in display order
_COMMANDS = ("process", "measure")
_GROUP_TITLES = {("process", "options"): "Rendering & output",
                 ("measure", "options"): "Build Camera Profile (grey card)"}

Event = dict
EventSink = Optional[Callable[[Event], Optional[bool]]]  # returning True requests cancel


class BridgeError(Exception):
    """A user-facing problem; ``key`` names the state key to highlight, if any."""

    def __init__(self, message: str, key: Optional[str] = None):
        super().__init__(message)
        self.key = key


# ------------------------------------------------------------------ camera profiles
@dataclass(frozen=True)
class CameraProfile:
    id: str
    label: str
    grey: Optional[float]          # None = user enters it (Others)
    note: str = ""


#: Measured profiles go here, e.g.
#: ``CameraProfile("ilce7rm3_iso100", "Sony A7R III · ISO 100", 0.1123, "grey card, 2026-12")``.
#: The "Others" entry is always appended and lets the user type a grey value.
CAMERA_PROFILES: tuple = ()


def camera_profiles() -> list:
    out = [asdict(p) for p in CAMERA_PROFILES]
    out.append(asdict(CameraProfile(OTHERS, "Others", None, "type the --grey value; "
                                    "leave empty to omit --grey (ISO 12232 default)")))
    return out


def resolve_grey(state: dict) -> Optional[float]:
    """Grey value for the state, or None meaning "no --grey flag"."""
    pid = str(state.get(K_PROFILE) or OTHERS)
    if pid != OTHERS:
        for p in CAMERA_PROFILES:
            if p.id == pid:
                return p.grey
        raise BridgeError(f"unknown camera profile '{pid}'", K_PROFILE)
    text = _text(state.get(K_GREY))
    if not text:
        return None
    try:
        g = float(text)
    except ValueError:
        raise BridgeError(f"--grey must be a number, got '{text}'", K_GREY) from None
    if not 0.0 < g <= 1.0:
        raise BridgeError(f"--grey must be in (0, 1] (F-Gamut linear, 1.0 = clip), got {g:g}",
                          K_GREY)
    return g


# ------------------------------------------------------------------ CLI options -> schema
@dataclass
class OptionSpec:
    id: str                         # argparse dest, e.g. "scene_dng"
    flag: str                       # "--scene-dng"
    kind: str                       # "flag" | "value" | "optional_value"
    value_type: str                 # "none" | "float" | "int" | "str" | "path" | "dir"
    help: str
    group: str
    commands: list = field(default_factory=list)  # subcommands accepting it
    default: object = None
    const: object = None            # value used for an optional_value ticked without value
    metavar: Optional[str] = None

    @property
    def key(self) -> str:
        return OPT + self.id

    @property
    def value_key(self) -> str:
        return OPT + self.id + VALUE

    @property
    def takes_value(self) -> bool:
        return self.kind != "flag"

    def placeholder(self) -> str:
        if self.kind == "optional_value":
            return f"empty = {self.const}"
        return "" if self.default is None else str(self.default)


def _subparsers(parser: argparse.ArgumentParser) -> dict:
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            return dict(a.choices)
    return {}


def _value_type(a: argparse.Action) -> str:
    if a.type is float:
        return "float"
    if a.type is int:
        return "int"
    mv = (a.metavar or "").upper()
    if mv == "DIR" or a.dest.endswith("_dir"):
        return "dir"
    if mv in ("PATH", "FILE"):
        return "path"
    return "str"


def _help(a: argparse.Action) -> str:
    return (a.help or "").replace("%%", "%")


def option_specs() -> list:
    """Every user option of the ``process`` and ``measure`` subcommands, from argparse."""
    from .cli import build_parser

    subs = _subparsers(build_parser())
    specs: dict = {}
    for cmd in _COMMANDS:
        for grp in subs[cmd]._action_groups:
            for a in grp._group_actions:
                if not a.option_strings or a.dest in _DEDICATED | _HIDDEN:
                    continue
                if a.dest in specs:
                    specs[a.dest].commands.append(cmd)
                    continue
                flag = max(a.option_strings, key=len)
                if isinstance(a, (argparse._StoreTrueAction, argparse._StoreConstAction)):
                    kind, vtype = "flag", "none"
                elif a.nargs == "?":
                    kind, vtype = "optional_value", _value_type(a)
                elif a.nargs is None:
                    kind, vtype = "value", _value_type(a)
                else:  # nargs="+"/"*" options would need a list control; none exist today
                    raise NotImplementedError(f"bridge: unsupported nargs for {flag}")
                specs[a.dest] = OptionSpec(
                    a.dest, flag, kind, vtype, _help(a),
                    _GROUP_TITLES.get((cmd, grp.title), grp.title[:1].upper() + grp.title[1:]),
                    [cmd],
                    None if kind == "flag" else a.default,
                    a.const if kind == "optional_value" else None, a.metavar)
    return list(specs.values())


def schema() -> dict:
    return dict(protocol=PROTOCOL_VERSION, options=[asdict(s) for s in option_specs()],
                camera_profiles=camera_profiles(), actions=list(ACTIONS),
                keys=dict(lut_dir=K_LUT_DIR, lut=K_LUT, camera_profile=K_PROFILE, grey=K_GREY,
                          option_prefix=OPT, value_suffix=VALUE))


# ------------------------------------------------------------------ LUT directory
def _lut_header(path: Path) -> dict:
    """Title, size and Fujifilm Gamma/Gamut comments without reading the table."""
    info = dict(title="", size=None, gamma="", gamut="")
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh):
            s = line.strip()
            if not s:
                continue
            if s.startswith("#"):
                k, _, v = s[1:].partition(":")
                k = k.strip().lower()
                if k in ("title", "gamma", "gamut") and not info[k]:
                    info[k] = v.strip()
                continue
            key, *rest = s.split()
            K = key.upper()
            if K == "TITLE":
                info["title"] = s[5:].strip().strip('"')
            elif K == "LUT_3D_SIZE" and rest:
                info["size"] = int(rest[0])
            elif K == "LUT_1D_SIZE":
                info["size"] = None
                info["error"] = "1D LUT (not supported)"
                break
            elif key[0].isdigit() or key[0] in "-+.":
                break  # first table row: header is over
            if n > 500:
                break
    return info


def _lut_input(text: str) -> str:
    """'F-Log2 to ETERNA' -> 'F-Log2'; 'F-Gamut to ITU-R BT.709' -> 'F-Gamut'."""
    return text.split(" to ", 1)[0].strip() if " to " in text else ""


def lut_info(path) -> dict:
    p = Path(path)
    out = dict(id=p.name, name=p.name, path=str(p.resolve()), title=p.stem, size=None,
               compatible=None, note="")
    try:
        h = _lut_header(p)
    except OSError as e:
        out.update(compatible=False, note=f"unreadable: {e}")
        return out
    out.update(title=h["title"] or p.stem, size=h["size"])
    if "error" in h:
        out.update(compatible=False, note=h["error"])
        return out
    gamma_in, gamut_in = _lut_input(h["gamma"]), _lut_input(h["gamut"])
    if gamma_in or gamut_in:
        ok = gamma_in in ("", "F-Log2") and gamut_in in ("", "F-Gamut")
        out["compatible"] = ok
        out["note"] = (f"input {gamma_in or '?'} / {gamut_in or '?'}" +
                       ("" if ok else " - this pipeline feeds F-Log2 / F-Gamut"))
    else:
        out["note"] = "no Fujifilm header: input encoding not stated, assumed F-Log2 / F-Gamut"
    return out


def list_luts(directory) -> list:
    """``.cube`` files directly inside ``directory`` (no recursion), sorted by name."""
    if not _text(directory):
        raise BridgeError("set the LUT directory", K_LUT_DIR)
    d = Path(_text(directory)).expanduser()
    if not d.is_dir():
        raise BridgeError(f"not a directory: {d}", K_LUT_DIR)
    files = sorted((p for p in d.iterdir()
                    if p.suffix.lower() == ".cube" and not p.name.startswith(".") and p.is_file()),
                   key=lambda p: p.name.lower())
    return [lut_info(p) for p in files]


def resolve_lut(state: dict) -> Path:
    name = _text(state.get(K_LUT))
    if not name:
        raise BridgeError("choose a LUT", K_LUT)
    p = Path(name).expanduser()
    if not p.is_absolute():
        if not _text(state.get(K_LUT_DIR)):
            raise BridgeError("set the LUT directory", K_LUT_DIR)
        p = Path(_text(state[K_LUT_DIR])).expanduser() / p
    if p.suffix.lower() != ".cube":
        raise BridgeError(f"not a .cube file: {p.name}", K_LUT)
    if not p.is_file():
        raise BridgeError(f"LUT not found: {p}", K_LUT)
    return p


# ------------------------------------------------------------------ state -> CLI arguments
def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):  # SDK FileItem values are arrays of paths
        v = v[0] if v else ""
    return str(v).strip()


def _ticked(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def option_args(state: dict, command: str = "process") -> tuple:
    """CLI arguments for the ticked options that ``command`` accepts, plus the flags of
    ticked options it does not accept (reported to the user, not an error)."""
    args, ignored = [], []
    for spec in option_specs():
        if not _ticked(state.get(spec.key)):
            continue
        if command not in spec.commands:
            ignored.append(spec.flag)
            continue
        value = _text(state.get(spec.value_key))
        if spec.kind == "flag":
            args.append(spec.flag)
        elif spec.kind == "optional_value":
            args.append(f"{spec.flag}={value}" if value else spec.flag)
        elif not value:
            raise BridgeError(f"{spec.flag} is ticked but has no value", spec.value_key)
        else:
            args.append(f"{spec.flag}={value}")  # '=' keeps values like '-1' unambiguous
    return args, ignored


def build_argv(state: dict, inputs: Iterable = (), command: str = "process") -> tuple:
    """Full CLI arguments (without the program name) for ``state`` and ``inputs``.

    ``--grey`` is added only when :func:`resolve_grey` gives a value, so an empty grey box
    with camera profile *Others* means the flag is absent, exactly as on the command line.
    """
    if command not in _COMMANDS:
        raise BridgeError(f"unknown command '{command}'")
    state = state or {}
    argv = [command, *(str(Path(str(i)).expanduser()) for i in inputs)]
    if command == "process":
        argv.append(f"--cube={resolve_lut(state)}")
        grey = resolve_grey(state)
        if grey is not None:
            argv.append(f"--grey={grey!r}")
    args, ignored = option_args(state, command)
    return argv + args, ignored


def _parse(argv: list) -> argparse.Namespace:
    """Parse with the real CLI parser, turning argparse errors into BridgeError."""
    from .cli import build_parser

    parser = build_parser()

    def fail(message):
        m = re.match(r"argument ([^:]+):", message)
        names = set(m.group(1).split("/")) if m else set()
        spec = next((s for s in option_specs() if s.flag in names), None)
        raise BridgeError(f"invalid option: {message}",
                          None if spec is None else (spec.value_key if spec.takes_value
                                                     else spec.key))

    for p in (parser, *_subparsers(parser).values()):
        p.error = fail
    with contextlib.redirect_stderr(io.StringIO()):
        return parser.parse_args(argv)


def command_line(state: dict, inputs: Iterable = (), command: str = "process") -> str:
    argv, _ = build_argv(state, inputs, command)
    return shlex.join(["srawfujilut", *argv])


def _roi(text: str) -> tuple:
    try:
        roi = tuple(float(v) for v in text.split(","))
    except ValueError:
        roi = ()
    if len(roi) != 4 or not (0 <= roi[0] < roi[2] <= 1 and 0 <= roi[1] < roi[3] <= 1):
        raise BridgeError(f"--roi must be x0,y0,x1,y1 fractions with x0<x1, y0<y1, got '{text}'",
                          OPT + "roi" + VALUE)
    return roi


# ------------------------------------------------------------------ validation
def validate(state: dict, action: str = A_PROCESS, inputs: Iterable = ()) -> list:
    """All problems as ``[{"key", "message"}]``; empty list = OK. Never raises for user input."""
    state = state or {}
    errors = []

    def add(e: BridgeError):
        errors.append(dict(key=e.key, message=str(e)))

    command = "measure" if action == A_BUILD_PROFILE else "process"
    if command == "process":
        try:
            info = lut_info(resolve_lut(state))
            if info["compatible"] is False:
                errors.append(dict(key=K_LUT, message=f"{info['name']}: {info['note']}"))
        except BridgeError as e:
            add(e)
        try:
            resolve_grey(state)
        except BridgeError as e:
            add(e)
    inputs = [str(i) for i in inputs]
    try:  # option values: types and choices checked by the real CLI parser
        args, _ = option_args(state, command)
        ns = _parse([command, "placeholder", *args])
        if command == "measure":
            _roi(ns.roi)
    except BridgeError as e:
        add(e)
    if action == A_BUILD_PROFILE and len(inputs) == 0:
        errors.append(dict(key=None, message="select the grey-card raw file"))
    for i in inputs:
        if not Path(i).expanduser().is_file():
            errors.append(dict(key=None, message=f"file not found: {i}"))
    return errors


# ------------------------------------------------------------------ layout (what to draw)
def _item(id, kind, title, **kw) -> dict:
    d = dict(id=id, kind=kind, title=title)
    d.update({k: v for k, v in kw.items() if v is not None})
    return d


def layout(state: dict) -> dict:
    """Controls for the current state, in SDK-neutral form.

    ``kind``: text | list | bool | button | label. ``refresh``: a change of this item changes
    the layout (ask again). ``inline_with``: draw next to that item if the toolkit can.
    """
    state = state or {}
    groups = []

    # 1-2: LUT directory + dropdown of its .cube files
    lut_items = [_item(K_LUT_DIR, "text", "LUT directory", value=_text(state.get(K_LUT_DIR)),
                       placeholder="/path/to/folder with .cube files", refresh=True,
                       hint="Folder containing the .cube LUTs (not searched recursively).")]
    try:
        luts = list_luts(state.get(K_LUT_DIR))
        options = [dict(id=x["id"], title=x["name"] + ("" if x["compatible"] is not False
                                                       else "  (incompatible input)"))
                   for x in luts]
        chosen = _text(state.get(K_LUT))
        if options and chosen not in {o["id"] for o in options}:
            chosen = options[0]["id"]
        note = next((x["note"] for x in luts if x["id"] == chosen), "")
        lut_items.append(_item(K_LUT, "list", "LUT", options=options, value=chosen or None,
                               hint=note or None))
        if not options:
            lut_items.append(_item("lut_message", "label", "", value="No .cube files in this folder."))
    except BridgeError as e:
        lut_items.append(_item(K_LUT, "list", "LUT", options=[], value=None))
        lut_items.append(_item("lut_message", "label", "", value=str(e)))
    groups.append(dict(id="lut", title="LUT", items=lut_items))

    # 3: camera profile (+ grey input for Others)
    profiles = camera_profiles()
    pid = _text(state.get(K_PROFILE)) or OTHERS
    if pid not in {p["id"] for p in profiles}:
        pid = OTHERS
    cam = [_item(K_PROFILE, "list", "Camera profile", refresh=True, value=pid,
                 options=[dict(id=p["id"], title=p["label"]) for p in profiles])]
    if pid == OTHERS:
        cam.append(_item(K_GREY, "text", "--grey", value=_text(state.get(K_GREY)),
                         placeholder="empty = no --grey flag",
                         hint="F-Gamut linear value of a metered 18 % grey card (use Build "
                              "Camera Profile). Empty: --grey is not passed and the ISO 12232 "
                              "default 10/78 = 0.128 applies."))
    groups.append(dict(id="camera", title="Camera profile", items=cam))

    # 4: one tick box per CLI option, with a value box next to it when it takes a value
    by_group: dict = {}
    for s in option_specs():
        items = by_group.setdefault(s.group, [])
        items.append(_item(s.key, "bool", s.flag, value=_ticked(state.get(s.key)), hint=s.help))
        if s.takes_value:
            v = state.get(s.value_key)
            items.append(_item(s.value_key, "text", f"{s.flag} value", inline_with=s.key,
                               value=_text(v) if v is not None else (
                                   "" if s.kind == "optional_value" or s.default is None
                                   else str(s.default)),
                               placeholder=s.placeholder() or None, value_type=s.value_type))
    for title, items in by_group.items():
        groups.append(dict(id="options:" + title, title=title, items=items))

    # 5: actions
    groups.append(dict(id="actions", title="", items=[
        _item(A_PROCESS, "button", "Process", hint="Run the pipeline on the selected raw files."),
        _item(A_BUILD_PROFILE, "button", "Build Camera Profile", inline_with=A_PROCESS,
              hint="Measure the grey card in the selected raw (ROI from --roi) and show the "
                   "--grey value.")]))
    return dict(protocol=PROTOCOL_VERSION, groups=groups)


def default_state() -> dict:
    """Initial state with every value box prefilled from the CLI defaults."""
    state = {K_LUT_DIR: "", K_LUT: "", K_PROFILE: OTHERS, K_GREY: ""}
    for s in option_specs():
        state[s.key] = False
        if s.takes_value:
            state[s.value_key] = ("" if s.kind == "optional_value" or s.default is None
                                  else str(s.default))
    return state


# ------------------------------------------------------------------ running
class _EventLog(logging.Handler):
    """Forwards the run's own log records only: a live-view render in another thread
    (HTML panel) must not show up in a Process run's log."""

    def __init__(self, emit):
        super().__init__(logging.INFO)
        self._emit = emit
        self._thread = threading.get_ident()

    def emit(self, record):
        if record.thread != self._thread:
            return
        try:
            self._emit(dict(event="log", level=record.levelname.lower(),
                            message=record.getMessage()))
        except Exception:  # never let logging break a run
            pass


@contextlib.contextmanager
def _forward_logs(emit):
    logger = logging.getLogger("srawfujilut")
    handler, old_level, old_prop = _EventLog(emit), logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logger.propagate = old_prop


def _sink(on_event: EventSink):
    def emit(ev: Event) -> bool:
        return bool(on_event(ev)) if on_event else False
    return emit


def process(state: dict, inputs: Iterable, on_event: EventSink = None) -> dict:
    """Run the pipeline (or ``--preview`` when ticked) on each input; one failure does not
    stop the batch. ``on_event`` gets progress/log events and may return True to cancel."""
    from .cli import _config
    from .pipeline import process as run_one
    from .preview import preview

    inputs = [str(i) for i in inputs]
    if not inputs:
        raise BridgeError("no raw files selected")
    argv, ignored = build_argv(state, inputs, "process")
    ns = _parse(argv)
    cfg = _config(ns)
    emit = _sink(on_event)
    command = shlex.join(["srawfujilut", *argv])
    results, cancelled = [], False
    with _forward_logs(emit):
        for i, path in enumerate(ns.inputs):
            if emit(dict(event="progress", done=i, total=len(ns.inputs), file=path,
                         message=f"Processing {Path(path).name} ({i + 1}/{len(ns.inputs)})")):
                cancelled = True
                break
            t0 = time.perf_counter()
            r = dict(input=path, ok=True)
            try:
                if ns.preview is not None:
                    pv = preview(path, cfg, ns.preview, ns.preview_quality,
                                 ns.keep_preview_artifacts)
                    r.update(outputs=dict(preview=str(pv.jpeg)), matrix_source=pv.matrix_source,
                             size=list(pv.size),
                             artifacts_dir=str(pv.artifacts_dir) if pv.artifacts_dir else None)
                else:
                    res = run_one(path, cfg)
                    r.update(outputs={k: str(v) for k, v in res.outputs.items()},
                             matrix_source=res.matrix_source, k=res.k, cct=res.cct,
                             white_xy=None if res.white_xy is None else list(res.white_xy),
                             matrix=res.matrix.tolist())
            except Exception as e:  # batch mode: report and continue, like the CLI
                logging.getLogger("srawfujilut").error("FAILED %s: %s", path, e)
                r.update(ok=False, error=f"{type(e).__name__}: {e}")
            r["seconds"] = round(time.perf_counter() - t0, 3)
            results.append(r)
        if not cancelled:
            emit(dict(event="progress", done=len(ns.inputs), total=len(ns.inputs), file=None,
                      message="Done"))
    failed = sum(not r["ok"] for r in results)
    msg = (f"{len(results) - failed} of {len(ns.inputs)} file(s) processed"
           + (f", {failed} failed" if failed else "") + (" (cancelled)" if cancelled else ""))
    return dict(command=command, results=results, ok=failed == 0 and not cancelled,
                failed=failed, cancelled=cancelled, ignored_options=ignored, message=msg)


def build_camera_profile(state: dict, inputs: Iterable, on_event: EventSink = None) -> dict:
    """Measure the grey card (``--roi``, colour options from the state) in each input.

    Returns per-file measurements and ``message``: the text for the pop-up, identical in
    every front end. ``state_update`` holds the keys to set to use the (first) value.
    """
    from .cli import _config
    from .pipeline import measure_grey

    inputs = [str(i) for i in inputs]
    if not inputs:
        raise BridgeError("select the grey-card raw file")
    emit = _sink(on_event)
    measurements, ignored, commands = [], [], []
    with _forward_logs(emit):
        for i, path in enumerate(inputs):
            if emit(dict(event="progress", done=i, total=len(inputs), file=path,
                         message=f"Measuring {Path(path).name}")):
                break
            argv, ignored = build_argv(state, [path], "measure")
            ns = _parse(argv)
            roi = _roi(ns.roi)
            commands.append(shlex.join(["srawfujilut", *argv]))
            try:
                m = measure_grey(ns.input, roi, _config(ns))
            except Exception as e:
                measurements.append(dict(input=path, ok=False, error=f"{type(e).__name__}: {e}"))
                continue
            warn = (f"{100 * m['clipped_fraction']:.1f} % of ROI pixels clipped - remeasure at "
                    f"lower exposure" if m["clipped_fraction"] > 0.001 else "")
            measurements.append(dict(
                input=path, ok=True, grey=round(float(m["Y"]), 5), rgb=[float(v) for v in m["rgb"]],
                ev_below_clip=float(m["ev_below_clip"]), clipped_fraction=m["clipped_fraction"],
                colour=m["colour"], roi=list(roi), warning=warn,
                grey_flag=f"--grey {m['Y']:.5f}"))
    lines = []
    for m in measurements:
        lines.append(Path(m["input"]).name)
        if not m["ok"]:
            lines.append(f"  measurement failed: {m['error']}")
            continue
        lines += [f"  measured grey  {m['grey']:.5f}   ({m['ev_below_clip']:.2f} EV below clip)",
                  f"  colour         {m['colour']}",
                  f"  -> use         {m['grey_flag']}"]
        if m["warning"]:
            lines.append(f"  WARNING        {m['warning']}")
    first = next((m for m in measurements if m["ok"]), None)
    return dict(measurements=measurements, ok=first is not None, ignored_options=ignored,
                commands=commands, message="\n".join(lines),
                grey=first["grey"] if first else None,
                state_update={K_PROFILE: OTHERS, K_GREY: f"{first['grey']:.5f}"} if first else {})


# ------------------------------------------------------------------ live view
_live = None
_live_lock = threading.Lock()


def live_session():
    """The process-wide :class:`srawfujilut.preview.LiveView` (created on first use in /tmp,
    removed at exit or by :func:`close_live`)."""
    global _live
    from .preview import LiveView

    with _live_lock:
        if _live is None or not _live.dir.is_dir():
            _live = LiveView()
            atexit.register(_live.close)
        return _live


def close_live() -> None:
    global _live
    with _live_lock:
        if _live is not None:
            _live.close()
            _live = None


def live_frame(name: str) -> Optional[Path]:
    """Path of a current live frame by bare file name (for serving it), else None."""
    with _live_lock:
        lv = _live
    return lv.frame_path(name) if lv is not None else None


def live_view(state: dict, input, factor=None) -> dict:
    """Quick preview (default 1:10) of one raw with the current settings, as a JPEG in the
    live-view directory. Only colour options trigger a new decode; LUT / grey / EV / gamma
    changes re-render from the cached image. Output options (--out-dir, --flog2, ...) are
    irrelevant here and ignored."""
    from .cli import _config
    from .preview import LIVE_FACTOR

    path = _text(input)
    if not path:
        raise BridgeError("add a raw file to see the live view")
    if not Path(path).expanduser().is_file():
        raise BridgeError(f"file not found: {path}")
    try:
        factor = float(factor) if factor not in (None, "") else LIVE_FACTOR
    except (TypeError, ValueError):
        raise BridgeError(f"live view factor must be a number, got {factor!r}") from None
    if factor < 1:
        raise BridgeError("live view factor must be >= 1 (1:N)")
    argv, _ = build_argv(state, [path], "process")
    ns = _parse(argv)
    cfg = _config(ns)
    lv = live_session()
    frame = lv.render(ns.inputs[0], cfg, factor)
    return dict(input=ns.inputs[0], jpeg=str(frame.jpeg), name=frame.jpeg.name, dir=str(lv.dir),
                size=list(frame.size), factor=frame.factor, seconds=round(frame.seconds, 3),
                decode_cached=frame.decode_cached, matrix_source=frame.matrix_source,
                lut=Path(cfg.cube).name if cfg.cube else None, grey=cfg.grey, ev=cfg.ev)


def hello() -> dict:
    from . import __version__, adobe_dng

    try:
        converter = str(adobe_dng.resolve_converter("auto"))
    except Exception:
        converter = None
    return dict(protocol=PROTOCOL_VERSION, version=__version__, python=sys.executable,
                exiftool=shutil.which("exiftool"), adobe_dng_converter=converter)


# ------------------------------------------------------------------ dispatch + protocol
def _p(params, name, default=None):
    return params.get(name, default) if isinstance(params, dict) else default


OPS = {
    "hello": lambda p, e: hello(),
    "schema": lambda p, e: schema(),
    "default_state": lambda p, e: default_state(),
    "camera_profiles": lambda p, e: camera_profiles(),
    "list_luts": lambda p, e: list_luts(_p(p, "directory")),
    "layout": lambda p, e: layout(_p(p, "state", {})),
    "validate": lambda p, e: validate(_p(p, "state", {}), _p(p, "action", A_PROCESS),
                                      _p(p, "inputs", [])),
    "command": lambda p, e: command_line(_p(p, "state", {}), _p(p, "inputs", []),
                                         "measure" if _p(p, "action") == A_BUILD_PROFILE
                                         else "process"),
    "process": lambda p, e: process(_p(p, "state", {}), _p(p, "inputs", []), e),
    "build_camera_profile": lambda p, e: build_camera_profile(_p(p, "state", {}),
                                                              _p(p, "inputs", []), e),
    "live_view": lambda p, e: live_view(_p(p, "state", {}), _p(p, "input"), _p(p, "factor")),
}


def _json_default(o):
    if isinstance(o, Path):
        return str(o)
    if hasattr(o, "tolist"):
        return o.tolist()
    return str(o)


def handle(request: dict, write: Callable[[dict], None],
           should_cancel: Optional[Callable[[], bool]] = None) -> dict:
    """Run one request, writing its events and its final result through ``write``.

    ``should_cancel`` is polled at every event; True stops a batch before the next file.
    """
    rid = request.get("id") if isinstance(request, dict) else None

    def emit(ev):
        write({"id": rid, **ev})
        return bool(should_cancel and should_cancel())

    try:
        op = request.get("op")
        if op not in OPS:
            raise BridgeError(f"unknown op '{op}' (known: {', '.join(OPS)})")
        result = {"id": rid, "event": "result", "ok": True,
                  "data": OPS[op](request.get("params") or {}, emit)}
    except BridgeError as e:
        result = {"id": rid, "event": "result", "ok": False,
                  "error": dict(type="BridgeError", message=str(e), key=e.key)}
    except Exception as e:  # unexpected: report, keep serving
        logging.getLogger(__name__).exception("bridge op failed")
        result = {"id": rid, "event": "result", "ok": False,
                  "error": dict(type=type(e).__name__, message=str(e), key=None)}
    write(result)
    return result


def _writer(stream):
    def write(obj):
        stream.write(json.dumps(obj, default=_json_default, allow_nan=False) + "\n")
        stream.flush()
    return write


def serve(stdin=None, stdout=None) -> int:
    """Answer newline-delimited JSON requests until EOF or ``{"op": "quit"}``.

    Requests run one at a time, in order. ``{"op": "cancel"}`` is the exception: it is read
    and acknowledged at once, even while a ``process`` / ``build_camera_profile`` request is
    running, and makes that run stop before its next file (the run's own result then has
    ``"cancelled": true``). A cancel sent before a run starts does not carry over to it.
    """
    lock = threading.Lock()
    raw_write = _writer(stdout)

    def write(obj):
        with lock:
            raw_write(obj)

    pending: "queue.Queue" = queue.Queue()
    cancel = threading.Event()

    def reader():
        for line in stdin:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as e:
                pending.put({"id": None, "event": "result", "ok": False,
                             "error": dict(type="JSONDecodeError", message=str(e), key=None)})
                continue
            op = req.get("op") if isinstance(req, dict) else None
            if op == "cancel":
                cancel.set()
                write({"id": req.get("id"), "event": "result", "ok": True,
                       "data": dict(cancel_requested=True)})
                continue
            if op in RUN_OPS:
                cancel.clear()  # in stream order: an earlier cancel does not hit this run
            pending.put(("request", req))
            if op == "quit":
                return
        pending.put(None)

    threading.Thread(target=reader, name="bridge-stdin", daemon=True).start()
    while True:
        item = pending.get()
        if item is None:
            return 0
        if isinstance(item, dict):  # a protocol error, reported in order
            write(item)
            continue
        req = item[1]
        if isinstance(req, dict) and req.get("op") == "quit":
            write({"id": req.get("id"), "event": "result", "ok": True, "data": None})
            return 0
        handle(req, write, cancel.is_set)


@contextlib.contextmanager
def _protocol_stdout():
    """Reserve the real stdout for protocol lines; everything else (prints, child processes
    inheriting fd 1) goes to stderr so it can never corrupt the JSON stream."""
    sys.stdout.flush()
    fd = os.dup(1)
    os.dup2(2, 1)
    real = os.fdopen(fd, "w", encoding="utf-8", buffering=1)
    saved, sys.stdout = sys.stdout, sys.stderr
    try:
        yield real
    finally:
        real.flush()
        sys.stdout = saved
        os.dup2(fd, 1)
        real.close()


def add_parser(sub) -> None:
    b = sub.add_parser("bridge", help="JSON bridge for front ends (Capture One plugin, UIs)",
                       description="Newline-delimited JSON protocol, see srawfujilut.bridge.")
    bs = b.add_subparsers(dest="mode", required=True)
    bs.add_parser("serve", help="answer JSON requests on stdin until EOF")
    c = bs.add_parser("call", help="run one op; params as JSON argument or on stdin")
    c.add_argument("op", choices=sorted(OPS))
    c.add_argument("params", nargs="?", help="JSON object (default: read stdin, may be empty)")


def main_bridge(a) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(message)s")
    with _protocol_stdout() as out:
        if a.mode == "serve":
            return serve(sys.stdin, out)
        raw = a.params if a.params is not None else sys.stdin.read()
        try:
            params = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as e:
            params = None
            _writer(out)({"id": None, "event": "result", "ok": False,
                          "error": dict(type="JSONDecodeError", message=str(e), key=None)})
        if params is None:
            return 2
        return 0 if handle({"id": None, "op": a.op, "params": params}, _writer(out))["ok"] else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(prog="python -m srawfujilut.bridge")
    add_parser(p.add_subparsers(dest="cmd", required=True))
    sys.exit(main_bridge(p.parse_args(["bridge", *sys.argv[1:]])))
