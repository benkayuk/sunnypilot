"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

The comma's own screen on the car's (`/screen`): the picture the UI has drawn, as JPEGs, and touches back to it,
which it takes as it takes a finger (system/ui/sunnypilot/lib/remote_screen.py is the UI's side).

Only for a device whose key may log in to the comma over SSH (GithubSshKeys; `/api/ssh/authorize` puts the
Oceanfront View app's there, never while the car is moving): it signs this connection's nonce with that key. A touch
can do what a finger can, and the picture can show a password being typed, so neither goes to anyone else.

Server -> page:
  text    {type: hello, nonce}
          {type: ready} | {type: denied, message}     the answer to auth; the socket closes after a denial
          {type: state, state: on | asleep | unavailable}    asleep: the display is off, a touch wakes it
  binary  a JPEG of the screen, when it has changed, at most 20 a second
Page -> server:
  {type: auth, publicKey, signature}     an OpenSSH public key line, and the base64 DER signature (SHA-256) of
                                         SIGN_PREFIX + nonce
  {type: touch, phase: down | move | up, x, y, t}    0 to 1 across the screen; t in ms, the page's clock. A held
                                         touch is repeated a few times a second, or it's let go
  {type: cancel}
  {type: ping}                           answered with {type: pong}
"""
import base64
import json
import os
import queue
import secrets
import subprocess
import threading
import time
from collections import deque

import numpy as np

from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.webhud.websocket import WebSocket
from openpilot.system.ui.sunnypilot.lib.remote_screen import FRAME_FPS, RemoteScreenClient

SIGN_PREFIX = "oceanfront-view comma screen\n"
WANT_PERIOD_S = 0.5
UNAVAILABLE_S = 2.0       # no picture from the UI for this long
QUICK_S = 2.0             # after a touch, frames don't wait for the next one in the encoder
JPEG_QUALITY = "3"        # ffmpeg's -q:v, 2 (best) to 31
JPEG_END = b"\xff\xd9"


def verify(public_key: bytes, signature: bytes, nonce: str) -> bool:
  """Whether `signature` is SIGN_PREFIX + nonce signed by the SSH public key line."""
  from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
  from cryptography.hazmat.primitives.asymmetric import ec
  from cryptography.hazmat.primitives.hashes import SHA256
  from cryptography.hazmat.primitives.serialization import load_ssh_public_key
  try:
    key = load_ssh_public_key(public_key)
    if not isinstance(key, ec.EllipticCurvePublicKey):   # what the app makes
      return False
    key.verify(signature, (SIGN_PREFIX + nonce).encode(), ec.ECDSA(SHA256()))
    return True
  except (InvalidSignature, UnsupportedAlgorithm, ValueError):
    return False


class JpegEncoder:
  """Frames of one size through ffmpeg. It gives a frame back when the next one goes in, so `push` can follow a
  frame with itself: on_jpeg gets each one once."""

  def __init__(self, width: int, height: int, on_jpeg):
    self.size = (width, height)
    self._on_jpeg = on_jpeg
    self._repeats: queue.SimpleQueue[bool] = queue.SimpleQueue()
    try:
      import ffmpeg
      binary = os.path.join(ffmpeg.BIN_DIR, "ffmpeg")
    except ImportError:
      binary = "ffmpeg"
    self._proc = subprocess.Popen([
      binary, "-v", "error", "-nostats", "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer", "-threads", "1",
      "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}", "-r", str(FRAME_FPS), "-i", "pipe:0",
      "-fps_mode", "passthrough", "-threads", "1", "-c:v", "mjpeg", "-pix_fmt", "yuvj444p", "-q:v", JPEG_QUALITY,
      "-flush_packets", "1", "-f", "rawvideo", "pipe:1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    self._reader = threading.Thread(target=self._read, name="webhud-screen-jpeg", daemon=True)
    self._reader.start()

  def push(self, pixels: np.ndarray, repeat: bool = False) -> None:
    assert self._proc.stdin is not None
    self._repeats.put(repeat)
    self._proc.stdin.write(pixels.tobytes())
    self._proc.stdin.flush()

  def _read(self) -> None:
    assert self._proc.stdout is not None
    buf = b""
    while data := os.read(self._proc.stdout.fileno(), 1 << 20):
      buf += data
      while (end := buf.find(JPEG_END)) >= 0:   # inside a JPEG's data 0xff is always followed by 0
        jpeg, buf = buf[:end + 2], buf[end + 2:]
        if not self._repeats.get():
          self._on_jpeg(jpeg)

  def close(self) -> None:
    self._on_jpeg = lambda jpeg: None
    try:
      self._proc.kill()
      self._proc.wait(2)
      self._reader.join(2)
      for pipe in (self._proc.stdin, self._proc.stdout):
        if pipe is not None:
          pipe.close()
    except (OSError, subprocess.TimeoutExpired):
      pass


class ScreenViewer:
  """One /screen socket. Only the newest picture waits for a slow link."""

  def __init__(self, ws: WebSocket):
    self.ws = ws
    self.alive = True
    self._texts: deque[str] = deque()
    self._jpeg: bytes | None = None
    self._cv = threading.Condition()
    threading.Thread(target=self._sender, name="webhud-screen-send", daemon=True).start()

  def push_text(self, msg: dict) -> None:
    with self._cv:
      self._texts.append(json.dumps(msg))
      self._cv.notify()

  def push_jpeg(self, jpeg: bytes) -> None:
    with self._cv:
      self._jpeg = jpeg
      self._cv.notify()

  def _sender(self) -> None:
    while self.alive:
      with self._cv:
        while self.alive and not self._texts and self._jpeg is None:
          self._cv.wait(1.0)
        text = self._texts.popleft() if self._texts else None
        jpeg = None
        if text is None:
          jpeg, self._jpeg = self._jpeg, None
      try:
        if text is not None:
          self.ws.send_text(text)
        elif jpeg is not None:
          self.ws.send_binary(jpeg)
      except Exception:
        self.close()

  def close(self) -> None:
    self.alive = False
    with self._cv:
      self._cv.notify()
    self.ws.close()


class ScreenHub:
  """Asks the UI for its screen while anyone watches, and passes on the touches of one viewer at a time."""

  def __init__(self, folder: str | None = None):
    self._folder = folder
    self._viewers: set[ScreenViewer] = set()
    self._lock = threading.Lock()
    self._thread: threading.Thread | None = None
    self._client: RemoteScreenClient | None = None
    self._toucher: ScreenViewer | None = None
    self._touched_t = 0.0
    self._state: str | None = None
    self._jpeg: bytes | None = None

  def add(self, viewer: ScreenViewer) -> None:
    with self._lock:
      if self._state is not None:
        viewer.push_text({"type": "state", "state": self._state})
      if self._jpeg is not None:
        viewer.push_jpeg(self._jpeg)
      self._viewers.add(viewer)
      if self._thread is None:
        self._client = RemoteScreenClient(self._folder)
        self._thread = threading.Thread(target=self._run, name="webhud-screen", daemon=True)
        self._thread.start()

  def remove(self, viewer: ScreenViewer) -> None:
    self.cancel(viewer)
    with self._lock:
      self._viewers.discard(viewer)

  def touch(self, viewer: ScreenViewer, msg: dict) -> None:
    try:
      touch = {"type": "touch", "phase": str(msg["phase"]), "x": float(msg["x"]), "y": float(msg["y"]), "t": float(msg["t"]) / 1000}
    except (KeyError, TypeError, ValueError):
      return
    with self._lock:
      if viewer not in self._viewers or self._client is None:
        return
      if touch["phase"] == "down" and self._toucher is None:
        self._toucher = viewer
      if self._toucher is not viewer:
        return
      if touch["phase"] == "up":
        self._toucher = None
      self._touched_t = time.monotonic()
      self._client.send(touch)

  def cancel(self, viewer: ScreenViewer) -> None:
    with self._lock:
      if self._toucher is viewer and self._client is not None:
        self._toucher = None
        self._client.send({"type": "cancel"})

  def _on_jpeg(self, jpeg: bytes) -> None:
    with self._lock:
      self._jpeg = jpeg
      for v in self._viewers:
        v.push_jpeg(jpeg)

  def _set_state(self, state: str) -> None:
    with self._lock:
      if state != self._state:
        self._state = state
        for v in self._viewers:
          v.push_text({"type": "state", "state": state})

  def _run(self) -> None:
    encoder: JpegEncoder | None = None
    client = self._client
    assert client is not None
    pixels: np.ndarray | None = None
    frame = None
    pending = False      # the encoder still holds the newest frame
    want_t = 0.0
    up = False           # the UI is there
    seen_t = time.monotonic()
    try:
      while True:
        start = time.monotonic()
        with self._lock:
          if not self._viewers:
            self._thread, self._client, self._toucher, self._state, self._jpeg = None, None, None, None, None
            return
        try:
          if start - want_t >= WANT_PERIOD_S:
            want_t = start
            up = client.send({"type": "want"})
          got = client.read() if up else None
          fresh = got is not None and got[0] != frame   # a UI that has gone leaves its last frame behind
          if fresh or (got is not None and not got[1]):
            seen_t = start
          if start - seen_t > UNAVAILABLE_S:
            self._set_state("unavailable")
          elif got is not None and not got[1]:
            self._set_state("asleep")
          elif got is not None:
            frame = got[0]
            if fresh and self._state != "on":
              self._set_state("on")
              pixels = None   # the page dropped its picture
            screen = got[2][::-1]
            if fresh and (pixels is None or not np.array_equal(screen, pixels)):
              pixels = screen
              h, w = screen.shape[:2]
              if encoder is None or encoder.size != (w, h):
                if encoder is not None:
                  encoder.close()
                encoder = JpegEncoder(w, h, self._on_jpeg)
              encoder.push(pixels)
              pending = True
              if start - self._touched_t < QUICK_S:
                encoder.push(pixels, repeat=True)
                pending = False
            elif pending and encoder is not None and pixels is not None:   # the screen is still: let its last frame out
              encoder.push(pixels, repeat=True)
              pending = False
        except Exception:
          cloudlog.exception("webhud: screen")
          if encoder is not None:
            encoder.close()
          encoder, pixels, pending = None, None, False
          time.sleep(1.0)
        time.sleep(max(0.0, 1 / FRAME_FPS - (time.monotonic() - start)))
    finally:
      if encoder is not None:
        encoder.close()
      client.close()


def serve(ws: WebSocket, hub: ScreenHub, allowed) -> None:
  """One viewer, from its upgrade to its close. allowed(public_key_line) says whether the comma lets that key in."""
  nonce = secrets.token_hex(32)
  ws.send_text(json.dumps({"type": "hello", "nonce": nonce}))
  viewer: ScreenViewer | None = None
  try:
    while (text := ws.recv()) is not None:
      try:
        msg = json.loads(text)
        kind = msg.get("type")
      except (ValueError, AttributeError):
        continue
      if kind == "auth" and viewer is None:
        if not _authorized(msg, nonce, allowed):
          ws.send_text(json.dumps({"type": "denied", "message": "the comma doesn't know this device's key"}))
          return
        ws.send_text(json.dumps({"type": "ready"}))
        viewer = ScreenViewer(ws)
        hub.add(viewer)
      elif viewer is None:
        continue
      elif kind == "touch":
        hub.touch(viewer, msg)
      elif kind == "cancel":
        hub.cancel(viewer)
      elif kind == "ping":   # a still screen sends nothing: how the page tells it from a dead link
        viewer.push_text({"type": "pong"})
  finally:
    if viewer is not None:
      hub.remove(viewer)
      viewer.close()
    else:
      ws.close()


def _authorized(msg: dict, nonce: str, allowed) -> bool:
  try:
    line, signature = str(msg["publicKey"]), base64.b64decode(msg["signature"], validate=True)
    return bool(allowed(line)) and verify(line.encode(), signature, nonce)
  except (KeyError, TypeError, ValueError):
    return False
