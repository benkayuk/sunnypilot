"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

The dash warning filter, for the HUD. The ADAS raises "ACC fault" for a few seconds after most ACC
switch-offs and "BSM/ELKA system fault" when a corner radar drops out for a moment; neither is a real
fault. The panda clears them from ADAS_0x317 on its way to the cluster (fisker_filter_dash_warnings in
opendbc/safety/modes/fisker.h), but the comma logs the frame as the ADAS sent it, so the HUD showed
warnings the dash didn't. This is the same filter, with the same windows, on the HUD's copy: keep the
two in step. A lasting fault, a critical one and every other warning go through unchanged.
"""

ACC_STATE, BSD_STATE, WARNINGS, GEAR = 0x313, 0x314, 0x317, 0x214
WATCHED = frozenset({ACC_STATE, BSD_STATE, WARNINGS, GEAR})
BUS_PT, BUS_CAM = 0, 2

ACC_FAIL_TRANSIENT_S = 1.0    # an ACC failure longer than this in a forward gear is real
ACC_TELLTALE_HIDE_S = 1.0
ACC_TEXT_HIDE_S = 15.0        # the text can follow up to ~10 s later
BSD_FAIL_TRANSIENT_S = 20.0   # a blind-spot dropout longer than this is real
BSD_TELLTALE_HIDE_S = 1.0
BSD_TEXT_HIDE_S = 5.0
ACC_FAULT_TEXT, BSD_FAULT_TEXT, FAULT_CHIME = 7, 13, 3
FORWARD_GEARS = (4, 6, 7)     # VCU_GearSig D, E, S
DATA_ID = 205                 # E2E DataID of ADAS_0x317


def crc8_j1850(data_id: int, data: bytes) -> int:
  crc = 0
  for byte in bytes([data_id]) + data:
    crc ^= byte
    for _ in range(8):
      crc = ((crc << 1) ^ 0x1D) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
  return crc


class _Episode:
  """A failure that is hidden while it's short: when it was last seen hideable, and whether its text is being hidden."""

  def __init__(self, transient_s: float):
    self.transient_s = transient_s
    self.failing = False
    self.start = 0.0
    self.last: float | None = None   # last time it was hideable, or None
    self.text_hiding = False

  def update(self, failing: bool, t: float, always: bool = False) -> None:
    if (failing and not self.failing) or always:
      self.start = t
    self.failing = failing
    if always or (failing and t - self.start < self.transient_s):
      self.last = t
    elif failing:   # a real failure: let everything through, also a text already being hidden
      self.last, self.text_hiding = None, False

  def hideable(self, t: float, window_s: float) -> bool:
    return self.last is not None and t - self.last < window_s

  def hide_text(self, showing: bool, t: float, window_s: float) -> bool:
    if not showing:
      self.text_hiding = False
    elif self.hideable(t, window_s):
      self.text_hiding = True
    return self.text_hiding


class DashFilter:
  def __init__(self):
    self.forward = True    # assume a forward gear until one is seen
    self.acc = _Episode(ACC_FAIL_TRANSIENT_S)
    self.bsd = _Episode(BSD_FAIL_TRANSIENT_S)

  def feed(self, addr: int, data: bytes, src: int, t: float) -> bytes:
    """Follow the state the filter needs; returns the frame, with false warnings cleared if it's ADAS_0x317."""
    if len(data) < 8:
      return data
    if addr == GEAR:
      if src == BUS_PT:
        self.forward = (data[3] & 0x0F) in FORWARD_GEARS
        self.acc.update(self.acc.failing, t, always=not self.forward)
    elif addr == WARNINGS:
      return self._warnings(data, t)
    elif src == BUS_CAM:
      if addr == ACC_STATE:
        self.acc.update((data[4] & 0x0F) in (9, 10), t, always=not self.forward)
      elif addr == BSD_STATE:
        lca, dow, bsd = (data[3] >> 3) & 0x0F, (data[5] >> 3) & 0x07, data[6] & 0x07
        self.bsd.update(bsd == 4 or dow == 4 or lca == 7, t)
    return data

  def _warnings(self, data: bytes, t: float) -> bytes:
    chime, text, telltale = (data[2] >> 3) & 0x1F, data[3] & 0x3F, (data[5] >> 6) & 0x03
    out = bytearray(data)
    hide_acc = self.acc.hide_text(text == ACC_FAULT_TEXT, t, ACC_TEXT_HIDE_S)
    hide_bsd = self.bsd.hide_text(text == BSD_FAULT_TEXT, t, BSD_TEXT_HIDE_S)
    modified = hide_acc or hide_bsd
    if modified:
      out[3] &= 0xC0
    if telltale == 1 and (self.acc.hideable(t, ACC_TELLTALE_HIDE_S) or self.bsd.hideable(t, BSD_TELLTALE_HIDE_S)):
      out[5] &= 0x3F
      modified = True
    if not modified:
      return data
    if chime == FAULT_CHIME:   # the fault chime only goes with a warning we hid
      out[2] &= 0x07
    out[0] = crc8_j1850(DATA_ID, bytes(out[1:8]))
    return bytes(out)
