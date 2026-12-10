"""HTML panel server: token/Host checks, bridge ops streamed as NDJSON, settings persisted,
one run at a time, idle exit. The page itself must stay generic (no option names)."""
import http.client
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from srawfujilut import bridge as b
from srawfujilut.panel import HTML, PanelApp, serve_panel


@pytest.fixture
def panel(tmp_path, fgamut_scene, fuji_style_cube):
    luts = tmp_path / "luts"
    luts.mkdir()
    shutil.copy(fuji_style_cube, luts)
    app = PanelApp([fgamut_scene[0], fgamut_scene[0]], tmp_path / "cfg" / "state.json",
                   idle_timeout=30)
    ready, urls = threading.Event(), []
    t = threading.Thread(target=serve_panel, args=(app, 0, False, ready, urls), daemon=True)
    t.start()
    assert ready.wait(10)
    port = int(urls[0].split(":")[2].split("/")[0])
    yield app, port, luts, t
    app.idle_timeout = 0  # let the watchdog stop the server


def req(port, method, path, body=None, token=None, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    headers = {"Content-Type": "application/json", "Host": host or f"127.0.0.1:{port}"}
    if token:
        headers["X-Panel-Token"] = token
    c.request(method, path, json.dumps(body) if body is not None else None, headers)
    r = c.getresponse()
    data = r.read().decode(errors="replace")
    c.close()
    return r.status, data


def api(app, port, route, body=None):
    status, data = req(port, "POST", route, body or {}, app.token)
    return status, json.loads(data)


def call(app, port, op, params):
    status, data = req(port, "POST", "/api/call", dict(id=7, op=op, params=params), app.token)
    assert status == 200, data
    return [json.loads(line) for line in data.splitlines()]


def test_page_is_generic():
    html = HTML.read_text()
    for s in b.option_specs():  # every option comes from the bridge's layout, none hard-coded
        assert s.flag not in html, s.flag


def test_security_checks(panel):
    app, port, _, _ = panel
    assert req(port, "GET", "/")[0] == 200
    assert req(port, "GET", "/", host="evil.example:80")[0] == 403          # DNS rebinding
    assert req(port, "POST", "/api/session", {})[0] == 403                   # no token
    assert req(port, "POST", "/api/session", {}, token="wrong")[0] == 403
    assert api(app, port, "/api/session")[0] == 200


def test_session_state_roundtrip_and_inputs(panel):
    app, port, luts, _ = panel
    _, s = api(app, port, "/api/session")
    data = s["data"]
    assert data["inputs"] == [str(Path(app.inputs[0]))] and Path(data["inputs"][0]).is_absolute()
    assert data["state"] == b.default_state() and data["hello"]["protocol"] == b.PROTOCOL_VERSION
    st = {**data["state"], b.K_LUT_DIR: str(luts), "opt.flog2": True}
    assert api(app, port, "/api/state", {"state": st})[0] == 200
    assert json.loads(app.state_path.read_text())["opt.flog2"] is True
    assert api(app, port, "/api/session")[1]["data"]["state"][b.K_LUT_DIR] == str(luts)
    assert api(app, port, "/api/state", {"state": [1]})[0] == 400
    _, r = api(app, port, "/api/inputs", {"inputs": ["~/a.ARW", "~/a.ARW", "/b.ARW"]})
    assert r["data"] == [str(Path("~/a.ARW").expanduser()), "/b.ARW"]


def test_call_streams_bridge_protocol(panel, tmp_path):
    app, port, luts, _ = panel
    msgs = call(app, port, "layout", {"state": {b.K_LUT_DIR: str(luts)}})
    assert len(msgs) == 1 and msgs[0]["ok"] and msgs[0]["id"] == 7
    st = {b.K_LUT_DIR: str(luts), b.K_LUT: "FLog2_to_TEST.cube", "opt.no_metadata": True,
          "opt.out_dir": True, "opt.out_dir.value": str(tmp_path / "out")}
    msgs = call(app, port, "process", {"state": st})  # inputs default to the session's files
    assert {m["event"] for m in msgs} == {"progress", "log", "result"}
    res = msgs[-1]
    assert res["event"] == "result" and res["ok"] and res["data"]["ok"]
    assert Path(res["data"]["results"][0]["outputs"]["lut"]).is_file()
    msgs = call(app, port, "process", {"state": {}})
    assert msgs[-1]["ok"] is False and msgs[-1]["error"]["key"] in (b.K_LUT, b.K_LUT_DIR)


def test_one_run_at_a_time(panel):
    app, port, _, _ = panel
    with app.run_lock:
        status, data = req(port, "POST", "/api/call", dict(op="process", params={}), app.token)
    assert status == 409 and "already" in data
    # non-run ops are not blocked
    with app.run_lock:
        assert call(app, port, "hello", {})[-1]["ok"]


def test_idle_exit(panel):
    app, _, _, thread = panel
    app.idle_timeout = 0.2
    app.last_seen = time.monotonic() - 1
    thread.join(10)
    assert not thread.is_alive()


def test_live_view_frames(panel):
    app, port, luts, _ = panel
    st = {b.K_LUT_DIR: str(luts), b.K_LUT: "FLog2_to_TEST.cube"}
    msgs = call(app, port, "live_view", {"state": st, "input": app.inputs[0]})
    r1 = msgs[-1]["data"]
    assert msgs[-1]["ok"] and not r1["decode_cached"] and r1["factor"] == 10
    assert r1["lut"] == "FLog2_to_TEST.cube" and Path(r1["jpeg"]).is_file()
    assert r1["name"].startswith("scene_FLog2_to_TEST_live_")
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    c.request("GET", f"/live/{r1['name']}?t={app.token}", headers={"Host": f"127.0.0.1:{port}"})
    r = c.getresponse()
    assert r.status == 200 and r.getheader("Content-Type") == "image/jpeg"
    assert r.read() == Path(r1["jpeg"]).read_bytes()
    c.close()
    assert req(port, "GET", f"/live/{r1['name']}")[0] == 403                      # no token
    assert req(port, "GET", f"/live/{r1['name']}?t=nope")[0] == 403
    assert req(port, "GET", f"/live/..%2Fpanel_state.json?t={app.token}")[0] == 404
    r2 = call(app, port, "live_view", {"state": {**st, "opt.ev": True, "opt.ev.value": "1"},
                                       "input": app.inputs[0]})[-1]["data"]
    assert r2["decode_cached"] and r2["ev"] == 1.0 and not Path(r1["jpeg"]).exists()
    assert req(port, "GET", f"/live/{r1['name']}?t={app.token}")[0] == 404        # replaced
    bad = call(app, port, "live_view", {"state": st, "input": "/nope.ARW"})[-1]
    assert not bad["ok"] and "not found" in bad["error"]["message"]
    live_dir = Path(r2["dir"])
    assert str(live_dir).startswith(("/tmp", "/private/tmp"))
    b.close_live()
    assert not live_dir.exists()
