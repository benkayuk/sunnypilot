"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

StreamBuilder collects what the sources read since the last tick -- the CAN frames the HUD decodes and
the openpilot service extracts -- for the bridge to stream to the page, which does the decoding and the
world-model fusion itself (static/js/world/). Live and replay sources feed it identically; only the
clock differs. It also keeps the latest frame of each message, so a page that connects mid-drive
starts from the current state and the CAN overrides page can show what the ICC is sending now.

Tick shape (JSON, the page's worker takes it apart):
  {now, reset?, brand, can: [[t, [[addr, bus, hex], ...]], ...], op: [[service, t, extract], ...]}
"""
import os

from openpilot.sunnypilot.webhud.dash_filter import WATCHED, DashFilter
from openpilot.sunnypilot.webhud.dbc import DBC
from openpilot.sunnypilot.webhud.extract import EXTRACTORS
from openpilot.sunnypilot.webhud.paths import DBC_PATH, RADAR_DBC_PATH

BUS_PT = 0       # vehicle side: gateway-mirrored body/HMI/chassis
BUS_RADAR = 1    # the mid-range radar's private CAN
BUS_CAM = 2      # OEM ADAS module side
RADAR_SLOTS = frozenset(range(0x310, 0x330))   # radar object slots; an unused one carries ID 0 in bytes 3-4
MERGE_LIMIT = 60   # ticks a slow client may fall behind before it's started over
THROTTLED = {"carStateSP": 0.1}   # s between the services' updates the page gets, for the fast ones it needs slowly
# Busy (50-100 Hz) status messages the page only shows: each tick carries their latest frame, not every one.
# Not the ones it integrates or assembles from every frame (yaw 0x112 and speed 0x115/0x318 for the map pose,
# the ADASIS horizon, the radar), nor the ADAS lanes and objects, which would step instead of glide.
THINNED = frozenset({
  0x117, 0x118, 0x121, 0x1C0, 0x1D0,                     # ADAS module: long/lat control and parking status
  0x102, 0x113, 0x114, 0x116, 0x120, 0x125, 0x150, 0x151,   # VCU torque requests, YRS accel, ESP, motors
  0x1BA, 0x1C2, 0x1C4, 0x214,                            # pedal and wheel torque, steering, VCU state
})


class StreamBuilder:
  def __init__(self, dbc: DBC | None = None, radar_dbc: DBC | None = None):
    self.dbc = dbc or DBC(DBC_PATH)
    if radar_dbc is None and os.path.isfile(RADAR_DBC_PATH):
      radar_dbc = DBC(RADAR_DBC_PATH)
    self.radar_dbc = radar_dbc
    # which frames the page decodes: the ADASBUS subset on the vehicle and cam buses, the radar's on bus 1
    self.wanted = frozenset(self.dbc.messages)
    self.radar_wanted = frozenset(radar_dbc.messages) if radar_dbc is not None else frozenset()
    self.native_bus = {addr: (BUS_CAM if m.transmitter == "ADAS" else BUS_PT) for addr, m in self.dbc.messages.items()}
    self.services: dict[str, dict] = {}
    self.service_t: dict[str, float] = {}
    self.latest: dict[tuple[int, int], tuple[bytes, float]] = {}   # (addr, bus) -> (data, t)
    self.brand: str | None = None
    self.t = 0.0
    self.can_batches: list = []
    self.thinned: dict[tuple[int, int], tuple[float, str]] = {}   # (addr, bus) -> (t, hex), the latest this tick
    self.op_updates: list = []
    self.pending_reset = False
    self.dash_filter = DashFilter()   # hides the false ADAS warnings the panda hides from the dash

  def reset(self) -> None:
    self.services.clear()
    self.service_t.clear()
    self.latest.clear()
    self.can_batches = []
    self.thinned = {}
    self.op_updates = []
    self.pending_reset = True
    self.dash_filter = DashFilter()
    self.t = 0.0

  @property
  def fisker(self) -> bool:
    # an unknown brand still parses, so logs/benches without carParams work
    return self.brand in (None, "fisker")

  def _keep(self, addr: int, data: bytes, src: int) -> bool:
    if src in (BUS_PT, BUS_CAM):
      return addr in self.wanted
    if src == BUS_RADAR and addr in self.radar_wanted:
      # an unused radar slot (ID 0) is nothing to decode: most of the 32 are, every cycle
      return addr not in RADAR_SLOTS or bool(data[3] or data[4])
    return False   # 128+ are TX echoes / blocked frames

  @property
  def can_keep(self) -> dict[int, frozenset[int]]:
    """By bus, the IDs _keep can take: what a CAN reader need not build at all."""
    return {BUS_PT: self.wanted, BUS_CAM: self.wanted, BUS_RADAR: self.radar_wanted}

  def feed_can(self, frames, t: float, pt_wanted: frozenset[int] | None = None) -> None:
    """frames: iterable of (address, data, src) as produced by can_capnp_to_list. pt_wanted: the vehicle-bus IDs
    any viewer wants (None for all): the rest still update `latest`, for snapshots, but go in no tick."""
    self.t = max(self.t, t)
    if not self.fisker:
      return
    kept = []
    latest, thinned = self.latest, self.thinned
    for addr, data, src in frames:
      if addr in WATCHED and src in (BUS_PT, BUS_CAM):
        data = self.dash_filter.feed(addr, data, src, t)
      if self._keep(addr, data, src):
        latest[(addr, src)] = (bytes(data), t)
        if pt_wanted is not None and src == BUS_PT and addr not in pt_wanted:
          continue
        if addr in THINNED and src != BUS_RADAR:
          thinned[(addr, src)] = (t, data.hex())
        else:
          kept.append([addr, src, data.hex()])
    if kept:
      self.can_batches.append([round(t, 6), kept])

  def feed_service(self, which: str, msg, t: float) -> None:
    extractor = EXTRACTORS.get(which)
    # carStateSP comes at 100 Hz for a route turn the page needs at a few: 10 Hz is plenty
    if which in THROTTLED and t - self.service_t.get(which, -1e9) < THROTTLED[which]:
      return
    if extractor is not None:
      self.feed_extract(which, extractor(msg), t)

  def feed_extract(self, which: str, data: dict, t: float) -> None:
    """A service already in its compact form (the demo drive makes them directly)."""
    self.services[which] = data
    self.service_t[which] = t
    self.t = max(self.t, t)
    self.op_updates.append([which, round(t, 6), data])
    if which == "carParams":
      self.brand = data.get("brand") or self.brand

  def set_brand(self, brand: str | None) -> None:
    self.brand = brand or None

  def decoded(self, addr: int) -> dict[str, float] | None:
    """The latest frame of an ADASBUS message, decoded (the native bus first), for the overrides page."""
    nb = self.native_bus.get(addr)
    if nb is None:
      return None
    entry = self.latest.get((addr, nb)) or self.latest.get((addr, BUS_PT if nb == BUS_CAM else BUS_CAM))
    return self.dbc.messages[addr].decode(entry[0]) if entry is not None else None

  def take_tick(self, now: float) -> dict:
    """Everything fed since the last tick, and clear it: the thinned messages' latest frames go in at their own
    times, among the rest."""
    batches = self.can_batches
    if self.thinned:
      by_t: dict[float, list] = {}
      for (addr, src), (t, hx) in self.thinned.items():
        by_t.setdefault(round(t, 6), []).append([addr, src, hx])
      batches = sorted(batches + [[t, frames] for t, frames in by_t.items()], key=lambda b: b[0])
      self.thinned = {}
    tick = {"now": round(now, 6), "brand": self.brand, "can": batches, "op": self.op_updates}
    if self.pending_reset:
      tick["reset"] = True
    self.can_batches, self.op_updates, self.pending_reset = [], [], False
    return tick

  def snapshot_tick(self, now: float) -> dict:
    """The current state for a client that just connected: a reset, then the latest frame of every message
    and every service, so its page starts where the drive is instead of waiting for each message to repeat."""
    by_t: dict[float, list] = {}
    for (addr, src), (data, t) in self.latest.items():
      by_t.setdefault(round(t, 6), []).append([addr, src, data.hex()])
    return {
      "now": round(now, 6), "reset": True, "brand": self.brand,
      "can": [[t, frames] for t, frames in sorted(by_t.items())],
      "op": [[which, round(self.service_t[which], 6), data] for which, data in self.services.items()],
    }


def merge_ticks(older: dict, newer: dict) -> dict:
  """Two ticks a slow client hasn't taken yet, as one: nothing is lost, and the page sees the newer clock.
  A reset in the newer one, or a backlog past MERGE_LIMIT, drops the older frames (the page starts over)."""
  if newer.get("reset") or older.get("_ticks", 1) >= MERGE_LIMIT:
    merged = dict(newer)
    merged["reset"] = True
    merged.pop("_ticks", None)
    return merged
  merged = dict(newer)
  merged["can"] = older["can"] + newer["can"]
  merged["op"] = older["op"] + newer["op"]
  if older.get("reset"):
    merged["reset"] = True
  merged["_ticks"] = older.get("_ticks", 1) + 1
  return merged
