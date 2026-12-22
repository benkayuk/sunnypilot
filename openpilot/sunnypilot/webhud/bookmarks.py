"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Bookmarks from OceanScape's "mark this moment" button, and submitting one as a GitHub issue.

A bookmark notes the segment being recorded and how far into it, keeps that segment from the deleter (the
same xattr loggerd sets for the comma's own bookmark button, so the two segments before it stay too), and
snapshots what the HUD showed (speed, engagement, the alert). The list is a JSON file beside realdata.

Submitting uploads the bookmarked segment's rlog and qcamera (and the segment before it, when the mark came
in its first 20 s, since a mark usually comes after the thing it marks) as files on one "logs" release of
the repo set in OceanScape, then opens an issue there linking them: the issues API takes no attachments.
Submitting several (a drive's faults) makes one issue. With no internet a submit waits and goes again every
few minutes (the hotspot drops with the car; the comma's home Wi-Fi comes later).

FaultWatcher marks fault disengagements and collision warnings by itself, only while the comma runs a fork of
the issues repo's owner, and OceanScape offers to submit them once the car is parked.

The repo should be private: an rlog holds the drive's GPS track. The token (a fine-grained one, Contents and
Issues write on that repo only) is kept in a file readable by the comma's user only and is never sent back.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

from openpilot.common.swaglog import cloudlog

PRESERVE_ATTR_NAME = "user.preserve"   # system/loggerd/loggerd.h, read by the deleter
PRESERVE_ATTR_VALUE = b"1"
LOCK_NAME = "rlog.lock"                # loggerd keeps this in the segment it's writing
SEGMENT_DIR_RE = re.compile(r"^(?P<route>.+)--(?P<seg>\d+)$")
PREVIOUS_SEGMENT_S = 20.0              # a mark this early in a segment takes the one before it too
MAX_BOOKMARKS = 100
SEGMENT_WAIT_S = 90.0                  # how long a submit waits for the segment to finish recording
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RELEASE_TAG = "logs"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
TIMEOUT_S = 60
UPLOAD_FILES = ("rlog.zst", "rlog.bz2", "rlog", "qcamera.ts")
CONTEXT_SERVICES = ("carState", "selfdriveState", "carStateSP", "controlsState", "gpsLocationExternal")


def boot_nanos() -> int:
  """openpilot's logMonoTime clock."""
  try:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)
  except (AttributeError, OSError):
    return time.monotonic_ns()


def _setxattr(path: str, name: str, value: bytes) -> None:
  try:
    os.setxattr(path, name, value)
  except (AttributeError, OSError):
    from openpilot.system.loggerd.xattr_cache import setxattr
    setxattr(path, name, value)


def _read_json(path: str, default):
  try:
    with open(path) as f:
      return json.load(f)
  except (OSError, ValueError):
    return default


def _write_json(path: str, data, mode: int = 0o644) -> None:
  tmp = f"{path}.tmp"
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
  with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=1)
  os.chmod(tmp, mode)
  os.replace(tmp, path)


class GitHubError(Exception):
  pass


