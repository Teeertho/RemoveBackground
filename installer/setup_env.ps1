param(
    [Parameter(Mandatory = $true)]
    [string]$AppDir,
    [switch]$Silent
)

# Keep "Continue" so native executables writing progress/info to stderr (like uv.exe)
# do not trigger false terminating errors in Windows PowerShell 5.1.
$ErrorActionPreference = "Continue"

$logFile = Join-Path $AppDir "setup.log"
function Log([string]$msg, [string]$color = "White") {
    Write-Host $msg -ForegroundColor $color
    Add-Content -Path $logFile -Value $msg -Encoding UTF8
}

function Run-Checked([string]$exe, [string[]]$exeArgs, [string]$failMsg) {
    if ($Silent) {
        $out = & $exe @exeArgs 2>&1
        $code = $LASTEXITCODE
        if ($out) {
            $out | ForEach-Object { Add-Content -Path $logFile -Value ($_.ToString()) -Encoding UTF8 }
        }
        if ($code -ne 0) {
            throw "$failMsg (exit code $code)"
        }
    } else {
        & $exe @exeArgs
        if ($LASTEXITCODE -ne 0) {
            throw "$failMsg (exit code $LASTEXITCODE)"
        }
    }
}

try {
    if (Test-Path $logFile) { Remove-Item $logFile -Force }

    $uv = Join-Path $AppDir "uv.exe"
    $pythonDir = Join-Path $AppDir "python"
    $pythonExe = Join-Path $pythonDir "tools\python.exe"
    $venvDir = Join-Path $AppDir "venv"
    $py = Join-Path $venvDir "Scripts\python.exe"
    $pyw = Join-Path $venvDir "Scripts\pythonw.exe"
    $script = Join-Path $AppDir "rembg_context.pyw"

    Log "=== Remove Background Setup ===" "Cyan"
    Log "Install folder: $AppDir"

    if (Test-Path $pyw) {
        & $pyw $script --stop-worker 2>$null
    }

    if (-not (Test-Path $pythonExe)) {
        Log "`n[1/4] Downloading portable Python 3.12.10..." "Yellow"
        $pyZip = Join-Path $AppDir "python312.zip"
        $oldPref = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        try {
            Invoke-WebRequest -Uri "https://www.nuget.org/api/v2/package/python/3.12.10" -OutFile $pyZip -UseBasicParsing
        } finally {
            $ProgressPreference = $oldPref
        }
        Expand-Archive -Path $pyZip -DestinationPath $pythonDir -Force
        Remove-Item $pyZip -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path $pythonExe)) {
            throw "Failed to extract Python 3.12.10."
        }
    }

    Log "`n[2/4] Creating environment and installing InSPyReNet + format codecs (AVIF/HEIC/JXL/WebP)..." "Yellow"
    Run-Checked $uv @("venv", "--python", $pythonExe, "--no-managed-python", "--allow-existing", $venvDir) "Failed to create Python 3.12 virtual environment."
    Run-Checked $uv @("pip", "install", "--python", $py, "transparent-background", "pillow-heif", "pillow-jxl-plugin") "Failed to install packages. Check your internet connection."

    $hasNvidia = $false
    try {
        $gpus = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name
        if ($gpus -match 'NVIDIA') { $hasNvidia = $true }
    } catch {}
    if (-not $hasNvidia -and (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
        $hasNvidia = $true
    }

    if ($hasNvidia) {
        Log "`n[3/4] NVIDIA GPU detected - installing CUDA PyTorch (falls back to DirectML/CPU if unavailable)..." "Yellow"
        & $uv pip install --python $py --reinstall torch torchvision --index-url https://download.pytorch.org/whl/cu126
        if ($LASTEXITCODE -ne 0) {
            Log "Warning: CUDA PyTorch install failed; setting up DirectML GPU backend instead." "DarkYellow"
            $hasNvidia = $false
        }
    }

    if ($hasNvidia) {
        Log "`n[4/4] Downloading InSPyReNet (base) model weights..." "Yellow"
        Run-Checked $py @("-c", "from transparent_background import Remover; Remover(mode='base', jit=False, device='cpu'); print('Model ready.')") "Failed to download InSPyReNet model weights. Check your internet connection."
    } else {
        Log "`n[3/4] No NVIDIA GPU detected - installing DirectML (AMD/Intel GPU acceleration)..." "Yellow"
        Run-Checked $uv @("pip", "install", "--python", $py, "onnx", "onnxscript", "onnxconverter-common", "onnxruntime-directml") "Failed to install DirectML runtime."
        Log "`n[4/4] Exporting low-VRAM FP16 InSPyReNet (base) for DirectML..." "Yellow"
        $env:REMBG_ONNX_OUT = Join-Path $AppDir "inspyrenet_base.onnx"
        $exportPy = @'
import gc, os, tempfile, warnings
warnings.filterwarnings('ignore')
import onnx, onnxruntime as ort, torch
from onnxconverter_common import float16
from transparent_background import Remover

out_path = os.environ['REMBG_ONNX_OUT']
r = Remover(mode='base', jit=False, device='cpu')
r.model.eval()
dummy = torch.randn(1, 3, 1024, 1024, device='cpu')
with tempfile.TemporaryDirectory() as td:
    fp32_p = os.path.join(td, 'fp32.onnx')
    fp16_p = os.path.join(td, 'fp16.onnx')
    torch.onnx.export(r.model, dummy, fp32_p, input_names=['input'], output_names=['output'], opset_version=17, dynamo=False)
    del r, dummy
    gc.collect()
    m16 = float16.convert_float_to_float16(onnx.load(fp32_p), keep_io_types=True)
    onnx.save(m16, fp16_p)
    del m16
    gc.collect()
    opts = ort.SessionOptions()
    opts.enable_mem_pattern = False
    opts.enable_mem_reuse = True
    opts.add_session_config_entry('ep.dml.disable_memory_arena', '1')
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    opts.optimized_model_filepath = out_path
    ort.set_default_logger_severity(3)
    s = ort.InferenceSession(fp16_p, sess_options=opts, providers=['DmlExecutionProvider', 'CPUExecutionProvider'])
    del s
    gc.collect()
print('Low-VRAM FP16 ONNX model ready.')
'@
        Run-Checked $py @("-c", $exportPy) "Failed to download/export InSPyReNet ONNX model."
        Remove-Item Env:REMBG_ONNX_OUT -ErrorAction SilentlyContinue
    }

    Log "`nSetup complete!" "Green"
    exit 0
} catch {
    $errText = $_.ToString()
    Log "`nERROR: $errText" "Red"
    if (-not $Silent) {
        try {
            Add-Type -AssemblyName PresentationFramework -ErrorAction SilentlyContinue
            [System.Windows.MessageBox]::Show("Remove Background setup failed:`n`n$errText`n`nSee log: $logFile", "Remove Background Setup", "OK", "Error") | Out-Null
        } catch {}
    }
    exit 1
}
