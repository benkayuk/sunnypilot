import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from email.message import Message
from unittest import mock

from openpilot.sunnypilot.webhud import bookmarks as bm
from openpilot.sunnypilot.webhud.bookmarks import Bookmarks, FaultWatcher, GitHub, Relay, context_from_services, issue_body, issue_title

ROUTE = "0000002a--07c7b455da"


class FakeResponse(io.BytesIO):
  def __init__(self, status: int, body):
    super().__init__(json.dumps(body).encode())
    self.status = status


class FakeGitHubServer:
  """Answers the calls GitHub makes, recording them."""

  def __init__(self, release_exists: bool = False):
    self.calls = []
    self.release_exists = release_exists
    self.assets = []

  def __call__(self, req, timeout=None):
    body = req.data
    if hasattr(body, "read"):
      read = body.read
      body = b"".join(iter(lambda: read(1 << 16), b""))
    self.calls.append((req.get_method(), req.full_url, body, dict(req.header_items())))
    url, method = req.full_url, req.get_method()
    if url.endswith("/releases/tags/logs"):
      if not self.release_exists:
        raise urllib.error.HTTPError(url, 404, "Not Found", Message(), io.BytesIO(b'{"message": "Not Found"}'))
      return FakeResponse(200, {"id": 7, "assets": self.assets})
    if url.endswith("/releases") and method == "POST":
      self.release_exists = True
      return FakeResponse(201, {"id": 7, "assets": []})
    if "/releases/7/assets?name=" in url:
      name = url.split("name=")[1]
      a = {"name": name, "browser_download_url": f"https://github.com/o/r/releases/download/logs/{name}"}
      self.assets.append(a)
      return FakeResponse(201, a)
    if url.endswith("/issues"):
      return FakeResponse(201, {"number": 3, "html_url": "https://github.com/o/r/issues/3"})
    raise AssertionError(url)