class GitHub:
  """The few REST calls a submit needs, stdlib only."""

  def __init__(self, repo: str, token: str, opener=None):
    self.repo = repo
    self.token = token
    self.open = opener or urllib.request.urlopen

  def _req(self, method: str, url: str, body=None, headers: dict | None = None, length: int | None = None):
    h = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "sunnypilot-webhud"}
    data = body
    if isinstance(body, (dict, list)):
      data = json.dumps(body).encode()
      h["Content-Type"] = "application/json"
    if length is not None:
      h["Content-Length"] = str(length)
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
      with self.open(req, timeout=TIMEOUT_S if length is None else max(TIMEOUT_S, length / 50_000)) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
      try:
        detail = json.loads(e.read() or b"{}")
      except ValueError:
        detail = {}
      return e.code, detail

  def _check(self, status: int, body, what: str):
    if status >= 300:
      msg = (body or {}).get("message") if isinstance(body, dict) else None
      if status in (401, 403):
        msg = f"{msg or 'refused'} (check the token can write Contents and Issues on {self.repo})"
      elif status == 404:
        msg = f"{self.repo} not found, or the token can't see it"
      raise GitHubError(f"{what}: HTTP {status} {msg or ''}".strip())
    return body

  def release(self) -> dict:
    status, body = self._req("GET", f"{API}/repos/{self.repo}/releases/tags/{RELEASE_TAG}")
    if status == 200:
      return body
    if status != 404:
      self._check(status, body, "finding the logs release")
    status, body = self._req("POST", f"{API}/repos/{self.repo}/releases", {
      "tag_name": RELEASE_TAG, "name": "Logs", "body": "Drive logs submitted from OceanScape bookmarks. Each issue links its own files.",
    })
    if status == 422:
      raise GitHubError(f"couldn't make the logs release in {self.repo}: it needs at least one commit (add a README)")
    return self._check(status, body, "making the logs release")

  def upload(self, release: dict, path: str, name: str, progress=None) -> str:
    """The file's download URL; a file already there under that name is reused."""
    for a in release.get("assets") or []:
      if a.get("name") == name:
        return a["browser_download_url"]
    size = os.path.getsize(path)
    with open(path, "rb") as f:
      reader = _CountingReader(f, progress)
      status, body = self._req("POST", f"{UPLOADS}/repos/{self.repo}/releases/{release['id']}/assets?name={name}", reader,
                               {"Content-Type": "application/octet-stream"}, length=size)
    if status == 422:   # uploaded by an earlier try that lost its answer
      status, body = self._req("GET", f"{API}/repos/{self.repo}/releases/{release['id']}/assets?per_page=100")
      for a in self._check(status, body, "listing the release's files"):
        if a.get("name") == name:
          return a["browser_download_url"]
    return self._check(status, body, f"uploading {name}")["browser_download_url"]

  def issue(self, title: str, body: str) -> dict:
    status, out = self._req("POST", f"{API}/repos/{self.repo}/issues", {"title": title, "body": body})
    return self._check(status, out, "opening the issue")


class _CountingReader:
  def __init__(self, f, progress):
    self.f = f
    self.progress = progress

  def read(self, n: int = -1) -> bytes:
    b = self.f.read(n)
    if b and self.progress:
      self.progress(len(b))
    return b


RELAY_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay", "relay.json")


def load_relay(path: str = RELAY_CONFIG) -> dict:
  """This fork's report relay (relay/relay.json): {owner, maintainer, url, key}; url empty until it's deployed."""
  r = _read_json(path, {})
  return r if isinstance(r, dict) else {}


class Relay:
  """Reports through the fork owner's relay (relay/worker.js), which holds the repo's token: for any driver on the
  fork, with no GitHub account. Same calls as GitHub."""

  def __init__(self, url: str, key: str, dongle: str, opener=None):
    self.url = url.rstrip("/")
    self.key = key
    self.dongle = dongle
    self.open = opener or urllib.request.urlopen

  def _post(self, path: str, data, headers: dict, length: int | None = None):
    h = {"X-Report-Key": self.key, "User-Agent": "sunnypilot-webhud", **headers}
    if length is not None:
      h["Content-Length"] = str(length)
    req = urllib.request.Request(self.url + path, data=data, headers=h, method="POST")
    try:
      with self.open(req, timeout=TIMEOUT_S if length is None else max(TIMEOUT_S, length / 50_000)) as r:
        return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
      try:
        msg = json.loads(e.read() or b"{}").get("error")
      except ValueError:
        msg = None
      raise GitHubError(f"report relay: HTTP {e.code} {msg or ''}".strip()) from None

  def release(self) -> dict:
    return {"id": None, "assets": []}

  def upload(self, release: dict, path: str, name: str, progress=None) -> str:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
      out = self._post(f"/v1/file?name={name}&dongle={self.dongle}", _CountingReader(f, progress),
                       {"Content-Type": "application/octet-stream"}, length=size)
    return out["url"]

  def issue(self, title: str, body: str) -> dict:
    out = self._post("/v1/issue", json.dumps({"title": title, "body": body, "dongle": self.dongle}).encode(),
                     {"Content-Type": "application/json"})
    return {"number": out.get("number"), "html_url": None}


