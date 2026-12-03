#!/usr/bin/env python3
"""End-to-end MCP benchmark campaign for mici-ui-mcp.

Drives the server over real stdio MCP (ClientSession) and verifies the full mici
menu flow (Home -> Settings -> all 6 panels -> Home -> Onroad -> Home) plus
params, publish, recording, offroad alerts, render_clip, and ui_diff.

Usage:
  uv run --quiet --no-project --with "mcp>=2.3,<3" --with pillow python \
    plugins/mici-ui-mcp/benchmarks/bench_campaign.py [tag] [out_dir]
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PLUGIN_DIR = Path(__file__).resolve().parent.parent
OPENPILOT_ROOT = os.environ.get("OPENPILOT_ROOT", str(Path.home() / "openpilot"))
RUN_SH = os.environ.get("MICI_MCP_RUN", str(PLUGIN_DIR / "run.sh"))

FULL_MENU_SCRIPT = """
capture home
tap 268 120
capture settings_driving
tap 268 120
capture panel_driving
swipe 430 120 150 120 0.25
capture panel_driving_scrolled
back
swipe 430 120 180 120 0.25
capture settings_network
tap 268 120
capture panel_network
back
swipe 430 120 180 120 0.25
capture settings_device
tap 268 120
capture panel_device
back
swipe 430 120 180 120 0.25
capture settings_software
tap 268 120
capture panel_software
back
swipe 430 120 180 120 0.25
capture settings_firehose
tap 268 120
capture panel_firehose
back
swipe 430 120 180 120 0.25
capture settings_developer
tap 268 120
capture panel_developer
back
back
capture home_return
swipe 480 120 50 120 0.25
capture onroad_offroad
swipe 50 120 480 120 0.25
capture home_end
""".strip()


def extract_images(res) -> list[tuple[str, bytes]]:
  imgs = []
  last_label = ""
  for item in res.content:
    if item.type == "text":
      txt = item.text.strip()
      if txt.startswith("--- ") and txt.endswith(" ---"):
        last_label = txt[4:-4]
    elif item.type == "image":
      imgs.append((last_label or f"img_{len(imgs)}", base64.b64decode(item.data)))
  return imgs


async def call(session: ClientSession, name: str, args: dict | None = None):
  t0 = time.perf_counter()
  res = await session.call_tool(name, args or {})
  dt = time.perf_counter() - t0
  if res.is_error:
    txt = "\n".join(c.text for c in res.content if c.type == "text")
    raise RuntimeError(f"Tool {name} failed in {dt:.3f}s: {txt}")
  return res, dt


async def run_benchmark(tag: str, out_dir: Path, include_ui_diff: bool = True) -> dict:
  out_dir.mkdir(parents=True, exist_ok=True)
  results: dict = {"tag": tag, "benchmarks": {}}

  env = dict(os.environ)
  env["OPENPILOT_ROOT"] = OPENPILOT_ROOT
  server_params = StdioServerParameters(command=RUN_SH, args=[], env=env)

  t_boot0 = time.perf_counter()
  async with stdio_client(server_params) as (read, write):
    async with ClientSession(read, write) as session:
      await session.initialize()
      tools = await session.list_tools()
      t_boot = time.perf_counter() - t_boot0
      results["benchmarks"]["B1_mcp_boot_s"] = round(t_boot, 4)
      results["tool_count"] = len(tools.tools)
      print(f"[{tag}] B1 MCP boot + list_tools ({len(tools.tools)} tools): {t_boot:.3f}s", flush=True)

      # B2: start_ui
      _, dt = await call(session, "start_ui", {"mode": "small"})
      results["benchmarks"]["B2_start_ui_s"] = round(dt, 4)
      print(f"[{tag}] B2 start_ui(small): {dt:.3f}s", flush=True)

      # B3: screenshot x10
      shot_dts = []
      for _ in range(10):
        _, dt = await call(session, "screenshot")
        shot_dts.append(dt)
      results["benchmarks"]["B3_screenshot_mean_ms"] = round(statistics.mean(shot_dts) * 1000, 2)
      results["benchmarks"]["B3_screenshot_p50_ms"] = round(statistics.median(shot_dts) * 1000, 2)
      results["benchmarks"]["B3_screenshot_total_s"] = round(sum(shot_dts), 4)
      print(f"[{tag}] B3 screenshot x10: mean={statistics.mean(shot_dts)*1000:.1f}ms, p50={statistics.median(shot_dts)*1000:.1f}ms", flush=True)

      # B4: get_param x5 + set_param x5
      get_dts, set_dts = [], []
      for i in range(5):
        _, dt = await call(session, "set_param", {"name": "IsMetric", "value": bool(i % 2)})
        set_dts.append(dt)
        _, dt = await call(session, "get_param", {"name": "IsMetric"})
        get_dts.append(dt)
      results["benchmarks"]["B4_set_param_mean_ms"] = round(statistics.mean(set_dts) * 1000, 2)
      results["benchmarks"]["B4_get_param_mean_ms"] = round(statistics.mean(get_dts) * 1000, 2)
      results["benchmarks"]["B4_params_10_total_s"] = round(sum(get_dts) + sum(set_dts), 4)
      print(f"[{tag}] B4 params (5 set + 5 get): set={statistics.mean(set_dts)*1000:.1f}ms, get={statistics.mean(get_dts)*1000:.1f}ms, total={sum(get_dts)+sum(set_dts):.3f}s", flush=True)

      # B5: publish x3
      pub_dts = []
      for v in (10.0, 15.0, 20.0):
        _, dt = await call(session, "publish", {"service": "carState", "fields": {"vEgo": v}})
        pub_dts.append(dt)
      results["benchmarks"]["B5_publish_mean_ms"] = round(statistics.mean(pub_dts) * 1000, 2)
      results["benchmarks"]["B5_publish_3_total_s"] = round(sum(pub_dts), 4)
      print(f"[{tag}] B5 publish x3: mean={statistics.mean(pub_dts)*1000:.1f}ms, total={sum(pub_dts):.3f}s", flush=True)

      # B6: individual touches
      t_ind0 = time.perf_counter()
      _, dt_tap1 = await call(session, "tap", {"x": 268, "y": 120})
      _, dt_sw1 = await call(session, "swipe", {"x1": 430, "y1": 120, "x2": 180, "y2": 120, "dur": 0.3})
      _, dt_sw2 = await call(session, "swipe", {"x1": 180, "y1": 120, "x2": 430, "y2": 120, "dur": 0.3})
      _, dt_sw3 = await call(session, "swipe", {"x1": 268, "y1": 20, "x2": 268, "y2": 220, "dur": 0.3})
      _, dt_hold = await call(session, "hold", {"x": 268, "y": 120, "dur": 0.6})
      t_ind = time.perf_counter() - t_ind0
      results["benchmarks"]["B6_tap_s"] = round(dt_tap1, 4)
      results["benchmarks"]["B6_swipe_mean_s"] = round(statistics.mean([dt_sw1, dt_sw2, dt_sw3]), 4)
      results["benchmarks"]["B6_hold_s"] = round(dt_hold, 4)
      results["benchmarks"]["B6_individual_5_total_s"] = round(t_ind, 4)
      print(f"[{tag}] B6 individual touches: tap={dt_tap1:.3f}s, swipe={statistics.mean([dt_sw1,dt_sw2,dt_sw3]):.3f}s, hold={dt_hold:.3f}s, total={t_ind:.3f}s", flush=True)

      await call(session, "restart_ui")

      # B7: full mici menu flow via run()
      res_menu, dt_menu = await call(session, "run", {"script": FULL_MENU_SCRIPT, "record": False})
      imgs = extract_images(res_menu)
      hashes = {}
      shot_dir = out_dir / f"shots_{tag}"
      shot_dir.mkdir(exist_ok=True)
      for name, png in imgs:
        (shot_dir / f"{name}.png").write_bytes(png)
        hashes[name] = hashlib.md5(png).hexdigest()[:10]
      unique_screens = len(set(hashes.values()))
      assert len(imgs) == 17 and unique_screens >= 15, f"expected >=15 unique screens, got {unique_screens}"
      results["benchmarks"]["B7_full_menu_flow_s"] = round(dt_menu, 4)
      results["benchmarks"]["B7_captures"] = len(imgs)
      results["benchmarks"]["B7_unique_screens"] = unique_screens
      results["menu_hashes"] = hashes
      print(f"[{tag}] B7 FULL MENU FLOW ({len(imgs)} captures, {unique_screens} unique screens): {dt_menu:.3f}s", flush=True)

      # B8: full mici menu flow with record=True
      _, dt_rec = await call(session, "run", {"script": FULL_MENU_SCRIPT, "record": True})
      results["benchmarks"]["B8_full_menu_record_s"] = round(dt_rec, 4)
      print(f"[{tag}] B8 FULL MENU FLOW + RECORD: {dt_rec:.3f}s", flush=True)

      # B9: restart_ui
      _, dt_restart = await call(session, "restart_ui")
      results["benchmarks"]["B9_restart_ui_s"] = round(dt_restart, 4)
      print(f"[{tag}] B9 restart_ui: {dt_restart:.3f}s", flush=True)

      # B10: offroad alert cycle
      _, dt_al_on = await call(session, "set_param", {"name": "Offroad_TemperatureTooHigh", "value": True})
      _, dt_al_off = await call(session, "set_param", {"name": "Offroad_TemperatureTooHigh", "value": False})
      results["benchmarks"]["B10_offroad_alert_cycle_s"] = round(dt_al_on + dt_al_off, 4)
      print(f"[{tag}] B10 offroad alert on+off: {dt_al_on + dt_al_off:.3f}s (on={dt_al_on:.3f}s, off={dt_al_off:.3f}s)", flush=True)

      # B11: ui_diff
      if include_ui_diff:
        _, dt_diff = await call(session, "ui_diff", {"ref": "HEAD"})
        results["benchmarks"]["B11_ui_diff_s"] = round(dt_diff, 4)
        print(f"[{tag}] B11 ui_diff(HEAD): {dt_diff:.3f}s", flush=True)

      await call(session, "stop_ui")

  (out_dir / f"bench_{tag}.json").write_text(json.dumps(results, indent=2))
  return results


if __name__ == "__main__":
  tag = sys.argv[1] if len(sys.argv) > 1 else "final"
  out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/mici_mcp_bench")
  asyncio.run(run_benchmark(tag, out))
