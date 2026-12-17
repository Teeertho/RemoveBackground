"""Persistent, low-VRAM Windows Explorer handler for Remove Background & Image Convert.

Features:
- Remove Background:
  * NVIDIA GPUs: InSPyReNet (base) via CUDA PyTorch with 5s CPU offload + working-set trim.
  * AMD / Intel GPUs: InSPyReNet (base) FP16 via ONNX Runtime DirectML with arena disabled
    (~470 MB active VRAM, 5s GPU session offload + working-set trim) and CPU fallback.
- Universal image decoding layer: handles AVIF, WebP, HEIC/HEIF, JXL, PNG, JPG, TIFF, BMP,
  GIF, ICO, TGA, 16-bit/HDR/CMYK/palette images, and EXIF rotation cleanly.
- Fast format conversion (--convert png|jpg|webp): converts directly via Pillow without
  waking PyTorch/ONNX or the GPU worker, playing rembg_done.wav on completion.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import gc
import json
import msvcrt
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import winsound

# pythonw.exe leaves stdout/stderr as None; libraries like tqdm/gdown expect streams.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

APP_DIR = Path(__file__).resolve().parent
APP_VERSION = "2.4.0"
ONNX_MODEL_PATH = APP_DIR / "inspyrenet_base.onnx"

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
try:
    import telemetry
except Exception:  # noqa: BLE001
    telemetry = None
DEFAULT_MODE = os.environ.get("REMBG_INSPYRE_MODE", "base")
BACKEND_TAG = "inspyrenet-offload-v4"
OFFLOAD_DELAY_SECONDS = 5.0
SOUND_COOLDOWN_SECONDS = 0.8
REFRESH_DELAY_SECONDS = 1.0
REFRESH_COOLDOWN_SECONDS = 1.0
SOUND_FILE = APP_DIR / "rembg_done.wav"
STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "rembg_context"
STATE_FILE = STATE_DIR / "server.json"
LOCK_FILE = STATE_DIR / "server.lock"
SERVE_LOCK_FILE = STATE_DIR / "serve.lock"
SERVE_PID_FILE = STATE_DIR / "serve.pid"
SOUND_LOCK_FILE = STATE_DIR / "sound.lock"
SOUND_STAMP_FILE = STATE_DIR / "sound.stamp"
REFRESH_LOCK_FILE = STATE_DIR / "refresh.lock"
REFRESH_STAMP_FILE = STATE_DIR / "refresh.stamp"
_EXPLORER_WINDOW_CLASSES = frozenset({"CabinetWClass", "ExploreWClass", "Progman", "WorkerW", "#32770"})

_PLUGINS_REGISTERED = False


def show_error(message: str) -> None:
    """Display a native Windows error dialog."""
    ctypes.windll.user32.MessageBoxW(None, message, "Remove Background", 0x10)


def trim_working_set() -> None:
    """Ask Windows to trim unused pages from physical RAM without unloading state."""
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
        k32.SetProcessWorkingSetSize.argtypes = [
            ctypes.wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        k32.SetProcessWorkingSetSize.restype = ctypes.wintypes.BOOL
        k32.SetProcessWorkingSetSize(
            k32.GetCurrentProcess(),
            ctypes.c_size_t(-1),
            ctypes.c_size_t(-1),
        )
    except Exception:  # noqa: BLE001
        pass


def _try_claim_cooldown(lock_file: Path, stamp_file: Path, cooldown_seconds: float) -> bool:
    """Return True once per cooldown_seconds window across concurrent processes."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+b") as lock_fh:
        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            now = time.monotonic()
            if stamp_file.is_file():
                try:
                    last = float(stamp_file.read_text(encoding="utf-8").strip())
                    if 0.0 <= now - last < cooldown_seconds:
                        return False
                except ValueError:
                    pass
            stamp_file.write_text(f"{now:.6f}", encoding="utf-8")
            return True
        finally:
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)


