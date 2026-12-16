"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import unittest
from unittest import mock

from openpilot.sunnypilot.webhud.server import Client, want_bus0
from openpilot.sunnypilot.webhud.state import BUS_CAM, BUS_PT, THINNED, StreamBuilder

YAW, STEER, STATUS, LANES = 0x112, 0x1C2, 0x1C0, 0x313   # every frame, thinned (bus 0), thinned (bus 2), every frame


def frame(addr: int, n: int) -> bytes:
  return bytes([n] * 8)


def feed(builder: StreamBuilder, steps: int = 5) -> None:
  for i in range(steps):
    t = 10.0 + i * 0.01
    builder.feed_can([(YAW, frame(YAW, i), BUS_PT), (STEER, frame(STEER, i), BUS_PT), (STATUS, frame(STATUS, i), BUS_CAM),
                      (LANES, frame(LANES, i), BUS_CAM)], t)


def frames_of(tick: dict, addr: int) -> list:
  return [(t, f) for t, batch in tick["can"] for f in batch if f[0] == addr]


def make_client() -> Client:
  with mock.patch("threading.Thread"):
    return Client(mock.MagicMock(), "127.0.0.1")


class TestStream(unittest.TestCase):
  def test_thinned_messages_send_their_latest_frame_per_tick(self):
    assert STEER in THINNED and STATUS in THINNED and YAW not in THINNED and LANES not in THINNED
    b = StreamBuilder()
    feed(b)
    tick = b.take_tick(10.05)
    assert len(frames_of(tick, YAW)) == 5 and len(frames_of(tick, LANES)) == 5
    (t, steer), = frames_of(tick, STEER)
    assert t == 10.04 and steer[2] == frame(STEER, 4).hex()
    assert len(frames_of(tick, STATUS)) == 1
    times = [t for t, _ in tick["can"]]
    assert times == sorted(times)
    assert b.take_tick(10.1)["can"] == []
    # the latest frame is still kept whole for a new viewer's snapshot and the overrides page
    assert b.latest[(STEER, BUS_PT)][0] == frame(STEER, 4)

  def test_want_filters_the_vehicle_bus_while_live(self):
    b = StreamBuilder()
    feed(b)
    tick = {**b.take_tick(10.05), "mode": "live"}
    c, engine = make_client(), mock.MagicMock()
    assert c._filter(tick) is tick
    want_bus0(engine, c, [YAW])
    out = c._filter(tick)
    assert frames_of(out, YAW) and not frames_of(out, STEER)
    assert frames_of(out, STATUS) and frames_of(out, LANES)   # the ADAS side comes whole
    assert frames_of(tick, STEER), "the shared tick is left as it was"
    assert c._filter({**tick, "mode": "replay"})["can"] == tick["can"]
    engine.command.assert_not_called()
    # everything again: and a snapshot, for what it hadn't been getting
    want_bus0(engine, c, None)
    assert c.bus0 is None
    engine.command.assert_called_once_with("snapshot", c)
    want_bus0(engine, c, None)
    engine.command.assert_called_once()
    want_bus0(engine, c, ["0x112", True, -1, 0x900, 0x113])
    assert c.bus0 == frozenset({0x113})
