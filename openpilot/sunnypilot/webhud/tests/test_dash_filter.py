"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import unittest

from openpilot.sunnypilot.webhud.dash_filter import DATA_ID, DashFilter, crc8_j1850
from openpilot.sunnypilot.webhud.state import BUS_CAM, BUS_PT, StreamBuilder

STANDBY, ACTIVE, FAILED = 2, 3, 10
DRIVE, REVERSE = 4, 3


def warning(text=0, telltale=0, chime=0) -> bytes:
  d = bytearray(8)
  d[2], d[3], d[5] = chime << 3, text, telltale << 6
  d[0] = crc8_j1850(DATA_ID, bytes(d[1:]))
  return bytes(d)


def acc(f: DashFilter, state: int, t: float) -> None:
  f.feed(0x313, bytes([0, 0, 0, 0, state, 0, 0, 0]), BUS_CAM, t)


def gear(f: DashFilter, g: int, t: float) -> None:
  f.feed(0x214, bytes([0, 0, 0, g, 0, 0, 0, 0]), BUS_PT, t)


def bsd(f: DashFilter, failed: bool, t: float) -> None:
  f.feed(0x314, bytes([0, 0, 0, 0, 0, 0, 4 if failed else 2, 0]), BUS_CAM, t)


def shown(f: DashFilter, t: float, **kw) -> bytes:
  return f.feed(0x317, warning(**kw), BUS_CAM, t)


class TestDashFilter(unittest.TestCase):
  def test_acc_switch_off_blip_is_hidden_as_long_as_its_text_lasts(self):
    f = DashFilter()
    acc(f, ACTIVE, 0.0)
    acc(f, FAILED, 1.0)
    acc(f, STANDBY, 1.04)
    assert shown(f, 1.06, text=7, telltale=1, chime=3) == warning()
    assert shown(f, 11.1, text=7) == warning()      # the text can come ~10 s later
    assert shown(f, 16.1, text=7) == warning()      # still the same text, past the window
    assert shown(f, 16.2) == warning()
    assert shown(f, 16.3, text=7) == warning(text=7)   # a new one, with nothing to explain it

  def test_lasting_acc_failure_shows(self):
    f = DashFilter()
    acc(f, FAILED, 0.0)
    assert shown(f, 0.1, text=7, telltale=1) == warning()
    acc(f, FAILED, 1.5)
    assert shown(f, 1.6, text=7, telltale=1, chime=3) == warning(text=7, telltale=1, chime=3)

  def test_out_of_a_forward_gear_is_hidden(self):
    f = DashFilter()
    for i in range(200):
      gear(f, REVERSE, i * 0.1)
      acc(f, FAILED, i * 0.1)
    assert shown(f, 19.95, text=7, telltale=1) == warning()
    gear(f, DRIVE, 20.0)
    acc(f, STANDBY, 20.1)
    assert shown(f, 20.2, text=7) == warning()

  def test_blind_spot_dropout(self):
    f = DashFilter()
    bsd(f, True, 0.0)
    assert shown(f, 0.1, text=13, telltale=1, chime=3) == warning()
    bsd(f, False, 2.0)
    assert shown(f, 4.0, text=13) == warning()
    bsd(f, True, 30.0)
    bsd(f, True, 51.0)
    assert shown(f, 51.1, text=13, telltale=1) == warning(text=13, telltale=1)

  def test_other_and_critical_warnings_pass(self):
    f = DashFilter()
    acc(f, FAILED, 0.0)
    for kw in ({"text": 22, "chime": 3}, {"text": 33}, {"telltale": 2, "chime": 6}):
      assert shown(f, 0.1, **kw) == warning(**kw)

  def test_stream_carries_the_filtered_frame(self):
    b = StreamBuilder()
    b.feed_can([(0x313, bytes([0, 0, 0, 0, FAILED, 0, 0, 0]), BUS_CAM), (0x317, warning(text=7), BUS_CAM)], 1.0)
    sent = [f for _, batch in b.take_tick(1.1)["can"] for f in batch if f[0] == 0x317]
    assert sent == [[0x317, BUS_CAM, warning().hex()]]