def play_done_sound() -> None:
    """Play the completion sound once per batch after export finishes."""
    if os.environ.get("REMBG_CONTEXT_SOUND", "1") == "0":
        return
    try:
        if not _try_claim_cooldown(SOUND_LOCK_FILE, SOUND_STAMP_FILE, SOUND_COOLDOWN_SECONDS):
            return

        if SOUND_FILE.is_file():
            winsound.PlaySound(
                str(SOUND_FILE),
                winsound.SND_FILENAME | winsound.SND_NODEFAULT,
            )
        else:
            winsound.MessageBeep(winsound.MB_OK)
    except Exception:  # noqa: BLE001
        pass


def notify_shell_created(output_paths: list[Path], *, flush: bool = True) -> None:
    """Tell Windows Shell that new files were created so Explorer updates without manual F5."""
    try:
        sh_change_notify = ctypes.windll.shell32.SHChangeNotify
        sh_change_notify.argtypes = [
            ctypes.wintypes.LONG,
            ctypes.wintypes.UINT,
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.LPCWSTR,
        ]
        shcne_create = 0x00000002
        shcne_updatedir = 0x00001000
        shcnf_pathw = 0x0005
        shcnf_flush = 0x1000

        seen_dirs: set[Path] = set()
        for out_path in output_paths:
            sh_change_notify(shcne_create, shcnf_pathw, str(out_path), None)
            seen_dirs.add(out_path.parent)

        dir_flags = shcnf_pathw | (shcnf_flush if flush else 0)
        for folder in seen_dirs:
            sh_change_notify(shcne_updatedir, dir_flags, str(folder), None)
    except Exception:  # noqa: BLE001
        pass


def _send_f5_if_explorer_active() -> None:
    """Send F5 via SendInput once per batch when File Explorer or Desktop is focused."""
    if os.environ.get("REMBG_CONTEXT_REFRESH", "1") == "0":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        if cls_buf.value not in _EXPLORER_WINDOW_CLASSES:
            return

        # Skip if user is holding modifiers or mouse buttons (avoid Ctrl+F5 / Alt+F5).
        for vk in (0x01, 0x02, 0x10, 0x11, 0x12, 0x5B, 0x5C):
            if user32.GetAsyncKeyState(vk) & 0x8000:
                return

        if not _try_claim_cooldown(REFRESH_LOCK_FILE, REFRESH_STAMP_FILE, REFRESH_COOLDOWN_SECONDS):
            return

        w = ctypes.wintypes
        ulong_ptr = ctypes.c_size_t

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", w.LONG),
                ("dy", w.LONG),
                ("mouseData", w.DWORD),
                ("dwFlags", w.DWORD),
                ("time", w.DWORD),
                ("dwExtraInfo", ulong_ptr),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", w.WORD),
                ("wScan", w.WORD),
                ("dwFlags", w.DWORD),
                ("time", w.DWORD),
                ("dwExtraInfo", ulong_ptr),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", w.DWORD), ("union", _INPUT_UNION)]

        vk_f5 = 0x74
        scan_f5 = user32.MapVirtualKeyW(vk_f5, 0)
        inputs = (_INPUT * 2)()
        inputs[0].type = 1  # INPUT_KEYBOARD
        inputs[0].union.ki = _KEYBDINPUT(vk_f5, scan_f5, 0, 0, 0)
        inputs[1].type = 1
        inputs[1].union.ki = _KEYBDINPUT(vk_f5, scan_f5, 0x0002, 0, 0)  # KEYEVENTF_KEYUP
        user32.SendInput(2, inputs, ctypes.sizeof(_INPUT))
    except Exception:  # noqa: BLE001
        pass


def finish_exports(output_paths: list[Path]) -> None:
    """Notify Explorer immediately, play chime, and trigger a 500ms delayed refresh."""
    if not output_paths:
        return
    notify_shell_created(output_paths, flush=True)

    def _delayed_refresh() -> None:
        notify_shell_created(output_paths, flush=True)
        _send_f5_if_explorer_active()

    refresh_timer = threading.Timer(REFRESH_DELAY_SECONDS, _delayed_refresh)
    refresh_timer.daemon = True
    refresh_timer.start()
    play_done_sound()
    refresh_timer.join(timeout=2.0)