class Bookmarks:
  def __init__(self, log_root: str, store_dir: str | None = None, github_factory=GitHub, relay_factory=Relay,
               relay: dict | None = None, remote_fn=None, dongle_fn=None):
    self.log_root = log_root.rstrip("/")
    store_dir = store_dir or os.path.dirname(self.log_root)
    self.path = os.path.join(store_dir, "webhud_bookmarks.json")
    self.config_path = os.path.join(store_dir, "webhud_github.json")
    self.github_factory = github_factory
    self.relay_factory = relay_factory
    self.relay = load_relay() if relay is None else relay
    self.remote_fn = remote_fn or str
    self.dongle_fn = dongle_fn or str
    self.lock = threading.Lock()
    self.submitting: set[str] | None = None

  # ---- storage ----------------------------------------------------------------------------------------------
  def _load(self) -> list[dict]:
    data = _read_json(self.path, [])
    return data if isinstance(data, list) else []

  def _save(self, items: list[dict]) -> None:
    _write_json(self.path, items[-MAX_BOOKMARKS:])

  def _update(self, bid: str, **fields) -> dict | None:
    with self.lock:
      items = self._load()
      for b in items:
        if b["id"] == bid:
          b.update(fields)
          self._save(items)
          return b
    return None

  def config(self) -> dict:
    c = _read_json(self.config_path, {})
    return c if isinstance(c, dict) else {}

  def config_public(self) -> dict:
    c = self.config()
    via = self._via()
    return {"repo": c.get("repo") or "", "token": bool(c.get("token")), "via": via,
            "maintainer": (self.relay.get("maintainer") or self.relay.get("owner")) if via == "relay" else None}

  def set_config(self, repo: str | None = None, token: str | None = None) -> dict:
    c = self.config()
    if repo is not None:
      repo = repo.strip().removeprefix("https://github.com/").strip("/")
      if repo and not REPO_RE.match(repo):
        raise ValueError("repo must be owner/name")
      c["repo"] = repo
    if token is not None:
      token = token.strip()
      if token and (len(token) > 255 or not re.match(r"^[A-Za-z0-9_]+$", token)):
        raise ValueError("that doesn't look like a GitHub token")
      c["token"] = token
    _write_json(self.config_path, c, 0o600)
    return self.config_public()

  # ---- segments ----------------------------------------------------------------------------------------------
  def recording_segment(self) -> str | None:
    """The segment loggerd is writing (it holds rlog.lock), newest first if there are stale locks."""
    try:
      entries = [e for e in os.scandir(self.log_root) if e.is_dir() and SEGMENT_DIR_RE.match(e.name)]
    except OSError:
      return None
    locked = []
    for e in entries:
      try:
        locked.append((os.stat(os.path.join(e.path, LOCK_NAME)).st_mtime, e.name))
      except OSError:
        pass
    return max(locked)[1] if locked else None

  def _segment_files(self, segment: str) -> list[str]:
    d = os.path.join(self.log_root, segment)
    out, have_rlog = [], False
    for name in UPLOAD_FILES:
      p = os.path.join(d, name)
      if name.startswith("rlog"):
        if have_rlog or not os.path.isfile(p):
          continue
        have_rlog = True
      if os.path.isfile(p):
        out.append(p)
    return out

  def _segments_for(self, b: dict) -> list[str]:
    segs = [f"{b['route']}--{b['segment']}"]
    if b.get("offset", 99) < PREVIOUS_SEGMENT_S and b["segment"] > 0:
      segs.insert(0, f"{b['route']}--{b['segment'] - 1}")
    return segs

  def _recording(self, segment: str) -> bool:
    return os.path.exists(os.path.join(self.log_root, segment, LOCK_NAME))

  # ---- whose drives get fault bookmarks -------------------------------------------------------------------------
  @staticmethod
  def _owner(remote: str | None) -> str:
    m = re.search(r"github\.com[:/]+([^/]+)/", remote or "")
    return m.group(1).lower() if m else ""

  def _via(self, remote: str | None = None) -> str | None:
    """How a report goes: "github" with a repo and token set here, else "relay" when the comma runs a fork of the
    relay's owner (relay/relay.json) and the relay is deployed, else nowhere."""
    c = self.config()
    if c.get("repo") and c.get("token"):
      return "github"
    owner = (self.relay.get("owner") or "").lower()
    if self.relay.get("url") and self.relay.get("key") and owner and self._owner(self.remote_fn() if remote is None else remote) == owner:
      return "relay"
    return None

  def fork_matches(self, remote: str | None = None) -> bool:
    """Faults are only marked and offered for submitting on the reports' owner's own fork: the comma's git remote's
    owner is the owner of the issues repo set here (benkayuk/sunnypilot -> benkayuk/fisker-logs), or, with none set,
    of this fork's relay."""
    remote = self.remote_fn() if remote is None else remote
    via = self._via(remote)
    if via == "github":
      return bool(self._owner(remote)) and self._owner(remote) == self.config()["repo"].split("/")[0].lower()
    return via == "relay"

  def _transport(self):
    via = self._via()
    if via == "github":
      c = self.config()
      return self.github_factory(c["repo"], c["token"])
    if via == "relay":
      return self.relay_factory(self.relay["url"], self.relay["key"], (self.dongle_fn() or "0" * 16)[:16])
    raise PermissionError("set the GitHub repo and token first")

  # ---- API ------------------------------------------------------------------------------------------------------
  def add(self, note: str = "", local_time: str = "", context: dict | None = None, auto: bool = False, fault: str = "") -> dict:
    segment = self.recording_segment()
    m = SEGMENT_DIR_RE.match(segment) if segment is not None else None
    if segment is None or m is None:
      raise LookupError("the comma isn't recording a drive")
    seg_dir = os.path.join(self.log_root, segment)
    try:
      started = os.stat(os.path.join(seg_dir, LOCK_NAME)).st_mtime
    except OSError:
      started = time.time()  # noqa: TID251 (wall clock, like the lock file's mtime)
    try:
      _setxattr(seg_dir, PRESERVE_ATTR_NAME, PRESERVE_ATTR_VALUE)
    except OSError:
      cloudlog.exception(f"webhud: couldn't preserve {segment}")
    now = time.time()  # noqa: TID251
    b = {
      "id": uuid.uuid4().hex[:12], "time": now, "localTime": str(local_time)[:64], "bootNanos": boot_nanos(),
      "route": m.group("route"), "segment": int(m.group("seg")), "offset": round(max(0.0, now - started), 1),
      "note": str(note)[:2000], "context": context or {}, "status": None, "issue": None,
      "auto": bool(auto), "fault": str(fault)[:200], "dismissed": False, "queued": None,
    }
    with self.lock:
      items = self._load()
      items.append(b)
      self._save(items)
    cloudlog.warning(f"webhud: bookmark {b['id']} at {segment} +{b['offset']} s{' fault ' + fault if auto else ''}")
    return b

  def listing(self) -> list[dict]:
    items = self._load()
    for b in items:
      segs = self._segments_for(b)
      b["files"] = [os.path.basename(p) for s in segs for p in self._segment_files(s)]
      b["size"] = sum(os.path.getsize(p) for s in segs for p in self._segment_files(s))
      b["recording"] = any(self._recording(s) for s in segs)
      b["submitting"] = self.submitting is not None and b["id"] in self.submitting
    return list(reversed(items))

  def delete(self, bid: str) -> bool:
    with self.lock:
      items = self._load()
      kept = [b for b in items if b["id"] != bid]
      self._save(kept)
    return len(kept) != len(items)

  def dismiss(self, ids: list[str]) -> int:
    """Not now: the drive-end prompt doesn't offer these again (they stay listed)."""
    n = 0
    with self.lock:
      items = self._load()
      for b in items:
        if b["id"] in ids:
          b["dismissed"] = True
          n += 1
      self._save(items)
    return n

  def submit(self, ids, note: str | None = None, wait: bool = False) -> list[dict]:
    """One issue for the given bookmarks (one, or a drive's faults), with every segment they need."""
    ids = [ids] if isinstance(ids, str) else [str(i) for i in ids]
    transport = self._transport()
    with self.lock:
      if self.submitting is not None:
        raise RuntimeError("another bookmark is being submitted")
      found = [b for b in self._load() if b["id"] in ids]
      if not found:
        raise KeyError(ids[0] if ids else "")
      self.submitting = {b["id"] for b in found}
    if note is not None:
      self._update(found[0]["id"], note=str(note)[:2000])
    marks = []
    for b in found:
      marks.append(self._update(b["id"], status="Waiting to start", dismissed=True, queued=None) or b)
    t = threading.Thread(target=self._submit, args=(marks, transport), name="webhud-bookmark-submit", daemon=True)
    t.start()
    if wait:
      t.join()
    return marks

  def retry_queued(self) -> bool:
    """Submissions that found no internet go again (from the monitor, every RETRY_S): the hotspot drops with the
    car, the comma's home Wi-Fi comes later."""
    groups: dict[str, list[str]] = {}
    for b in self._load():
      if b.get("queued"):
        groups.setdefault(b["queued"], []).append(b["id"])
    for ids in groups.values():
      try:
        self.submit(ids)
        return True
      except (RuntimeError, PermissionError, KeyError):
        return False
    return False

  def _update_all(self, ids, **fields) -> None:
    for bid in ids:
      self._update(bid, **fields)

  def _submit(self, marks: list[dict], gh) -> None:
    ids = [b["id"] for b in marks]
    try:
      segs = sorted({s for b in marks for s in self._segments_for(b)}, key=_segment_key)
      deadline = time.monotonic() + SEGMENT_WAIT_S
      while any(self._recording(s) for s in segs) and time.monotonic() < deadline:
        self._update_all(ids, status="Waiting for the segment to finish recording")
        time.sleep(2)
      files = [(s, p) for s in segs for p in self._segment_files(s)]
      if not files:
        raise GitHubError("the segments' files are gone")
      self._update_all(ids, status="Preparing")
      release = gh.release()
      total = sum(os.path.getsize(p) for _, p in files)
      sent = [0]
      last = [0.0]

      def progress(n: int) -> None:
        sent[0] += n
        if time.monotonic() - last[0] > 1:
          last[0] = time.monotonic()
          self._update_all(ids, status=f"Uploading {sent[0] * 100 // max(1, total)}%")

      links = []
      for seg, p in files:
        name = f"{seg}--{os.path.basename(p)}"
        url = gh.upload(release, p, name, progress)
        links.append((name, os.path.getsize(p), url))
      self._update_all(ids, status="Opening the issue")
      issue = gh.issue(issue_title(marks), issue_body(marks, links))
      self._update_all(ids, status="Submitted", issue={"number": issue.get("number"), "url": issue.get("html_url")})
      cloudlog.warning(f"webhud: bookmarks {ids} submitted as {issue.get('html_url')}")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
      if isinstance(e, urllib.error.HTTPError):
        cloudlog.exception(f"webhud: bookmarks {ids} submit failed")
        self._update_all(ids, status=f"Failed: {e}")
      else:   # no internet: try again later, as one issue still
        self._update_all(ids, status="Waiting for internet (tries again every few minutes)", queued=ids[0])
    except Exception as e:
      cloudlog.exception(f"webhud: bookmarks {ids} submit failed")
      self._update_all(ids, status=f"Failed: {e}")
    finally:
      self.submitting = None


