import io
import json
import os
import tempfile
import unittest
import urllib.error

from openpilot.sunnypilot.webhud import bookmarks as bm
from openpilot.sunnypilot.webhud.bookmarks import Bookmarks, GitHub, context_from_services, issue_body, issue_title

ROUTE = "0000002a--07c7b455da"


class FakeResponse(io.BytesIO):
  def __init__(self, status: int, body):
    super().__init__(json.dumps(body).encode())
    self.status = status

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False


class FakeGitHubServer:
  """Answers the calls GitHub makes, recording them."""

  def __init__(self, release_exists: bool = False):
    self.calls = []
    self.release_exists = release_exists
    self.assets = []

  def __call__(self, req, timeout=None):
    body = req.data
    if hasattr(body, "read"):
      body = b"".join(iter(lambda: body.read(1 << 16), b""))
    self.calls.append((req.get_method(), req.full_url, body, dict(req.header_items())))
    url, method = req.full_url, req.get_method()
    if url.endswith("/releases/tags/logs"):
      if not self.release_exists:
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b'{"message": "Not Found"}'))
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
    self._setxattr = bm._setxattr
    bm._setxattr = lambda path, name, value: self.preserved.append(os.path.basename(path))
    bm.SEGMENT_WAIT_S = 0.0

  def tearDown(self):
    bm._setxattr = self._setxattr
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

  def store(self, server=None) -> Bookmarks:
    factory = (lambda repo, token: GitHub(repo, token, opener=server)) if server else GitHub
    return Bookmarks(self.root, github_factory=factory)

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
    listed = s.list()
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
    assert out == {"repo": "benkayuk/fisker-logs", "token": True}
    assert os.stat(s.config_path).st_mode & 0o077 == 0
    assert "github_pat" not in json.dumps(s.config_public())

  def test_submit_uploads_and_opens_issue(self):
    self.segment(4)
    self.segment(5, recording=True)
    server = FakeGitHubServer()
    s = self.store(server)
    s.set_config(repo="o/r", token="tok")
    b = s.add("pulled left", "20 Dec 22:50")
    b = s._update(b["id"], offset=5.0)   # early in segment 5: segment 4 goes too
    os.remove(os.path.join(self.root, f"{ROUTE}--5", "rlog.lock"))
    s.submit(b["id"], wait=True)
    done = s.list()[0]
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
    assert s.list()[0]["status"] == "Submitted"
    posted = [c[1] for c in server.calls if c[0] == "POST"]
    assert not any(u.endswith("/releases") for u in posted)
    assert sum("rlog.zst" in u for u in posted) == 0   # already there
    assert "https://x/old" in json.loads(server.calls[-1][2])["body"]

  def test_submit_failure_is_reported(self):
    self.segment(2)
    def refuse(req, timeout=None):
      raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"message": "Bad credentials"}'))
    s = self.store(refuse)
    s.set_config(repo="o/r", token="tok")
    with s.lock:
      s._save([{"id": "a1", "time": 0, "localTime": "", "bootNanos": 1, "route": ROUTE, "segment": 2, "offset": 30,
                "note": "", "context": {}, "status": None, "issue": None}])
    s.submit("a1", wait=True)
    status = s.list()[0]["status"]
    assert status.startswith("Failed:") and "Bad credentials" in status, status
    assert s.submitting is None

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
