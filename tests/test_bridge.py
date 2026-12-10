"""Front-end bridge: schema mirrors the CLI, state -> CLI equivalence, LUT listing,
grey handling, layout, end-to-end process / Build Camera Profile, JSON protocol."""
import io
import json
import shlex
import shutil
import subprocess
import sys

import numpy as np
import pytest
import tifffile

from srawfujilut import bridge as b
from srawfujilut.cli import _config, build_parser
from srawfujilut.pipeline import ISO12232_GREY, PipelineConfig, process as pipeline_process

GREY = 10 / 78
ROI = "0.45,0.4,0.55,0.6"  # the grey patch of fgamut_scene


@pytest.fixture
def lut_dir(tmp_path, fuji_style_cube):
    d = tmp_path / "luts"
    d.mkdir()
    shutil.copy(fuji_style_cube, d / "FLog2_to_TEST.cube")
    shutil.copy(fuji_style_cube, d / "B_upper.CUBE")
    (d / "FLog2C_to_X.cube").write_text(
        "#title:FLog2C_to_X\n#Gamma:F-Log2C to X\n#Gamut:F-GamutC to ITU-R BT.709\n"
        "LUT_3D_SIZE 2\n" + "0 0 0\n" * 8)
    (d / "plain.cube").write_text("LUT_3D_SIZE 2\n" + "0 0 0\n" * 8)
    (d / "._FLog2_to_TEST.cube").write_bytes(b"\0\x05\x16\x07AppleDouble")  # macOS metadata
    (d / "notes.txt").write_text("x")
    (d / "sub").mkdir()
    shutil.copy(fuji_style_cube, d / "sub" / "nested.cube")
    return d


def _state(lut_dir, **kw):
    s = b.default_state()
    s.update({b.K_LUT_DIR: str(lut_dir), b.K_LUT: "FLog2_to_TEST.cube"})
    s.update(kw)
    return s


# ------------------------------------------------------------------ schema
def test_schema_mirrors_every_cli_option():
    subs = b._subparsers(build_parser())
    expected = {a.dest for cmd in ("process", "measure") for a in subs[cmd]._actions
                if a.option_strings} - {"help", "cube", "grey"}
    specs = {s.id: s for s in b.option_specs()}
    assert set(specs) == expected
    assert specs["flog2"].kind == "flag" and specs["ev"].kind == "value"
    assert specs["ev"].value_type == "float" and specs["ev"].default == 0.0
    assert specs["adobe_dng"].kind == "optional_value" and specs["adobe_dng"].const == "auto"
    assert specs["preview"].const == 5.0 and specs["preview_quality"].value_type == "int"
    assert specs["adobe_dng"].commands == ["process", "measure"]
    assert specs["roi"].commands == ["measure"]
    json.dumps(b.schema())  # serialisable


def test_default_state_prefills_values_and_ticks_nothing():
    s = b.default_state()
    assert s[b.K_PROFILE] == b.OTHERS and s[b.K_GREY] == ""
    assert s["opt.gamma.value"] == "2.4" and s["opt.roi.value"] == "0.4,0.4,0.6,0.6"
    assert s["opt.adobe_dng.value"] == ""  # empty = const ("auto")
    assert not any(v for k, v in s.items() if k.startswith(b.OPT) and not k.endswith(b.VALUE))


# ------------------------------------------------------------------ LUT directory
def test_list_luts_only_cube_files_sorted_not_recursive(lut_dir):
    luts = b.list_luts(lut_dir)
    assert [x["name"] for x in luts] == ["B_upper.CUBE", "FLog2_to_TEST.cube", "FLog2C_to_X.cube",
                                         "plain.cube"]
    by = {x["name"]: x for x in luts}
    assert by["FLog2_to_TEST.cube"]["size"] == 65 and by["FLog2_to_TEST.cube"]["compatible"]
    assert by["FLog2_to_TEST.cube"]["title"] == "FLog2_to_TEST"
    assert by["FLog2C_to_X.cube"]["compatible"] is False and "F-Log2C" in by["FLog2C_to_X.cube"]["note"]
    assert by["plain.cube"]["compatible"] is None