class TestBookmarks(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = os.path.join(self.tmp.name, "realdata")
    os.makedirs(self.root)
    self.preserved = []
    patcher = mock.patch.object(bm, "_setxattr", lambda path, name, value: self.preserved.append(os.path.basename(path)))
    patcher.start()
    self.addCleanup(patcher.stop)
    bm.SEGMENT_WAIT_S = 0.0

  def tearDown(self):
    self.tmp.cleanup()

  def segment(self, n: int, recording: bool = False, size: int = 1000) -> str:
    d = os.path.join(self.root, f"{ROUTE}--{n}")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "rlog.zst"), "wb") as f:
      f.write(b"\x28\xb5\x2f\xfd" + b"x" * size)
    with open(os.path.join(d, "qcamera.ts"), "wb") as f:
      f.write(b"q" * 10)
    if recording:
      open(os.path.join(d, "rlog.lock"), "w").close()
    return d

  def store(self, server=None, relay=None, remote="https://github.com/benkayuk/sunnypilot.git") -> Bookmarks:
    factory = (lambda repo, token: GitHub(repo, token, opener=server)) if server else GitHub
    relay_factory = (lambda url, key, dongle: Relay(url, key, dongle, opener=server)) if server else Relay
    return Bookmarks(self.root, github_factory=factory, relay_factory=relay_factory, relay=relay or {},
                     remote_fn=lambda: remote, dongle_fn=lambda: "0123456789abcdef")

  def test_add_needs_recording(self):
    self.segment(0)
    with self.assertRaises(LookupError):
      self.store().add("x")

  def test_add_marks_recording_segment(self):
    self.segment(3)
    self.segment(4, recording=True)
    s = self.store()
    b = s.add("notch at 12", "20 Dec 22:50", {"speed": "10"})
    assert b["route"] == ROUTE and b["segment"] == 4 and b["note"] == "notch at 12"
    assert self.preserved == [f"{ROUTE}--4"]
    listed = s.listing()
    assert listed[0]["id"] == b["id"] and listed[0]["recording"]

  def test_submit_needs_config(self):
    self.segment(1, recording=True)
    s = self.store()
    b = s.add()
    with self.assertRaises(PermissionError):
      s.submit(b["id"])

  def test_config_validates_and_hides_token(self):
    s = self.store()
    with self.assertRaises(ValueError):
      s.set_config(repo="not a repo")
    with self.assertRaises(ValueError):
      s.set_config(token="abc def")
    out = s.set_config(repo="https://github.com/benkayuk/fisker-logs/", token="github_pat_ABC123")
    assert out == {"repo": "benkayuk/fisker-logs", "token": True, "via": "github", "maintainer": None}
    assert os.stat(s.config_path).st_mode & 0o077 == 0
    assert "github_pat" not in json.dumps(s.config_public())

  def test_submit_uploads_and_opens_issue(self):
    self.segment(4)
    self.segment(5, recording=True)
    server = FakeGitHubServer()
    s = self.store(server)
    s.set_config(repo="o/r", token="tok")
    b = s.add("pulled left", "20 Dec 22:50")
    b = s._update(b["id"], offset=5.0) or b   # early in segment 5: segment 4 goes too
    os.remove(os.path.join(self.root, f"{ROUTE}--5", "rlog.lock"))
    s.submit(b["id"], wait=True)
    done = s.listing()[0]
    assert done["status"] == "Submitted", done["status"]
    assert done["issue"]["url"] == "https://github.com/o/r/issues/3"
    names = [a["name"] for a in server.assets]
    assert names == [f"{ROUTE}--4--rlog.zst", f"{ROUTE}--4--qcamera.ts", f"{ROUTE}--5--rlog.zst", f"{ROUTE}--5--qcamera.ts"]
    issue = json.loads(server.calls[-1][2])
    assert issue["title"] == "20 Dec 22:50: pulled left"
    assert f"{ROUTE}--5--rlog.zst" in issue["body"] and "5 s in" in issue["body"]
    assert all(c[3]["Authorization"] == "Bearer tok" for c in server.calls)

  def test_submit_reuses_existing_release_and_files(self):
    self.segment(2)
    server = FakeGitHubServer(release_exists=True)
    server.assets.append({"name": f"{ROUTE}--2--rlog.zst", "browser_download_url": "https://x/old"})
    s = self.store(server)
    s.set_config(repo="o/r", token="tok")
    with s.lock:
      s._save([{"id": "a1", "time": 0, "localTime": "", "bootNanos": 1, "route": ROUTE, "segment": 2, "offset": 30,
                "note": "", "context": {}, "status": None, "issue": None}])
    s.submit("a1", wait=True)
    assert s.listing()[0]["status"] == "Submitted"
    posted = [c[1] for c in server.calls if c[0] == "POST"]
    assert not any(u.endswith("/releases") for u in posted)
    assert sum("rlog.zst" in u for u in posted) == 0   # already there
    assert "https://x/old" in json.loads(server.calls[-1][2])["body"]

  def test_submit_failure_is_reported(self):
    self.segment(2)
    def refuse(req, timeout=None):
      raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", Message(), io.BytesIO(b'{"message": "Bad credentials"}'))
    s = self.store(refuse)
    s.set_config(repo="o/r", token="tok")
    with s.lock:
      s._save([{"id": "a1", "time": 0, "localTime": "", "bootNanos": 1, "route": ROUTE, "segment": 2, "offset": 30,
                "note": "", "context": {}, "status": None, "issue": None}])
    s.submit("a1", wait=True)
    status = s.listing()[0]["status"]
    assert status.startswith("Failed:") and "Bad credentials" in status, status
    assert s.submitting is None

  def test_fork_matches(self):
    s = self.store()
    assert not s.fork_matches("https://github.com/benkayuk/sunnypilot.git")   # nothing set up
    s.set_config(repo="benkayuk/fisker-logs", token="tok")
    assert s.fork_matches("https://github.com/benkayuk/sunnypilot.git")
    assert s.fork_matches("git@github.com:BenKayUK/sunnypilot.git")
    assert not s.fork_matches("https://github.com/moistpope/sunnypilot.git")
    assert not s.fork_matches("")

  def test_fault_watcher(self):
    self.segment(7, recording=True)
    s = self.store()
    s.set_config(repo="benkayuk/fisker-logs", token="tok")
    remote = ["https://github.com/benkayuk/sunnypilot.git"]
    w = FaultWatcher(s, lambda: remote[0], lambda: {"speed": "x"})
    assert w.update("", "", "", now=0) is None
    m = w.update("controlsMismatch/immediateDisable", "TAKE CONTROL IMMEDIATELY", "Controls Mismatch", now=1)
    assert m and m["auto"] and m["fault"] == "TAKE CONTROL IMMEDIATELY / Controls Mismatch"
    assert m["context"]["event"] == "controlsMismatch/immediateDisable" and m["context"]["speed"] == "x"
    assert w.update("controlsMismatch/immediateDisable", "a", "b", now=2) is None   # the same alert running on
    assert w.update("steerTempUnavailable/softDisable", "a", "b", now=5) is None    # within the gap
    assert w.update("", "", "", now=40) is None
    assert w.update("steerTempUnavailable/softDisable", "TAKE CONTROL", "Steering", now=41)
    assert w.update("", "", "", now=80) is None
    assert w.update("fcw/permanent", "BRAKE!", "", now=81)
    assert w.update("", "", "", now=120) is None
    assert w.update("steerSaturated/warning", "Take Control", "Turn Exceeds Steering Limit", now=121) is None   # not a fault
    remote[0] = "https://github.com/moistpope/sunnypilot.git"
    assert w.update("controlsMismatch/immediateDisable", "a", "b", now=300) is None   # not Ben's fork
    assert sum(bool(b.get("auto")) for b in s.listing()) == 3

  def test_grouped_submit_and_dismiss(self):
    self.segment(2)
    self.segment(6)
    server = FakeGitHubServer()
    s = self.store(server)
    s.set_config(repo="o/r", token="tok")
    with s.lock:
      s._save([{"id": i, "time": 0, "localTime": "20 Dec 18:0" + i[-1], "bootNanos": 1, "route": ROUTE, "segment": seg, "offset": 30,
                "note": "Fault: " + f, "context": {"alert": f}, "status": None, "issue": None, "auto": True, "fault": f,
                "dismissed": False, "queued": None} for i, seg, f in (("a1", 2, "Controls Mismatch"), ("a2", 6, "System Lagging"))])
    assert s.dismiss(["a2"]) == 1 and [b["dismissed"] for b in s.listing()] == [True, False]
    s.submit(["a1", "a2"], wait=True)
    marks = s.listing()
    assert all(b["status"] == "Submitted" and b["issue"]["number"] == 3 for b in marks)
    issue = json.loads(server.calls[-1][2])
    assert issue["title"] == "20 Dec 18:01: Controls Mismatch (+1 more)"
    assert "### 2. System Lagging" in issue["body"]
    assert sum(c[0] == "POST" and "/issues" in c[1] for c in server.calls) == 1
    assert [a["name"].split("--")[2] for a in server.assets if a["name"].endswith("rlog.zst")] == ["2", "6"]

  def test_no_internet_queues_then_retries(self):
    self.segment(2)
    up = [False]
    server = FakeGitHubServer()
    def net(req, timeout=None):
      if not up[0]:
        raise urllib.error.URLError("Temporary failure in name resolution")
      return server(req, timeout)
    s = self.store(net)
    s.set_config(repo="o/r", token="tok")
    with s.lock:
      s._save([{"id": "a1", "time": 0, "localTime": "", "bootNanos": 1, "route": ROUTE, "segment": 2, "offset": 30,
                "note": "", "context": {}, "status": None, "issue": None}])
    s.submit("a1", wait=True)
    b = s.listing()[0]
    assert b["queued"] == "a1" and b["status"].startswith("Waiting for internet")
    up[0] = True
    assert s.retry_queued()
    for _ in range(100):
      if s.submitting is None and s.listing()[0]["status"] == "Submitted":
        break
      time.sleep(0.02)
    assert s.listing()[0]["status"] == "Submitted" and not s.listing()[0]["queued"]

  def test_relay_for_drivers_on_the_fork(self):
    relay = {"owner": "benkayuk", "maintainer": "Ben", "url": "https://relay.example/", "key": "k"}
    calls = []
    def server(req, timeout=None):
      body = req.data
      if hasattr(body, "read"):
        read = body.read
        body = b"".join(iter(lambda: read(1 << 16), b""))
      calls.append((req.full_url, dict(req.header_items()), body))
      if "/v1/file" in req.full_url:
        return FakeResponse(200, {"url": "https://github.com/benkayuk/fisker-logs/releases/download/logs/x"})
      return FakeResponse(200, {"number": 12})
    self.segment(3, recording=True)
    other = self.store(server, relay, remote="https://github.com/moistpope/sunnypilot.git")
    assert not other.fork_matches() and other.config_public()["via"] is None
    s = self.store(server, relay)
    assert s.fork_matches() and s.config_public() == {"repo": "", "token": False, "via": "relay", "maintainer": "Ben"}
    w = FaultWatcher(s, s.remote_fn)
    m = w.update("controlsMismatch/immediateDisable", "TAKE CONTROL IMMEDIATELY", "Controls Mismatch", now=1)
    assert m is not None
    os.remove(os.path.join(self.root, f"{ROUTE}--3", "rlog.lock"))
    s.submit(m["id"], wait=True)
    done = s.listing()[0]
    assert done["status"] == "Submitted" and done["issue"] == {"number": 12, "url": None}
    assert calls[0][0] == f"https://relay.example/v1/file?name={ROUTE}--3--rlog.zst&dongle=0123456789abcdef"
    assert all(c[1]["X-report-key"] == "k" for c in calls)
    issue = json.loads(calls[-1][2])
    assert issue["dongle"] == "0123456789abcdef" and "Controls Mismatch" in issue["title"]

  def test_relay_not_deployed_or_refused(self):
    self.segment(3, recording=True)
    s = self.store(relay={"owner": "benkayuk", "url": "", "key": "k"})
    assert not s.fork_matches()
    b = s.add("x")
    with self.assertRaises(PermissionError):
      s.submit(b["id"])
    def refuse(req, timeout=None):
      raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", Message(), io.BytesIO(b'{"error": "forbidden"}'))
    s = self.store(refuse, {"owner": "benkayuk", "url": "https://relay.example", "key": "bad"})
    os.remove(os.path.join(self.root, f"{ROUTE}--3", "rlog.lock"))
    s.submit(b["id"], wait=True)
    assert s.listing()[0]["status"] == "Failed: report relay: HTTP 403 forbidden"

  def test_title_and_context(self):
    b = {"time": 0, "note": "", "localTime": "", "route": ROUTE, "segment": 1, "offset": 3, "bootNanos": 5, "context": {}}
    assert issue_title(b).startswith("Bookmark 1970-01-01")
    ctx = context_from_services({"carState": {"vEgo": 10.0}, "selfdriveState": {"enabled": True, "alertText1": "A", "alertText2": "B"},
                                 "selfdriveStateSP": {"mads": {"active": True}}, "carStateSP": {"takeoverHeld": False}})
    assert ctx == {"speed": "10.0 m/s (36 km/h, 22 mph)", "engaged": "yes", "lateral": "steering", "takeoverHeld": "no", "alert": "A / B"}
    body = issue_body({**b, "context": ctx}, [("f.zst", 2_000_000, "https://u")])
    assert "| Alert | A / B |" in body and "[f.zst](https://u) (2.0 MB)" in body


if __name__ == "__main__":
  unittest.main()
