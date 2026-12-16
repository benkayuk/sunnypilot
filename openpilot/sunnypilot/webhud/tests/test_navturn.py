import unittest

from openpilot.sunnypilot.webhud.navturn import parse

NOW = 500 * 10**9


def turn(data: dict, now_ns: int = NOW) -> dict:
  f = parse(data, now_ns)
  assert f is not None
  return f


class TestNavTurn(unittest.TestCase):
  def test_turn(self):
    f = turn({"type": "routeTurn", "direction": "left", "distance": 120, "tolerance": 5, "age": 1.5, "step": "Turn left onto A61",
               "app": "com.google.android.apps.maps"}, NOW)
    assert f["direction"] == "turnLeft"
    assert f["distance"] == 120.0 and f["distanceTolerance"] == 5.0
    assert f["observedMonoTime"] == NOW - int(1.5e9)
    assert f["turnId"] == turn({"direction": "right", "distance": 3, "step": "Turn left onto A61"})["turnId"]
    assert f["turnId"] != turn({"direction": "left", "distance": 3, "step": "Turn left onto B6161"})["turnId"]

  def test_no_turn(self):
    for direction in (None, "straight", "uturn"):
      f = turn({"direction": direction, "distance": 400})
      assert f["direction"] == "none" and f["distance"] == 0.0

  def test_nonsense_refused(self):
    assert parse({"direction": "left", "distance": "far"}, NOW) is None
    assert parse({"direction": "left", "distance": -5}, NOW) is None
    assert parse({"direction": "left", "distance": 1e6}, NOW) is None

  def test_age_kept_sane(self):
    assert turn({"direction": "left", "distance": 50, "age": -3})["observedMonoTime"] == NOW
    assert turn({"direction": "left", "distance": 50, "age": 1e9})["observedMonoTime"] == NOW - 120 * 10**9