def test_list_luts_errors_name_the_key(tmp_path):
    for bad in ("", None, tmp_path / "missing"):
        with pytest.raises(b.BridgeError) as e:
            b.list_luts(bad)
        assert e.value.key == b.K_LUT_DIR


def test_lut_resolution(lut_dir, fuji_style_cube):
    assert b.resolve_lut(_state(lut_dir)) == lut_dir / "FLog2_to_TEST.cube"
    assert b.resolve_lut({b.K_LUT: str(fuji_style_cube)}) == fuji_style_cube  # absolute wins
    for bad in ("", "nope.cube", "notes.txt"):
        with pytest.raises(b.BridgeError) as e:
            b.resolve_lut(_state(lut_dir, lut=bad))
        assert e.value.key == b.K_LUT


# ------------------------------------------------------------------ grey / camera profile
def test_empty_grey_means_no_grey_flag(lut_dir):
    argv, _ = b.build_argv(_state(lut_dir), ["x.ARW"])
    assert not any(a.startswith("--grey") for a in argv)
    assert b._parse(argv).grey == ISO12232_GREY  # the CLI default applies


@pytest.mark.parametrize("text,ok", [("0.11", True), (" 0.1234 ", True), ("abc", False),
                                     ("0", False), ("1.5", False)])
def test_grey_text(lut_dir, text, ok):
    st = _state(lut_dir, grey=text)
    if ok:
        argv, _ = b.build_argv(st, ["x.ARW"])
        assert b._parse(argv).grey == float(text)
    else:
        with pytest.raises(b.BridgeError) as e:
            b.build_argv(st, ["x.ARW"])
        assert e.value.key == b.K_GREY


def test_registered_camera_profile_supplies_grey(lut_dir, monkeypatch):
    monkeypatch.setattr(b, "CAMERA_PROFILES", (b.CameraProfile("a7r3", "A7R III", 0.111),))
    assert [p["id"] for p in b.camera_profiles()] == ["a7r3", b.OTHERS]
    argv, _ = b.build_argv(_state(lut_dir, camera_profile="a7r3", grey="0.9"), ["x.ARW"])
    assert b._parse(argv).grey == 0.111  # the grey box is ignored for a named profile
    with pytest.raises(b.BridgeError):
        b.build_argv(_state(lut_dir, camera_profile="gone"), ["x.ARW"])


# ------------------------------------------------------------------ state -> CLI
def test_state_gives_same_config_as_command_line(lut_dir, tmp_path):
    st = _state(lut_dir, grey="0.11", **{
        "opt.ev": True, "opt.ev.value": "-1.5",          # negative value
        "opt.flog2": True, "opt.scene_dng": True,
        "opt.adobe_dng": True, "opt.adobe_dng.value": "",  # tick without value -> "auto"
        "opt.out_dir": True, "opt.out_dir.value": str(tmp_path / "o u t"),  # space in path
        "opt.gamma": False, "opt.gamma.value": "9",       # unticked: value ignored
        "opt.roi": True, "opt.roi.value": ROI})           # measure-only
    argv, ignored = b.build_argv(st, ["/raw/a b.ARW", "/raw/c.ARW"])
    assert ignored == ["--roi"]
    ns = b._parse(argv)
    assert ns.inputs == ["/raw/a b.ARW", "/raw/c.ARW"] and ns.ev == -1.5 and ns.flog2
    assert ns.adobe_dng == "auto" and ns.gamma == 2.4 and ns.out_dir == str(tmp_path / "o u t")
    # the printed command reproduces exactly the same PipelineConfig
    cmd = b.command_line(st, ["/raw/a b.ARW", "/raw/c.ARW"])
    via_cli = _config(build_parser().parse_args(shlex.split(cmd)[1:]))
    assert via_cli == _config(ns)
    assert isinstance(via_cli, PipelineConfig) and via_cli.grey == 0.11


