"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from opendbc.car.structs import car
from openpilot.cereal import custom
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.selfdrive.selfdrived.events import EVENTS_SP, EventsSP
from openpilot.sunnypilot.selfdrive.selfdrived.events_base import ET

EventNameSP = custom.OnroadEventSP.EventName


class TestTakeoverHeldAlert(OpenpilotTestCase):
  def alert(self, event, event_type: str, standstill: bool):
    CS = car.CarState(standstill=standstill)
    events = EventsSP()
    events.add(event)
    alerts = events.create_alerts([event_type], [None, CS, None, False, 0, None])
    assert len(alerts) == 1
    return alerts[0]

  def test_says_what_to_do(self) -> None:
    for event, event_type in ((EventNameSP.takeoverHeldPress, ET.PERMANENT), (EventNameSP.takeoverHeld, ET.NO_ENTRY)):
      assert self.alert(event, event_type, standstill=False).alert_text_1 == "sunnypilot Not Ready Yet"
      assert self.alert(event, event_type, standstill=True).alert_text_1 == "Car Still Starting"

  def test_silent_without_a_press(self) -> None:
    assert ET.PERMANENT not in EVENTS_SP[EventNameSP.takeoverHeld]
