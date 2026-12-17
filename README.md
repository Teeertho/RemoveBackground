# Remove Background & Convert Image (Windows 10 / 11 Right-Click Tool)

A lightweight Windows File Explorer context-menu tool that removes backgrounds with **InSPyReNet (`base`)** and converts between image formats in one right-click — right in the **Windows 11 new context menu** (and classic Explorer menu).

---

## Features

- **Native Windows 11 Context Menu (`IExplorerCommand` + Sparse MSIX):**
  - **Remove Background** — exports `<name> Background Removed.png` right next to your original file.
  - **Convert Image -> Convert to PNG / Convert to JPG / Convert to WebP** — instant Pillow conversion without waking AI runtimes (`PNG`/`WebP` preserve transparency; `JPG` composites transparent regions onto white).
  - Cleanly shown only on image files (hidden on folders and non-image files).
- **Universal Image Format Support:**
  - Works on **PNG, JPG/JPEG/JFIF, WebP, AVIF, HEIC/HEIF, JXL, BMP, GIF, TIFF, ICO, TGA**, 16-bit/HDR/CMYK inputs, and EXIF-rotated photos (plus optional `ffmpeg` fallback).
- **GPU-Accelerated + Minimal Idle RAM/VRAM:**
  - **NVIDIA GPUs:** PyTorch CUDA (`InSPyReNet base`) with automatic 5-second CPU offload (`~5–15 MB` idle RAM, `~0.68s` warm run).
  - **AMD / Intel GPUs (Non-NVIDIA):** Automatic FP16 ONNX export + DirectML (`ep.dml.disable_memory_arena=1`), cutting active VRAM to **`~421 MB`** and dropping to **`~87 MB` VRAM / `~6 MB` RAM** after 5s idle offload (`~0.73s` warm / `~2.0s` from offload).
- **macOS-Style Completion Flow:**
  - Plays a soft audio cue once per batch and automatically refreshes Explorer (`SHChangeNotify` + 1000 ms foreground Explorer refresh) so new files appear next to the original immediately.
- **Privacy-First Telemetry (Optional):**
  - Can be unchecked right in the installer or toggled anytime via `--telemetry off|on|status|preview`. Never collects filenames, paths, PC names, usernames, or image data — only anonymous hardware specs and coarse daily latency/memory aggregates once per 24 hours.

---

## Installation

1. Download **`RemoveBackground-Setup.exe`** from the [Releases](../../releases) page.
2. Run the installer (accept the UAC prompt so the Windows 11 Sparse MSIX package & public code-signing certificate can be trusted cleanly).
3. Wait for the first-time setup to download portable Python 3.12, format codecs, and GPU runtime/weights.
4. Right-click any image in File Explorer and pick **Remove Background** or **Convert Image**.

---

## Telemetry Controls

- **During install:** Uncheck *"Send anonymous daily performance & hardware telemetry..."* to opt out completely.
- **After install:**
  ```powershell
  "C:\Program Files\RemoveBackground\venv\Scripts\python.exe" "C:\Program Files\RemoveBackground\rembg_context.pyw" --telemetry status
  "C:\Program Files\RemoveBackground\venv\Scripts\python.exe" "C:\Program Files\RemoveBackground\rembg_context.pyw" --telemetry preview
  "C:\Program Files\RemoveBackground\venv\Scripts\python.exe" "C:\Program Files\RemoveBackground\rembg_context.pyw" --telemetry off
  ```
- **Self-hosting your own collector:** Deploy [`collector/worker.js`](collector/worker.js) to Cloudflare Workers + D1 (`collector/schema.sql`, `collector/wrangler.toml`) and set `DEFAULT_ENDPOINT` in [`src/telemetry.py`](src/telemetry.py).

---

## Building From Source

Prerequisites:
- [Inno Setup 6](https://jrsoftware.org/isinfo.php) (`ISCC.exe`)
- Python 3.12+ with `Pillow` (for icon PNG generation)
- PowerShell 5.1+ with internet access (downloads `uv.exe`, `Microsoft.Windows.SDK.BuildTools`, and `zig` compiler into ignored `build_tools/` on first build)

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

This compiles `RemoveBackgroundShell.dll` + `RemoveBackground.exe`, packs & signs `RemoveBackgroundShell.msix` (generating a local `.pfx` in `staging/` that stays gitignored), and outputs `dist\RemoveBackground-Setup.exe`.

---

## License

[MIT](LICENSE)
