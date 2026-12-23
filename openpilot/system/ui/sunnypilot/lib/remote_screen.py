"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

The comma's screen for a viewer elsewhere, and its touches back: the UI's half (RemoteScreen) and the other
process's (RemoteScreenClient; sunnypilot/webhud/screen.py serves it to the car's screen).

The client asks for the screen over a datagram socket and keeps asking. While it does, the UI copies what it has
drawn into shared memory, at most FRAME_FPS times a second; with nobody asking it costs the UI one comparison a
frame. Touches come over the same socket and join the touch panel's own events, so every widget sees them as it
sees a finger. A finger on the panel itself always wins: it ends a remote touch, and none starts while it's down.
"""
import json
import mmap
import os
import socket
import struct
import threading
import time
from collections.abc import Callable
from typing import NamedTuple

import numpy as np

from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog

FRAME_FPS = 20
MAX_WIDTH = 1080        # a wider screen (the comma 3's) goes at a whole fraction of its size
WANTED_S = 2.0          # the client asks at least this often, or the UI stops copying
TOUCH_TIMEOUT_S = 1.0   # a held touch is repeated by the client; this long without one, the link is gone
RELAY_LAG_MAX_S = 0.5   # touch times older than this are taken as now

HEADER = struct.Struct("<IIIII")   # sequence (odd while it's written), frame, width, height, awake
HEADER_BYTES = 64


def _paths(folder: str | None) -> tuple[str, str]:
  folder = folder or Paths.shm_path()
  return os.path.join(folder, "ui_remote_screen"), os.path.join(folder, "ui_remote_screen.sock")


class RemoteTouch(NamedTuple):
  x: float       # 0 to 1 across the screen
  y: float
  pressed: bool
  released: bool
  t: float       # time.monotonic()
  canceled: bool = False


class RemoteScreen:
  """In the UI. on_touch gets each RemoteTouch on the listener's thread and returns False to turn it down."""

  def __init__(self, on_touch: Callable[[RemoteTouch], bool], folder: str | None = None):
    self._shm_path, self._sock_path = _paths(folder)
    self._on_touch = on_touch
    self._wanted_until = 0.0
    self._next_frame_t = 0.0
    self._map: mmap.mmap | None = None
    self._shape: tuple[int, int] | None = None
    self._seq = 0
    self._frame = 0
    self._down: tuple[float, float] | None = None
    self._lock = threading.Lock()
    self._lag = 0.0   # this clock less the client's, during a touch
    self._last_touch_t = 0.0
    self._sock: socket.socket | None = None

  def start(self) -> None:
    try:
      if os.path.exists(self._sock_path):
        os.unlink(self._sock_path)
      self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
      self._sock.bind(self._sock_path)
      os.chmod(self._sock_path, 0o600)
    except OSError:
      cloudlog.exception("remote screen: no socket")
      self._sock = None
      return
    threading.Thread(target=self._listen, args=(self._sock,), name="ui-remote-screen", daemon=True).start()

  def close(self) -> None:
    sock, self._sock = self._sock, None
    if sock is not None:
      sock.close()
      try:
        os.unlink(self._sock_path)
      except OSError:
        pass

  # the screen ---------------------------------------------------------------------
  def wants_frame(self, now: float) -> bool:
    return now < self._wanted_until and now >= self._next_frame_t

  def publish(self, screen: np.ndarray, now: float) -> None:
    """The screen as raylib has it: RGBA, rows from the bottom up."""
    # keep to the rate on average, whatever the display's own
    self._next_frame_t = max(self._next_frame_t + 1 / FRAME_FPS, now)
    step = max(1, round(screen.shape[1] / MAX_WIDTH))
    try:
      self._write(screen[::step, ::step], True)
    except (OSError, ValueError):
      cloudlog.exception("remote screen: frame")
      self._wanted_until = 0.0

  def asleep(self, now: float) -> None:
    """The display is off and nothing is drawn."""
    if self.wants_frame(now):
      self._next_frame_t = now + 1 / FRAME_FPS
      if self._map is None:
        self._open(1, 1)
      self._write(None, False)

  def _write(self, screen: np.ndarray | None, awake: bool) -> None:
    if screen is not None and (self._map is None or self._shape != screen.shape[:2]):
      self._open(screen.shape[0], screen.shape[1])
    assert self._map is not None and self._shape is not None
    h, w = self._shape
    self._seq = (self._seq + 1) & 0xffffffff
    HEADER.pack_into(self._map, 0, self._seq, self._frame, w, h, awake)
    if screen is not None:
      self._frame = (self._frame + 1) & 0xffffffff
      np.copyto(np.frombuffer(self._map, np.uint8, h * w * 4, HEADER_BYTES).reshape(h, w, 4), screen)
    self._seq = (self._seq + 1) & 0xffffffff
    HEADER.pack_into(self._map, 0, self._seq, self._frame, w, h, awake)

  def _open(self, h: int, w: int) -> None:
    # a new file each time: a client still on the old one keeps a whole mapping until it looks again
    size = HEADER_BYTES + h * w * 4
    tmp = f"{self._shm_path}.{os.getpid()}"
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
      os.ftruncate(fd, size)
      self._map = mmap.mmap(fd, size)
    finally:
      os.close(fd)
    os.replace(tmp, self._shm_path)
    self._shape = (h, w)

  # touches ------------------------------------------------------------------------
  def _listen(self, sock: socket.socket) -> None:
    sock.settimeout(TOUCH_TIMEOUT_S)
    while self._sock is sock:
      try:
        self._message(json.loads(sock.recv(4096)))
      except TimeoutError:
        self.cancel()
      except OSError:
        break
      except (ValueError, TypeError, KeyError, AttributeError):
        continue

  def _message(self, msg: dict) -> None:
    now = time.monotonic()
    if msg["type"] == "want":
      self._wanted_until = now + WANTED_S
      if now - self._last_touch_t > TOUCH_TIMEOUT_S:
        self.cancel()
    elif msg["type"] == "cancel":
      self.cancel()
    elif msg["type"] == "touch":
      self.touch(msg["phase"], float(msg["x"]), float(msg["y"]), float(msg["t"]), now)

  def touch(self, phase: str, x: float, y: float, t: float, now: float) -> None:
    """phase: down, move (repeated while it's held still) or up."""
    if phase not in ("down", "move", "up") or not (0 <= x <= 1 and 0 <= y <= 1):   # NaN too
      return
    with self._lock:
      if phase == "down":
        if self._down is not None:
          return
        self._lag = now - t
      elif self._down is None:   # ended here already: a finger on the panel, or a gap in the link
        return
      # as far apart as they were made, however they came over the network
      self._lag = min(self._lag, now - t)
      made = min(now, max(t + self._lag, now - RELAY_LAG_MAX_S))
      taken = self._on_touch(RemoteTouch(x, y, phase == "down", phase == "up", made))
      self._down = (x, y) if taken and phase != "up" else None
      self._last_touch_t = now

  def cancel(self) -> None:
    """The touch ends where it can't press anything."""
    with self._lock:
      if self._down is not None:
        x, y = self._down
        self._down = None
        self._on_touch(RemoteTouch(x, y, False, True, time.monotonic(), canceled=True))


