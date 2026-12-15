"""The HUD's CAN reader: the frames it keeps, read straight out of each `can` message's bytes.

At ~11,000 frames/s, building a pycapnp reader and a Python tuple for every frame is most of what the HUD
spends on CAN, yet half the frames are panda TX echoes (src 128+) and most of the rest are IDs the page never
decodes. This walks the message's one segment with struct, looks only at each frame's address and src, and
builds tuples for the frames the caller keeps. Anything other than that simple one-segment shape (a far
pointer, an unexpected layout) is read with pycapnp instead, so the result is always the same.
"""
import struct

_U16 = struct.Struct('<H').unpack_from
_U32 = struct.Struct('<I').unpack_from
_U64 = struct.Struct('<Q').unpack_from
NO_TRAVERSAL_LIMIT = 2**64 - 1


def _target(ptr: int, at: int) -> int:
  """Where a struct/list pointer at byte `at` points."""
  off = (ptr & 0xFFFFFFFF) >> 2
  if off & (1 << 29):
    off -= 1 << 30
  return at + 8 + off * 8


class CanReader:
  """read(raw_msgs, keep) -> [(logMonoTime, [(address, dat, src), ...]), ...] like can_capnp_to_list, with only
  the frames whose src is below 128 and whose address is in keep[src]."""

  def __init__(self):
    from openpilot.cereal import log
    self.log = log
    ev = log.Event.schema
    cd = log.CanData.schema.fields
    self.fields = (cd['address'], cd['dat'], cd['src'])
    can = ev.fields['can'].proto
    self.ev_ptr = can.slot.offset
    self.disc_off = ev.node.struct.discriminantOffset
    self.disc_val = can.discriminantValue
    self.mono_word = ev.fields['logMonoTime'].proto.slot.offset
    self.addr_off = cd['address'].proto.slot.offset   # in u32s
    self.src_off = cd['src'].proto.slot.offset        # in bytes
    self.dat_ptr = cd['dat'].proto.slot.offset        # pointer index
    self._elem: dict = {}
    self.fallbacks = 0

  def _elem_struct(self, edw: int, epw: int):
    """A Struct for one list element of this size, giving (address, src, dat pointer); None if a field is past it."""
    key = (edw, epw)
    if key not in self._elem:
      a, s, d = self.addr_off * 4, self.src_off, edw * 8 + self.dat_ptr * 8
      if a + 4 > edw * 8 or s + 1 > edw * 8 or self.dat_ptr >= epw:
        self._elem[key] = None
      else:
        fmt, pos, order = '<', 0, []
        for off, code, name in sorted([(a, 'I', 'a'), (s, 'B', 's'), (d, 'Q', 'd')]):
          fmt += 'x' * (off - pos) + code
          pos = off + struct.calcsize('<' + code)
          order.append(name)
        fmt += 'x' * ((edw + epw) * 8 - pos)
        self._elem[key] = (struct.Struct(fmt), order.index('a'), order.index('s'), order.index('d'))
    return self._elem[key]

  def _fast(self, buf: bytes, keep: dict):
    if len(buf) < 16 or _U32(buf, 0)[0] != 0:
      return None   # more than one segment
    root = _U64(buf, 8)[0]
    if root & 3 != 0:
      return None
    ev = _target(root, 8)
    dw, pw = (root >> 32) & 0xFFFF, root >> 48
    if self.mono_word >= dw or self.disc_off * 2 + 2 > dw * 8 or self.ev_ptr >= pw:
      return None
    if _U16(buf, ev + self.disc_off * 2)[0] != self.disc_val:
      return None
    mono = _U64(buf, ev + self.mono_word * 8)[0]
    pp = ev + dw * 8 + self.ev_ptr * 8
    lp = _U64(buf, pp)[0]
    if lp == 0:
      return mono, []
    if lp & 3 != 1 or (lp >> 32) & 7 != 7:
      return None   # not an inline composite list
    tagp = _target(lp, pp)
    tag = _U64(buf, tagp)[0]
    n, edw, epw = (tag & 0xFFFFFFFF) >> 2, (tag >> 32) & 0xFFFF, tag >> 48
    es = self._elem_struct(edw, epw)
    if es is None:
      return None
    st, ia, is_, idp = es
    step, start = st.size, tagp + 8
    if start + n * step > len(buf):
      return None
    dat_at = edw * 8 + self.dat_ptr * 8
    out = []
    e = start
    for t in st.iter_unpack(memoryview(buf)[start:start + n * step]):
      src = t[is_]
      if src < 128 and t[ia] in keep.get(src, ()):
        dp = t[idp]
        if dp == 0:
          dat = b''
        elif dp & 3 != 1 or (dp >> 32) & 7 != 2:
          return None   # not a byte list
        else:
          s = _target(dp, e + dat_at)
          if s + (dp >> 35) > len(buf):
            return None
          dat = buf[s:s + (dp >> 35)]
        out.append((t[ia], dat, src))
      e += step
    return mono, out

  def _slow(self, buf: bytes, keep: dict):
    af, df, sf = self.fields
    with self.log.Event.from_bytes(buf, traversal_limit_in_words=NO_TRAVERSAL_LIMIT) as evt:
      out = [(addr, f._get_by_field(df), src) for f in evt.can
             if (src := f._get_by_field(sf)) < 128 and (addr := f._get_by_field(af)) in keep.get(src, ())]
      return evt.logMonoTime, out

  def read(self, raw_msgs, keep: dict) -> list:
    out = []
    for buf in raw_msgs:
      try:
        r = self._fast(buf, keep)
      except struct.error:
        r = None
      if r is None:
        self.fallbacks += 1
        r = self._slow(buf, keep)
      out.append(r)
    return out