class FaultWatcher:
  """Marks the moments sunnypilot disengaged for a fault or warned of a collision, from selfdriveState: an alert of
  type softDisable or immediateDisable (Controls Mismatch, Steering Temporarily Unavailable, System Lagging, ...) or a
  collision warning. One mark per FAULT_GAP_S (a fault's alerts run on), at most MAX_AUTO_PER_DRIVE a drive. Only
  on the owner's own fork (Bookmarks.fork_matches), checked on each new fault."""

  def __init__(self, store: Bookmarks, remote_fn, context_fn=None):
    self.store = store
    self.remote_fn = remote_fn
    self.context_fn = context_fn or dict
    self.last_type = ""
    self.last_mark = -1e9
    self.route = None
    self.count = 0

  @staticmethod
  def is_fault(alert_type: str) -> bool:
    name, _, et = (alert_type or "").partition("/")
    return et in ("softDisable", "immediateDisable") or name in COLLISION_EVENTS

  def update(self, alert_type: str, text1: str, text2: str, now: float | None = None) -> dict | None:
    now = time.monotonic() if now is None else now
    new = alert_type != self.last_type
    self.last_type = alert_type
    if not (new and self.is_fault(alert_type)) or now - self.last_mark < FAULT_GAP_S:
      return None
    try:
      if not self.store.fork_matches(self.remote_fn()):
        return None
      seg = self.store.recording_segment()
      route = seg.rpartition("--")[0] if seg else None
      if route != self.route:
        self.route, self.count = route, 0
      if seg is None or self.count >= MAX_AUTO_PER_DRIVE:
        return None
      fault = " / ".join(t for t in (text1, text2) if t) or alert_type
      ctx = dict(self.context_fn() or {})
      ctx["alert"] = fault
      ctx["event"] = alert_type
      mark = self.store.add(f"Fault: {fault}", "", ctx, auto=True, fault=fault)
      self.last_mark = now
      self.count += 1
      return mark
    except Exception:
      cloudlog.exception("webhud: fault bookmark failed")
      return None