def test_optional_value_with_value_and_ticked_value_option_without_value(lut_dir):
    st = _state(lut_dir, **{"opt.adobe_dng": True, "opt.adobe_dng.value": "/A/Conv.app",
                            "opt.preview": True, "opt.preview.value": "8"})
    ns = b._parse(b.build_argv(st, ["x.ARW"])[0])
    assert ns.adobe_dng == "/A/Conv.app" and ns.preview == 8.0
    with pytest.raises(b.BridgeError) as e:
        b.build_argv(_state(lut_dir, **{"opt.suffix": True, "opt.suffix.value": " "}), ["x"])
    assert e.value.key == "opt.suffix.value"


def test_ticks_accept_sdk_value_types(lut_dir):
    st = _state(lut_dir, **{"opt.flog2": "true", "opt.half": 1, "opt.scene_dng": "0",
                            "opt.out_dir": True, "opt.out_dir.value": ["/tmp/o"]})  # FileItem array
    ns = b._parse(b.build_argv(st, ["x"])[0])
    assert ns.flog2 and ns.half and not ns.scene_dng and ns.out_dir == "/tmp/o"


# ------------------------------------------------------------------ validation
def test_validate(lut_dir, fgamut_scene):
    assert b.validate(_state(lut_dir), b.A_PROCESS, [fgamut_scene[0]]) == []
    errs = b.validate(_state(lut_dir, lut="FLog2C_to_X.cube", grey="x",
                             **{"opt.ev": True, "opt.ev.value": "abc"}), b.A_PROCESS)
    assert {e["key"] for e in errs} == {b.K_LUT, b.K_GREY, "opt.ev.value"}
    errs = b.validate(_state(lut_dir, **{"opt.roi": True, "opt.roi.value": "0.6,0,0.4,1"}),
                      b.A_BUILD_PROFILE)
    assert {e["key"] for e in errs} == {"opt.roi.value", None}  # bad ROI + no file selected
    # Build Camera Profile needs no LUT
    assert b.validate({}, b.A_BUILD_PROFILE, [fgamut_scene[0]]) == []


# ------------------------------------------------------------------ layout
def _items(lay):
    return [i for g in lay["groups"] for i in g["items"]]


def test_layout(lut_dir):
    lay = b.layout(_state(lut_dir, lut="missing.cube"))
    items = _items(lay)
    ids = [i["id"] for i in items]
    lut = items[ids.index(b.K_LUT)]
    assert [o["id"] for o in lut["options"]] == [x["id"] for x in b.list_luts(lut_dir)]
    assert lut["value"] == "B_upper.CUBE"  # unknown choice falls back to the first file
    assert items[ids.index(b.K_GREY)]["kind"] == "text"
    for s in b.option_specs():  # tick box, and value box right after it when needed
        k = ids.index(s.key)
        assert items[k]["kind"] == "bool" and items[k]["title"] == s.flag
        if s.takes_value:
            assert items[k + 1]["id"] == s.value_key and items[k + 1]["inline_with"] == s.key
    assert ids[-2:] == [b.A_PROCESS, b.A_BUILD_PROFILE]
    assert {i["id"] for i in items if i.get("refresh")} == {b.K_LUT_DIR, b.K_PROFILE}
    assert len(ids) == len(set(ids))
    json.dumps(lay)


def test_layout_hides_grey_for_named_profile_and_reports_bad_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(b, "CAMERA_PROFILES", (b.CameraProfile("p", "P", 0.1),))
    items = _items(b.layout({b.K_PROFILE: "p", b.K_LUT_DIR: str(tmp_path / "nope")}))
    ids = [i["id"] for i in items]
    assert b.K_GREY not in ids
    assert "not a directory" in items[ids.index("lut_message")]["value"]


