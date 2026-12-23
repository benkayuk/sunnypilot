"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import base64
import json
import os
import socket
import tempfile
import threading
import time
from types import SimpleNamespace as NS

import numpy as np
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

os.environ.setdefault("SCALE", "1")   # the UI's module otherwise measures the PC's monitor, and there may be none

from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.webhud.screen import SIGN_PREFIX, ScreenHub, serve
from openpilot.sunnypilot.webhud.websocket import OP_BINARY, OP_TEXT, WebSocket, encode_frame, read_frame
from openpilot.system.ui.lib.application import MouseState
from openpilot.system.ui.sunnypilot.lib.remote_screen import RemoteScreen, RemoteScreenClient

W, H = 536, 240


class Page:
  """The page's end of a /screen socket."""

  def __init__(self, hub, allowed):
    ours, theirs = socket.socketpair()
    self.sock = ours
    self.sock.settimeout(5)
    self.reader = ours.makefile("rb")
    self.thread = threading.Thread(target=serve, args=(WebSocket(theirs, theirs.makefile("rb")), hub, allowed), daemon=True)
    self.thread.start()
    self.nonce = self.text()["nonce"]

  def send(self, msg):
    self.sock.sendall(encode_frame(json.dumps(msg).encode(), OP_TEXT, mask=b"abcd"))

  def read(self):
    _, op, payload = read_frame(self.reader)
    return op, payload

  def text(self):
    op, payload = self.read()
    assert op == OP_TEXT, op
    return json.loads(payload)

  def until(self, op_wanted, check=lambda payload: True):
    while True:
      op, payload = self.read()
      if op == op_wanted and check(payload):
        return payload

  def auth(self, key, line, nonce=None):
    signature = key.sign((SIGN_PREFIX + (nonce or self.nonce)).encode(), ec.ECDSA(SHA256()))
    self.send({"type": "auth", "publicKey": line, "signature": base64.b64encode(signature).decode()})
    return self.text()

  def close(self):
    self.reader.close()
    self.sock.close()
    self.thread.join(5)


def make_key():
  key = ec.generate_private_key(ec.SECP256R1())
  return key, key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode() + " oceanfront-view"


def wait_for(check, timeout=5):
  end = time.monotonic() + timeout
  while not check():
    assert time.monotonic() < end, "timed out"
    time.sleep(0.01)