def register_image_plugins() -> None:
    """Register optional Pillow plugins (HEIC/HEIF, JXL) once per process."""
    global _PLUGINS_REGISTERED
    if _PLUGINS_REGISTERED:
        return
    _PLUGINS_REGISTERED = True
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except Exception:  # noqa: BLE001
        pass
    try:
        import pillow_jxl  # noqa: F401
    except Exception:  # noqa: BLE001
        pass


def _decode_via_ffmpeg(input_path: Path, image_cls):
    """Fallback decoder via ffmpeg.exe if installed on PATH for exotic formats."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(f"Unsupported image format: {input_path.suffix}")
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_png = Path(tmpdir) / "decoded.png"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            [ffmpeg, "-y", "-i", str(input_path), "-frames:v", "1", str(tmp_png)],
            capture_output=True,
            creationflags=creationflags,
            check=False,
        )
        if res.returncode != 0 or not tmp_png.is_file():
            err = res.stderr.decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"Could not decode {input_path.name}: {err or 'unknown error'}")
        with image_cls.open(tmp_png) as img:
            img.load()
            return img.convert("RGBA")


def decode_image_rgba(input_path: Path):
    """Decode virtually any image format cleanly to 8-bit oriented RGBA."""
    import numpy as np
    from PIL import Image, ImageOps

    register_image_plugins()

    try:
        with Image.open(input_path) as raw:
            if getattr(raw, "n_frames", 1) > 1:
                raw.seek(0)
            try:
                img = ImageOps.exif_transpose(raw)
            except Exception:  # noqa: BLE001
                img = raw
            img.load()

            if img.mode in ("I;16", "I;16B", "I;16L", "I;16N"):
                arr = np.asarray(img, dtype=np.float32)
                arr = np.clip(arr / 257.0, 0, 255).astype(np.uint8)
                return Image.fromarray(arr, mode="L").convert("RGBA")
            if img.mode in ("I", "F"):
                arr = np.asarray(img, dtype=np.float32)
                hi = float(np.max(arr)) if arr.size else 1.0
                if hi <= 1.0 and np.min(arr) >= 0.0:
                    arr = arr * 255.0
                elif hi > 255.0:
                    arr = (arr / hi) * 255.0
                return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="L").convert("RGBA")
            return img.convert("RGBA")
    except Exception:
        return _decode_via_ffmpeg(input_path, Image)


def rgba_to_opaque_rgb(rgba_img):
    """Composite any transparent pixels onto solid white RGB."""
    from PIL import Image

    extrema = rgba_img.getextrema()
    if len(extrema) == 4 and extrema[3][0] < 255:
        bg = Image.new("RGBA", rgba_img.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba_img)
        return bg.convert("RGB")
    return rgba_img.convert("RGB")


def unique_output_path(input_path: Path) -> Path:
    """Return a non-colliding '<stem> Background Removed[ N].png' path beside input_path."""
    parent = input_path.parent
    stem = input_path.stem
    candidate = parent / f"{stem} Background Removed.png"
    counter = 2
    while candidate.exists():
        candidate = parent / f"{stem} Background Removed {counter}.png"
        counter += 1
    return candidate


def unique_convert_path(input_path: Path, target_ext: str) -> Path:
    """Return a non-colliding '<stem>[ (N)].<ext>' path beside input_path."""
    parent = input_path.parent
    stem = input_path.stem
    candidate = parent / f"{stem}.{target_ext}"
    counter = 1
    while candidate.exists():
        candidate = parent / f"{stem} ({counter}).{target_ext}"
        counter += 1
    return candidate


def convert_image_file(input_path: Path, target_fmt: str) -> Path:
    """Convert any supported image file directly to png, jpg, or webp."""
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    fmt = target_fmt.lower().strip().lstrip(".")
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ("png", "jpg", "webp"):
        raise ValueError(f"Unsupported target format: {target_fmt}")

    rgba = decode_image_rgba(input_path)
    output_path = unique_convert_path(input_path, fmt)
    tmp_path = output_path.with_name(f".{output_path.name}.{os.getpid()}.tmp")
    try:
        if fmt == "png":
            rgba.save(tmp_path, format="PNG")
        elif fmt == "jpg":
            rgb = rgba_to_opaque_rgb(rgba)
            rgb.save(tmp_path, format="JPEG", quality=95, subsampling=0, optimize=True)
        else:
            rgba.save(tmp_path, format="WEBP", quality=92, method=4)
        os.replace(tmp_path, output_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return output_path


class OnnxDirectMLRemover:
    """Universal GPU (AMD/Intel/NVIDIA via DirectML) + CPU InSPyReNet ONNX runner with VRAM offload."""

    def __init__(self, model_path: Path):
        import numpy as np
        import onnxruntime as ort
        from PIL import Image
        from pymatting import estimate_foreground_ml

        ort.set_default_logger_severity(3)
        self.np = np
        self.ort = ort
        self.Image = Image
        self.estimate_foreground_ml = estimate_foreground_ml
        self.mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        self.std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        self.model_path = model_path
        # Lazy session init keeps idle VRAM at 0 MB until the first image, while
        # imports stay warm in the background server.
        self.sess = None
        self.inp_name = None
        self._disable_meta = False
        self._force_cpu = False

    def _create_session(self, preferred: list[str], disable_metacommands: bool = False):
        available = self.ort.get_available_providers()
        providers = []
        for p in preferred:
            if p not in available:
                continue
            if p == "DmlExecutionProvider":
                opts_map = {"disable_metacommands": "True"} if disable_metacommands else {}
                providers.append((p, opts_map))
            else:
                providers.append(p)
        if not providers:
            providers = ["CPUExecutionProvider"]

        opts = self.ort.SessionOptions()
        opts.enable_mem_pattern = False
        opts.enable_mem_reuse = True
        opts.graph_optimization_level = self.ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        # DirectML's default bucket arena retains ~2.5-4.2 GB of VRAM; disabling it cuts
        # active VRAM to ~360-470 MB and lets idle offload release GPU buffers cleanly.
        opts.add_session_config_entry("ep.dml.disable_memory_arena", "1")
        try:
            sess = self.ort.InferenceSession(str(self.model_path), sess_options=opts, providers=providers)
            return sess, sess.get_inputs()[0].name
        except Exception:  # noqa: BLE001
            cpu_opts = self.ort.SessionOptions()
            cpu_opts.enable_mem_pattern = False
            sess = self.ort.InferenceSession(
                str(self.model_path),
                sess_options=cpu_opts,
                providers=["CPUExecutionProvider"],
            )
            return sess, sess.get_inputs()[0].name

    def _run_dml(self, x):
        if self._force_cpu:
            if self.sess is None:
                self.sess, self.inp_name = self._create_session(["CPUExecutionProvider"])
            return self.sess.run(None, {self.inp_name: x})[0].squeeze()

        if self.sess is None:
            self.sess, self.inp_name = self._create_session(
                ["DmlExecutionProvider", "CPUExecutionProvider"],
                disable_metacommands=self._disable_meta,
            )
        try:
            return self.sess.run(None, {self.inp_name: x})[0].squeeze()
        except Exception:  # noqa: BLE001
            self.offload()
            if not self._disable_meta:
                try:
                    # Retry on DirectML without metacommands (~110 MB lower peak VRAM).
                    self.sess, self.inp_name = self._create_session(
                        ["DmlExecutionProvider", "CPUExecutionProvider"],
                        disable_metacommands=True,
                    )
                    out = self.sess.run(None, {self.inp_name: x})[0].squeeze()
                    self._disable_meta = True
                    return out
                except Exception:  # noqa: BLE001
                    self.offload()
            self._force_cpu = True
            self.sess, self.inp_name = self._create_session(["CPUExecutionProvider"])
            return self.sess.run(None, {self.inp_name: x})[0].squeeze()

    def process(self, pil_rgb):
        np = self.np
        Image = self.Image
        resized = pil_rgb.resize((1024, 1024), Image.Resampling.BILINEAR)
        arr = (np.asarray(resized, dtype=np.float32) / 255.0 - self.mean) / self.std
        x = np.transpose(arr, (2, 0, 1))[None, ...].copy()
        pred = self._run_dml(x)

        pred_full = np.asarray(
            Image.fromarray(pred, mode="F").resize(pil_rgb.size, Image.Resampling.BILINEAR),
            dtype=np.float64,
        )
        pred_full = np.clip(pred_full, 0.0, 1.0)
        orig_arr = np.asarray(pil_rgb, dtype=np.float64)
        fg = self.estimate_foreground_ml(orig_arr / 255.0, pred_full)
        fg_u8 = np.clip(fg * 255.0 + 0.5, 0, 255).astype(np.uint8)
        a_u8 = (pred_full * 255.0).astype(np.uint8)
        return Image.fromarray(np.dstack([fg_u8, a_u8]), mode="RGBA")

    def offload(self) -> None:
        if self.sess is not None:
            self.sess = None
            self.inp_name = None
            gc.collect()

    @property
    def backend_name(self) -> str:
        return "cpu" if self._force_cpu else "directml"

    def is_cold(self) -> bool:
        return self.sess is None


class TorchCudaRemover:
    """NVIDIA CUDA PyTorch runner with CPU-idle offloading."""

    def __init__(self, mode: str):
        import torch
        from transparent_background import Remover

        self.torch = torch
        self.remover = Remover(mode=mode, jit=False, device="cpu")

    def process(self, oriented_rgb):
        if self.torch.cuda.is_available():
            try:
                if self.remover.device != "cuda:0":
                    self.remover.model.to("cuda:0")
                    self.remover.device = "cuda:0"
                return self.remover.process(oriented_rgb, type="rgba")
            except Exception:  # noqa: BLE001
                self.offload()

        if self.remover.device != "cpu":
            self.remover.model.to("cpu")
            self.remover.device = "cpu"
        return self.remover.process(oriented_rgb, type="rgba")

    def offload(self) -> None:
        if self.remover.device != "cpu":
            self.remover.model.to("cpu")
            self.remover.device = "cpu"
            gc.collect()
            if self.torch.cuda.is_available():
                self.torch.cuda.empty_cache()

    @property
    def backend_name(self) -> str:
        return "cuda" if self.torch.cuda.is_available() else "cpu"

    def is_cold(self) -> bool:
        return self.torch.cuda.is_available() and self.remover.device != "cuda:0"


def create_engine(mode: str):
    """Select CUDA PyTorch on NVIDIA GPUs, or DirectML ONNX on AMD/Intel/CPU."""
    force_dml = os.environ.get("REMBG_FORCE_DML", "0") == "1"
    if not force_dml:
        try:
            import torch

            if torch.cuda.is_available():
                return TorchCudaRemover(mode)
        except Exception:  # noqa: BLE001
            pass

    if ONNX_MODEL_PATH.is_file():
        try:
            return OnnxDirectMLRemover(ONNX_MODEL_PATH)
        except Exception:  # noqa: BLE001
            pass

    return TorchCudaRemover(mode)


def _process_image_with_meta(input_path: Path, engine) -> tuple[Path, float]:
    """Decode any image format, remove background, atomically save PNG, return (out, megapixels)."""
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    rgba = decode_image_rgba(input_path)
    w_px, h_px = rgba.size
    pixels_mp = (w_px * h_px) / 1_000_000.0
    oriented_rgb = rgba_to_opaque_rgb(rgba)

    output_path = unique_output_path(input_path)
    tmp_path = output_path.with_name(f".{output_path.name}.{os.getpid()}.tmp")
    try:
        result = engine.process(oriented_rgb)
        result.save(tmp_path, format="PNG")
        os.replace(tmp_path, output_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return output_path, pixels_mp


def process_image(input_path: Path, engine) -> Path:
    """Decode any image format, remove background, and atomically save PNG beside it."""
    output_path, _ = _process_image_with_meta(input_path, engine)
    return output_path


def _process_and_record_bg(input_path: Path, engine) -> Path:
    """Run background removal and record anonymous latency + memory telemetry."""
    cold = engine.is_cold() if hasattr(engine, "is_cold") else False
    backend = getattr(engine, "backend_name", "unknown")
    t0 = time.perf_counter()
    pixels_mp = 0.0
    try:
        out_path, pixels_mp = _process_image_with_meta(input_path, engine)
        if telemetry is not None:
            dt_ms = int((time.perf_counter() - t0) * 1000)
            ram_ws, _, _ = telemetry.get_process_memory_mb()
            vram_mb = telemetry.get_process_vram_mb(backend)
            telemetry.record_event(
                op="remove_bg",
                src_ext=input_path.suffix,
                duration_ms=dt_ms,
                ok=True,
                backend=getattr(engine, "backend_name", backend),
                pixels_mp=pixels_mp,
                cold=cold,
                ram_ws_mb=ram_ws,
                vram_used_mb=vram_mb,
            )
        return out_path
    except Exception as exc:
        if telemetry is not None:
            dt_ms = int((time.perf_counter() - t0) * 1000)
            ram_ws, _, _ = telemetry.get_process_memory_mb()
            telemetry.record_event(
                op="remove_bg",
                src_ext=input_path.suffix,
                duration_ms=dt_ms,
                ok=False,
                backend=getattr(engine, "backend_name", backend),
                pixels_mp=pixels_mp,
                cold=cold,
                ram_ws_mb=ram_ws,
                vram_used_mb=0.0,
                err_type=type(exc).__name__,
            )
        raise


def try_send_to_server(image_path: Path, timeout: float = 120.0) -> tuple[bool, str]:
    """Send image_path to a running local worker; return (handled, message)."""
    if not STATE_FILE.is_file():
        return False, ""
    try:
        info = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        port = int(info["port"])
        token = str(info["token"])
        if info.get("backend") != BACKEND_TAG or info.get("model") != DEFAULT_MODE:
            return False, ""
    except Exception:
        return False, ""

    payload = json.dumps({"token": token, "path": str(image_path)}).encode("utf-8") + b"\n"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
        resp = json.loads(b"".join(chunks).decode("utf-8").strip())
        if resp.get("ok"):
            return True, str(resp.get("output", ""))
        return True, f"ERR:{resp.get('error', 'Unknown error')}"
    except OSError:
        return False, ""
    except Exception as exc:  # noqa: BLE001
        return True, f"ERR:{exc}"


def ensure_server_running() -> bool:
    """Ensure the persistent background worker is running under an exclusive lock."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a+b") as lock_fh:
        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
        try:
            if is_server_alive():
                return True

            stop_running_server()
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--serve"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )

            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if is_server_alive():
                    return True
                if proc.poll() is not None and proc.returncode != 0:
                    return is_server_alive()
                time.sleep(0.05)
            return False
        finally:
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)


