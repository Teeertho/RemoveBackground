"""Privacy-first, daily aggregated telemetry for Remove Background.

Design & guarantees:
- Zero PII: uses a random UUID4 install_id; never collects file names, folder paths,
  image contents, usernames, PC hostnames, MAC addresses, or raw exception messages.
- Opt-out friendly: honors Inno Setup checkbox (HKCU\\Software\\RemoveBackground\\TelemetryEnabled),
  REMBG_TELEMETRY=0/1 env override, telemetry_config.json, and `--telemetry off|on|status|preview`.
- Industry-standard daily batching: appends compact events to local JSONL spool and aggregates
  + sends at most once every 24 hours asynchronously from the background worker.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
from datetime import datetime, timezone
import json
import msvcrt
import os
from pathlib import Path
import platform
import sys
import time
import urllib.error
import urllib.request
import uuid
import winreg

DEFAULT_ENDPOINT = "https://YOUR-TELEMETRY-WORKER.workers.dev/ingest"
SCHEMA_VERSION = 1
FLUSH_INTERVAL_SECONDS = 86400.0  # 24 hours
RETRY_BACKOFF_SECONDS = 3600.0  # 1 hour if offline / transient HTTP error
MAX_SPOOL_BYTES = 2 * 1024 * 1024  # 2 MB local cap
HTTP_TIMEOUT_SECONDS = 5.0

_STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "rembg_context"
_TEL_DIR = _STATE_DIR / "telemetry"
_EVENTS_FILE = _TEL_DIR / "events.jsonl"
_CONFIG_FILE = _TEL_DIR / "telemetry_config.json"
_STATE_FILE = _TEL_DIR / "telemetry_state.json"
_LOCK_FILE = _TEL_DIR / "telemetry.lock"

_REG_SUBKEY = r"Software\RemoveBackground"
_REG_VALUE = "TelemetryEnabled"

_CACHED_SPECS: dict | None = None


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _with_lock(fn):
    _TEL_DIR.mkdir(parents=True, exist_ok=True)
    with open(_LOCK_FILE, "a+b") as fh:
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            return fn()
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_json(path: Path, data: dict) -> None:
    _TEL_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def is_enabled() -> bool:
    """Return True if telemetry is permitted by env, user config, and installer registry."""
    env = os.environ.get("REMBG_TELEMETRY", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True

    cfg = _read_json(_CONFIG_FILE)
    if "enabled" in cfg:
        return bool(cfg["enabled"])

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, _REG_SUBKEY) as key:
                val, _ = winreg.QueryValueEx(key, _REG_VALUE)
                return bool(int(val))
        except OSError:
            continue
    return True


def set_enabled(enabled: bool) -> None:
    """Persist telemetry opt-in/opt-out preference cleanly."""
    cfg = _read_json(_CONFIG_FILE)
    cfg["enabled"] = bool(enabled)
    _write_json(_CONFIG_FILE, cfg)
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _REG_SUBKEY) as key:
            winreg.SetValueEx(key, _REG_VALUE, 0, winreg.REG_DWORD, 1 if enabled else 0)
    except OSError:
        pass


def get_endpoint() -> str:
    """Return configured ingestion HTTPS URL (empty string if unset or placeholder)."""
    env_url = os.environ.get("REMBG_TELEMETRY_ENDPOINT", "").strip()
    if env_url:
        return env_url
    cfg = _read_json(_CONFIG_FILE)
    url = str(cfg.get("endpoint") or DEFAULT_ENDPOINT).strip()
    if not url or "YOUR-TELEMETRY-WORKER" in url or not url.startswith("https://"):
        if url.startswith("http://127.0.0.1") or url.startswith("http://localhost"):
            return url
        return ""
    return url


def _load_or_init_state() -> dict:
    state = _read_json(_STATE_FILE)
    changed = False
    if not state.get("install_id"):
        state["install_id"] = uuid.uuid4().hex
        changed = True
    if "last_sent_ts" not in state:
        state["last_sent_ts"] = time.time()
        changed = True
    if changed:
        _write_json(_STATE_FILE, state)
    return state


def get_process_memory_mb() -> tuple[float, float, float]:
    """Return (working_set_mb, peak_ws_mb, private_mb) in <0.1 ms."""
    try:
        w = ctypes.wintypes
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = w.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD]
        k32.K32GetProcessMemoryInfo.restype = w.BOOL

        class _PMC_EX(ctypes.Structure):
            _fields_ = [
                ("cb", w.DWORD),
                ("PageFaultCount", w.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        pmc = _PMC_EX()
        pmc.cb = ctypes.sizeof(_PMC_EX)
        if k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return (
                round(pmc.WorkingSetSize / 1048576.0, 1),
                round(pmc.PeakWorkingSetSize / 1048576.0, 1),
                round(pmc.PrivateUsage / 1048576.0, 1),
            )
    except Exception:  # noqa: BLE001
        pass
    return 0.0, 0.0, 0.0


def get_process_vram_mb(backend: str | None = None) -> float:
    """Measure process Dedicated GPU VRAM via CUDA or DXGI IDXGIAdapter3 (<0.5 ms)."""
    if backend == "cuda":
        try:
            import torch

            if torch.cuda.is_available():
                used = max(torch.cuda.memory_allocated(0), torch.cuda.memory_reserved(0))
                return round(used / 1048576.0, 1)
        except Exception:  # noqa: BLE001
            pass

    try:
        w = ctypes.wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", w.DWORD),
                ("Data2", w.WORD),
                ("Data3", w.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

            def __init__(self, s: str):
                u = uuid.UUID(s)
                self.Data1, self.Data2, self.Data3 = u.time_low, u.time_mid, u.time_hi_version
                for i, b in enumerate(u.bytes[8:]):
                    self.Data4[i] = b

        class _VID_MEM_INFO(ctypes.Structure):
            _fields_ = [
                ("Budget", ctypes.c_uint64),
                ("CurrentUsage", ctypes.c_uint64),
                ("AvailableForReservation", ctypes.c_uint64),
                ("CurrentReservation", ctypes.c_uint64),
            ]

        def _vtbl(ptr, idx, restype, *args):
            vtbl_ptr = ctypes.cast(
                ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                ctypes.POINTER(ctypes.c_void_p),
            )
            fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *(t for t, _ in args))(vtbl_ptr[idx])
            return fn(ptr, *(v for _, v in args))

        dxgi = ctypes.windll.dxgi
        iid_fac = _GUID("770aae78-f26f-4dba-a829-253c83d1b387")
        iid_adp3 = _GUID("645967A4-1392-4310-A798-8053CE3E93FD")
        fac = ctypes.c_void_p()
        if dxgi.CreateDXGIFactory1(ctypes.byref(iid_fac), ctypes.byref(fac)) != 0 or not fac:
            return 0.0

        total_bytes = 0
        try:
            idx = 0
            while True:
                adp = ctypes.c_void_p()
                hr = _vtbl(fac, 12, ctypes.c_long, (w.UINT, idx), (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(adp)))
                if hr != 0 or not adp:
                    break
                try:
                    adp3 = ctypes.c_void_p()
                    if (
                        _vtbl(
                            adp,
                            0,
                            ctypes.c_long,
                            (ctypes.POINTER(_GUID), ctypes.byref(iid_adp3)),
                            (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(adp3)),
                        )
                        == 0
                        and adp3
                    ):
                        try:
                            info = _VID_MEM_INFO()
                            if (
                                _vtbl(
                                    adp3,
                                    14,
                                    ctypes.c_long,
                                    (w.UINT, 0),
                                    (w.UINT, 0),
                                    (ctypes.POINTER(_VID_MEM_INFO), ctypes.byref(info)),
                                )
                                == 0
                            ):
                                total_bytes += int(info.CurrentUsage)
                        finally:
                            _vtbl(adp3, 2, w.ULONG)
                finally:
                    _vtbl(adp, 2, w.ULONG)
                idx += 1
        finally:
            _vtbl(fac, 2, w.ULONG)
        return round(total_bytes / 1048576.0, 1)
    except Exception:  # noqa: BLE001
        return 0.0


def collect_system_specs(backend: str | None = None) -> dict:
    """Gather coarse, non-PII hardware & OS specs once per process."""
    global _CACHED_SPECS
    if _CACHED_SPECS is not None:
        specs = dict(_CACHED_SPECS)
        if backend:
            specs["backend"] = backend
        return specs

    cpu_name = platform.processor() or "unknown"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            cpu_name = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except OSError:
        pass

    ram_gb = 0.0
    try:
        w = ctypes.wintypes

        class _MEMSTATEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", w.DWORD),
                ("dwMemoryLoad", w.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        ms = _MEMSTATEX()
        ms.dwLength = ctypes.sizeof(_MEMSTATEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            ram_gb = round(ms.ullTotalPhys / (1024**3), 1)
    except Exception:  # noqa: BLE001
        pass

    gpus: list[tuple[str, float]] = []
    cls_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, cls_path) as base:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(base, idx)
                    idx += 1
                except OSError:
                    break
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(base, sub) as gk:
                        desc = str(winreg.QueryValueEx(gk, "DriverDesc")[0]).strip()
                        if "basic display" in desc.lower():
                            continue
                        vram_bytes = 0
                        try:
                            raw_vram, _ = winreg.QueryValueEx(gk, "HardwareInformation.qwMemorySize")
                            if isinstance(raw_vram, bytes):
                                vram_bytes = int.from_bytes(raw_vram, "little")
                            else:
                                vram_bytes = int(raw_vram)
                        except OSError:
                            pass
                        gpus.append((desc, round(vram_bytes / (1024**3), 1)))
                except OSError:
                    continue
    except OSError:
        pass

    gpu_name = "unknown"
    gpu_vram_gb = 0.0
    if gpus:
        # Prefer discrete GPU (highest VRAM), fallback to first non-basic adapter.
        gpus.sort(key=lambda item: item[1], reverse=True)
        gpu_name, gpu_vram_gb = gpus[0]

    low_gpu = gpu_name.lower()
    if "nvidia" in low_gpu:
        gpu_vendor = "nvidia"
    elif "amd" in low_gpu or "radeon" in low_gpu:
        gpu_vendor = "amd"
    elif "intel" in low_gpu:
        gpu_vendor = "intel"
    else:
        gpu_vendor = "other"

    win_ver = sys.getwindowsversion() if hasattr(sys, "getwindowsversion") else None
    build = int(win_ver.build) if win_ver else 0
    os_name = "Windows 11" if build >= 22000 else f"Windows {platform.release()}"

    _CACHED_SPECS = {
        "os": os_name,
        "build": build,
        "arch": platform.machine() or "AMD64",
        "cpu": cpu_name,
        "cores": os.cpu_count() or 0,
        "ram_gb": ram_gb,
        "gpu": gpu_name,
        "gpu_vendor": gpu_vendor,
        "vram_gb": gpu_vram_gb,
        "backend": backend or "unknown",
    }
    return dict(_CACHED_SPECS)


def record_event(
    *,
    op: str,
    src_ext: str,
    duration_ms: int,
    ok: bool,
    backend: str = "",
    target_fmt: str = "",
    pixels_mp: float = 0.0,
    cold: bool = False,
    ram_ws_mb: float = 0.0,
    vram_used_mb: float = 0.0,
    err_type: str = "",
) -> None:
    """Append one anonymous usage/performance event to the local daily spool."""
    if not is_enabled():
        return

    ev = {
        "ts": time.time(),
        "op": op,
        "ext": (src_ext or "").lower()[:12],
        "fmt": (target_fmt or "").lower()[:8],
        "mp": round(float(pixels_mp), 1),
        "cold": bool(cold),
        "ms": max(0, int(duration_ms)),
        "ok": bool(ok),
        "err": (err_type or "")[:40],
        "ram_mb": round(float(ram_ws_mb), 1),
        "vram_mb": round(float(vram_used_mb), 1),
        "backend": backend[:16],
    }

    def _write() -> None:
        _load_or_init_state()
        if _EVENTS_FILE.is_file() and _EVENTS_FILE.stat().st_size >= MAX_SPOOL_BYTES:
            return
        with open(_EVENTS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, separators=(",", ":")) + "\n")

    try:
        _with_lock(_write)
    except Exception:  # noqa: BLE001
        pass


def record_idle_sample(backend: str) -> None:
    """Record post-offload idle RAM/VRAM footprint cleanly in telemetry state."""
    if not is_enabled():
        return
    ram_ws, _, _ = get_process_memory_mb()
    vram_mb = get_process_vram_mb(backend)

    def _update() -> None:
        st = _load_or_init_state()
        st["idle_sample"] = {"ram_ws_mb": ram_ws, "vram_mb": vram_mb, "ts": time.time()}
        st["last_backend"] = backend
        _write_json(_STATE_FILE, st)

    try:
        _with_lock(_update)
    except Exception:  # noqa: BLE001
        pass


def _percentile(sorted_vals: list[int], pct: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * pct))))
    return sorted_vals[idx]


def _summarize_group(events: list[dict], *, include_targets: bool = False) -> dict:
    if not events:
        return {"count": 0}
    durations = sorted(int(e.get("ms", 0)) for e in events if e.get("ok"))
    formats: dict[str, int] = {}
    targets: dict[str, int] = {}
    for e in events:
        ext = e.get("ext") or "unknown"
        formats[ext] = formats.get(ext, 0) + 1
        if include_targets and e.get("fmt"):
            f = e["fmt"]
            targets[f] = targets.get(f, 0) + 1

    out = {
        "count": len(events),
        "ok": sum(1 for e in events if e.get("ok")),
        "err": sum(1 for e in events if not e.get("ok")),
        "p50_ms": _percentile(durations, 0.50),
        "p95_ms": _percentile(durations, 0.95),
        "max_ram_mb": max((float(e.get("ram_mb", 0)) for e in events), default=0.0),
        "max_vram_mb": max((float(e.get("vram_mb", 0)) for e in events), default=0.0),
        "formats": formats,
    }
    if not include_targets:
        out["cold_count"] = sum(1 for e in events if e.get("cold"))
    else:
        out["targets"] = targets
    return out


def build_daily_payload(*, app_version: str, backend: str = "") -> tuple[dict | None, int]:
    """Aggregate spooled JSONL events into one daily summary JSON dict."""
    if not _EVENTS_FILE.is_file():
        return None, 0

    lines = [ln.strip() for ln in _EVENTS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
    events: list[dict] = []
    for ln in lines:
        try:
            events.append(json.loads(ln))
        except Exception:  # noqa: BLE001
            continue

    if not events:
        return None, 0

    state = _load_or_init_state()
    inferred_backend = backend or next((e.get("backend", "") for e in reversed(events) if e.get("backend")), "") or state.get("last_backend", "")
    ts_list = [float(e.get("ts", time.time())) for e in events]
    rm_events = [e for e in events if e.get("op") == "remove_bg"]
    cv_events = [e for e in events if e.get("op") == "convert"]
    errors: dict[str, int] = {}
    for e in events:
        if not e.get("ok"):
            et = e.get("err") or "UnknownError"
            errors[et] = errors.get(et, 0) + 1

    idle = state.get("idle_sample") or {}
    payload = {
        "schema": SCHEMA_VERSION,
        "install_id": state["install_id"],
        "app_version": app_version,
        "period_start": _utc_iso(min(ts_list)),
        "period_end": _utc_iso(max(ts_list)),
        "specs": collect_system_specs(inferred_backend),
        "summary": {
            "total_ops": len(events),
            "remove_bg": _summarize_group(rm_events, include_targets=False),
            "convert": _summarize_group(cv_events, include_targets=True),
            "idle_sample": {
                "ram_ws_mb": idle.get("ram_ws_mb", 0.0),
                "vram_mb": idle.get("vram_mb", 0.0),
            },
            "errors": errors,
        },
    }
    return payload, len(events)


def flush_if_due(*, app_version: str, backend: str = "", force: bool = False) -> str:
    """Send aggregated daily telemetry once every 24h; return short status string."""
    if not is_enabled():
        return "disabled"

    def _prepare():
        st = _load_or_init_state()
        now = time.time()
        elapsed = now - float(st.get("last_sent_ts", 0.0))
        next_retry = float(st.get("next_retry_ts", 0.0))
        if not force:
            if elapsed < FLUSH_INTERVAL_SECONDS or now < next_retry:
                return None, 0
        return build_daily_payload(app_version=app_version, backend=backend)

    try:
        payload, count = _with_lock(_prepare)
    except Exception:  # noqa: BLE001
        return "lock_error"

    if not payload or count == 0:
        return "nothing_due"

    endpoint = get_endpoint()
    if not endpoint:
        # Keep rotating last_sent_ts when no endpoint is configured if forced/daily passed,
        # OR keep spool capped so GitHub forks without a server don't accumulate errors.
        if force:
            return "no_endpoint_configured"
        return "no_endpoint_configured"

    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"RemoveBackground/{app_version}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            status = getattr(resp, "status", 200)
        if 200 <= status < 300:
            def _commit_ok() -> None:
                st = _load_or_init_state()
                st["last_sent_ts"] = time.time()
                st["next_retry_ts"] = 0.0
                _write_json(_STATE_FILE, st)
                _EVENTS_FILE.unlink(missing_ok=True)

            _with_lock(_commit_ok)
            return f"sent:{count}"
        raise RuntimeError(f"http_{status}")
    except (urllib.error.URLError, TimeoutError, OSError, RuntimeError):
        def _commit_backoff() -> None:
            st = _load_or_init_state()
            st["next_retry_ts"] = time.time() + RETRY_BACKOFF_SECONDS
            _write_json(_STATE_FILE, st)

        try:
            _with_lock(_commit_backoff)
        except Exception:  # noqa: BLE001
            pass
        return "send_failed_retry_scheduled"


def status_report(*, app_version: str) -> dict:
    """Return current telemetry status & queued daily preview without sending anything."""
    state = _load_or_init_state()
    preview, queued = build_daily_payload(app_version=app_version)
    return {
        "enabled": is_enabled(),
        "endpoint_configured": bool(get_endpoint()),
        "queued_events": queued,
        "last_sent": _utc_iso(float(state.get("last_sent_ts", 0.0))),
        "next_due_in_hours": round(
            max(0.0, (float(state.get("last_sent_ts", 0.0)) + FLUSH_INTERVAL_SECONDS - time.time()) / 3600.0),
            2,
        ),
        "preview": preview or {"specs": collect_system_specs()},
    }