class TestScreen(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    self.tmp = tempfile.TemporaryDirectory()
    self.mouse = MouseState()
    self.ui = RemoteScreen(lambda touch: self.mouse.add_remote_touch(touch, W, H), self.tmp.name)
    self.ui.start()
    self.hub = ScreenHub(self.tmp.name)
    self.key, self.line = make_key()
    self.stop = threading.Event()
    self.awake = True
    self.pixels = np.zeros((H, W, 4), np.uint8)
    self.pixels[:H // 2] = (0, 0, 255, 255)   # raylib's rows are from the bottom: blue below
    self.pixels[H // 2:] = (255, 0, 0, 255)
    self.render = threading.Thread(target=self._render, daemon=True)
    self.render.start()

  def tearDown(self):
    self.stop.set()
    self.render.join()
    self.ui.close()
    self.tmp.cleanup()
    super().tearDown()

  def _render(self):
    while not self.stop.wait(1 / 60):
      now = time.monotonic()
      if not self.awake:
        self.ui.asleep(now)
      elif self.ui.wants_frame(now):
        self.ui.publish(self.pixels, now)

  def page(self):
    page = Page(self.hub, lambda line: line == self.line)
    self.addCleanup(page.close)
    return page

  def test_only_a_key_the_comma_knows(self):
    stranger, stranger_line = make_key()
    for key, line, nonce in ((stranger, stranger_line, None), (stranger, self.line, None), (self.key, self.line, "0" * 64)):
      page = self.page()
      assert page.auth(key, line, nonce)["type"] == "denied"
      page.thread.join(5)
      assert not page.thread.is_alive()
    # nothing before the answer to the nonce is acted on
    page = self.page()
    page.send({"type": "touch", "phase": "down", "x": 0.5, "y": 0.5, "t": 0})
    assert page.auth(self.key, self.line)["type"] == "ready"
    assert self.mouse.get_events() == []

  def test_the_picture(self):
    page = self.page()
    assert page.auth(self.key, self.line)["type"] == "ready"
    page.until(OP_TEXT, lambda p: json.loads(p) == {"type": "state", "state": "on"})
    # a still screen comes too, without waiting for a change
    jpeg = page.until(OP_BINARY)
    assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
    sof = jpeg.index(b"\xff\xc0")
    assert (int.from_bytes(jpeg[sof + 5:sof + 7]), int.from_bytes(jpeg[sof + 7:sof + 9])) == (H, W)
    self.awake = False
    page.until(OP_TEXT, lambda p: json.loads(p)["state"] == "asleep")
    self.awake = True
    page.until(OP_TEXT, lambda p: json.loads(p)["state"] == "on")
    page.until(OP_BINARY)
    page.send({"type": "ping"})
    page.until(OP_TEXT, lambda p: json.loads(p) == {"type": "pong"})
    # the UI copies nothing once nobody watches
    page.close()
    wait_for(lambda: self.hub._thread is None)
    wait_for(lambda: not self.ui.wants_frame(time.monotonic() + 1))

  def test_no_ui(self):
    self.ui.close()
    page = self.page()
    assert page.auth(self.key, self.line)["type"] == "ready"
    page.until(OP_TEXT, lambda p: json.loads(p)["state"] == "unavailable")

  def test_touches(self):
    page, other = self.page(), self.page()
    for p in (page, other):
      assert p.auth(self.key, self.line)["type"] == "ready"
    events = []

    def got(n):
      events.extend(self.mouse.get_events())
      return len(events) >= n
    page.send({"type": "touch", "phase": "down", "x": 0.5, "y": 0.25, "t": 1000})
    wait_for(lambda: got(1))
    other.send({"type": "touch", "phase": "down", "x": 0.1, "y": 0.1, "t": 5})   # one at a time
    other.send({"type": "ping"})   # that one has been seen to, before the first lets go
    other.until(OP_TEXT, lambda p: json.loads(p) == {"type": "pong"})
    page.send({"type": "touch", "phase": "move", "x": 0.25, "y": 0.25, "t": 1020})
    page.send({"type": "touch", "phase": "up", "x": 0.25, "y": 0.25, "t": 1040})
    wait_for(lambda: got(3))
    assert [(tuple(e.pos), e.left_pressed, e.left_released, e.left_down) for e in events] == \
      [((268, 60), True, False, True), ((134, 60), False, False, True), ((134, 60), False, True, False)]
    assert all(e.slot == 0 for e in events) and events[0].t <= events[1].t <= events[2].t <= time.monotonic()
    for bad in ({"x": 2}, {"y": -0.1}, {"x": float("nan")}, {"phase": "press"}, {"x": "left"}, {"t": None}):
      page.send({"type": "touch", "phase": "down", "x": 0.5, "y": 0.5, "t": 0, **bad})
      page.send({"type": "cancel"})
    page.send({"type": "touch", "phase": "down", "x": 1, "y": 1, "t": 2000})
    wait_for(lambda: got(4))
    assert tuple(events[3].pos) == (W, H) and len(events) == 4

    # the link goes in the middle of a press: it's let go where nothing is pressed
    page.close()
    wait_for(lambda: got(7))
    assert not events[-1].left_down and all(e.pos.x < 0 for e in events[4:])


class TestTouchTiming(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    self.touches = []
    self.taken = True

    def on_touch(touch):
      self.touches.append(touch)
      return self.taken
    self.ui = RemoteScreen(on_touch, "/nonexistent")

  def test_the_page_s_spacing_survives_a_burst(self):
    self.ui.touch("down", 0, 0, 100.00, 10.00)
    for i in range(1, 4):   # made 10 ms apart, here all at once
      self.ui.touch("move", 0, 0, 100.00 + i / 100, 10.05)
    np.testing.assert_allclose([t.t for t in self.touches], [10.00, 10.01, 10.02, 10.03])

  def test_a_turned_down_touch_starts_again_only_with_a_new_press(self):
    self.taken = False
    self.ui.touch("down", 0, 0, 0, 0)
    self.taken = True
    self.ui.touch("move", 0, 0, 0.1, 0.1)
    self.ui.touch("up", 0, 0, 0.2, 0.2)
    assert len(self.touches) == 1
    self.ui.touch("down", 0, 0, 0.3, 0.3)
    assert len(self.touches) == 2 and self.touches[1].pressed

  def test_a_held_touch_ends_with_the_link(self):
    now = time.monotonic()
    self.ui.touch("down", 0, 0, now, now)
    self.ui._message({"type": "want"})
    assert len(self.touches) == 1
    self.ui._last_touch_t -= 2
    self.ui._message({"type": "want"})
    assert self.touches[-1].canceled


class TestPanelWins(OpenpilotTestCase):
  def test_a_finger_on_the_panel_ends_a_remote_touch(self):
    from unittest import mock
    from openpilot.system.ui.sunnypilot.lib.remote_screen import RemoteTouch
    mouse = MouseState()
    panel = {"down": False}
    fake = NS(get_touch_position=lambda slot: NS(x=5, y=6), is_mouse_button_pressed=lambda slot: False,
              is_mouse_button_released=lambda slot: False, is_mouse_button_down=lambda slot: panel["down"] and slot == 0)
    with mock.patch("openpilot.system.ui.lib.application.rl", fake):
      mouse._handle_mouse_event()
      mouse.get_events()
      assert mouse.add_remote_touch(RemoteTouch(0.5, 0.5, True, False, 1.0), W, H)
      mouse._handle_mouse_event()
      assert len(mouse.get_events()) == 1
      panel["down"] = True
      mouse._handle_mouse_event()
      events = mouse.get_events()
      assert events[-1].left_down and events[-1].pos == (5, 6)
      assert events[-2].left_released and events[-2].pos.x < 0
      assert not mouse.add_remote_touch(RemoteTouch(0.6, 0.5, False, False, 1.1), W, H)
      assert not mouse.add_remote_touch(RemoteTouch(0.6, 0.5, True, False, 1.2), W, H)


class TestSharedPicture(OpenpilotTestCase):
  def test_a_big_screen_goes_at_half_size(self):
    with tempfile.TemporaryDirectory() as folder:
      ui, client = RemoteScreen(lambda touch: True, folder), RemoteScreenClient(folder)
      assert client.read() is None
      ui.publish(np.full((1080, 2160, 4), 7, np.uint8), 1.0)
      got = client.read()
      assert got is not None
      frame, awake, pixels = got
      assert awake and pixels.shape == (540, 1080, 4) and (pixels == 7).all()
      ui.publish(np.full((240, 536, 4), 8, np.uint8), 2.0)   # another size: the client moves to the new file
      got = client.read()
      assert got is not None and got[0] == frame + 1 and got[2].shape == (240, 536, 4)
      client.close()