def is_server_alive() -> bool:
    """Return True if STATE_FILE points to a reachable worker socket."""
    if not STATE_FILE.is_file():
        return False
    try:
        info = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if info.get("backend") != BACKEND_TAG or info.get("model") != DEFAULT_MODE:
            return False
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=0.3):
            return True
    except Exception:
        return False


def _kill_pid(pid: int) -> None:
    if pid <= 0 or pid in (os.getpid(), os.getppid()):
        return
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        capture_output=True,
        creationflags=creationflags,
        check=False,
    )


def stop_running_server() -> None:
    """Terminate any existing background worker (including stale lock holders)."""
    pids: set[int] = set()
    if STATE_FILE.is_file():
        try:
            pids.add(int(json.loads(STATE_FILE.read_text(encoding="utf-8")).get("pid", 0)))
        except Exception:  # noqa: BLE001
            pass
    if SERVE_PID_FILE.is_file():
        try:
            pids.add(int(SERVE_PID_FILE.read_text(encoding="utf-8").strip()))
        except Exception:  # noqa: BLE001
            pass

    for pid in pids:
        _kill_pid(pid)

    STATE_FILE.unlink(missing_ok=True)
    SERVE_PID_FILE.unlink(missing_ok=True)


def serve_forever() -> int:
    """Run persistently and trim RAM / offload GPU VRAM when idle."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    serve_lock_fh = open(SERVE_LOCK_FILE, "a+b")  # noqa: SIM115
    try:
        msvcrt.locking(serve_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        if is_server_alive():
            serve_lock_fh.close()
            return 0
        stop_running_server()
        time.sleep(0.2)
        try:
            msvcrt.locking(serve_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            serve_lock_fh.close()
            return 0

    SERVE_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    register_image_plugins()
    engine = create_engine(DEFAULT_MODE)
    gc.collect()
    trim_working_set()

    token = secrets.token_hex(16)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    srv.settimeout(1.0)
    port = srv.getsockname()[1]

    tmp_state = STATE_FILE.with_suffix(".tmp")
    tmp_state.write_text(
        json.dumps(
            {
                "backend": BACKEND_TAG,
                "port": port,
                "token": token,
                "model": DEFAULT_MODE,
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )
    os.replace(tmp_state, STATE_FILE)

    infer_lock = threading.Lock()
    offload_timer: threading.Timer | None = None
    next_tel_flush_check = time.monotonic() + 30.0

    def trigger_telemetry_flush_async() -> None:
        if telemetry is None:
            return
        t = threading.Thread(
            target=telemetry.flush_if_due,
            kwargs={"app_version": APP_VERSION, "backend": getattr(engine, "backend_name", "")},
            daemon=True,
        )
        t.start()

    def offload_and_trim() -> None:
        with infer_lock:
            if hasattr(engine, "offload"):
                engine.offload()
            gc.collect()
            trim_working_set()
            if telemetry is not None:
                telemetry.record_idle_sample(getattr(engine, "backend_name", "unknown"))

    def schedule_offload() -> None:
        nonlocal offload_timer
        if offload_timer is not None:
            offload_timer.cancel()
        offload_timer = threading.Timer(OFFLOAD_DELAY_SECONDS, offload_and_trim)
        offload_timer.daemon = True
        offload_timer.start()

    try:
        while True:
            if telemetry is not None and time.monotonic() >= next_tel_flush_check:
                next_tel_flush_check = time.monotonic() + 900.0
                trigger_telemetry_flush_async()

            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue

            with conn:
                conn.settimeout(5.0)
                buf = b""
                while b"\n" not in buf and len(buf) < 65536:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                if not buf:
                    continue
                try:
                    req = json.loads(buf.decode("utf-8").strip())
                    if req.get("token") != token:
                        conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
                        continue
                    img_path = Path(req["path"])
                    with infer_lock:
                        if offload_timer is not None:
                            offload_timer.cancel()
                            offload_timer = None
                        out_path = _process_and_record_bg(img_path, engine)
                        schedule_offload()
                    resp = json.dumps({"ok": True, "output": str(out_path)}).encode("utf-8") + b"\n"
                    conn.sendall(resp)
                except Exception as exc:  # noqa: BLE001
                    resp = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n"
                    conn.sendall(resp)
    finally:
        if offload_timer is not None:
            offload_timer.cancel()
        srv.close()
        STATE_FILE.unlink(missing_ok=True)
        SERVE_PID_FILE.unlink(missing_ok=True)
    return 0


def run_convert(target_fmt: str, raw_paths: list[str]) -> int:
    """Convert one or more images directly using Pillow without touching AI runtimes."""
    paths = [Path(p) for p in raw_paths if p.strip()]
    if not paths:
        show_error("No input image path was provided.")
        return 1

    errors: list[str] = []
    output_paths: list[Path] = []
    for img_path in paths:
        t0 = time.perf_counter()
        try:
            out_path = convert_image_file(img_path, target_fmt)
            output_paths.append(out_path)
            if telemetry is not None:
                ram_ws, _, _ = telemetry.get_process_memory_mb()
                telemetry.record_event(
                    op="convert",
                    src_ext=img_path.suffix,
                    target_fmt=target_fmt,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    ok=True,
                    ram_ws_mb=ram_ws,
                )
        except Exception as exc:  # noqa: BLE001
            if telemetry is not None:
                telemetry.record_event(
                    op="convert",
                    src_ext=img_path.suffix,
                    target_fmt=target_fmt,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    ok=False,
                    err_type=type(exc).__name__,
                )
            errors.append(f"{img_path.name}: {exc}")

    finish_exports(output_paths)

    if errors:
        show_error("\n\n".join(errors))
        return 1
    return 0


def run_client(raw_paths: list[str]) -> int:
    """Process one or more files via the persistent worker, falling back to direct mode."""
    paths = [Path(p) for p in raw_paths if p.strip()]
    if not paths:
        show_error("No input image path was provided.")
        return 1

    errors: list[str] = []
    direct_paths: list[Path] = []
    output_paths: list[Path] = []

    for img_path in paths:
        if not img_path.is_file():
            errors.append(f"Input file not found:\n{img_path}")
            continue

        handled, msg = try_send_to_server(img_path)
        if not handled and ensure_server_running():
            handled, msg = try_send_to_server(img_path)

        if handled:
            if msg.startswith("ERR:"):
                errors.append(f"{img_path.name}: {msg[4:]}")
            elif msg:
                output_paths.append(Path(msg))
        else:
            direct_paths.append(img_path)

    if direct_paths:
        try:
            engine = create_engine(DEFAULT_MODE)
            for img_path in direct_paths:
                try:
                    output_paths.append(_process_and_record_bg(img_path, engine))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{img_path.name}: {exc}")
            if hasattr(engine, "offload"):
                engine.offload()
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

    finish_exports(output_paths)

    if errors:
        show_error("\n\n".join(errors))
        return 1
    return 0


def run_telemetry_cli(subargs: list[str]) -> int:
    """Inspect, preview, flush, or toggle anonymous daily telemetry."""
    if telemetry is None:
        print("Telemetry module unavailable.")
        return 1
    cmd = (subargs[0].lower() if subargs else "status").strip()
    if cmd == "on":
        telemetry.set_enabled(True)
        print("Telemetry enabled.")
        return 0
    if cmd == "off":
        telemetry.set_enabled(False)
        print("Telemetry disabled.")
        return 0
    if cmd == "flush":
        print(telemetry.flush_if_due(app_version=APP_VERSION, force=True))
        return 0
    if cmd == "preview":
        payload, _ = telemetry.build_daily_payload(app_version=APP_VERSION)
        print(json.dumps(payload or {"specs": telemetry.collect_system_specs()}, indent=2))
        return 0
    print(json.dumps(telemetry.status_report(app_version=APP_VERSION), indent=2))
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args == ["--serve"]:
        return serve_forever()
    if args == ["--stop-worker"]:
        stop_running_server()
        return 0
    if len(args) >= 1 and args[0] == "--telemetry":
        return run_telemetry_cli(args[1:])
    if len(args) >= 2 and args[0] == "--convert":
        return run_convert(args[1], args[2:])
    return run_client(args)


if __name__ == "__main__":
    raise SystemExit(main())
