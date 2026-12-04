from __future__ import annotations

from typing import Any

from .bootstrap import bootstrap
from . import replay_shim
from .route_cache import RouteData

bootstrap()

import hashlib  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

_LIB = None

LIB_CDEF = """
void init_tests(void);
int set_safety_hooks(uint16_t mode, uint16_t param);
void set_alternative_experience(int mode);
""" + replay_shim.CDEF


def _safety_source_hash(libdir: Path) -> str:
  h = hashlib.sha1()
  safety_dir = libdir.parents[1]
  for p in sorted([libdir / "safety.c", Path(replay_shim.__file__), *safety_dir.rglob("*.h")]):
    if p.is_file():
      st = p.stat()
      h.update(f"{p}:{st.st_size}:{st.st_mtime_ns}\n".encode())
  return h.hexdigest()[:16]


# -O2 safety.c plus the replay loop, cached persistently in ~/.cache/logreader_mcp/safety
# keyed by source mtime/size so server restarts dlopen in <1ms instead of recompiling.
def _libsafety():
  global _LIB
  if _LIB is None:
    import opendbc
    from cffi import FFI
    libdir = Path(opendbc.__file__).resolve().parent / "safety" / "tests" / "libsafety"
    include_root = libdir.parents[3]
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "logreader_mcp" / "safety"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _safety_source_hash(libdir)
    so = cache_dir / f"libreplay_{key}.so"
    if not so.exists():
      build = Path(tempfile.mkdtemp(prefix="logreader_mcp_safety_"))
      try:
        obj, tmp_so = build / "safety.o", cache_dir / f".libreplay_{key}_{os.getpid()}.so"
        subprocess.check_call(["cc", "-fPIC", "-O2", "-std=gnu11", "-nostdlib", "-fno-builtin", "-DALLOW_DEBUG",
                               "-I", str(include_root), "-c", str(libdir / "safety.c"), "-o", str(obj)])
        shim = replay_shim.build_object(build, include_root)
        subprocess.check_call(["cc", "-shared", str(obj), str(shim), "-o", str(tmp_so)])
        os.replace(tmp_so, so)
      finally:
        shutil.rmtree(build, ignore_errors=True)
    ffi = FFI()
    ffi.cdef(LIB_CDEF)
    _LIB = (ffi, ffi.dlopen(str(so)))
  return _LIB


_SKIP_MODES = {"silent", "noOutput", "elm327", "elm"}


def _safety_enum() -> dict[str, int]:
  from opendbc.car.structs import CarParams
  return {str(k): int(v) for k, v in CarParams.SafetyModel.schema.enumerants.items()}


def active_safety_config(rd: RouteData) -> dict[str, Any]:
  cp = rd.car_params
  if cp is None:
    return {"error": "no carParams in route; cannot determine safety model"}
  enum = _safety_enum()
  configs = []
  for sc in cp.safetyConfigs:
    name = str(sc.safetyModel)
    configs.append({"model": name, "mode_int": enum.get(name), "param": int(sc.safetyParam)})
  chosen = None
  for c in reversed(configs):
    if c["model"] not in _SKIP_MODES and c["mode_int"] is not None:
      chosen = c
      break
  if chosen is None and configs:
    chosen = configs[-1]
  return {"carFingerprint": cp.carFingerprint, "alternativeExperience": int(cp.alternativeExperience),
          "configs": configs, "active": chosen}


# rx and tx frames in time order (rx first on ties) as arrays over one data buffer.
# drops panda TX echoes (src=bus+0x80), CANPacket bus is 3-bit
def _merged(rd: RouteData) -> dict[str, Any]:
  if rd._merged_can is not None:
    return rd._merged_can
  from . import fast_capnp
  c, s = rd.can, rd.sendcan
  out = fast_capnp.merge_can_sorted_fast(c, s)
  if out is None:
    rx, tx = np.flatnonzero(c.bus < 8), np.flatnonzero(s.bus < 8)
    cols = {
      "t": np.concatenate([c.t_ns[rx], s.t_ns[tx]]),
      "kind": np.concatenate([np.zeros(len(rx), dtype=np.int64), np.ones(len(tx), dtype=np.int64)]),
      "addr": np.concatenate([c.addr[rx], s.addr[tx]]),
      "bus": np.concatenate([c.bus[rx], s.bus[tx]]),
      "off": np.concatenate([c.off[rx], s.off[tx] + len(c.buf)]),
      "len": np.concatenate([c.ln[rx], s.ln[tx]]),
    }
    order = np.lexsort((cols["kind"], cols["t"]))
    out = {k: np.ascontiguousarray(v[order], dtype=np.int64) for k, v in cols.items()}
    out["buf"] = c.buf[:] + s.buf[:]  # the buffers can be memory mapped
  rd._merged_can = out
  return out


