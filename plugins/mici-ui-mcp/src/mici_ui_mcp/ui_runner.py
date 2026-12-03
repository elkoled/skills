"""Fast in-process UI runner driven over a Unix domain socket.

Launches openpilot's real UI (MiciMainLayout or MainLayout) inside the checkout's
venv with OFFSCREEN=1 and FLAG_WINDOW_HIDDEN. In fast-clock mode (default when
offroad/interactive), touch inputs and animations step on a deterministic virtual
clock at full software-renderer speed (~500-1000 FPS) with zero X11 round-trips
or wall-clock sleeps. When a live replay or background publisher is active, it
switches seamlessly to wall-clock ticking while still capturing directly from
rl.cpu.screen() and injecting touches directly into gui_app._mouse._events.
"""
from __future__ import annotations

import io
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

_REAL_MONOTONIC = time.monotonic


def _ff(name: str) -> str:
  return f"/usr/bin/{name}" if os.path.exists(f"/usr/bin/{name}") else (shutil.which(name) or name)


def _send_msg(conn: socket.socket, meta: dict, blobs: list[bytes] = ()) -> None:
  meta = dict(meta)
  meta["_blobs"] = [len(b) for b in blobs]
  hdr = json.dumps(meta).encode("utf-8")
  parts = [struct.pack("<I", len(hdr)), hdr, *blobs]
  conn.sendall(b"".join(parts))


def _recv_exact(conn: socket.socket, n: int) -> bytes:
  buf = bytearray(n)
  view = memoryview(buf)
  got = 0
  while got < n:
    chunk = conn.recv_into(view[got:], n - got)
    if chunk == 0:
      raise EOFError("peer closed")
    got += chunk
  return bytes(buf)


def _recv_msg(conn: socket.socket) -> tuple[dict, list[bytes]]:
  raw_len = _recv_exact(conn, 4)
  (hdr_len,) = struct.unpack("<I", raw_len)
  meta = json.loads(_recv_exact(conn, hdr_len).decode("utf-8"))
  blobs = [_recv_exact(conn, sz) for sz in meta.pop("_blobs", ())]
  return meta, blobs


class VirtualClock:
  def __init__(self, fps: int, fast: bool = True):
    self.dt = 1.0 / fps
    self.fast = fast
    self._boot = _REAL_MONOTONIC()
    self._vtime = self._boot

  def now(self) -> float:
    if not self.fast:
      self._vtime = max(self._vtime, _REAL_MONOTONIC())
    return self._vtime

  def rel(self) -> float:
    return self.now() - self._boot

  def step(self) -> float:
    if self.fast:
      self._vtime += self.dt
    else:
      self._vtime = max(self._vtime, _REAL_MONOTONIC())
    return self._vtime

  def sync_wall(self) -> None:
    self._vtime = max(self._vtime, _REAL_MONOTONIC())


def _patch_instant_onroad() -> None:
  try:
    from openpilot.selfdrive.ui.mici.layouts import main as mici_main
  except ImportError:
    return
  mici_main.ONROAD_DELAY = 0
  layout = getattr(mici_main, "MiciMainLayout", None)
  if layout is None or not hasattr(layout, "_scroll_to"):
    return
  orig_scroll_to = layout._scroll_to

  def _scroll_to(self, target):
    if target is getattr(self, "_onroad_layout", None):
      self._scroller.scroll_to(int(target.rect.x), smooth=False)
    else:
      orig_scroll_to(self, target)

  layout._scroll_to = _scroll_to


