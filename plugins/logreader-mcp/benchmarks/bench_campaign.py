#!/usr/bin/env python3
"""End-to-end stdio MCP benchmark campaign for logreader-mcp.

Measures real MCP client -> server timings across cold cache, warm disk cache,
and hot memory queries, and records exact output invariants to catch regressions.

Usage:
  uv run --no-project --with "mcp>=2.3,<3" python benchmarks/bench_campaign.py [tag] [route_dir]
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PLUGIN_DIR = Path(__file__).resolve().parents[1]
OPENPILOT_ROOT = os.environ.get("OPENPILOT_ROOT", str(Path.home() / "openpilot"))
RUN_SH = os.environ.get("LOGREADER_MCP_RUN", str(PLUGIN_DIR / "run.sh"))


def _default_route_dir() -> str:
  env_route = os.environ.get("LOGREADER_BENCH_ROUTE")
  if env_route and Path(env_route).exists():
    return env_route
  if Path("/tmp/logreader_bench_route").exists():
    return "/tmp/logreader_bench_route"
  raise SystemExit("Pass a local route directory with >=2 rlog segments as argv[2] or set LOGREADER_BENCH_ROUTE.")


def _find_segments(route_dir: Path) -> list[Path]:
  segs = sorted(p for p in route_dir.rglob("*") if p.is_file() and ("rlog" in p.name or "qlog" in p.name))
  return segs


async def call(session: ClientSession, name: str, args: dict | None = None):
  t0 = time.perf_counter()
  res = await session.call_tool(name, args or {})
  dt = time.perf_counter() - t0
  if res.is_error:
    txt = "\n".join(c.text for c in res.content if c.type == "text")
    raise RuntimeError(f"Tool {name} failed in {dt:.3f}s: {txt}")
  texts = [c.text for c in res.content if c.type == "text"]
  data = None
  if texts:
    try:
      data = json.loads(texts[0])
    except Exception:
      data = texts[0]
  return res, data, dt


async def run_benchmark(tag: str, route_dir: str, out_dir: Path) -> dict:
  out_dir.mkdir(parents=True, exist_ok=True)
  cache_dir = Path(tempfile.mkdtemp(prefix=f"lr_bench_{tag}_"))
  segs = _find_segments(Path(route_dir))
  results: dict = {"tag": tag, "route_dir": route_dir, "benchmarks": {}, "invariants": {}}

  env = dict(os.environ)
  env["OPENPILOT_ROOT"] = OPENPILOT_ROOT
  env["LOGREADER_MCP_CACHE"] = str(cache_dir)

  server_params = StdioServerParameters(command=RUN_SH, args=[], env=env)
  try:
    t_boot0 = time.perf_counter()
    async with stdio_client(server_params) as (read, write):
      async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        t_boot = time.perf_counter() - t_boot0
        results["benchmarks"]["L1_mcp_boot_s"] = round(t_boot, 4)
        results["tool_count"] = len(tools.tools)
        print(f"[{tag}] L1 MCP boot + list_tools ({len(tools.tools)} tools): {t_boot:.3f}s", flush=True)

        # L2: Cold load_route
        _, lr_data, dt = await call(session, "load_route", {"route": route_dir})
        results["benchmarks"]["L2_cold_load_route_s"] = round(dt, 4)
        results["invariants"]["car"] = lr_data["car"]
        results["invariants"]["duration_s"] = lr_data["duration_s"]
        results["invariants"]["n_services"] = lr_data["n_services"]
        print(f"[{tag}] L2 cold load_route ({len(segs)} segs, {lr_data['car']}): {dt:.3f}s", flush=True)

        # L3: Cold can_summary
        _, can_data, dt = await call(session, "can_summary", {"route": route_dir})
        results["benchmarks"]["L3_cold_can_summary_s"] = round(dt, 4)
        results["invariants"]["can_frames"] = can_data["n_frames"]
        results["invariants"]["can_addrs"] = can_data["n_addresses"]
        print(f"[{tag}] L3 cold can_summary ({can_data['n_frames']} frames, {can_data['n_addresses']} addrs): {dt:.3f}s", flush=True)

        # L4: Cold scalar field extraction (5 services)
        field_specs = [
          ("carState", "vEgo"),
          ("controlsState", "curvature"),
          ("selfdriveState", "enabled"),
          ("carControl", "actuators/accel"),
          ("longitudinalPlan", "aTarget"),
        ]
        f_dts = []
        field_inv = {}
        for svc, fld in field_specs:
          _, fdata, dt = await call(session, "summarize_field", {"route": route_dir, "service": svc, "field": fld})
          f_dts.append(dt)
          field_inv[f"{svc}/{fld}"] = {"n": fdata["n"], "mean": round(fdata["mean"], 5) if fdata.get("mean") is not None else None}
        results["benchmarks"]["L4_cold_5_fields_total_s"] = round(sum(f_dts), 4)
        results["benchmarks"]["L4_cold_field_mean_ms"] = round(statistics.mean(f_dts) * 1000, 2)
        results["invariants"]["fields"] = field_inv
        print(f"[{tag}] L4 cold 5 scalar fields: total={sum(f_dts):.3f}s, mean={statistics.mean(f_dts)*1000:.1f}ms", flush=True)

        # L5: eval_expr + find_windows
        _, ev_data, dt_ev = await call(session, "eval_expr", {
          "route": route_dir,
          "expression": "abs(modelV2.action.desiredCurvature * carState.vEgo**2)",
        })
        _, fw_data, dt_fw = await call(session, "find_windows", {
          "route": route_dir,
          "condition": "selfdriveState.enabled and carState.vEgo > 15",
          "score": "carState.vEgo",
          "min_duration": 1.0,
        })
        results["benchmarks"]["L5_eval_expr_s"] = round(dt_ev, 4)
        results["benchmarks"]["L5_find_windows_s"] = round(dt_fw, 4)
        results["invariants"]["expr_max"] = round(ev_data["max"], 4) if ev_data.get("max") is not None else None
        results["invariants"]["n_windows"] = fw_data["n_windows"]
        print(f"[{tag}] L5 eval_expr={dt_ev:.3f}s, find_windows={dt_fw:.3f}s ({fw_data['n_windows']} windows)", flush=True)

        # L6: route_dbcs + changing_bits + decode_signal
        await call(session, "route_dbcs", {"route": route_dir})
        bus0_addrs = sorted([a for a in can_data["addresses"] if a["bus"] == 0], key=lambda x: -x["count"])
        top_addr = bus0_addrs[0]["address"] if bus0_addrs else can_data["addresses"][0]["address"]
        top_bus = 0 if bus0_addrs else can_data["addresses"][0]["bus"]
        _, cb_data, dt_cb = await call(session, "changing_bits", {"route": route_dir, "address": top_addr, "bus": top_bus})
        dt_dec = None
        dec_n = None
        for cand_addr, cand_sig, cand_bus in [(0x125, "STEERING_ANGLE", 1), (0x125, "STEERING_ANGLE", 0), (0xEA, "MDPS_Typ", 1), (0xA0, "WHEEL_SPEED_1", 1)]:
          _, d_res, d_dt = await call(session, "decode_signal", {"route": route_dir, "address": cand_addr, "signal": cand_sig, "bus": cand_bus})
          if isinstance(d_res, dict) and "error" not in d_res:
            dt_dec = d_dt
            dec_n = d_res["n"]
            results["invariants"]["decode"] = {
              "addr": hex(cand_addr), "bus": cand_bus, "sig": cand_sig,
              "n": d_res["n"], "v0": d_res["v"][0], "vlast": d_res["v"][-1],
            }
            break
        results["benchmarks"]["L6_changing_bits_s"] = round(dt_cb, 4)
        results["benchmarks"]["L6_decode_signal_s"] = round(dt_dec, 4) if dt_dec is not None else None
        results["invariants"]["changing_bits"] = cb_data.get("n_changing_bits")
        if dt_dec is not None:
          print(f"[{tag}] L6 changing_bits={dt_cb:.3f}s, decode_signal={dt_dec:.3f}s (n={dec_n})", flush=True)
        else:
          print(f"[{tag}] L6 changing_bits={dt_cb:.3f}s, decode_signal=N/A", flush=True)

        # L7: events_timeline + engagement_summary + health_scan
        _, ev_tl, dt_etl = await call(session, "events_timeline", {"route": route_dir})
        _, eng, dt_eng = await call(session, "engagement_summary", {"route": route_dir})
        _, hlth, dt_hlth = await call(session, "health_scan", {"route": route_dir})
        results["benchmarks"]["L7_events_s"] = round(dt_etl, 4)
        results["benchmarks"]["L7_engagement_s"] = round(dt_eng, 4)
        results["benchmarks"]["L7_health_scan_s"] = round(dt_hlth, 4)
        results["invariants"]["events_n"] = ev_tl["n_transitions"]
        results["invariants"]["engaged_s"] = eng["engaged_s"]
        results["invariants"]["health_findings"] = hlth["n_findings"]
        print(f"[{tag}] L7 events={dt_etl:.3f}s, engagement={dt_eng:.3f}s ({eng['engaged_s']}s), health={dt_hlth:.3f}s", flush=True)

        # L8: plot_route (cold + warm 3-panel PNG)
        plot_args = {
          "route": route_dir,
          "series": ["carState/vEgo", "controlsState/curvature", "selfdriveState.personality"],
        }
        res_plot, _, dt_plot_cold = await call(session, "plot_route", plot_args)
        _, _, dt_plot_warm = await call(session, "plot_route", plot_args)
        png_bytes = next(c.data for c in res_plot.content if c.type == "image")
        results["benchmarks"]["L8_plot_route_cold_s"] = round(dt_plot_cold, 4)
        results["benchmarks"]["L8_plot_route_warm_s"] = round(dt_plot_warm, 4)
        results["invariants"]["plot_png_b64_len"] = len(png_bytes)
        print(f"[{tag}] L8 plot_route (3 panels): cold={dt_plot_cold:.3f}s, warm={dt_plot_warm:.3f}s", flush=True)

        # L9: panda_safety_config + panda_blocked_messages + panda_replay
        _, _, dt_pcfg = await call(session, "panda_safety_config", {"route": route_dir})
        _, _, dt_pblk = await call(session, "panda_blocked_messages", {"route": route_dir})
        _, prep, dt_prep = await call(session, "panda_replay", {"route": route_dir})
        results["benchmarks"]["L9_panda_cfg_s"] = round(dt_pcfg, 4)
        results["benchmarks"]["L9_panda_blocked_s"] = round(dt_pblk, 4)
        results["benchmarks"]["L9_panda_replay_s"] = round(dt_prep, 4)
        results["invariants"]["panda_tx"] = prep.get("n_tx")
        results["invariants"]["panda_blocked"] = prep.get("n_blocked")
        print(f"[{tag}] L9 panda: cfg={dt_pcfg:.3f}s, blocked={dt_pblk:.3f}s, replay={dt_prep:.3f}s (tx={prep.get('n_tx')}, blocked={prep.get('n_blocked')})", flush=True)

        # L10: compare_routes (first two segments)
        if len(segs) >= 2:
          _, cmp_data, dt_cmp = await call(session, "compare_routes", {"route_a": str(segs[0]), "route_b": str(segs[1])})
          results["benchmarks"]["L10_compare_routes_s"] = round(dt_cmp, 4)
          results["invariants"]["compare_metrics"] = len(cmp_data["metrics"])
          print(f"[{tag}] L10 compare_routes ({segs[0].parent.name} vs {segs[1].parent.name}): {dt_cmp:.3f}s", flush=True)

        # L11: Warm disk-cache reload
        await call(session, "clear_route_cache")
        t_w0 = time.perf_counter()
        _, _, dt_wload = await call(session, "load_route", {"route": route_dir})
        _, _, dt_wcan = await call(session, "can_summary", {"route": route_dir})
        _, _, dt_wfld = await call(session, "summarize_field", {"route": route_dir, "service": "carState", "field": "vEgo"})
        t_warm = time.perf_counter() - t_w0
        results["benchmarks"]["L11_warm_reload_total_s"] = round(t_warm, 4)
        print(f"[{tag}] L11 warm disk reload (load+can+field): {t_warm:.3f}s (load={dt_wload:.3f}s, can={dt_wcan:.3f}s, field={dt_wfld:.3f}s)", flush=True)

        # L12: Hot in-memory queries (5 rapid calls)
        hot_dts = []
        for fn, a in [
          ("list_services", {"route": route_dir}),
          ("get_field", {"route": route_dir, "service": "carState", "field": "vEgo", "max_points": 500}),
          ("eval_expr", {"route": route_dir, "expression": "carState.vEgo * 3.6"}),
          ("find_windows", {"route": route_dir, "condition": "carState.vEgo > 20"}),
          ("can_summary", {"route": route_dir}),
        ]:
          _, _, d = await call(session, fn, a)
          hot_dts.append(d)
        results["benchmarks"]["L12_hot_5_queries_total_s"] = round(sum(hot_dts), 4)
        results["benchmarks"]["L12_hot_query_mean_ms"] = round(statistics.mean(hot_dts) * 1000, 2)
        print(f"[{tag}] L12 hot 5 queries: total={sum(hot_dts)*1000:.1f}ms, mean={statistics.mean(hot_dts)*1000:.1f}ms", flush=True)

  finally:
    shutil.rmtree(cache_dir, ignore_errors=True)

  out_path = out_dir / f"lr_bench_{tag}.json"
  out_path.write_text(json.dumps(results, indent=2))
  print(f"[{tag}] saved -> {out_path}", flush=True)
  return results


if __name__ == "__main__":
  tag = sys.argv[1] if len(sys.argv) > 1 else "run"
  route_dir = sys.argv[2] if len(sys.argv) > 2 else _default_route_dir()
  out = Path(sys.argv[3]) if len(sys.argv) > 3 else Path("/tmp/lr_mcp_bench")
  asyncio.run(run_benchmark(tag, route_dir, out))