def _window(t_start: float | None, t_end: float | None, rt0: float = 0.0) -> tuple[int, int]:
  """A route time window as ns relative to the first frame, which sits at route time rt0."""
  return (int((t_start - rt0) * 1e9) if t_start is not None else -(1 << 62), int((t_end - rt0) * 1e9) if t_end is not None else (1 << 62))


def _route_s(rd: RouteData, t_ns: int) -> float:
  return round(float(rd.route_time(np.array([t_ns / 1e9]))[0]), 3)


def replay(rd: RouteData, t_start: float | None = None, t_end: float | None = None) -> dict[str, Any]:
  cfg = active_safety_config(rd)
  if "error" in cfg or not cfg.get("active"):
    return {"error": cfg.get("error", "no usable safety config")}
  active = cfg["active"]
  ffi, lib = _libsafety()
  lib.init_tests()
  set_rc = lib.set_safety_hooks(active["mode_int"], active["param"])
  lib.set_alternative_experience(cfg["alternativeExperience"])
  if set_rc != 0:
    return {"error": f"set_safety_hooks failed rc={set_rc} for {active}"}

  m = _merged(rd)
  n = len(m["t"])
  if not n:
    return {"error": "no can/sendcan frames in route"}
  frames = replay_shim.Frames(ffi, m)
  ok = np.full(n, 2, dtype=np.uint8)  # 2 = not run (rx, or outside the window)
  frames.run(lib, 0, n, *_window(t_start, t_end, _route_s(rd, frames.t0)), True, ffi.cast("unsigned char *", ffi.from_buffer(ok)))

  ran_tx = (m["kind"] == 1) & (ok != 2)
  blocked_i = np.flatnonzero(ran_tx & (ok == 0))
  allowed = ran_tx & (ok == 1)
  allowed_keys = set(zip(m["bus"][allowed].tolist(), m["addr"][allowed].tolist(), strict=True))
  blocked: dict[tuple[int, int], dict[str, Any]] = {}
  for i in blocked_i:
    b, a = int(m["bus"][i]), int(m["addr"][i])
    e = blocked.get((b, a))
    if e is None:
      o, ln = int(m["off"][i]), int(m["len"][i])
      e = blocked[(b, a)] = {"bus": b, "address": a, "address_hex": hex(a), "blocked": 0,
                             "first_t": _route_s(rd, int(m["t"][i])), "sample_dat": m["buf"][o:o + ln].hex()}
    e["blocked"] += 1
  groups = sorted(blocked.values(), key=lambda g: -g["blocked"])
  for g in groups:
    g["also_allowed_sometimes"] = (g["bus"], g["address"]) in allowed_keys
  return {"route": rd.identifier, "safety": active, "n_tx": int(ran_tx.sum()),
          "n_blocked": len(blocked_i), "n_blocked_addresses": len(groups),
          "note": "replay applies the route's final safety mode to the whole log; "
                  "diagnostic/UDS frames sent during early fingerprinting (when panda "
                  "was still in ELM/allOutput) may be over-flagged. Cross-check with "
                  "panda_blocked_messages for hardware truth.",
          "blocked": groups}


_RETURNED_OFFSET = 0x80   # panda CAN_RETURNED_BUS_OFFSET: accepted TX echoed back
_REJECTED_OFFSET = 0xC0   # panda CAN_REJECTED_BUS_OFFSET: TX panda refused to send


def blocked_via_echo(rd: RouteData, window_ms: float = 100.0) -> dict[str, Any]:
  can, s = rd.can, rd.sendcan
  win = window_ms * 1e6
  # nearest echo per tx frame, searched within each (addr, bus). only a handful of tx addresses
  em = (can.bus >= _RETURNED_OFFSET) & (can.bus < _REJECTED_OFFSET)
  ekey, et = (can.addr[em] << 8) | (can.bus[em] - _RETURNED_OFFSET), can.t_ns[em]
  skey = (s.addr << 8) | s.bus
  near = np.full(len(s), np.inf)
  for k in np.unique(skey):
    si = np.flatnonzero(skey == k)
    echoes = np.sort(et[ekey == k])
    if not len(echoes):
      continue
    st = s.t_ns[si]
    p = np.searchsorted(echoes, st)
    for q in (p - 1, p):
      ok = (q >= 0) & (q < len(echoes))
      near[si[ok]] = np.minimum(near[si[ok]], np.abs(echoes[q[ok]] - st[ok]))
  miss = np.flatnonzero(near > win)
  blocked: dict[tuple[int, int], dict[str, Any]] = {}
  n_blocked = len(miss)
  for i in miss:
    b, a = int(s.bus[i]), int(s.addr[i])
    e = blocked.get((b, a))
    if e is None:
      e = blocked[(b, a)] = {"bus": b, "address": a, "address_hex": hex(a),
                             "no_echo": 0, "first_t": _route_s(rd, int(s.t_ns[i]))}
    e["no_echo"] += 1
  return {"route": rd.identifier, "method": "echo_diff",
          "note": "no_echo strongly implies a panda block; cross-check with panda_replay",
          "n_sendcan": len(s), "n_no_echo": n_blocked,
          "blocked": sorted(blocked.values(), key=lambda g: -g["no_echo"])}