COLLISION_EVENTS = ("fcw", "stockFcw", "stockAeb")
FAULT_GAP_S = 30.0
MAX_AUTO_PER_DRIVE = 10
RETRY_S = 180.0


def _segment_key(seg: str):
  route, _, n = seg.rpartition("--")
  return route, int(n) if n.isdigit() else 0


def issue_title(marks) -> str:
  marks = [marks] if isinstance(marks, dict) else marks
  b = marks[0]
  when = b.get("localTime") or time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(b["time"]))
  faults = [m["fault"] for m in marks if m.get("auto") and m.get("fault")]
  note = " ".join((b.get("note") or "").split())
  if b.get("auto") and faults:
    more = f" (+{len(faults) - 1} more)" if len(faults) > 1 else ""
    return f"{when}: {faults[0][:70]}{more}"
  return f"{when}: {note[:80]}" if note else f"Bookmark {when}"


def _mb(n: int) -> str:
  return f"{n / 1e6:.1f} MB"


def _moment_rows(b: dict) -> list[str]:
  utc = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(b["time"]))
  rows = [
    "| | |", "|---|---|",
    f"| When | {b.get('localTime') or ''} ({utc}) |",
    f"| Route | `{b['route']}` |",
    f"| Segment | {b['segment']}, {b['offset']:.0f} s in |",
    f"| Boot time | {b['bootNanos']} ns (logMonoTime clock) |",
  ]
  ctx = b.get("context") or {}
  for key, label in (("speed", "Speed"), ("engaged", "Engaged"), ("lateral", "Steering"), ("autospeed", "Autospeed"),
                     ("takeoverHeld", "Takeover held"), ("alert", "Alert"), ("event", "Event")):
    if ctx.get(key) not in (None, ""):
      rows.append(f"| {label} | {ctx[key]} |")
  return rows


