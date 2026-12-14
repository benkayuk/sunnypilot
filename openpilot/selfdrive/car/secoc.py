"""Load or provision a SecOC key before card publishes its initial CarParams."""
import datetime

from opendbc.car.carlog import carlog
from opendbc.car.fisker.secoc_key import recover_secoc_key, probe_secoc_nodes

PROBE_LOG = "/data/fisker_secoc_probe.log"


def _run_secoc_probe(can_recv, can_send, reference_key):
  """One-shot, read-only diagnostic (param FiskerSecocProbe): ask every candidate
  node for DID EFF5 and record how each answered. Never changes a stored key, and
  never writes the key bytes — only whether each node matches the trusted key."""
  results = probe_secoc_nodes(can_recv, can_send, reference_key)
  have_ref = reference_key is not None and len(reference_key) == 16
  lines = [f"Fisker SecOC node probe {datetime.datetime.now().isoformat()}",
           f"reference key present: {have_ref}", ""]
  for r in results:
    detail = "" if r["matches_reference"] is None else f"  matches_reference={r['matches_reference']}"
    lines.append(f"  {r['name']:8s} req={hex(r['req'])} resp={hex(r['resp'])}  {r['status']}{detail}")
  text = "\n".join(lines) + "\n"
  try:
    with open(PROBE_LOG, "w") as f:
      f.write(text)
  except OSError:
    carlog.warning("Fisker SecOC probe: could not write %s", PROBE_LOG)
  carlog.warning("Fisker SecOC probe complete:\n%s", text)


def configure_secoc_key(CI, params, can_recv, can_send, *, controller_available: bool, replay: bool):
  CI.CP.secOcKeyAvailable = False
  saved_secoc_key = None
  # Prefer the current param, then the user-provided cache. Malformed hex
  # must leave controls blocked, rather than crashing card.
  stored_keys = [params.get("SecOCKey")]
  try:
    with open("/cache/params/SecOCKey") as f:
      stored_keys.append(f.readline().strip())
  except OSError:
    pass
  for stored in stored_keys:
    try:
      key = bytes.fromhex(stored.strip()) if stored is not None else b""
    except (ValueError, TypeError):
      continue
    if len(key) == 16:
      saved_secoc_key = key
      break

  if saved_secoc_key is None and CI.CP.brand == "fisker" and not CI.CP.passive and not replay:
    saved_secoc_key = recover_secoc_key(can_recv, can_send)

  if saved_secoc_key is not None:
    CI.CS.secoc_key = saved_secoc_key
    if controller_available:
      CI.CC.secoc_key = saved_secoc_key
    CI.CP.secOcKeyAvailable = True
    params.put("SecOCKey", saved_secoc_key.hex(), block=True)

  # Optional one-shot diagnostic. Runs after the normal key load so it can report
  # which nodes match the trusted key, and clears its own flag so it runs once.
  # It only reads DIDs and never touches SecOCKey, so it is safe on a healthy car.
  # A diagnostic must never block card startup, so any failure is logged, not raised.
  if CI.CP.brand == "fisker" and not CI.CP.passive and not replay and params.get_bool("FiskerSecocProbe"):
    try:
      _run_secoc_probe(can_recv, can_send, saved_secoc_key)
    except Exception:
      carlog.warning("Fisker SecOC probe failed; startup continues")
    finally:
      # FiskerSecocProbe is a BOOL param; it must be cleared with put_bool. Writing
      # a string here raises a type mismatch that would crash card at startup.
      params.put_bool("FiskerSecocProbe", False)