# ------------------------------------------------------------------ running
def test_process_matches_direct_pipeline(fgamut_scene, lut_dir, tmp_path):
    raw, _ = fgamut_scene
    events = []
    st = _state(lut_dir, grey=repr(GREY), **{
        "opt.out_dir": True, "opt.out_dir.value": str(tmp_path / "bridge"),
        "opt.flog2": True, "opt.no_metadata": True})
    res = b.process(st, [raw, tmp_path / "missing.ARW"], events.append)
    assert res["failed"] == 1 and not res["ok"] and not res["cancelled"]
    good, bad = res["results"]
    assert good["ok"] and set(good["outputs"]) == {"lut", "flog2"} and "missing" in bad["input"]
    assert np.allclose(good["matrix"], np.eye(3), atol=2e-3)
    ref = pipeline_process(raw, PipelineConfig(cube=str(lut_dir / "FLog2_to_TEST.cube"), grey=GREY,
                                               out_dir=str(tmp_path / "direct"), write_flog2=True,
                                               copy_metadata=False))
    for kind in ("lut", "flog2"):
        assert np.array_equal(tifffile.imread(good["outputs"][kind]), tifffile.imread(ref.outputs[kind]))
    kinds = [e["event"] for e in events]
    assert kinds.count("progress") == 3 and "log" in kinds
    assert any(e["event"] == "log" and e["level"] == "error" for e in events)
    json.dumps(res)


def test_process_cancel_and_preview(fgamut_scene, lut_dir, tmp_path):
    raw, _ = fgamut_scene
    st = _state(lut_dir, **{"opt.out_dir": True, "opt.out_dir.value": str(tmp_path / "o"),
                            "opt.no_metadata": True})
    res = b.process(st, [raw], lambda e: e["event"] == "progress")
    assert res["cancelled"] and res["results"] == [] and not (tmp_path / "o").exists()
    st.update({"opt.preview": True, "opt.preview.value": "3"})
    res = b.process(st, [raw])
    assert res["ok"] and list(res["results"][0]["outputs"]) == ["preview"]
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == ["scene_FLog2_to_TEST_preview.jpg"]


def test_build_camera_profile(fgamut_scene, lut_dir):
    raw, _ = fgamut_scene
    st = _state(lut_dir, **{"opt.roi": True, "opt.roi.value": ROI, "opt.flog2": True})
    res = b.build_camera_profile(st, [raw])
    m = res["measurements"][0]
    assert res["ok"] and abs(m["grey"] - GREY) < 1e-3 and abs(res["grey"] - GREY) < 1e-3
    assert res["ignored_options"] == ["--flog2"] and m["warning"] == ""
    assert "--grey 0.128" in res["message"] and "EV below clip" in res["message"]
    assert res["state_update"] == {b.K_PROFILE: b.OTHERS, b.K_GREY: f"{res['grey']:.5f}"}
    # the value it suggests round-trips into a process request
    st.update(res["state_update"])
    assert abs(b._parse(b.build_argv(st, ["x"])[0]).grey - GREY) < 1e-3
    with pytest.raises(b.BridgeError):
        b.build_camera_profile(st, [])


