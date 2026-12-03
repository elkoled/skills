"""MCP server that drives the openpilot UI locally for fast build/validate loops.

Architecture:
  - The UI runs via ui_runner.py inside the checkout's venv with OFFSCREEN=1 and a
    hidden window on a persistent shared Xvfb display (never restarted across restart_ui).
  - Control, touch injection, screenshots, params, and cereal publishing go over a local
    Unix domain socket directly into the UI process (zero X11 round-trips, zero per-call
    subprocess spawns).
  - In fast-clock mode (default when offroad/interactive), touches, animations, and menu
    chains step on a deterministic virtual clock at full software-renderer speed
    (~500-1000 FPS), running a full menu tour in under a second.
  - When start_replay or publish(background=True) starts, the runner switches cleanly to
    wall-clock mode so live driving data plays in real time, then returns to fast-clock
    mode when stopped.

Coordinates are the upright capture frame: small UI 536x240, big (tici) UI 2160x1080,
origin top-left.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

if TYPE_CHECKING:
  from PIL import Image as PILImage

SIZES = {
  "small": (536, 240),
  "big": (2160, 1080),
}

UI_READY_TIMEOUT = 40.0
UI_RUNNER = Path(__file__).resolve().parent / "ui_runner.py"
REPLAY_READY_TIMEOUT = 40.0
ONROAD_MOTION = 0.3
DEMO_START = 90
DEMO_ROUTE = "5beb9b58bd12b691/0000010a--a51155e496"
ROUTE_CACHE = Path("/tmp/op_ui_mcp_routes")
ROUTE_CACHE_SEGMENTS = 3
ROUTE_CACHE_SCRIPT = Path(__file__).resolve().parent / "route_cache.py"

CLIP_DIR = Path("/tmp/op_ui_mcp_clips")
CLIP_RUNNER = Path(__file__).resolve().parent / "clip_runner.py"
FAST_CLIP = Path(__file__).resolve().parent / "fast_clip.py"
UI_DIFF_RUNNER = Path(__file__).resolve().parent / "ui_diff_runner.py"
MAP_FRAMES_RUNNER = Path(__file__).resolve().parent / "map_frames_runner.py"
MAPSD_RUNNER = Path(__file__).resolve().parent / "mapsd_runner.py"
MAP_DIR = Path("/tmp/op_ui_mcp_maps")
MAP_FORMAT = "c2"
DEFAULT_TILES = Path.home() / ".comma" / "navigation" / "tiles"
NAV_DESTINATION = {"latitude": 0.0, "longitude": 0.0}
ROUTE_RE = r"([0-9a-f]{16})[/|]([0-9a-f]{8}--[0-9a-f]{10}|\d{4}-\d{2}-\d{2}--\d{2}-\d{2}-\d{2})"
UI_DIFF_FPS = 60
UI_DIFF_GAP = 30

# Skip transient/schema-fragile host params when seeding a fresh session prefix
_SKIP_SEED_PARAMS = frozenset({"Notifications"})

# Reusable MCP 2.3 tool annotations
_RO_LOCAL = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
_MUT_LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
_MUT_IDEM = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_MUT_NET = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)


def _ff(name: str) -> str:
  return f"/usr/bin/{name}" if os.path.exists(f"/usr/bin/{name}") else (shutil.which(name) or name)


def _pkg_prefix(root: Path) -> str | None:
  for prefix in ("", "openpilot"):
    if (root / prefix / "selfdrive" / "ui" / "ui.py").exists():
      return prefix
  return None


def _is_checkout(p: Path) -> bool:
  return (p / "SConstruct").exists() and _pkg_prefix(p) is not None


def _find_openpilot_root() -> Path:
  env = os.getenv("OPENPILOT_ROOT")
  if env:
    return Path(env).expanduser().resolve()
  for start in (Path.cwd().resolve(), Path(__file__).resolve()):
    for p in [start, *start.parents]:
      if _is_checkout(p):
        return p
  return Path.home() / "openpilot"


def _is_built(root: Path) -> bool:
  return any(any((root / d).glob(pat)) for d in ("msgq_repo/msgq", "msgq") for pat in ("_ipc*.so", "ipc_pyx*.so"))


def _tiles_dir(tiles_dir: str) -> str:
  if tiles_dir:
    p = Path(tiles_dir).expanduser().resolve()
    if not (p / "version").exists():
      raise ToolError(f"no tile cache at {p}: copy a device's /data/navigation/tiles there (it has a 'version' file)")
    return str(p)
  return str(DEFAULT_TILES) if (DEFAULT_TILES / "version").exists() else ""


OPENPILOT_ROOT = _find_openpilot_root()

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()#][0-9A-Za-z]|[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _strip_ansi(s: str) -> str:
  return _ANSI.sub("", s)


class UISessionError(ToolError):
  pass


def _sweep_stale_prefixes() -> None:
  pat = re.compile(r"(?:\.comma|msgq_)?(?:op_ui_mcp_|fastclip)(\d+)")
  for base, names in ((Path.home(), os.listdir(Path.home())), (Path("/dev/shm"), os.listdir("/dev/shm"))):
    for name in names:
      m = pat.match(name)
      if m is None or Path(f"/proc/{m.group(1)}").exists():
        continue
      p = base / name
      if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
      else:
        p.unlink(missing_ok=True)


def _rpc_send(sock: socket.socket, meta: dict) -> None:
  meta = dict(meta)
  meta["_blobs"] = []
  hdr = json.dumps(meta).encode("utf-8")
  sock.sendall(struct.pack("<I", len(hdr)) + hdr)


def _rpc_recv_exact(sock: socket.socket, n: int) -> bytes:
  buf = bytearray(n)
  view = memoryview(buf)
  got = 0
  while got < n:
    chunk = sock.recv_into(view[got:], n - got)
    if chunk == 0:
      raise EOFError("UI runner closed connection")
    got += chunk
  return bytes(buf)


def _rpc_recv(sock: socket.socket) -> tuple[dict, list[bytes]]:
  (hdr_len,) = struct.unpack("<I", _rpc_recv_exact(sock, 4))
  meta = json.loads(_rpc_recv_exact(sock, hdr_len).decode("utf-8"))
  blobs = [_rpc_recv_exact(sock, sz) for sz in meta.pop("_blobs", ())]
  return meta, blobs


def _read_version_constants(root: Path, pkg_prefix: str) -> tuple[str | None, str | None]:
  vp = root / pkg_prefix / "common" / "version.py"
  if not vp.exists():
    return None, None
  txt = vp.read_text(errors="ignore")
  terms = re.search(r'^\s*terms_version(?:\s*:\s*[^=]+)?\s*=\s*["\']([^"\']+)["\']', txt, re.M)
  train = re.search(r'^\s*training_version(?:\s*:\s*[^=]+)?\s*=\s*["\']([^"\']+)["\']', txt, re.M)
  return (terms.group(1) if terms else None), (train.group(1) if train else None)


_PARAM_HELPER_CODE = (
  "import json, sys\n"
  "from openpilot.common.params import Params\n"
  "p = Params()\n"
  "try:\n"
  "  from openpilot.selfdrive.selfdrived.alertmanager import OFFROAD_ALERTS\n"
  "except ImportError:\n"
  "  OFFROAD_ALERTS = {}\n"
  "for line in sys.stdin:\n"
  "  req = json.loads(line)\n"
  "  try:\n"
  "    op, name = req['op'], req['name']\n"
  "    if op == 'get':\n"
  "      v = p.get(name)\n"
  "      if isinstance(v, bytes): v = v.decode(errors='replace')\n"
  "      out = {'ok': True, 'value': v}\n"
  "    elif op == 'set':\n"
  "      v = req['value']\n"
  "      alert = name in OFFROAD_ALERTS or name.startswith('Offroad_') or name in ('UpdaterNewDescription', 'UpdateAvailable')\n"
  "      if name in OFFROAD_ALERTS and isinstance(v, bool):\n"
  "        v = dict(OFFROAD_ALERTS[name], extra='') if v else None\n"
  "      if v is None:\n"
  "        p.remove(name)\n"
  "      else:\n"
  "        put = p.put_bool if isinstance(v, bool) else p.put\n"
  "        try: put(name, v, block=True)\n"
  "        except TypeError: put(name, v)\n"
  "      out = {'ok': True, 'alert': alert}\n"
  "    else:\n"
  "      out = {'ok': False, 'error': f'unknown op {op}'}\n"
  "  except Exception as e:\n"
  "    out = {'ok': False, 'error': str(e)}\n"
  "  print(json.dumps(out, default=str), flush=True)\n"
)


class UISession:
  def __init__(self, root: Path):
    self.root = root
    self.pkg_prefix = _pkg_prefix(root) or ""
    self.mode = "small"
    self.instant_onroad = True
    self.fast_clock = True
    self.prefix = f"op_ui_mcp_{os.getpid()}"
    self._prefix_ready = False
    self.width = 0
    self.height = 0
    self.display_num: int | None = None
    self.display_name = ""
    self._xvfb: subprocess.Popen | None = None
    self._ui: subprocess.Popen | None = None
    self._sock_path = f"/tmp/op_ui_mcp_ctrl_{os.getpid()}.sock"
    self._rpc_sock: socket.socket | None = None
    self._param_helper: subprocess.Popen | None = None
    self._replay: subprocess.Popen | None = None
    self._publisher: subprocess.Popen | None = None
    self._mapsd: subprocess.Popen | None = None
    self._render_prefix_ready = False
    self.ui_log = ""
    self.replay_log = ""
    self.publish_log = ""
    self.mapsd_log = ""

  def is_running(self) -> bool:
    return self._ui is not None and self._ui.poll() is None

  def set_root(self, root: str) -> None:
    p = Path(root).expanduser().resolve()
    if p == self.root:
      return
    if not (p / "SConstruct").exists():
      raise UISessionError(f"not an openpilot checkout: {p}")
    prefix = _pkg_prefix(p)
    if prefix is None:
      raise UISessionError(f"no selfdrive/ui/ui.py under {p}")
    if self.is_running():
      raise UISessionError("stop the UI before changing root")
    self._kill_proc("_param_helper")
    self.root = p
    self.pkg_prefix = prefix

  def ensure_prefix(self) -> None:
    if self._prefix_ready:
      return
    self._setup_prefix(self.prefix)
    self._prefix_ready = True

  # Pure-Python prefix setup (~1ms vs ~400ms subprocess). Seeds from ~/.comma/params/d,
  # skips stale Notifications, and syncs terms/training versions so onboarding is skipped cleanly.
  def _setup_prefix(self, prefix: str) -> None:
    os.makedirs(f"/dev/shm/msgq_{prefix}", exist_ok=True)
    home = Path.home() / f".comma{prefix}"
    home.mkdir(exist_ok=True)
    auth = Path.home() / ".comma" / "auth.json"
    if auth.exists() and not (home / "auth.json").exists():
      (home / "auth.json").symlink_to(auth)
    params_root = home / "params"
    real_dir = params_root / ".tmp_init"
    real_dir.mkdir(parents=True, exist_ok=True)
    link = params_root / prefix
    if not link.exists():
      link.symlink_to(real_dir)
    src = Path.home() / ".comma" / "params" / "d"
    if src.is_dir():
      for entry in os.scandir(src):
        if entry.is_file() and entry.name not in _SKIP_SEED_PARAMS:
          shutil.copy2(entry.path, real_dir / entry.name)
    terms_v, train_v = _read_version_constants(self.root, self.pkg_prefix)
    if terms_v:
      (real_dir / "HasAcceptedTerms").write_text(terms_v)
    if train_v:
      (real_dir / "CompletedTrainingVersion").write_text(train_v)

  @property
  def render_prefix(self) -> str:
    return f"{self.prefix}_clip"

  def _ensure_xvfb(self) -> str:
    if self._xvfb is not None and self._xvfb.poll() is None and self.display_name:
      return self.display_name
    self.display_num = self._free_display(99)
    self.display_name = f":{self.display_num}"
    with open(f"/tmp/op_ui_mcp_xvfb{self.display_num}.log", "w") as xvfb_log:
      self._xvfb = subprocess.Popen(
        ["Xvfb", self.display_name, "-screen", "0", "640x480x24", "-nolisten", "tcp"],
        stdout=xvfb_log, stderr=subprocess.STDOUT, start_new_session=True,
      )
    self._wait_for_xserver(self.display_name)
    return self.display_name

  def render_display(self) -> str:
    return self._ensure_xvfb()

  def cleanup_prefix(self) -> None:
    self._kill_proc("_param_helper")
    self._kill_proc("_xvfb")
    Path(self._sock_path).unlink(missing_ok=True)
    for prefix in (self.prefix, self.render_prefix):
      shutil.rmtree(f"/dev/shm/msgq_{prefix}", ignore_errors=True)
      shutil.rmtree(Path.home() / f".comma{prefix}", ignore_errors=True)
    self._prefix_ready = self._render_prefix_ready = False

  def _rel(self, *parts: str) -> str:
    return str(Path(self.pkg_prefix, *parts))

  def _env(self) -> dict:
    env = dict(os.environ)
    venv_bin = self.root / ".venv" / "bin"
    if venv_bin.exists():
      env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
    env["OPENPILOT_PREFIX"] = self.prefix
    env.setdefault("COMMA_CACHE", "/tmp/comma_download_cache")
    if self.pkg_prefix:
      existing = env.get("PYTHONPATH")
      env["PYTHONPATH"] = str(self.root) + (os.pathsep + existing if existing else "")
    return env

  def _python(self) -> list[str]:
    venv_python = self.root / ".venv" / "bin" / "python"
    if venv_python.exists():
      return [str(venv_python)]
    return ["uv", "run", "--no-sync", "python3"]

  def _free_display(self, start: int = 99) -> int:
    for n in range(start, start + 128):
      if not os.path.exists(f"/tmp/.X{n}-lock") and not os.path.exists(f"/tmp/.X11-unix/X{n}"):
        return n
    raise UISessionError("no free X display found")

  def _wait_for_xserver(self, name: str, timeout: float = 10.0) -> None:
    from Xlib import display
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
      if self._xvfb and self._xvfb.poll() is not None:
        raise UISessionError(f"Xvfb exited early (code {self._xvfb.returncode}); "
                             f"see /tmp/op_ui_mcp_xvfb{self.display_num}.log")
      try:
        d = display.Display(name)
        d.close()
        return
      except Exception as e:  # noqa: BLE001
        last = e
        time.sleep(0.01)
    raise UISessionError(f"X server {name} did not come up: {last}")

  def _close_rpc(self) -> None:
    if self._rpc_sock is not None:
      try:
        self._rpc_sock.close()
      except Exception:  # noqa: BLE001
        pass
      self._rpc_sock = None

  def _rpc(self, op: str, timeout: float = 60.0, **kwargs) -> tuple[dict, list[bytes]]:
    if not self.is_running():
      raise UISessionError("UI is not running; call start_ui first")
    for attempt in range(2):
      if self._rpc_sock is None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(self._sock_path)
        self._rpc_sock = s
      else:
        self._rpc_sock.settimeout(timeout)
      try:
        _rpc_send(self._rpc_sock, {"op": op, **kwargs})
        resp, blobs = _rpc_recv(self._rpc_sock)
        break
      except Exception as e:  # noqa: BLE001
        self._close_rpc()
        if attempt == 0 and self.is_running() and op != "quit":
          continue
        if not self.is_running():
          raise UISessionError(f"UI exited during {op}: {self.logs(15)}") from e
        raise UISessionError(f"UI RPC {op} failed: {e}") from e
    if not resp.get("ok"):
      raise UISessionError(f"{op} failed: {resp.get('error', 'unknown error')}")
    return resp, blobs

  def _wait_ui_ready(self, timeout: float = UI_READY_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      if not self.is_running():
        return False
      if os.path.exists(self._sock_path):
        try:
          resp, _ = self._rpc("ping", timeout=5.0)
          self.width = int(resp["width"])
          self.height = int(resp["height"])
          return True
        except Exception:  # noqa: BLE001
          pass
      time.sleep(0.01)
    return False

  def start(self, mode: str = "small", show_touches: bool = False, show_fps: bool = False,
            extra_env: dict | None = None, instant_onroad: bool | None = None,
            fast_clock: bool | None = None, keep_feeds: bool = False) -> dict:
    if mode not in SIZES:
      raise UISessionError(f"unknown mode {mode!r}; use one of {list(SIZES)}")
    if self.is_running():
      raise UISessionError("UI already running; call stop_ui first or use restart_ui")
    if not _is_checkout(self.root):
      raise UISessionError(f"{self.root} is not an openpilot checkout; pass root= or set OPENPILOT_ROOT")
    if not _is_built(self.root):
      raise UISessionError(f"{self.root} is not built (no msgq _ipc); run `scons -j$(nproc)` there or pass root=")
    self.stop(quiet=True, keep_feeds=keep_feeds, keep_xvfb=True)
    self.ensure_prefix()

    self.mode = mode
    if instant_onroad is not None:
      self.instant_onroad = instant_onroad
    if fast_clock is not None:
      self.fast_clock = fast_clock
    self.width, self.height = SIZES[mode]
    disp_name = self._ensure_xvfb()
    Path(self._sock_path).unlink(missing_ok=True)

    # If replay or background publish is already running (restart_ui), boot in live mode
    live = (self._replay is not None and self._replay.poll() is None) or (
      self._publisher is not None and self._publisher.poll() is None
    )

    try:
      env = self._env()
      env.update({
        "DISPLAY": disp_name,
        "SCALE": "1.0",
        "BIG": "1" if mode == "big" else "0",
        "SHOW_TOUCHES": "1" if show_touches else "0",
        "SHOW_FPS": "1" if show_fps else "0",
        "QT_QPA_PLATFORM": "offscreen",
        "OP_UI_MCP_INSTANT_ONROAD": "1" if self.instant_onroad else "0",
        "OP_UI_MCP_FAST_CLOCK": "1" if (self.fast_clock and not live) else "0",
      })
      if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})

      self.ui_log = f"/tmp/op_ui_mcp_ui{self.display_num}.log"
      with open(self.ui_log, "w") as ui_log_f:
        self._ui = subprocess.Popen(
          [*self._python(), str(UI_RUNNER), self._sock_path],
          cwd=str(self.root), env=env,
          stdout=ui_log_f, stderr=subprocess.STDOUT,
          start_new_session=True,
        )
    except Exception:
      self.stop(quiet=True, keep_xvfb=True)
      raise

    ready = self._wait_ui_ready(UI_READY_TIMEOUT)
    status = self.status()
    status["rendered"] = ready
    if not ready:
      status["hint"] = f"UI did not render in {UI_READY_TIMEOUT}s; check logs via the 'logs' tool"
    return status

  def restart(self, mode: str | None = None, show_touches: bool = False, show_fps: bool = False) -> dict:
    self.stop(quiet=True, keep_feeds=True, keep_xvfb=True)
    return self.start(mode=mode or self.mode, show_touches=show_touches, show_fps=show_fps, keep_feeds=True)

  def stop(self, quiet: bool = False, keep_feeds: bool = False, keep_xvfb: bool = False) -> dict:
    if not keep_feeds:
      self.stop_replay(quiet=True)
      self.stop_publish(quiet=True)
      self.stop_mapsd(quiet=True)
    if self.is_running() and os.path.exists(self._sock_path):
      try:
        self._rpc("quit", timeout=1.0)
        self._ui.wait(timeout=2.0)
      except Exception:  # noqa: BLE001
        pass
    self._close_rpc()
    self._kill_proc("_ui")
    Path(self._sock_path).unlink(missing_ok=True)
    if not keep_xvfb:
      self._kill_proc("_xvfb")
      self.display_name = ""
      self.display_num = None
    return {"stopped": True} if not quiet else {}

  def status(self) -> dict:
    return {
      "running": self.is_running(),
      "mode": self.mode,
      "instant_onroad": self.instant_onroad,
      "fast_clock": self.fast_clock,
      "resolution": f"{self.width}x{self.height}" if self.width else None,
      "display": self.display_name or None,
      "openpilot_root": str(self.root),
      "pkg_prefix": self.pkg_prefix or None,
      "openpilot_prefix": self.prefix,
      "replay_running": self._replay is not None and self._replay.poll() is None,
      "publish_running": self._publisher is not None and self._publisher.poll() is None,
      "mapsd_running": self._mapsd is not None and self._mapsd.poll() is None,
      "ui_log": self.ui_log or None,
    }

  def screenshot_png(self, settle: bool = False) -> bytes:
    _, blobs = self._rpc("screenshot", settle=settle)
    return blobs[0]

  def tap_png(self, x: int, y: int, hold: float = 0.08) -> bytes:
    _, blobs = self._rpc("tap", x=int(x), y=int(y), hold=float(hold))
    return blobs[0]

  def swipe_png(self, x1: int, y1: int, x2: int, y2: int, dur: float = 0.4) -> bytes:
    _, blobs = self._rpc("swipe", x1=int(x1), y1=int(y1), x2=int(x2), y2=int(y2), dur=float(dur))
    return blobs[0]

  def hold_png(self, x: int, y: int, dur: float = 0.8) -> bytes:
    _, blobs = self._rpc("hold", x=int(x), y=int(y), dur=float(dur))
    return blobs[0]

  def run_chain(self, script: str, record: bool = False) -> tuple[list[str], list[tuple[str, bytes]], Path | None]:
    steps = []
    for raw in re.split(r"[;\n]", script):
      line = raw.split("#", 1)[0].strip()
      if line:
        steps.append(shlex.split(line))
    out: Path | None = None
    if record:
      CLIP_DIR.mkdir(parents=True, exist_ok=True)
      out = CLIP_DIR / f"run_{time.strftime('%Y%m%d_%H%M%S')}.mp4"
    resp, blobs = self._rpc("run", timeout=180.0, steps=steps, record_path=str(out) if out else "")
    shots = list(zip(resp["names"], blobs, strict=True))
    return resp["log"], shots, out

  def _param_helper_call(self, req: dict) -> dict:
    self.ensure_prefix()
    if self._param_helper is None or self._param_helper.poll() is not None:
      self._param_helper = subprocess.Popen(
        [*self._python(), "-u", "-c", _PARAM_HELPER_CODE],
        cwd=str(self.root), env=self._env(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
      )
    assert self._param_helper.stdin is not None and self._param_helper.stdout is not None
    self._param_helper.stdin.write(json.dumps(req) + "\n")
    self._param_helper.stdin.flush()
    line = self._param_helper.stdout.readline()
    if not line:
      err = self._param_helper.stderr.read() if self._param_helper.stderr else ""
      self._kill_proc("_param_helper")
      raise UISessionError(f"param helper exited: {err.strip()}")
    resp = json.loads(line)
    if not resp.get("ok"):
      raise UISessionError(f"{req['op']}_param failed: {resp.get('error')}")
    return resp

  def get_param(self, name: str):
    if self.is_running():
      resp, _ = self._rpc("get_param", name=name)
      return resp["value"]
    return self._param_helper_call({"op": "get", "name": name})["value"]

  def set_param(self, name: str, value: bool | int | float | str | dict | list | None) -> bool:
    if self.is_running():
      resp, _ = self._rpc("set_param", name=name, value=value)
      return bool(resp["alert"])
    return bool(self._param_helper_call({"op": "set", "name": name, "value": value})["alert"])

  def _sync_clock_mode(self) -> None:
    if not self.is_running():
      return
    live = (self._replay is not None and self._replay.poll() is None) or (
      self._publisher is not None and self._publisher.poll() is None
    )
    self._rpc("set_realtime", realtime=(live or not self.fast_clock))

  def publish(self, service: str, fields: dict, hz: float = 0.0, secs: float = 0.0,
              background: bool = False) -> str:
    if not self.is_running():
      raise UISessionError("start the UI before publish so they share the same msgq")
    if hz <= 0 and secs > 0:
      raise UISessionError("secs needs hz > 0")
    if background and hz <= 0:
      raise UISessionError("background publish needs hz > 0")
    if hz > 0 and secs <= 0 and not background:
      raise UISessionError("a foreground repeat needs secs > 0; use background=True for indefinite")
    if not background:
      resp, _ = self._rpc("publish", timeout=max(60.0, secs + 30.0), service=service, fields=fields, hz=hz, secs=secs)
      return str(resp["result"])

    cereal_pkg = f"{self.pkg_prefix}.cereal" if self.pkg_prefix else "cereal"
    code = (
      "import sys, time, json\n"
      f"from {cereal_pkg} import messaging\n"
      f"service = {service!r}\n"
      f"fields = json.loads({json.dumps(fields)!r})\n"
      f"hz, secs = {hz!r}, {secs!r}\n"
      "pm = messaging.PubMaster([service])\n"
      "msg = messaging.new_message(service)\n"
      "for path, val in fields.items():\n"
      "  obj = getattr(msg, service)\n"
      "  parts = path.split('.')\n"
      "  for p in parts[:-1]:\n"
      "    obj = getattr(obj, p)\n"
      "  setattr(obj, parts[-1], val)\n"
      "pm.send(service, msg)\n"
      "print('READY', file=sys.stderr, flush=True)\n"
      "end = None if secs <= 0 else time.monotonic() + secs\n"
      "while end is None or time.monotonic() < end:\n"
      "  time.sleep(1.0 / hz)\n"
      "  pm.send(service, msg)\n"
    )
    cmd = [*self._python(), "-c", code]
    self.stop_publish(quiet=True)
    self.publish_log = f"/tmp/op_ui_mcp_publish{self.display_num}.log"
    with open(self.publish_log, "w") as log_f:
      self._publisher = subprocess.Popen(cmd, cwd=str(self.root), env=self._env(),
                                          stdout=log_f, stderr=subprocess.STDOUT,
                                          stdin=subprocess.DEVNULL, start_new_session=True)
    self._sync_clock_mode()
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
      rc = self._publisher.poll()
      if rc is not None and rc != 0:
        err = self._read_log(self.publish_log)
        self._publisher = None
        self._sync_clock_mode()
        raise UISessionError(f"publish failed: {err}")
      if rc == 0 or "READY" in self._read_log(self.publish_log):
        break
      time.sleep(0.05)
    return f"publishing {service} in background (pid {self._publisher.pid}); stop with stop_publish"

  def stop_publish(self, quiet: bool = False) -> dict:
    self._kill_proc("_publisher")
    self._sync_clock_mode()
    return {} if quiet else {"publish_stopped": True}

  def go_offroad(self) -> str:
    return self.publish("deviceState", {"started": False}, hz=20, secs=0.5)

  def clear_alerts(self) -> str:
    self.stop_publish(quiet=True)
    return self.publish("selfdriveState",
                        {"alertText1": "", "alertText2": "", "alertSize": "none", "alertStatus": "normal"},
                        hz=25, secs=1.5)

  def start_replay(self, route: str = "", extra_args: list[str] | None = None) -> dict:
    if not self.is_running():
      raise UISessionError("start the UI before replay so they share the same msgq")
    self.stop_replay(quiet=True)
    args = [self._rel("tools", "replay", "replay")]
    args.append(route if route else "--demo")
    if extra_args:
      args += list(extra_args)
    self.replay_log = f"/tmp/op_ui_mcp_replay{self.display_num}.log"
    env = self._env()
    env["DISPLAY"] = self.display_name
    with open(self.replay_log, "w") as log_f:
      self._replay = subprocess.Popen(args, cwd=str(self.root), env=env,
                                      stdout=log_f, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, start_new_session=True)
    self._sync_clock_mode()
    time.sleep(0.05)
    alive = self._replay.poll() is None
    return {"replay_started": alive, "args": args, "replay_log": self.replay_log}

  def cache_route(self, route: str, first_seg: int, dcam: bool, ecam: bool) -> Path | None:
    m = re.fullmatch(ROUTE_RE, route)
    if m is None:
      return None
    self.ensure_prefix()
    cache_dir = ROUTE_CACHE / f"{m.group(1)}_{m.group(2)}"
    wanted = ["fcamera.hevc"] + (["dcamera.hevc"] if dcam else []) + (["ecamera.hevc"] if ecam else [])
    seg_dirs = [cache_dir / f"{m.group(2)}--{seg}" for seg in range(first_seg, first_seg + ROUTE_CACHE_SEGMENTS)]
    have = all((d / f).exists() for d in seg_dirs for f in wanted) and all(any(d.glob("?log*")) for d in seg_dirs)
    if not have:
      cmd = [*self._python(), str(ROUTE_CACHE_SCRIPT), f"{m.group(1)}/{m.group(2)}", str(cache_dir), str(first_seg),
             str(ROUTE_CACHE_SEGMENTS), *(["dcam"] if dcam else []), *(["ecam"] if ecam else [])]
      res = subprocess.run(cmd, cwd=str(self.root), env=self._env(), capture_output=True, text=True, timeout=600)
      if res.returncode != 0 or not (seg_dirs[0] / "fcamera.hevc").exists():
        return None
    return cache_dir

  def wait_onroad(self, timeout: float = REPLAY_READY_TIMEOUT) -> tuple[bool, bytes]:
    resp, blobs = self._rpc(
      "wait_onroad", timeout=timeout + 5.0,
      motion_need=(ONROAD_MOTION if self.instant_onroad else 1.5),
    )
    return bool(resp["onroad"]), blobs[0]

  def start_mapsd(self, tiles_dir: str = "") -> dict:
    if not self.is_running():
      raise UISessionError("start the UI before start_nav so they share the same msgq")
    if not (self.root / self._rel("selfdrive", "navigation", "mapsd.py")).exists():
      raise UISessionError(f"{self.root} has no selfdrive/navigation/mapsd.py, check out a branch with navigation")
    tiles = _tiles_dir(tiles_dir)
    self.stop_mapsd(quiet=True)
    self.set_param("NavigationEnabled", True)
    self.set_param("NavDestination", NAV_DESTINATION)
    self.mapsd_log = f"/tmp/op_ui_mcp_mapsd{self.display_num}.log"
    with open(self.mapsd_log, "w") as log_f:
      self._mapsd = subprocess.Popen([*self._python(), str(MAPSD_RUNNER), tiles], cwd=str(self.root), env=self._env(),
                                     stdout=log_f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    time.sleep(0.5)
    if self._mapsd.poll() is not None:
      raise UISessionError(f"mapsd exited: {self._read_log(self.mapsd_log)}")
    return {"mapsd_started": True, "tiles": tiles or "online (needs a device key, fails on a PC)", "mapsd_log": self.mapsd_log}

  def stop_mapsd(self, quiet: bool = False) -> dict:
    self._kill_proc("_mapsd")
    return {} if quiet else {"mapsd_stopped": True}

  def resolve_data_dir(self, route: str, data_dir: str) -> str:
    if not data_dir:
      return ""
    d = Path(data_dir).expanduser().resolve()
    m = re.fullmatch(ROUTE_RE, route.rsplit("/", 2)[0] if route.count("/") == 3 else route)
    if m is None or not d.is_dir():
      return str(d)
    if d.name == f"{m.group(1)}|{m.group(2)}":
      return str(d.parent)
    plain = [c for c in d.iterdir() if c.is_dir() and re.fullmatch(rf"{re.escape(m.group(2))}--\d+", c.name)]
    if not plain:
      return str(d)
    links = ROUTE_CACHE / f"{m.group(1)}_{m.group(2)}_links"
    links.mkdir(parents=True, exist_ok=True)
    for c in plain:
      link = links / f"{m.group(1)}|{c.name}"
      if not link.exists():
        link.symlink_to(c)
    return str(links)

  def make_map_frames(self, route: str, start: int, end: int, data_dir: str = "", tiles_dir: str = "",
                      output: str = "", refresh: bool = False) -> dict:
    m = re.fullmatch(ROUTE_RE, route)
    if m is None:
      raise UISessionError(f"route must be dongle/route, got {route!r}")
    if end <= start:
      raise UISessionError(f"end ({end}) must be after start ({start})")
    tiles = _tiles_dir(tiles_dir)
    out = Path(output).expanduser().resolve() if output else MAP_DIR / f"{m.group(1)}_{m.group(2)}_{start}_{end}_{MAP_FORMAT}.npz"
    if out.exists() and not refresh:
      return {"map_frames": str(out), "cached": True}
    out.parent.mkdir(parents=True, exist_ok=True)
    self.ensure_prefix()
    t0 = time.monotonic()
    cmd = [*self._python(), str(MAP_FRAMES_RUNNER), f"{m.group(1)}/{m.group(2)}", self.resolve_data_dir(route, data_dir),
           str(start), str(end), str(out), tiles]
    res = subprocess.run(cmd, cwd=str(self.root), env=self._env(), capture_output=True, text=True, timeout=3600)
    if res.returncode != 0 or not out.exists():
      raise UISessionError(f"map frames failed:\n{_strip_ansi((res.stderr or res.stdout).strip())[-2000:]}")
    return {"map_frames": str(out), "cached": False, "seconds": round(time.monotonic() - t0, 1),
            "tiles": tiles or "online", "result": res.stdout.strip().splitlines()[-1]}

  def stop_replay(self, quiet: bool = False) -> dict:
    self._kill_proc("_replay")
    self._sync_clock_mode()
    return {} if quiet else {"replay_stopped": True}

  def _kill_proc(self, attr: str) -> None:
    proc = getattr(self, attr)
    if proc is not None and proc.poll() is None:
      try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=3)
      except Exception:  # noqa: BLE001
        try:
          proc.kill()
          proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
          pass
    setattr(self, attr, None)

  def _read_log(self, path: str, lines: int = 20) -> str:
    try:
      with open(path) as f:
        return _strip_ansi("".join(f.readlines()[-lines:])).strip()
    except OSError:
      return ""

  def _git(self, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True)
    if res.returncode != 0:
      raise UISessionError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout

  def _ref_overlay(self, ref: str, overlay_dir: Path) -> list[str]:
    self._git("rev-parse", "--verify", f"{ref}^{{commit}}")
    ui_dirs = [self._rel("selfdrive", "ui"), self._rel("system", "ui")]
    modules = []
    for path in self._git("diff", "--name-only", ref, "--", *ui_dirs).split():
      if not path.endswith(".py") or path.endswith("__init__.py") or "/tests/" in path:
        continue
      res = subprocess.run(["git", "-C", str(self.root), "show", f"{ref}:{path}"], capture_output=True)
      if res.returncode != 0:
        continue
      rel = Path(path).relative_to(self.pkg_prefix) if self.pkg_prefix else Path(path)
      module = "openpilot." + ".".join(rel.with_suffix("").parts)
      (overlay_dir / f"{module}.py").write_bytes(res.stdout)
      modules.append(module)
    return modules

  def render_clip(self, route: str = "", start: int | None = None, end: int | None = None,
                  compare_ref: str = "", big: bool = False, qcam: bool = False,
                  overlays: bool = False, output: str = "", speed: float = 1.0,
                  map_frames: str = "", data_dir: str = "", env: dict | None = None) -> tuple[dict, Path]:
    if overlays:
      if speed != 1.0 or map_frames or data_dir:
        raise UISessionError("overlays render with the checkout's clip tool, which has no speed, map_frames or data_dir")
      return self._render_clip_tool(route, start, end, compare_ref, big, qcam, overlays, output)
    if not _is_built(self.root):
      raise UISessionError(f"{self.root} is not built (no msgq _ipc); run `scons -j$(nproc)` there")
    if route.count("/") == 3:
      route, s, e = route.rsplit("/", 2)
      start, end = int(s) if start is None else start, int(e) if end is None else end
    elif not route:
      route = DEMO_ROUTE
      start = DEMO_START if start is None else start
      end = start + 15 if end is None else end
    if start is None or end is None:
      raise UISessionError("pass start and end (seconds) with a route, or route as dongle/route/start/end")
    if end <= start:
      raise UISessionError(f"end ({end}) must be after start ({start})")
    if map_frames and not Path(map_frames).expanduser().exists():
      raise UISessionError(f"no map frames at {map_frames}")
    if not self._render_prefix_ready:
      self._setup_prefix(self.render_prefix)
      self._render_prefix_ready = True
    run_env = self._env()
    run_env.update({str(k): str(v) for k, v in (env or {}).items()})
    run_env.update({"OPENPILOT_PREFIX": self.render_prefix, "DISPLAY": self.render_display()})

    args = ["--route", route, "--start", str(start), "--end", str(end), "--speed", str(speed)]
    if big:
      args.append("--big")
    if qcam:
      args.append("--qcam")
    if map_frames:
      args += ["--map", str(Path(map_frames).expanduser().resolve())]
    if data_dir:
      args += ["--data-dir", self.resolve_data_dir(route, data_dir)]

    CLIP_DIR.mkdir(parents=True, exist_ok=True)
    out = Path(output).expanduser().resolve() if output else CLIP_DIR / f"clip_{time.strftime('%Y%m%d_%H%M%S')}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="clip_", dir=CLIP_DIR))
    renders = [("current", "", out if not compare_ref else work / "current.mp4")]
    overlay_modules: list[str] = []
    if compare_ref:
      overlay_dir = work / "overlay"
      overlay_dir.mkdir()
      overlay_modules = self._ref_overlay(compare_ref, overlay_dir)
      renders.insert(0, (compare_ref, str(overlay_dir), work / "ref.mp4"))

    t0 = time.monotonic()
    procs = []
    for i, (label, overlay, dst) in enumerate(renders):
      log = work / f"render{i}.log"
      cmd = [*self._python(), str(FAST_CLIP), *args, "-o", str(dst)] + (["--overlay", overlay] if overlay else [])
      with open(log, "w") as log_f:
        procs.append((label, dst, log, subprocess.Popen(cmd, cwd=str(self.root), env=run_env, stdout=log_f, stderr=subprocess.STDOUT,
                                                        stdin=subprocess.DEVNULL, start_new_session=True)))
    timings = {}
    for label, dst, log, proc in procs:
      rc = proc.wait()
      if rc != 0 or not dst.exists() or dst.stat().st_size == 0:
        raise UISessionError(f"render of {label} failed (code {rc}):\n{self._read_log(str(log), 15)}")
      timings[label] = next((line.strip() for line in open(log) if line.startswith("rendered")), "")

    if compare_ref:
      res = subprocess.run([_ff("ffmpeg"), "-y", "-v", "error", "-i", str(renders[0][2]), "-i", str(renders[1][2]), "-filter_complex",
                            "[0:v]pad=w=iw:h=ih+4:x=0:y=0:color=white[top];[top][1:v]vstack=inputs=2:shortest=1",
                            "-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-an", str(out)], capture_output=True, text=True)
      if res.returncode != 0:
        raise UISessionError(f"stacking failed: {res.stderr.strip()}")

    result = {
      "output": str(out),
      "start": start, "end": end, "speed": speed,
      "seconds": round(time.monotonic() - t0, 2),
      "layout": f"top={compare_ref}, bottom=working tree" if compare_ref else "working tree",
      "render": timings,
      "work_dir": str(work),
    }
    if compare_ref:
      result["ref_modules"] = overlay_modules
    return result, out

  def _render_clip_tool(self, route: str = "", start: int | None = None, end: int | None = None,
                        compare_ref: str = "", big: bool = False, qcam: bool = False,
                        overlays: bool = False, output: str = "") -> tuple[dict, Path]:
    clip_script = self.root / self._rel("tools", "clip", "run.py")
    if not clip_script.exists():
      raise UISessionError(f"no clip tool at {clip_script}")
    if not _is_built(self.root):
      raise UISessionError(f"{self.root} is not built (no msgq _ipc); run `scons -j$(nproc)` there")
    if route and (start is None or end is None) and route.count("/") != 3:
      raise UISessionError("pass start and end (seconds) with a route, or route as dongle/route/start/end")
    self.ensure_prefix()

    clip_args = [route] if route else ["--demo"]
    if start is not None:
      clip_args += ["-s", str(start)]
    if end is not None:
      clip_args += ["-e", str(end)]
    clip_args += ["-f", "0"]
    if big:
      clip_args.append("--big")
    if qcam:
      clip_args.append("--qcam")
    if not overlays:
      clip_args += ["--no-metadata", "--no-time-overlay"]

    CLIP_DIR.mkdir(parents=True, exist_ok=True)
    out = Path(output).expanduser().resolve() if output else CLIP_DIR / f"clip_{time.strftime('%Y%m%d_%H%M%S')}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="clip_", dir=CLIP_DIR))

    renders = [("current", "", out if not compare_ref else work / "current.mp4")]
    overlay_modules: list[str] = []
    if compare_ref:
      overlay_dir = work / "overlay"
      overlay_dir.mkdir()
      overlay_modules = self._ref_overlay(compare_ref, overlay_dir)
      renders.insert(0, (compare_ref, str(overlay_dir), work / "ref.mp4"))

    t0 = time.monotonic()
    procs = []
    for i, (label, overlay, dst) in enumerate(renders):
      log = work / f"render{i}.log"
      cmd = [*self._python(), str(CLIP_RUNNER), overlay, str(clip_script), *clip_args, "-o", str(dst)]
      with open(log, "w") as log_f:
        procs.append((label, dst, log, subprocess.Popen(cmd, cwd=str(self.root), env=self._env(),
                                                        stdout=log_f, stderr=subprocess.STDOUT,
                                                        stdin=subprocess.DEVNULL, start_new_session=True)))
    warnings = []
    for label, dst, log, proc in procs:
      rc = proc.wait()
      if not dst.exists() or dst.stat().st_size == 0:
        raise UISessionError(f"render of {label} failed (code {rc}):\n{self._read_log(str(log), 15)}")
      if rc != 0:
        warnings.append(f"{label} exited {rc} after writing the clip: {self._read_log(str(log), 1)}")

    if compare_ref:
      res = subprocess.run([_ff("ffmpeg"), "-y", "-v", "error", "-i", str(renders[0][2]), "-i", str(renders[1][2]), "-filter_complex",
                            "[0:v]pad=w=iw:h=ih+4:x=0:y=0:color=white[top];[top][1:v]vstack=inputs=2:shortest=1",
                            "-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-an", str(out)], capture_output=True, text=True)
      if res.returncode != 0:
        raise UISessionError(f"stacking failed: {res.stderr.strip()}")

    result = {
      "output": str(out),
      "seconds": round(time.monotonic() - t0, 1),
      "layout": f"top={compare_ref}, bottom=working tree" if compare_ref else "working tree",
      "work_dir": str(work),
    }
    if compare_ref:
      result["ref_modules"] = overlay_modules
    if warnings:
      result["warnings"] = warnings
    return result, out

  # Fast UI regression diff: runs ref and working tree tours in parallel, hashing frames
  # in-memory with CRC32 + deduplicated zstd blobs (no lossless x264 encode/decode).
  def ui_diff(self, ref: str, big: bool = False) -> dict:
    replay = self.root / self._rel("selfdrive", "ui", "tests", "diff", "replay.py")
    if not replay.exists():
      raise UISessionError(f"no UI tour at {replay}")
    if not _is_built(self.root):
      raise UISessionError(f"{self.root} is not built (no msgq _ipc); run `scons -j$(nproc)` there")
    self.ensure_prefix()
    CLIP_DIR.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="ui_diff_", dir=CLIP_DIR))
    overlay_dir = work / "overlay"
    overlay_dir.mkdir()
    modules = self._ref_overlay(ref, overlay_dir)
    variant = "tizi" if big else "mici"

    run_env = self._env()
    run_env["DISPLAY"] = self.render_display()

    t0 = time.monotonic()
    procs = []
    for label, overlay, stem in ((ref, str(overlay_dir), "ref"), ("working tree", "", "new")):
      prefix = work / stem
      log = work / f"{stem}.log"
      with open(log, "w") as log_f:
        procs.append((label, prefix, log, subprocess.Popen(
          [*self._python(), str(UI_DIFF_RUNNER), overlay, variant, str(prefix)],
          cwd=str(self.root), env=run_env, stdout=log_f, stderr=subprocess.STDOUT,
          stdin=subprocess.DEVNULL, start_new_session=True,
        )))
    for label, prefix, log, proc in procs:
      idx_file = Path(f"{prefix}.json")
      if proc.wait() != 0 or not idx_file.exists():
        raise UISessionError(f"UI tour for {label} failed:\n{self._read_log(str(log), 15)}")

    ref_idx = json.loads(Path(f"{procs[0][1]}.json").read_text())
    new_idx = json.loads(Path(f"{procs[1][1]}.json").read_text())
    h_ref, h_new = ref_idx["hashes"], new_idx["hashes"]
    changed = [i for i, (a, b) in enumerate(zip(h_ref, h_new, strict=False)) if a != b]
    runs: list[list[int]] = []
    for i in changed:
      if runs and i - runs[-1][1] <= UI_DIFF_GAP:
        runs[-1][1] = i
      else:
        runs.append([i, i])
    return {
      "ref": ref, "variant": variant, "seconds": round(time.monotonic() - t0, 2),
      "frames": [len(h_ref), len(h_new)], "changed_frames": len(changed), "ref_modules": modules,
      "runs": runs, "ref_index": ref_idx, "new_index": new_idx, "work_dir": str(work),
    }

  def logs(self, lines: int = 40) -> str:
    return self._read_log(self.ui_log, lines) if self.ui_log else "(no UI log yet)"


SESSION = UISession(OPENPILOT_ROOT)


def _img(pil: PILImage.Image) -> Image:
  buf = io.BytesIO()
  pil.save(buf, format="PNG", compress_level=1)
  return Image(data=buf.getvalue(), format="png")


def _img_bytes(png: bytes) -> Image:
  return Image(data=png, format="png")


@asynccontextmanager
async def _lifespan(_server: MCPServer):
  _sweep_stale_prefixes()
  try:
    yield {}
  finally:
    SESSION.stop(quiet=True)
    SESSION.cleanup_prefix()


mcp = MCPServer(
  "mici-ui-mcp",
  instructions=(
    "Drive the openpilot UI locally to build and validate UI changes without a device.\n"
    "Typical loop: start_ui -> screenshot (find the target in the image) -> "
    "tap/swipe/hold at those coordinates -> the tool returns a fresh screenshot to confirm.\n"
    "Coordinates are the pixels you see in the screenshot: small UI is 536x240, big UI is "
    "2160x1080, origin top-left. For multi-step flows prefer the 'run' tool (one chain, runs "
    "at full software-renderer speed so a full menu tour finishes in under a second).\n"
    "After editing UI code, call restart_ui to reload it (a running replay keeps going). Use start_replay "
    "to feed a route so the onroad UI shows real driving data.\n"
    "Videos: render_clip renders a route offline in seconds, use frames=[...] to see moments without "
    "opening the mp4. Find moments with logreader's find_windows. To screen-record an interactive flow "
    "(taps, typing, settings), use run(script, record=True).\n"
    "Params: get_param reads, set_param writes (null removes). Fake any message (GPS, carState, ...) "
    "with publish.\n"
    "Navigation view (arrow + map): render_clip(nav=True) for videos, start_nav before start_replay for "
    "live. Both build the map from the drive's own log, the drive must have been navigating. Maps come from "
    "a tile cache copied off a device to ~/.comma/navigation/tiles (or tiles_dir=), a PC can't use the "
    "online tile API.\n"
    "Local drive copies: pass the folder as data_dir, any layout (dongle|route, route--N dirs, "
    "/tmp/op_ui_mcp_routes). Without data_dir, routes download from comma.\n"
    "Comparing UI variants: compare_ref for git refs, or env={...} per render_clip call for variants your "
    "code reads from os.environ.\n"
    "These tools cover the whole loop. Don't write scripts to run mapsd, build map frames, rename route "
    "folders, switch variants, record the screen, or read and write params, a tool does each of those."
  ),
  lifespan=_lifespan,
)


@mcp.tool(annotations=_MUT_LOCAL)
def start_ui(mode: str = "small", show_touches: bool = False, show_fps: bool = False,
             root: str | None = None, instant_onroad: bool = True, fast_clock: bool = True) -> list:
  """Launch the openpilot UI on a private headless display and return a screenshot.

  mode: 'small' (536x240, comma four/mici layout) or 'big' (2160x1080, tici layout).
  show_touches: draw a red dot + trail at injected touches plus red debug outlines on every widget.
  root: point at a different checkout for this and later calls (defaults to $OPENPILOT_ROOT).
  instant_onroad: go onroad as soon as replay starts (default). False keeps the device's ~2.5s
  offroad hold and scroll animation.
  fast_clock: step interactive offroad touches/animations on a fast virtual clock (~500-1000 FPS, default True).
  Automatically switches to real-time during start_replay and publish(background=True).
  """
  if root:
    SESSION.set_root(root)
  status = SESSION.start(mode=mode, show_touches=show_touches, show_fps=show_fps,
                         instant_onroad=instant_onroad, fast_clock=fast_clock)
  out: list = [f"started: {status}"]
  if SESSION.is_running():
    out.append(_img_bytes(SESSION.screenshot_png()))
  return out


@mcp.tool(annotations=_MUT_LOCAL)
def restart_ui(mode: str | None = None, show_touches: bool = False, show_fps: bool = False) -> list:
  """Stop and relaunch the UI to pick up code changes. Keeps the same mode unless given.

  A running replay, background publish, mapsd (start_nav), and Xvfb keep running, so the
  relaunched UI comes back fast and picks the drive and map straight back up.
  """
  status = SESSION.restart(mode=mode, show_touches=show_touches, show_fps=show_fps)
  out: list = [f"restarted: {status}"]
  if SESSION.is_running():
    out.append(_img_bytes(SESSION.screenshot_png()))
  return out


@mcp.tool(annotations=_MUT_IDEM)
def stop_ui() -> str:
  """Stop the UI, replay and the private display, freeing all resources."""
  return str(SESSION.stop())


@mcp.tool(annotations=_RO_LOCAL)
def status() -> str:
  """Report whether the UI is running, its mode/resolution, display and log path."""
  return str(SESSION.status())


@mcp.tool(annotations=_RO_LOCAL)
def screenshot() -> Image:
  """Capture the current UI screen as a PNG. Read this to see what is on screen."""
  return _img_bytes(SESSION.screenshot_png())


@mcp.tool(annotations=_MUT_LOCAL)
def tap(x: int, y: int, hold: float = 0.08) -> list:
  """Tap at (x, y) in screenshot pixels, then return a fresh screenshot.

  hold: press duration in seconds (default 0.08).
  """
  png = SESSION.tap_png(x, y, hold)
  return [f"tapped ({x},{y}) hold={hold}", _img_bytes(png)]


@mcp.tool(annotations=_MUT_LOCAL)
def swipe(x1: int, y1: int, x2: int, y2: int, dur: float = 0.4) -> list:
  """Swipe from (x1,y1) to (x2,y2) over dur seconds (stepped so it scrolls, not jumps).

  To scroll a list up, swipe from a lower y to a higher y. Horizontal swipes move
  between screens/cards. Returns a fresh screenshot.
  """
  png = SESSION.swipe_png(x1, y1, x2, y2, dur)
  return [f"swiped ({x1},{y1})->({x2},{y2}) dur={dur}", _img_bytes(png)]


@mcp.tool(annotations=_MUT_LOCAL)
def hold(x: int, y: int, dur: float = 0.8) -> list:
  """Long-press at (x, y) for dur seconds (default 0.8). Returns a fresh screenshot."""
  png = SESSION.hold_png(x, y, dur)
  return [f"held ({x},{y}) dur={dur}", _img_bytes(png)]


@mcp.tool(annotations=_MUT_LOCAL)
def run(script: str, record: bool = False) -> list:
  """Execute a multi-step touch chain in one call and return each captured screenshot.

  record=True also screen-records the whole chain to an mp4 (red dot marks each touch)
  and returns its path. Check it with clip_frames.

  Steps are separated by ';' or newlines; '#' starts a comment. Coordinates are
  screenshot pixels. Steps:
    tap X Y [HOLD]            # tap and settle; optional hold seconds (default 0.08)
    swipe X1 Y1 X2 Y2 [DUR]   # swipe and settle over DUR seconds (default 0.4)
    hold X Y [DUR]            # long-press and settle (default 0.8)
    back                      # swipe down to dismiss current mici panel and settle
    settle                    # wait until animations stop changing pixels
    wait S                    # advance S seconds
    param KEY JSON_VALUE      # set an openpilot param mid-chain
    capture [NAME]            # screenshot; NAME labels it (default = step index)

  Example: 'tap 268 120; capture settings; tap 268 120; capture driving; back; capture settings_back'
  """
  log, shots, video = SESSION.run_chain(script, record)
  out: list = ["\n".join(log)]
  if video is not None:
    out.append(f"recording: {video}")
  for name, png in shots:
    out.append(f"--- {name} ---")
    out.append(_img_bytes(png))
  return out


@mcp.tool(annotations=_RO_LOCAL)
def get_param(name: str) -> str:
  """Read an openpilot Param from the UI session, as JSON (null when unset)."""
  return json.dumps(SESSION.get_param(name))


@mcp.tool(annotations=_MUT_LOCAL)
def set_param(name: str, value: bool | int | float | str | dict | list | None, restart: bool = False) -> str:
  """Write an openpilot Param (e.g. ShowDebugInfo=true). null removes it.

  value type must match the param type: bool for BOOL, int for INT, float for FLOAT,
  str for STRING, dict/list for JSON. For offroad alert keys (e.g. Offroad_TemperatureTooHigh),
  true shows the alert and false clears it immediately when the UI is running.
  """
  alert = SESSION.set_param(name, value)
  msg = f"set {name}" if value is not None else f"removed {name}"
  if restart and SESSION.is_running():
    SESSION.restart()
    msg += " (UI restarted)"
  elif alert and SESSION.is_running():
    msg += " (offroad alert refreshed)"
  return msg


@mcp.tool(annotations=_MUT_LOCAL)
def publish(service: str, fields: dict, hz: float = 0.0, secs: float = 0.0,
            background: bool = False) -> str:
  """Publish a cereal message so the UI sees data not in any recorded route.

  fields are keyed by dotted path under the message, e.g.
  publish('selfdriveState', {'alertText1': 'hi', 'alertStatus': 'userPrompt'}) or
  publish('carState', {'vEgo': 12.5, 'cruiseState.enabled': True}).
  background=True returns at once and keeps sending; call stop_publish to end it.
  """
  return SESSION.publish(service, fields, hz, secs, background)


@mcp.tool(annotations=_MUT_IDEM)
def stop_publish() -> str:
  """Stop a background publisher started with publish(background=True)."""
  return str(SESSION.stop_publish())


@mcp.tool(annotations=_MUT_LOCAL)
def go_offroad() -> list:
  """Force the UI offroad to the home page (publishes deviceState.started=False). Returns a screenshot."""
  SESSION.go_offroad()
  out: list = ["went offroad"]
  if SESSION.is_running():
    out.append(_img_bytes(SESSION.screenshot_png(settle=True)))
  return out


@mcp.tool(annotations=_MUT_LOCAL)
def clear_alerts() -> list:
  """Clear a sticky onroad alert left on screen after a publish. Returns a screenshot."""
  SESSION.clear_alerts()
  out: list = ["cleared alerts"]
  if SESSION.is_running():
    out.append(_img_bytes(SESSION.screenshot_png(settle=True)))
  return out


@mcp.tool(annotations=_MUT_NET)
def start_replay(route: str = "", dcam: bool = False, ecam: bool = False, start: int | None = None,
                 speed: float = 1.0, wait: bool = True, local: bool = True) -> list:
  """Replay a route so the onroad UI shows real data. Empty route uses --demo."""
  extra = []
  if dcam:
    extra.append("--dcam")
  if ecam:
    extra.append("--ecam")
  if start is None and not route:
    start = DEMO_START
  start = start or 0
  cache_dir = SESSION.cache_route(route or DEMO_ROUTE, start // 60, dcam, ecam) if local else None
  if cache_dir is not None:
    route, start = route or DEMO_ROUTE, start % 60
    extra += ["-d", str(cache_dir)]
  if start:
    extra += ["-s", str(start)]
  if speed != 1.0:
    extra += ["-x", str(speed)]
  status = SESSION.start_replay(route, extra)
  out: list = [str(status)]
  if wait and status["replay_started"]:
    ok, png = SESSION.wait_onroad()
    if not ok:
      out.append(f"onroad camera not playing after {REPLAY_READY_TIMEOUT}s; see {SESSION.replay_log}")
    out.append(_img_bytes(png))
  return out


@mcp.tool(annotations=_MUT_IDEM)
def stop_replay() -> str:
  """Stop the running replay."""
  return str(SESSION.stop_replay())


@mcp.tool(annotations=_MUT_LOCAL)
def start_nav(tiles_dir: str = "") -> list:
  """Show the live navigation view: run the checkout's mapsd on the session's msgq and turn navigation on."""
  status = SESSION.start_mapsd(tiles_dir)
  SESSION.restart()
  return [f"nav: {status}", _img_bytes(SESSION.screenshot_png())]


@mcp.tool(annotations=_MUT_IDEM)
def stop_nav() -> str:
  """Stop mapsd and turn navigation off, the onroad UI goes back to the camera view."""
  SESSION.stop_mapsd()
  SESSION.set_param("NavDestination", None)
  return "mapsd stopped, navigation off (restart_ui to drop the nav view now)"


@mcp.tool(annotations=_MUT_NET)
def make_map_frames(route: str, start: float, end: float, data_dir: str = "", tiles_dir: str = "",
                    output: str = "", refresh: bool = False) -> str:
  """Build the map frames render_clip needs for the nav view, from a navigating drive's log."""
  return str(SESSION.make_map_frames(route, math.floor(start), math.ceil(end), data_dir, tiles_dir, output, refresh))