def root_cause(rd: RouteData, address: int | None = None, bus: int | None = None,
               t_start: float | None = None, t_end: float | None = None,
               max_groups: int = 10) -> dict[str, Any]:
  from .panda_trace import get_trace_lib
  cfg = active_safety_config(rd)
  if "error" in cfg or not cfg.get("active"):
    return {"error": cfg.get("error", "no usable safety config")}
  active = cfg["active"]
  trace = get_trace_lib()
  if not trace.ok:
    return {"error": f"gcov trace unavailable ({trace.reason}); use panda_replay for verdicts",
            "safety": active}
  trace.setup(active["mode_int"], active["param"], cfg["alternativeExperience"])

  m = _merged(rd)
  if not len(m["t"]):
    return {"error": "no can/sendcan frames"}
  frames = replay_shim.Frames(trace.ffi, m)
  t0 = frames.t0
  start_rel, end_rel = _window(t_start, t_end, _route_s(rd, t0))
  no_ok = trace.ffi.new("unsigned char[]", len(m["t"]))  # unused, the C loop runs no tx hook here
  # tx frames that may need a coverage sample. everything between them (rx hooks, timer and tick
  # for every frame) runs in C, other tx frames get timer and tick but no tx hook, as before
  cand = m["kind"] == 1
  if address is not None:
    cand &= m["addr"] == address
  if bus is not None:
    cand &= m["bus"] == bus
  blocked_cov: dict[tuple[int, int], dict] = {}
  allowed_cov: dict[tuple[int, int], dict] = {}
  pos = 0
  for i in np.flatnonzero(cand).tolist():
    stop = frames.run(trace.lib, pos, i + 1, start_rel, end_rel, False, no_ok)
    if stop <= i:
      break  # past t_end
    pos = i + 1
    rel = int(m["t"][i]) - t0
    if rel < start_rel:
      continue
    k = (int(m["bus"][i]), int(m["addr"][i]))
    need_blocked, need_allowed = k not in blocked_cov, k not in allowed_cov
    if not (need_blocked or need_allowed):
      continue
    o, n = int(m["off"][i]), int(m["len"][i])
    dat = m["buf"][o:o + n]
    # tx_hook mutates rate-limit state, so use this call's verdict, never re-call
    allowed, cov = trace.executed_lines(k[1], k[0], dat, lambda a, nb=need_blocked, na=need_allowed: na if a else nb)
    tsec = _route_s(rd, int(m["t"][i]))
    if not allowed and need_blocked:
      blocked_cov[k] = {"t": tsec, "dat": dat.hex(), "cov": cov}
    elif allowed and need_allowed:
      allowed_cov[k] = {"t": tsec, "dat": dat.hex(), "cov": cov}

  results = []
  for k, info in list(blocked_cov.items())[:max_groups]:
    bnum, addr = k
    blk_lines = {(f, ln) for f, lines in info["cov"].items() for ln in lines}
    allow = allowed_cov.get(k)
    diff = blk_lines
    if allow:
      allow_lines = {(f, ln) for f, lines in allow["cov"].items() for ln in lines}
      diff = blk_lines - allow_lines
    culprits = []
    for f, ln in sorted(diff):
      src = trace.source_line(f, ln)
      if not src:
        continue
      low = src.lower()
      decisive = any(s in low for s in ("false", "violation", "= tx", "return", "_check(", "_limit", "block"))
      culprits.append({"file": f.split("/opendbc/")[-1], "line": ln, "code": src, "decisive": decisive})
    results.append({
      "bus": bnum, "address": addr, "address_hex": hex(addr),
      "first_blocked_t": info["t"], "sample_dat": info["dat"],
      "has_allowed_baseline": allow is not None,
      "decisive_lines": [c for c in culprits if c["decisive"]][:20],
      "root_cause_lines": culprits[:60],
    })
  return {"route": rd.identifier, "safety": active,
          "n_blocked_addresses": len(blocked_cov), "results": results}
