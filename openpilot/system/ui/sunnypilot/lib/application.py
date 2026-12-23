"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import os
from typing import TYPE_CHECKING

import raylib_nb as rl

from openpilot.system.ui.sunnypilot.lib.remote_screen import RemoteScreen

if TYPE_CHECKING:
  from openpilot.system.ui.lib.application import MouseState

SHOW_MOUSE_COORDS = os.getenv("SHOW_MOUSE_COORDS") == "1"
SUNNYPILOT_UI = os.getenv("SUNNYPILOT_UI", "1") == "1"


class GuiApplicationExt:
  _width: int
  _height: int
  _mouse: "MouseState"
  _scale: float
  _scaled_width: int

  def __init__(self):
    self._show_mouse_coords = SHOW_MOUSE_COORDS
    self._remote_screen: RemoteScreen | None = None

  # the car's screen can show this one and send touches back (sunnypilot/webhud/screen.py)
  def start_remote_screen(self):
    self._remote_screen = RemoteScreen(lambda touch: self._mouse.add_remote_touch(touch, self._width, self._height))
    self._remote_screen.start()

  def _publish_remote_screen(self, now: float):
    # before the dimming, which is this display's own
    if self._remote_screen is not None and self._remote_screen.wants_frame(now):
      self._remote_screen.publish(rl.cpu.screen(), now)

  def _remote_screen_asleep(self, now: float):
    if self._remote_screen is not None:
      self._remote_screen.asleep(now)

  def close_remote_screen(self):
    if self._remote_screen is not None:
      self._remote_screen.close()
      self._remote_screen = None

  @staticmethod
  def sunnypilot_ui() -> bool:
    return SUNNYPILOT_UI

  def _draw_mouse_coordinates(self, font):
    coords_text = f"X:{int(rl.get_mouse_position().x)}, Y:{int(rl.get_mouse_position().y)}"

    green_color = rl.Color(0, 159, 47, 255)  # Match the green color of FPS counter

    # Calculate text width to position it at the right edge; estimate width based on text length
    # Each character is approximately 10-12 pixels wide at font size 20
    estimated_text_width = len(coords_text) * 11

    # Position text at the top right corner, 10px from the top
    screen_width = self._scaled_width if self._scale != 1.0 else self._width
    text_pos = rl.Vector2(screen_width - estimated_text_width - 10, 6)

    # Draw the text
    rl.draw_text_ex(font, coords_text, text_pos, 20, 0, green_color)

  def set_show_mouse_coords(self, show: bool):
    self._show_mouse_coords = show