def _load_zst_frame(idx: dict, frame_num: int) -> PILImage.Image | None:
  from PIL import Image as PILImage
  import zstandard
  hashes = idx["hashes"]
  if frame_num < 0 or frame_num >= len(hashes):
    return None
  hk = str(hashes[frame_num])
  off, length = idx["offsets"][hk]
  with open(idx["blob"], "rb") as f:
    f.seek(off)
    comp = f.read(length)
  raw = zstandard.ZstdDecompressor().decompress(comp)
  return PILImage.frombytes("RGB", (idx["width"], idx["height"]), raw)


def _diff_panel(a: PILImage.Image, b: PILImage.Image) -> PILImage.Image:
  from PIL import Image as PILImage, ImageChops
  mask = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 8 else 0)
  dim = PILImage.blend(b, PILImage.new("RGB", b.size), 0.6)
  hl = PILImage.composite(PILImage.new("RGB", b.size, (255, 0, 0)), dim, mask)
  gap = 4
  out = PILImage.new("RGB", (a.width * 3 + gap * 2, a.height), (255, 255, 255))
  for i, im in enumerate((a, b, hl)):
    out.paste(im, (i * (a.width + gap), 0))
  return out


def _clip_preview(path: Path) -> Image | None:
  probe = subprocess.run([_ff("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True)
  try:
    mid = float(probe.stdout.strip()) / 2
  except ValueError:
    mid = 0.0
  res = subprocess.run([_ff("ffmpeg"), "-v", "error", "-ss", f"{mid:.2f}", "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"],
                       capture_output=True)
  return Image(data=res.stdout, format="png") if res.returncode == 0 and res.stdout else None


def _contact_sheet(video: Path, times: list[float], labels: list[str], crop: list[int] | None, columns: int) -> Image:
  from concurrent.futures import ThreadPoolExecutor
  from PIL import Image as PILImage, ImageDraw

  def grab(t: float) -> PILImage.Image | None:
    res = subprocess.run([_ff("ffmpeg"), "-nostdin", "-v", "error", "-ss", f"{max(t, 0.0):.3f}", "-i", str(video), "-frames:v", "1",
                          "-f", "image2pipe", "-c:v", "png", "-"], capture_output=True, check=False)
    if res.returncode != 0 or not res.stdout:
      return None
    im = PILImage.open(io.BytesIO(res.stdout)).convert("RGB")
    if crop:
      x, y, w, h = crop
      im = im.crop((x, y, x + w, y + h))
    return im

  with ThreadPoolExecutor(min(16, max(1, len(times)))) as ex:
    ims = list(ex.map(grab, times))
  pairs = [(im, label) for im, label in zip(ims, labels, strict=True) if im is not None]
  if not pairs:
    raise ToolError(f"no frames at {times} in {video}")
  w, h = max(im.width for im, _ in pairs), max(im.height for im, _ in pairs)
  cols = max(1, min(columns or len(pairs), len(pairs)))
  rows = (len(pairs) + cols - 1) // cols
  gap, bar = 4, 14
  sheet = PILImage.new("RGB", (cols * w + (cols - 1) * gap, rows * (h + bar) + (rows - 1) * gap), (255, 255, 255))
  draw = ImageDraw.Draw(sheet)
  for i, (im, label) in enumerate(pairs):
    x, y = (i % cols) * (w + gap), (i // cols) * (h + bar + gap)
    draw.text((x + 2, y + 1), label, fill=(0, 0, 0))
    sheet.paste(im, (x, y + bar))
  return _img(sheet)


@mcp.tool(annotations=_RO_LOCAL)
def clip_frames(path: str, times: list[float], crop: list[int] | None = None, columns: int = 0) -> Image:
  """Frames of any video at the given seconds as one labeled grid image, to check a render without ffmpeg."""
  video = Path(path).expanduser()
  if not video.exists():
    raise ToolError(f"no video at {video}")
  return _contact_sheet(video, times, [f"{t:.2f}s" for t in times], crop, columns)


@mcp.tool(annotations=_MUT_NET)
def render_clip(route: str = "", start: float | None = None, end: float | None = None, compare_ref: str = "",
                big: bool = False, qcam: bool = False, overlays: bool = False, output: str = "",
                speed: float = 1.0, map_frames: str = "", data_dir: str = "", root: str = "",
                frames: list[float] | None = None, crop: list[int] | None = None, columns: int = 0,
                nav: bool = False, tiles_dir: str = "", env: dict | None = None) -> list:
  """Render the onroad UI over a route to an mp4, offline, cold in about a second for 20s of mici UI."""
  if root:
    SESSION.set_root(root)
  start_i = math.floor(start) if start is not None else None
  end_i = math.ceil(end) if end is not None else None
  if nav and not map_frames:
    r, s_i, e_i = route, start_i, end_i
    if route.count("/") == 3:
      r, a, b = route.rsplit("/", 2)
      s_i, e_i = int(a) if s_i is None else s_i, int(b) if e_i is None else e_i
    if not r or s_i is None or e_i is None:
      raise UISessionError("nav needs a route with start and end")
    map_frames = SESSION.make_map_frames(r, s_i, e_i, data_dir, tiles_dir)["map_frames"]
  result, out = SESSION.render_clip(route, start_i, end_i, compare_ref, big, qcam, overlays, output, speed, map_frames, data_dir, env)
  content: list = [str(result)]
  if frames:
    t0, sp = result.get("start", start_i) or 0, result.get("speed", 1.0) or 1.0
    content.append(_contact_sheet(out, [(f - t0) / sp for f in frames], [f"{f:.2f}s" for f in frames], crop, columns))
  else:
    preview = _clip_preview(out)
    if preview is not None:
      content.append(preview)
  return content


@mcp.tool(annotations=_RO_LOCAL)
def ui_diff(ref: str = "master", big: bool = False, max_screens: int = 10) -> list:
  """UI regression review in one call: run openpilot's scripted UI tour with ref's UI code and
  with the working tree in parallel, hash every frame in memory, and return only changed screens
  as ref | working tree | changed pixels in red.
  """
  res = SESSION.ui_diff(ref, big)
  runs = res["runs"]
  summary = {k: v for k, v in res.items() if k not in ("runs", "ref_index", "new_index")}
  summary["changed_screens"] = [{"frames": f"{a}-{b}", "t": f"{a / UI_DIFF_FPS:.1f}s-{b / UI_DIFF_FPS:.1f}s"} for a, b in runs]
  if res["frames"][0] != res["frames"][1]:
    summary["note"] = "tours differ in length, frames after the first change in timing may all differ"
  out: list = [str(summary) if runs else f"no pixel changes in {res['frames'][1]} frames: {summary}"]
  ref_idx, new_idx = res["ref_index"], res["new_index"]
  for a, b in runs[:max_screens]:
    mid = (a + b) // 2
    fa, fb = _load_zst_frame(ref_idx, mid), _load_zst_frame(new_idx, mid)
    if fa is None or fb is None:
      continue
    out.append(f"--- frames {a}-{b} ({a / UI_DIFF_FPS:.1f}s-{b / UI_DIFF_FPS:.1f}s), showing {mid} ---")
    out.append(_img(_diff_panel(fa, fb)))
  if len(runs) > max_screens:
    out.append(f"{len(runs) - max_screens} more changed runs not shown, raise max_screens")
  return out


@mcp.tool(annotations=_RO_LOCAL)
def logs(lines: int = 40) -> str:
  """Return the last N lines of the UI process log (stdout+stderr) for debugging."""
  return SESSION.logs(lines)


def main() -> None:
  import atexit
  import sys
  _sweep_stale_prefixes()
  atexit.register(lambda: (SESSION.stop(quiet=True), SESSION.cleanup_prefix()))

  def _on_signal(*_):
    SESSION.stop(quiet=True)
    SESSION.cleanup_prefix()
    sys.exit(0)

  for sig in (signal.SIGTERM, signal.SIGHUP):
    try:
      signal.signal(sig, _on_signal)
    except (ValueError, OSError):
      pass
  mcp.run()


if __name__ == "__main__":
  main()