def main() -> None:
  sock_path = sys.argv[1]
  fast_clock = os.getenv("OP_UI_MCP_FAST_CLOCK", "1") == "1"
  instant_onroad = os.getenv("OP_UI_MCP_INSTANT_ONROAD", "1") == "1"

  # Set OFFSCREEN before importing gui_app so raylib doesn't cap FPS
  os.environ["OFFSCREEN"] = "1"

  import numpy as np
  from PIL import Image as PILImage, ImageDraw
  import raylib_nb as rl

  rl.set_config_flags(rl.ConfigFlags.FLAG_WINDOW_HIDDEN)

  if instant_onroad:
    _patch_instant_onroad()

  from openpilot.common.params import Params
  from openpilot.cereal import messaging
  from openpilot.system.ui.lib.application import MouseEvent, MousePos, gui_app
  from openpilot.selfdrive.ui.ui_state import device, ui_state

  big_ui = gui_app.big_ui()
  if big_ui:
    from openpilot.selfdrive.ui.layouts.main import MainLayout as LayoutCls
  else:
    from openpilot.selfdrive.ui.mici.layouts.main import MiciMainLayout as LayoutCls

  gui_app.init_window("UI")
  fps = gui_app.target_fps or (20 if big_ui else 60)
  clock = VirtualClock(fps=fps, fast=fast_clock)

  # Patch raylib & widget clocks so animations, holds, and scroll physics run on VirtualClock
  vars(rl).update(get_frame_time=lambda: clock.dt, get_time=clock.rel)
  time.monotonic = clock.now
  gui_app._mouse._handle_mouse_event = lambda: None

  main_layout = LayoutCls()
  device.set_override_interactive_timeout(999999)

  params = Params()
  try:
    from openpilot.selfdrive.selfdrived.alertmanager import OFFROAD_ALERTS
  except ImportError:
    OFFROAD_ALERTS = {}

  pub_masters: dict[str, messaging.PubMaster] = {}
  render_gen = gui_app.render()

  # Recording state (for run(record=True))
  rec_proc: subprocess.Popen | None = None
  rec_fps = 30
  rec_stride = max(1, fps // rec_fps)
  rec_frame_n = 0
  pointer = [0, 0]
  pressed = [False]
  w, h = gui_app.width, gui_app.height
  dot_r = max(6, h // 24)

  # Keep last upright RGB frame captured right after widgets + overlays
  def _screen_bytes_raw():
    return rl.cpu.screen()

  def _grab_rgb() -> np.ndarray:
    return np.ascontiguousarray(rl.cpu.screen()[::-1, :, :3])

  def _grab_png() -> bytes:
    buf = io.BytesIO()
    PILImage.fromarray(_grab_rgb()).save(buf, format="PNG", compress_level=1)
    return buf.getvalue()

  def _screen_hash() -> int:
    return zlib.crc32(rl.cpu.screen())

  def _record_write_frame() -> None:
    nonlocal rec_frame_n
    if rec_proc is None or rec_proc.stdin is None:
      return
    rec_frame_n += 1
    if (rec_frame_n - 1) % rec_stride != 0:
      return
    rgb = _grab_rgb()
    if pressed[0]:
      img = PILImage.fromarray(rgb)
      x, y = pointer
      ImageDraw.Draw(img).ellipse((x - dot_r, y - dot_r, x + dot_r, y + dot_r), fill=(255, 40, 40))
      rec_proc.stdin.write(img.tobytes())
    else:
      rec_proc.stdin.write(rgb.tobytes())

  def _step_frame() -> None:
    clock.step()
    next(render_gen)
    ui_state.update()
    _record_write_frame()

  def _inject_mouse(x: int, y: int, is_pressed: bool, is_released: bool, is_down: bool) -> None:
    pointer[0], pointer[1] = x, y
    pressed[0] = is_down
    ev = MouseEvent(MousePos(float(x), float(y)), 0, is_pressed, is_released, is_down, clock.now())
    with gui_app._mouse._lock:
      gui_app._mouse._events.append(ev)

  def _clamp(x: int, y: int) -> tuple[int, int]:
    return max(0, min(w - 1, int(x))), max(0, min(h - 1, int(y)))

  def _settle(min_s: float = 0.05, stable_s: float = 0.05, max_s: float = 1.0) -> None:
    min_frames = max(1, round(min_s * fps))
    stable_need = max(2, round(stable_s * fps))
    max_frames = max(min_frames + stable_need, round(max_s * fps))
    prev = _screen_hash()
    stable = 0
    for i in range(1, max_frames + 1):
      _step_frame()
      dismissing = any(getattr(w, "is_dismissing", False) for w in gui_app._nav_stack)
      cur = _screen_hash()
      if cur == prev and not dismissing:
        stable += 1
      else:
        stable = 0
        prev = cur
      if i >= min_frames and stable >= stable_need:
        break

  def _tap(x: int, y: int, hold: float = 0.08, do_settle: bool = True) -> None:
    x, y = _clamp(x, y)
    hold_frames = max(1, round(max(hold, 0.05) * fps))
    _inject_mouse(x, y, True, False, True)
    _step_frame()
    for _ in range(hold_frames - 1):
      _inject_mouse(x, y, False, False, True)
      _step_frame()
    _inject_mouse(x, y, False, True, False)
    _step_frame()
    if do_settle:
      _settle()

  def _swipe(x1: int, y1: int, x2: int, y2: int, dur: float = 0.4, do_settle: bool = True) -> None:
    x1, y1 = _clamp(x1, y1)
    x2, y2 = _clamp(x2, y2)
    steps = max(4, round(max(dur, 0.05) * fps))
    _inject_mouse(x1, y1, True, False, True)
    _step_frame()
    for i in range(1, steps + 1):
      t = i / steps
      _inject_mouse(int(x1 + (x2 - x1) * t), int(y1 + (y2 - y1) * t), False, False, True)
      _step_frame()
    _inject_mouse(x2, y2, False, True, False)
    _step_frame()
    if do_settle:
      _settle()

  def _wait(secs: float) -> None:
    n = max(1, round(max(secs, 0.0) * fps))
    for _ in range(n):
      _step_frame()

  def _refresh_offroad_alerts() -> None:
    al = getattr(main_layout, "_alerts_layout", None)
    if al is not None and hasattr(al, "sorted_alerts"):
      al._pending_params = (
        {"UpdaterNewDescription": params.get("UpdaterNewDescription")}
        | {a.key: params.get(a.key) for a in al.sorted_alerts}
      )
    _step_frame()
    _step_frame()

  def _get_param(name: str):
    v = params.get(name)
    if isinstance(v, bytes):
      return v.decode(errors="replace")
    return v

  def _set_param(name: str, value) -> bool:
    alert = name in OFFROAD_ALERTS or name.startswith("Offroad_") or name in ("UpdaterNewDescription", "UpdateAvailable")
    v = value
    if name in OFFROAD_ALERTS and isinstance(v, bool):
      v = dict(OFFROAD_ALERTS[name], extra="") if v else None
    if v is None:
      params.remove(name)
    else:
      put = params.put_bool if isinstance(v, bool) else params.put
      try:
        put(name, v, block=True)
      except TypeError:
        put(name, v)
    try:
      ui_state.update_params()
    except Exception:  # noqa: BLE001
      pass
    if alert:
      _refresh_offroad_alerts()
    else:
      _step_frame()
    return alert

  def _publish(service: str, fields: dict, hz: float = 0.0, secs: float = 0.0) -> str:
    pm = pub_masters.get(service)
    if pm is None:
      pm = messaging.PubMaster([service])
      pub_masters[service] = pm
    msg = messaging.new_message(service)
    for path, val in fields.items():
      obj = getattr(msg, service)
      parts = path.split(".")
      for part in parts[:-1]:
        obj = getattr(obj, part)
      setattr(obj, parts[-1], val)
    pm.send(service, msg)
    _step_frame()
    if hz > 0 and secs > 0:
      n = max(1, round(secs * hz))
      frames_per_send = max(1, round(fps / hz))
      for _ in range(n):
        if not clock.fast:
          time.sleep(1.0 / hz)
        pm.send(service, msg)
        for _ in range(frames_per_send):
          _step_frame()
      return f"published {service} {n + 1} times"
    return f"published {service} once"

  def _run_chain(steps: list, record_path: str = "") -> tuple[list[str], list[tuple[str, bytes]]]:
    nonlocal rec_proc, rec_frame_n
    log: list[str] = []
    shots: list[tuple[str, bytes]] = []
    if record_path:
      rec_frame_n = 0
      rec_proc = subprocess.Popen(
        [_ff("ffmpeg"), "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
         "-r", str(rec_fps), "-i", "pipe:0", "-vf", "format=yuv420p", "-c:v", "libx264", "-crf", "20",
         "-preset", "ultrafast", "-movflags", "+faststart", record_path],
        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
      )
      _record_write_frame()
    try:
      just_settled = False
      for i, parts in enumerate(steps):
        op, args = parts[0], parts[1:]
        if op == "tap":
          x, y = int(args[0]), int(args[1])
          hold_s = float(args[2]) if len(args) > 2 else 0.08
          _tap(x, y, hold_s, do_settle=True)
          just_settled = True
          log.append(f"[{i}] tap {x} {y} hold={hold_s}")
        elif op == "swipe":
          a = [int(v) for v in args[:4]]
          dur = float(args[4]) if len(args) > 4 else 0.4
          _swipe(*a, dur=dur, do_settle=True)
          just_settled = True
          log.append(f"[{i}] swipe {a} dur={dur}")
        elif op == "hold":
          x, y = int(args[0]), int(args[1])
          dur = float(args[2]) if len(args) > 2 else 0.8
          _tap(x, y, dur, do_settle=True)
          just_settled = True
          log.append(f"[{i}] hold {x} {y} dur={dur}")
        elif op == "back":
          # Swipe down from top to dismiss current NavScroller panel on mici
          _swipe(w // 2, max(10, h // 12), w // 2, h - max(10, h // 12), dur=0.25, do_settle=True)
          just_settled = True
          log.append(f"[{i}] back")
        elif op == "settle":
          _settle()
          just_settled = True
          log.append(f"[{i}] settle")
        elif op == "wait":
          _wait(float(args[0]))
          just_settled = False
          log.append(f"[{i}] wait {args[0]}")
        elif op == "param":
          val = json.loads(args[1])
          _set_param(args[0], val)
          just_settled = False
          log.append(f"[{i}] param {args[0]}={val!r}")
        elif op == "capture":
          name = args[0] if args else str(i)
          if not just_settled:
            _settle(min_s=0.02, stable_s=0.05, max_s=0.4)
            just_settled = True
          shots.append((name, _grab_png()))
          log.append(f"[{i}] capture -> {name}")
        else:
          raise ValueError(f"[{i}] unknown step: {op!r}")
      if record_path:
        _wait(0.35)  # let the final screen hold cleanly in the video
    finally:
      if rec_proc is not None:
        if rec_proc.stdin is not None:
          rec_proc.stdin.close()
        rec_proc.wait(timeout=60)
        rec_proc = None
    return log, shots

  # Initial render & settle past wake animation
  for _ in range(3):
    _step_frame()
  _settle(min_s=0.1, stable_s=0.1, max_s=1.0)

  # Bind Unix domain socket and signal ready
  sock_p = Path(sock_path)
  sock_p.unlink(missing_ok=True)
  srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  srv.bind(sock_path)
  srv.listen(4)

  def _handle_req(req: dict) -> tuple[dict, list[bytes]]:
    op = req["op"]
    if op == "ping":
      return {"ok": True, "width": w, "height": h, "fps": fps, "fast_clock": clock.fast}, []
    if op == "screenshot":
      if req.get("settle"):
        _settle()
      return {"ok": True}, [_grab_png()]
    if op == "tap":
      _tap(req["x"], req["y"], req.get("hold", 0.08), do_settle=True)
      return {"ok": True}, [_grab_png()]
    if op == "swipe":
      _swipe(req["x1"], req["y1"], req["x2"], req["y2"], req.get("dur", 0.4), do_settle=True)
      return {"ok": True}, [_grab_png()]
    if op == "hold":
      _tap(req["x"], req["y"], req.get("dur", 0.8), do_settle=True)
      return {"ok": True}, [_grab_png()]
    if op == "run":
      log, shots = _run_chain(req["steps"], req.get("record_path", ""))
      return {"ok": True, "log": log, "names": [n for n, _ in shots]}, [b for _, b in shots]
    if op == "get_param":
      return {"ok": True, "value": _get_param(req["name"])}, []
    if op == "set_param":
      alert = _set_param(req["name"], req["value"])
      return {"ok": True, "alert": alert}, []
    if op == "publish":
      msg = _publish(req["service"], req["fields"], req.get("hz", 0.0), req.get("secs", 0.0))
      return {"ok": True, "result": msg}, []
    if op == "set_realtime":
      clock.fast = not bool(req["realtime"])
      clock.sync_wall()
      return {"ok": True, "fast_clock": clock.fast}, []
    if op == "wait_onroad":
      # Live replay mode: pump real-time frames until camera pixels change continuously
      timeout = float(req.get("timeout", 40.0))
      motion_need = float(req.get("motion_need", 0.3))
      clock.fast = False
      clock.sync_wall()
      start = _REAL_MONOTONIC()
      prev = _screen_hash()
      moving_since = None
      while _REAL_MONOTONIC() - start < timeout:
        _step_frame()
        cur = _screen_hash()
        now = _REAL_MONOTONIC()
        if cur != prev:
          moving_since = moving_since or now
          if now - moving_since >= motion_need:
            return {"ok": True, "onroad": True}, [_grab_png()]
        else:
          moving_since = None
        prev = cur
        time.sleep(1.0 / fps)
      return {"ok": True, "onroad": False}, [_grab_png()]
    if op == "quit":
      return {"ok": True, "quit": True}, []
    return {"ok": False, "error": f"unknown op {op!r}"}, []

  try:
    running = True
    clients: list[socket.socket] = []
    while running:
      timeout = (1.0 / fps) if not clock.fast else 0.25
      r, _, _ = select.select([srv, *clients], [], [], timeout)
      if not r:
        if not clock.fast:
          _step_frame()
        else:
          clock.sync_wall()
        continue
      for s in r:
        if s is srv:
          conn, _ = srv.accept()
          clients.append(conn)
        else:
          try:
            req, _ = _recv_msg(s)
            resp, blobs = _handle_req(req)
            _send_msg(s, resp, blobs)
            if resp.get("quit"):
              running = False
          except EOFError:
            clients.remove(s)
            s.close()
          except Exception as e:  # noqa: BLE001
            try:
              _send_msg(s, {"ok": False, "error": str(e)}, [])
            except Exception:  # noqa: BLE001
              if s in clients:
                clients.remove(s)
              s.close()
  finally:
    for c in clients:
      c.close()
    srv.close()
    sock_p.unlink(missing_ok=True)
    gui_app.close()


if __name__ == "__main__":
  main()
