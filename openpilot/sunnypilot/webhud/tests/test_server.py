"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import base64
import gzip
import http.client
import json
import os
import socket
import tempfile
import threading
import time
from unittest import mock

from opendbc.car.fisker import values

from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.selfdrive.car.can_overrides import PARAM
import openpilot.sunnypilot.webhud.server as webhud_server
from openpilot.sunnypilot.webhud.paths import page_roots
from openpilot.sunnypilot.webhud.server import Engine, OverridesApi, _DevParams, make_server
from openpilot.sunnypilot.webhud.websocket import OP_TEXT, encode_frame, read_frame


class TestServer(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    self.tmp = tempfile.TemporaryDirectory()
    os.environ["LOG_ROOT"] = os.path.join(self.tmp.name, "realdata")
    self.saved = dict(values.ICC_0x35B_OVERRIDES)
    self.saved_52a = dict(values.ICC_0x52A_OVERRIDES)
    self.params = _DevParams(os.path.join(self.tmp.name, "params.json"))
    self.engine = Engine(self.params)
    api = OverridesApi(self.params, self.engine.builder, self.engine.monitor)
    self.server = make_server("127.0.0.1", 0, self.engine, self.params, api, "sunnypilot-test")
    self.port = self.server.server_address[1]
    threading.Thread(target=self.server.serve_forever, daemon=True).start()
    self.engine_thread = threading.Thread(target=self.engine.run, daemon=True)
    self.engine_thread.start()

  def tearDown(self):
    self.engine.stop_event.set()
    self.server.shutdown()
    self.server.server_close()
    self.engine_thread.join(timeout=5)
    values.ICC_0x35B_OVERRIDES.clear()
    values.ICC_0x35B_OVERRIDES.update(self.saved)
    values.ICC_0x52A_OVERRIDES.clear()
    values.ICC_0x52A_OVERRIDES.update(self.saved_52a)
    self.tmp.cleanup()
    super().tearDown()

  def request(self, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    conn.request(method, path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
    res = conn.getresponse()
    raw = res.read()
    if res.getheader("Content-Encoding") == "gzip":
      raw = gzip.decompress(raw)
    conn.close()
    return res.status, raw, res

  def test_static_and_status(self):
    # the page isn't here (it's the Oceanfront View app): "/" says where it is, its files are 404s
    status, body, res = self.request("GET", "/")
    assert status == 200 and b"Oceanfront View" in body and res.getheader("Cache-Control") == "no-cache"
    for path in ("/js/main.js", "/vendor/OrbitControls.js", "/models/pulse_ocean_v0.10_parts.glb", "/api/dbc",
                 "/../../server.py", "/dbc/../server.py", "/dbc/../../../sunnypilot/webhud/server.py"):
      assert self.request("GET", path)[0] == 404, path
    status, body, _ = self.request("GET", "/api/status")
    st = json.loads(body)
    assert status == 200 and st["hostname"] == "sunnypilot-test.local" and st["overrides"]
    assert "busy" in st and st["busy"] is None
    # the page decodes the buses itself, with the DBCs served as files (the radar's lives in opendbc)
    status, body, res = self.request("GET", "/dbc/fisker_ocean_adas_world.dbc")
    assert status == 200 and body.count(b"\nBO_ ") > 80 and "max-age" in res.getheader("Cache-Control")
    status, body, _ = self.request("GET", "/dbc/fisker_ocean_mrr.dbc")
    assert status == 200 and b"MRR_" in body

  def test_busy_reason(self):
    # comma reboots and updates wait for sunnypilot to let go, and while moving for the car's own ACC too
    br = webhud_server.busy_reason
    assert br(False, False, False, False) is None and br(True, False, False, False) is None
    assert br(False, False, False, True) is None          # ACC holding at a stop: fine
    assert br(True, False, False, True) == "the car's ACC is on"
    assert br(False, True, False, False) == "sunnypilot is steering"
    assert br(False, False, True, False) == "Autospeed is driving the speed"

  def test_static_validators(self):
    # every file can be checked with a 304 instead of sent again
    path = "/dbc/fisker_ocean_adas_world.dbc"
    status, body, res = self.request("GET", path)
    etag, modified = res.getheader("ETag"), res.getheader("Last-Modified")
    assert status == 200 and etag and modified and len(body) > 100_000
    status, body, res = self.request("GET", path, headers={"If-None-Match": etag})
    assert status == 304 and body == b"" and res.getheader("ETag") == etag
    assert self.request("GET", path, headers={"If-Modified-Since": modified})[0] == 304
    assert self.request("GET", path, headers={"If-None-Match": '"0-0"'})[0] == 200
    # gzip is its own entity; either tag matches the same file
    status, _, res = self.request("GET", path, headers={"Accept-Encoding": "gzip"})
    gz_tag = res.getheader("ETag")
    assert status == 200 and gz_tag.endswith('-gz"') and res.getheader("Vary") == "Accept-Encoding"
    assert self.request("GET", path, headers={"If-None-Match": gz_tag})[0] == 304

  def test_page_dir(self):
    # WEBHUD_PAGE_DIR names an Oceanfront View checkout: the page, three.js and the model are served from it
    page = os.path.join(self.tmp.name, "oceanfront-view")
    for rel, text in (("static/index.html", "<title>Oceanfront View</title><script src=/js/main.js></script>"),
                      ("static/js/main.js", "class CarScene {}"), ("static/sw.js", "// worker"),
                      ("third_party/three/OrbitControls.js", "class OrbitControls {}"), ("third_party/models/car.glb", "glTF"),
                      ("dbc/fisker_ocean_adas_world.dbc", "BO_ 1 X: 8 ADAS")):
      os.makedirs(os.path.dirname(os.path.join(page, rel)), exist_ok=True)
      with open(os.path.join(page, rel), "w") as f:
        f.write(text)
    roots = page_roots(page)
    with mock.patch.object(webhud_server, "STATIC_ROOTS", roots), mock.patch.object(webhud_server, "STATIC_DIR", roots[""]):
      status, body, res = self.request("GET", "/")
      assert status == 200 and b"Oceanfront View" in body and res.getheader("Cache-Control") == "no-cache"
      status, body, res = self.request("GET", "/js/main.js", headers={"Accept-Encoding": "gzip"})
      assert status == 200 and res.getheader("Content-Encoding") == "gzip" and b"CarScene" in body
      status, body, res = self.request("GET", "/vendor/OrbitControls.js")
      assert status == 200 and b"OrbitControls" in body and "max-age" in res.getheader("Cache-Control")
      status, body, res = self.request("GET", "/models/car.glb")
      assert status == 200 and body == b"glTF" and res.getheader("Content-Type") == "model/gltf-binary"
      assert self.request("GET", "/sw.js")[2].getheader("Cache-Control") == "no-cache"
      for path in ("/settings", "/../../server.py", "/vendor/../../../sunnypilot/webhud/server.py"):
        status, body, _ = self.request("GET", path)
        assert status == 200 and b"Oceanfront View" in body       # deep links and traversal fall back to the app shell
      assert b"MRR_" in self.request("GET", "/dbc/fisker_ocean_mrr.dbc")[1]   # the radar DBC still comes from opendbc

  def test_overrides_api(self):
    status, body, _ = self.request("GET", "/api/overrides")
    data = json.loads(body)
    assert status == 200 and data["supported"] and [t["message"] for t in data["tables"]] == ["ICC_0x52A", "ICC_0x35B"]
    acc = data["tables"][0]
    assert acc["address"] == 0x52A and not acc["customized"]
    accsigs = {s["name"]: s for s in acc["signals"]}
    assert accsigs["ICCACCSwt"]["override"] == 1 and accsigs["ICCACCSpdLimOffs"]["override"] is None
    assert accsigs["ICCACCSpdLimOffs"]["factor"] == 0.5 and accsigs["ICCACCSpdLimOffs"]["max"] == 31.5
    assert all(accsigs[n]["locked"] for n in ("ICC_0x52ACheckSum", "ICC_0x52AAliveCounter", "ICCACCTiGapCfm", "ICC_0x52A_Rsv49"))
    table = data["tables"][1]
    assert table["address"] == 0x35B and not table["customized"]
    sig = next(s for s in table["signals"] if s["name"] == "ICC_AHBA_Setting")
    assert sig["default"] == self.saved["ICC_AHBA_Setting"] and sig["values"]["1"] and not sig["locked"]
    assert next(s for s in table["signals"] if s["name"] == "ICC_ViewReq")["locked"]   # camera-view requests always pass through
    assert next(s for s in table["signals"] if s["name"] == "ICC_BSDSetting")["locked"]   # so does the head unit's BSD setting

    status, body, _ = self.request("PUT", "/api/overrides", {"ICC_0x35B": {"ICC_DOW_Setting": 9}})
    assert status == 400 and b"outside" in body
    status, body, _ = self.request("PUT", "/api/overrides", {"ADAS_0x31C": {"ADAS_TiGapSet_ACC": 1}})
    assert status == 400 and b"not an overridable message" in body
    status, body, _ = self.request("PUT", "/api/overrides", {"ICC_0x52A": {"ICCACCSpdLimOffs": 7.3}})
    assert status == 400 and b"step 0.5" in body
    status, body, _ = self.request("PUT", "/api/overrides", {"ICC_0x35B": {"ICC_DOW_Setting": 2}})
    assert status == 200 and self.params.get(PARAM) == {"ICC_0x35B": {"ICC_DOW_Setting": 2}}
    assert json.loads(body)["tables"][1]["customized"] and not json.loads(body)["tables"][0]["customized"]
    # the HUD's Assist settings: the whole 0x52A table, merged with the stored 0x35B one
    acc_table = {"ICCACCSwt": 1, "ICCACCFuncTyp": 2, "ICCACCSpdStepSize": 1, "ICCLaneTrajectorySetting": 1,
                 "ICCACCTerrainSetting": 1, "ICCACCSpdLimOffsTyp": 2, "ICCACCSpdLimOffs": 7.5}
    status, body, _ = self.request("PUT", "/api/overrides", {"ICC_0x52A": acc_table})
    assert status == 200 and self.params.get(PARAM) == {"ICC_0x35B": {"ICC_DOW_Setting": 2}, "ICC_0x52A": acc_table}
    assert json.loads(body)["tables"][0]["customized"]

    status, _, _ = self.request("PUT", "/api/overrides", {"ICC_0x35B": {}}, headers={"Origin": "http://evil.example"})
    assert status == 403

    status, body, _ = self.request("DELETE", "/api/overrides?message=ICC_0x35B")
    assert status == 200 and self.params.get(PARAM) == {"ICC_0x52A": acc_table}   # resetting one table keeps the other
    status, body, _ = self.request("DELETE", "/api/overrides?message=ICC_0x52A")
    assert status == 200 and self.params.get(PARAM) is None

  def test_params_allowlist(self):
    status, body, _ = self.request("PUT", "/api/params", {"ExperimentalMode": True, "LongitudinalPersonality": 2})
    assert status == 200 and json.loads(body)["ExperimentalMode"] is True
    assert self.request("PUT", "/api/params", {"LongitudinalPersonality": 7})[0] == 400
    assert self.request("PUT", "/api/params", {"DisableUpdates": True})[0] == 400

  def test_acc_toggle_params(self):
    for key in ("FiskerACCTerrain", "FiskerACCAutoSpeed"):
      for enabled in (True, False):
        status, body, _ = self.request("PUT", "/api/params", {key: enabled})
        assert status == 200 and json.loads(body)[key] is enabled
        assert self.params.get_bool(key) is enabled
        status, body, _ = self.request("GET", "/api/params")
        assert status == 200 and json.loads(body)[key] is enabled

  def test_adasis_meta_params(self):
    # speed-limit unit / traffic side / country the ADAS is told (panda's ICC_0x362 fix-up)
    body = {"FiskerSpeedLimitUnit": 1, "FiskerTrafficSide": 1, "FiskerCountryCode": 826}
    status, out, _ = self.request("PUT", "/api/params", body)
    assert status == 200 and all(json.loads(out)[k] == v for k, v in body.items())
    for bad in ({"FiskerSpeedLimitUnit": 4}, {"FiskerTrafficSide": 3}, {"FiskerCountryCode": 1000}, {"FiskerCountryCode": -1}):
      assert self.request("PUT", "/api/params", bad)[0] == 400
    # Auto from GPS can be turned off and on; the country it went by is read-only
    for on in (False, True):
      status, out, _ = self.request("PUT", "/api/params", {"FiskerAdasAuto": on})
      assert status == 200 and json.loads(out)["FiskerAdasAuto"] is on
    assert self.request("PUT", "/api/params", {"FiskerAdasAutoCountry": "France"})[0] == 400

  def test_override_torque_param(self):
    # the takeover torque (the OceanScape takeover slider): 1.0-6.4 Nm, 6.5 = the EPS's own; writable while the car moves
    self.server.engine.monitor.moving = True
    status, out, _ = self.request("PUT", "/api/params", {"FiskerOverrideTorque": 4.2})
    assert status == 200 and json.loads(out)["FiskerOverrideTorque"] == 4.2
    assert self.request("PUT", "/api/params", {"FiskerOverrideTorque": 6.5})[0] == 200
    assert self.request("PUT", "/api/params", {"FiskerOverrideTorque": 1.0})[0] == 200
    for bad in (0.9, 6.6, "nan"):
      assert self.request("PUT", "/api/params", {"FiskerOverrideTorque": bad})[0] == 400

  def test_ssh_keys(self):
    # the Oceanfront View app's key joins whatever keys are there, once, and SSH comes on; revoking takes only it
    blob = b"\x00\x00\x00\x13ecdsa-sha2-nistp256" + b"\x00\x00\x00\x08nistp256" + b"\x00\x00\x00\x41\x04" + bytes(64)
    key = "ecdsa-sha2-nistp256 " + base64.b64encode(blob).decode() + " oceanfront-view"
    other = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519" + b"\x00\x00\x00\x20" + bytes(32)).decode() + " me@laptop"
    self.params.put("GithubSshKeys", other)
    for _ in range(2):
      status, body, _ = self.request("POST", "/api/ssh/authorize", {"publicKey": key})
      st = json.loads(body)
      assert status == 200 and st["enabled"] is True and [k["comment"] for k in st["keys"]] == ["me@laptop", "oceanfront-view"]
    assert self.params.get("GithubSshKeys").splitlines() == [other, key]
    for bad in ("ssh-dss AAAA", "ecdsa-sha2-nistp256 not-base64!", "ssh-ed25519 " + base64.b64encode(blob).decode(), key + "\n" + other, None):
      assert self.request("POST", "/api/ssh/authorize", {"publicKey": bad})[0] == 400, bad
    assert self.request("POST", "/api/ssh/authorize", {"publicKey": key}, {"Origin": "http://evil.example"})[0] == 403
    with mock.patch.object(self.engine.monitor, "tick"):   # the engine thread would read the (absent) car again
      self.engine.monitor.moving = True
      assert self.request("POST", "/api/ssh/authorize", {"publicKey": key})[0] == 409
      self.engine.monitor.moving = False
    status, body, _ = self.request("DELETE", "/api/ssh/authorize", {"publicKey": key})
    assert status == 200 and self.params.get("GithubSshKeys") == other

  def test_websocket_streams_demo_ticks(self):
    sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    headers = ["GET /ws HTTP/1.1", f"Host: 127.0.0.1:{self.port}", "Upgrade: websocket", "Connection: Upgrade",
               f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
    sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
    reader = sock.makefile("rb")
    assert b"101" in reader.readline()
    while reader.readline() not in (b"\r\n", b""):
      pass
    sock.sendall(encode_frame(json.dumps({"type": "replay", "action": "demo"}).encode(), OP_TEXT, mask=b"abcd"))

    # the first tick is a snapshot (reset) of the current state; then the demo's frames and services flow
    seen, ticks = {}, []
    acc = self.engine.builder.dbc.by_name["ADAS_0x31C"]
    end = time.monotonic() + 10

    def acc_frames(tick):
      return [f for _, batch in tick["can"] for f in batch if f[0] == acc.address]
    while time.monotonic() < end and not any(acc_frames(t) and t["mode"] == "replay" for t in ticks):
      _, _op, payload = read_frame(reader)
      msg = json.loads(payload)
      seen[msg["type"]] = msg["data"]
      if msg["type"] == "tick":
        ticks.append(msg["data"])
    sock.close()
    assert seen["hello"]["version"]
    assert ticks[0]["reset"]
    tick = next(t for t in ticks if acc_frames(t) and t["mode"] == "replay")
    assert tick["replay"]["route"] == "demo" and tick["brand"] == "fisker"
    frame = acc_frames(tick)[-1]
    assert frame[1] == 2 and acc.decode(bytes.fromhex(frame[2]))["ADAS_AccTrgSpdDisp"] == 60
    cs = next(d for w, _, d in tick["op"] if w == "carState")
    assert cs["vEgo"] > 0

  def test_video_socket_runs_the_encoder_while_watched(self):
    sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    headers = ["GET /video?camera=wide HTTP/1.1", f"Host: 127.0.0.1:{self.port}", "Upgrade: websocket", "Connection: Upgrade",
               f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
    sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
    reader = sock.makefile("rb")
    assert b"101" in reader.readline()
    while reader.readline() not in (b"\r\n", b""):
      pass
    _, op, payload = read_frame(reader)
    assert op == OP_TEXT and json.loads(payload) == {"type": "hello", "cameras": ["road", "wide"]}
    end = time.monotonic() + 5
    while not self.params.get_bool("WebHudVideo") and time.monotonic() < end:
      time.sleep(0.05)
    assert self.params.get_bool("WebHudVideo")

    # the last viewer gone: the encoder is let go once the linger is over
    with mock.patch("openpilot.sunnypilot.webhud.video.LINGER_S", 0.2):
      reader.close()
      sock.close()
      end = time.monotonic() + 5
      while self.params.get_bool("WebHudVideo") and time.monotonic() < end:
        time.sleep(0.05)
      assert not self.params.get_bool("WebHudVideo")


def test_notice_clears_after_a_while():
  engine = Engine(_DevParams(os.path.join(tempfile.mkdtemp(), "params.json")))
  tick: dict = {}
  with mock.patch.object(webhud_server.time, "monotonic", return_value=100.0):
    engine._set_notice("Replay stopped: the car is moving")
    engine._decorate(tick, 1)
  assert tick["server"]["notice"] == "Replay stopped: the car is moving"
  with mock.patch.object(webhud_server.time, "monotonic", return_value=100.0 + webhud_server.NOTICE_S):
    engine._decorate(tick, 1)
  assert tick["server"]["notice"] is None
