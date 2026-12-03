"""Fast UI tour diff runner: hashes frames in-memory and stores deduplicated zstd frames.

Avoids lossless H.264 encode + full ffmpeg decode passes when checking UI diffs.
Writes a JSON index + compact zstd-compressed blob of unique RGB frames so the MCP
server can compare 5,000+ frames in milliseconds and pull any changed midpoint frame
instantly.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import zlib
from pathlib import Path

from clip_runner import OverlayFinder


def main() -> None:
  overlay_dir, variant, out_prefix = sys.argv[1], sys.argv[2], sys.argv[3]
  if overlay_dir:
    sys.meta_path.insert(0, OverlayFinder(overlay_dir))
  if variant == "tizi":
    os.environ["BIG"] = "1"
  os.environ["OFFSCREEN"] = "1"
  os.environ["RECORD"] = "0"

  import numpy as np
  import raylib_nb as rl
  import zstandard

  from openpilot.cereal.messaging import PubMaster
  from openpilot.common.prefix import OpenpilotPrefix

  with OpenpilotPrefix():
    rl.set_config_flags(rl.ConfigFlags.FLAG_WINDOW_HIDDEN)
    from openpilot.selfdrive.ui.tests.diff.replay import FPS, setup_state

    setup_state()
    from openpilot.selfdrive.ui.ui_state import device, ui_state
    from openpilot.system.ui.lib.application import gui_app
    from openpilot.selfdrive.ui.tests.diff.replay_script import build_script

    gui_app.init_window("ui diff test", fps=FPS)
    if variant == "mici":
      from openpilot.selfdrive.ui.mici.layouts.main import MiciMainLayout as MainLayout
    else:
      from openpilot.selfdrive.ui.layouts.main import MainLayout
    main_layout = MainLayout()
    device.set_override_interactive_timeout(99999)

    pm = PubMaster(["deviceState", "pandaStates", "driverStateV2", "selfdriveState"])
    script = build_script(pm, main_layout, variant)
    script_index = 0
    send_fn = None
    frame = 0
    vars(rl).update(get_frame_time=lambda: 1.0 / FPS, get_time=lambda: frame / FPS)

    cctx = zstandard.ZstdCompressor(level=1)
    blob_path = Path(f"{out_prefix}.frames.zst")
    idx_path = Path(f"{out_prefix}.json")
    w, h = gui_app.width, gui_app.height

    hashes: list[int] = []
    seen: set[int] = set()
    offsets: dict[str, list[int]] = {}
    q: queue.Queue = queue.Queue(maxsize=64)

    def _writer() -> None:
      pos = 0
      with open(blob_path, "wb") as bf:
        while True:
          item = q.get()
          if item is None:
            return
          hk, raw_rgba = item
          rgb = np.ascontiguousarray(raw_rgba[::-1, :, :3])
          comp = cctx.compress(rgb.tobytes())
          bf.write(comp)
          offsets[hk] = [pos, len(comp)]
          pos += len(comp)

    wt = threading.Thread(target=_writer, daemon=True)
    wt.start()

    for _ in gui_app.render():
      while script_index < len(script) and script[script_index][0] == frame:
        _, event = script[script_index]
        if event.setup:
          event.setup()
        if event.mouse_events:
          with gui_app._mouse._lock:
            gui_app._mouse._events.extend(event.mouse_events)
        if event.send_fn is not None:
          send_fn = event.send_fn
        script_index += 1
      if send_fn:
        send_fn()
      ui_state.update()

      scr = rl.cpu.screen()
      hv = zlib.crc32(scr)
      hashes.append(hv)
      if hv not in seen:
        seen.add(hv)
        q.put((str(hv), scr.copy()))

      frame += 1
      if script_index >= len(script):
        break

    q.put(None)
    wt.join()
    gui_app.close()

    idx_path.write_text(json.dumps({
      "width": w,
      "height": h,
      "frames": frame,
      "hashes": hashes,
      "offsets": offsets,
      "blob": str(blob_path),
    }))


if __name__ == "__main__":
  main()