# ------------------------------------------------------------------ protocol
def _serve(lines):
    out = io.StringIO()
    assert b.serve(io.StringIO("".join(json.dumps(x) + "\n" if not isinstance(x, str) else x
                                       for x in lines)), out) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_serve_protocol(fgamut_scene, lut_dir, tmp_path):
    st = _state(lut_dir, **{"opt.out_dir": True, "opt.out_dir.value": str(tmp_path / "o"),
                            "opt.no_metadata": True})
    msgs = _serve([{"id": 1, "op": "hello"},
                   {"id": 2, "op": "layout", "params": {"state": st}},
                   "not json\n",
                   {"id": 3, "op": "nope"},
                   {"id": 4, "op": "list_luts", "params": {"directory": "/does/not/exist"}},
                   {"id": 5, "op": "process", "params": {"state": st, "inputs": [str(fgamut_scene[0])]}},
                   {"id": 6, "op": "quit"},
                   {"id": 7, "op": "hello"}])  # after quit: not answered
    results = [m for m in msgs if m["event"] == "result"]
    assert [m["id"] for m in results] == [1, 2, None, 3, 4, 5, 6]
    assert results[0]["data"]["protocol"] == b.PROTOCOL_VERSION
    assert results[2]["error"]["type"] == "JSONDecodeError"
    assert "unknown op" in results[3]["error"]["message"]
    assert results[4]["error"]["key"] == b.K_LUT_DIR
    assert results[5]["ok"] and results[5]["data"]["results"][0]["ok"]
    assert {m["event"] for m in msgs if m["id"] == 5} == {"progress", "log", "result"}


def test_cli_call_keeps_stdout_pure_json(tmp_path):
    r = subprocess.run([sys.executable, "-m", "srawfujilut", "bridge", "call", "list_luts",
                        json.dumps({"directory": str(tmp_path)})], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    (line,) = r.stdout.splitlines()
    assert json.loads(line) == {"id": None, "event": "result", "ok": True, "data": []}
    r = subprocess.run([sys.executable, "-m", "srawfujilut", "bridge", "call", "list_luts"],
                       input="{}", capture_output=True, text=True)
    assert r.returncode == 1 and json.loads(r.stdout)["error"]["key"] == b.K_LUT_DIR


def test_protocol_stdout_diverts_stray_output():
    code = ("import os\nfrom srawfujilut.bridge import _protocol_stdout\n"
            "with _protocol_stdout() as out:\n"
            "    print('stray print'); os.system('echo child noise')\n"
            "    out.write('PROTO\\n')\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.stdout == "PROTO\n"
    assert "stray print" in r.stderr and "child noise" in r.stderr


def test_serve_cancel_during_run(fgamut_scene, lut_dir, tmp_path):
    """A cancel line is read while a run is busy and stops it before the next file."""
    import os
    import threading as th

    st = _state(lut_dir, **{"opt.out_dir": True, "opt.out_dir.value": str(tmp_path / "o"),
                            "opt.no_metadata": True})
    r_fd, w_fd = os.pipe()
    rin, win = os.fdopen(r_fd, "r"), os.fdopen(w_fd, "w")
    out, gate = [], th.Event()

    class Out:  # progress event before the 2nd file -> send cancel
        def write(self, s):
            for line in s.splitlines():
                msg = json.loads(line)
                out.append(msg)
                if (msg.get("event") == "progress" and msg["id"] == 1 and msg["done"] == 1
                        and not gate.is_set()):
                    gate.set()
                    win.write(json.dumps({"id": 2, "op": "cancel"}) + "\n")
                    win.flush()
                    time.sleep(0.3)  # let the reader thread pick it up

        def flush(self):
            pass

    import time
    inputs = [str(fgamut_scene[0])] * 3
    win.write(json.dumps({"id": 0, "op": "cancel"}) + "\n")  # stale: must not cancel run 1
    win.write(json.dumps({"id": 1, "op": "process", "params": {"state": st, "inputs": inputs}}) + "\n")
    win.flush()
    t = th.Thread(target=b.serve, args=(rin, Out()))
    t.start()
    assert gate.wait(30)
    win.write(json.dumps({"id": 3, "op": "quit"}) + "\n")
    win.close()
    t.join(60)
    run = next(m for m in out if m["id"] == 1 and m["event"] == "result")
    assert run["data"]["cancelled"] and len(run["data"]["results"]) == 1  # stopped after file 1
    acks = [m for m in out if m["id"] in (0, 2)]
    assert all(m["data"] == {"cancel_requested": True} for m in acks) and len(acks) == 2