def issue_body(marks, links: list[tuple[str, int, str]]) -> str:
  marks = [marks] if isinstance(marks, dict) else marks
  lines = [(marks[0].get("note") or "_No note._").strip(), ""]
  if len(marks) == 1:
    lines += _moment_rows(marks[0])
  else:
    for i, b in enumerate(marks, 1):
      lines += [f"### {i}. {b.get('fault') or b.get('note') or 'Bookmark'}", ""] + _moment_rows(b) + [""]
  lines += ["", "**Files** (download needs access to this repo):", ""]
  lines += [f"- [{name}]({url}) ({_mb(size)})" for name, size, url in links]
  return "\n".join(lines) + "\n"


def context_from_services(services: dict) -> dict:
  """What the HUD was showing, from the stream's latest compact services."""
  cs = services.get("carState") or {}
  ss = services.get("selfdriveState") or {}
  sp = services.get("carStateSP") or {}
  mads = (services.get("selfdriveStateSP") or {}).get("mads") or {}
  out = {}
  v = cs.get("vEgo")
  if isinstance(v, (int, float)):
    out["speed"] = f"{v:.1f} m/s ({v * 3.6:.0f} km/h, {v * 2.237:.0f} mph)"
  if "enabled" in ss:
    out["engaged"] = "yes" if ss.get("enabled") else "no"
  if "active" in mads:
    out["lateral"] = "steering" if mads.get("active") else "off"
  if "takeoverHeld" in sp:
    out["takeoverHeld"] = "yes" if sp.get("takeoverHeld") else "no"
  alert = " / ".join(t for t in (ss.get("alertText1"), ss.get("alertText2")) if t)
  if alert:
    out["alert"] = alert
  return out