class RemoteScreenClient:
  """In the process that serves the screen."""

  def __init__(self, folder: str | None = None):
    self._shm_path, self._sock_path = _paths(folder)
    self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    self._sock.setblocking(False)
    self._map: mmap.mmap | None = None
    self._inode = 0

  def send(self, msg: dict) -> bool:
    """False without a UI to take it."""
    try:
      self._sock.sendto(json.dumps(msg).encode(), self._sock_path)
      return True
    except OSError:
      return False

  def read(self) -> tuple[int, bool, np.ndarray] | None:
    """(frame number, awake, RGBA rows from the bottom up), or None before there is one."""
    try:
      inode = os.stat(self._shm_path).st_ino
      if self._map is None or inode != self._inode:
        with open(self._shm_path, "rb") as f:
          self._map = mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ)
          self._inode = os.fstat(f.fileno()).st_ino
    except (OSError, ValueError):
      return None
    for _ in range(5):
      seq, frame, w, h, awake = HEADER.unpack_from(self._map, 0)
      if not seq % 2 and w and h:
        pixels = np.frombuffer(self._map, np.uint8, h * w * 4, HEADER_BYTES).reshape(h, w, 4).copy()
        if HEADER.unpack_from(self._map, 0)[0] == seq:
          return frame, bool(awake), pixels
      time.sleep(0.001)
    return None

  def close(self) -> None:
    self._sock.close()
