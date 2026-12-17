param(
    [string]$CertPassword = "RembgBuildLocalOnly!"
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$tools = Join-Path $root "build_tools"
$stage = Join-Path $root "staging"
$dist  = Join-Path $root "dist"

New-Item -ItemType Directory -Force $tools, $stage, $dist | Out-Null

# 1. Fetch build tools (Windows SDK BuildTools for makeappx/signtool, Zig C++, and uv.exe)
$sdkDir = Join-Path $tools "sdk"
if (-not (Test-Path $sdkDir)) {
    Write-Host "[1/5] Downloading Microsoft.Windows.SDK.BuildTools..."
    $sdkZip = Join-Path $tools "sdk_bt.zip"
    Invoke-WebRequest -Uri "https://www.nuget.org/api/v2/package/Microsoft.Windows.SDK.BuildTools/10.0.26100.1742" -OutFile $sdkZip -UseBasicParsing
    Expand-Archive -Path $sdkZip -DestinationPath $sdkDir -Force
}

$zigDir = Join-Path $tools "zig"
if (-not (Test-Path $zigDir)) {
    Write-Host "[2/5] Downloading Zig 0.13.0 x64 compiler..."
    $zigZip = Join-Path $tools "zig.zip"
    Invoke-WebRequest -Uri "https://ziglang.org/download/0.13.0/zig-windows-x86_64-0.13.0.zip" -OutFile $zigZip -UseBasicParsing
    Expand-Archive -Path $zigZip -DestinationPath $zigDir -Force
}

$uvExe = Join-Path $stage "uv.exe"
if (-not (Test-Path $uvExe)) {
    Write-Host "[3/5] Downloading uv.exe..."
    $uvZip = Join-Path $tools "uv.zip"
    Invoke-WebRequest -Uri "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip" -OutFile $uvZip -UseBasicParsing
    $uvTmp = Join-Path $tools "uv_extract"
    Expand-Archive -Path $uvZip -DestinationPath $uvTmp -Force
    $foundUv = Get-ChildItem $uvTmp -Recurse -Filter "uv.exe" | Select-Object -First 1
    Copy-Item $foundUv.FullName $uvExe -Force
}

$zig = (Get-ChildItem $zigDir -Recurse -Filter "zig.exe" | Select-Object -First 1).FullName
$sdkBin = (Get-ChildItem $sdkDir -Recurse -Filter "makeappx.exe" | Where-Object { $_.FullName -match "\\x64\\" } | Select-Object -First 1).DirectoryName
$makeappx = Join-Path $sdkBin "makeappx.exe"
$signtool = Join-Path $sdkBin "signtool.exe"

# 2. Copy static source/asset files into staging
Copy-Item (Join-Path $root "src\rembg_context.pyw") $stage -Force
Copy-Item (Join-Path $root "src\telemetry.py") $stage -Force
Copy-Item (Join-Path $root "assets\app.ico") $stage -Force
Copy-Item (Join-Path $root "assets\rembg_done.wav") $stage -Force
Copy-Item (Join-Path $root "installer\setup_env.ps1") $stage -Force
Copy-Item (Join-Path $root "installer\register_shell.ps1") $stage -Force

# 3. Compile native x64 COM DLL + tiny launcher stub
Write-Host "[4/5] Compiling native x64 COM Shell DLL and MSIX..."
$dllOut = Join-Path $stage "RemoveBackgroundShell.dll"
$exeOut = Join-Path $stage "RemoveBackground.exe"
& $zig c++ -std=c++17 -O2 -s -shared -static -target x86_64-windows-gnu `
    (Join-Path $root "shell\RemoveBackgroundShell.cpp") `
    (Join-Path $root "shell\RemoveBackgroundShell.def") `
    -o $dllOut -lole32 -lshell32 -lshlwapi -luuid
if ($LASTEXITCODE -ne 0) { throw "DLL compile failed" }

& $zig c++ -std=c++17 -O2 -s -static -municode "-Wl,--subsystem,windows" -target x86_64-windows-gnu `
    (Join-Path $root "shell\RemoveBackgroundLauncher.cpp") -o $exeOut
if ($LASTEXITCODE -ne 0) { throw "Launcher compile failed" }

# Generate local self-signed cert (stays in staging/, gitignored)
$pfx = Join-Path $stage "RemoveBackground.pfx"
$cer = Join-Path $stage "RemoveBackground.cer"
if (-not (Test-Path $pfx)) {
    $pw = ConvertTo-SecureString $CertPassword -AsPlainText -Force
    $cert = New-SelfSignedCertificate -Type Custom -Subject "CN=RemoveBackground" -KeyUsage DigitalSignature -FriendlyName "Remove Background Shell Signing" -CertStoreLocation "Cert:\CurrentUser\My" -TextExtension @("2.5.29.37={text}1.3.6.1.5.5.7.3.3", "2.5.29.19={text}") -NotAfter (Get-Date).AddYears(20)
    Export-PfxCertificate -Cert $cert -FilePath $pfx -Password $pw | Out-Null
    Export-Certificate -Cert $cert -FilePath $cer -Type CERT | Out-Null
    Remove-Item "Cert:\CurrentUser\My\$($cert.Thumbprint)" -ErrorAction SilentlyContinue
}

# Sync thumbprint dynamically into staged register_shell.ps1
$thumb = (New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($cer)).Thumbprint
$regPs1 = Join-Path $stage "register_shell.ps1"
$regTxt = (Get-Content $regPs1 -Raw) -replace '\$certThumb\s*=\s*"[^"]+"', "`$certThumb = `"$thumb`""
Set-Content $regPs1 -Value $regTxt -Encoding UTF8

$msixDir = Join-Path $stage "msix_src"
Remove-Item -Recurse -Force $msixDir -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force (Join-Path $msixDir "Assets") | Out-Null
Copy-Item (Join-Path $root "shell\AppxManifest.xml") $msixDir -Force
Copy-Item (Join-Path $root "shell\Assets\*") (Join-Path $msixDir "Assets") -Force

$msixOut = Join-Path $stage "RemoveBackgroundShell.msix"
& $makeappx pack /d $msixDir /p $msixOut /o /nv
if ($LASTEXITCODE -ne 0) { throw "makeappx failed" }

foreach ($target in @($dllOut, $exeOut, $msixOut)) {
    & $signtool sign /fd SHA256 /f $pfx /p $CertPassword $target
    if ($LASTEXITCODE -ne 0) { throw "signtool failed on $target" }
}

# 4. Compile Inno Setup installer
Write-Host "[5/5] Compiling Inno Setup installer..."
$iscc = @(
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 (ISCC.exe) not found." }
& $iscc (Join-Path $root "installer\RemoveBackground.iss")
if ($LASTEXITCODE -ne 0) { throw "ISCC failed" }

Write-Host "`nDone -> $(Join-Path $dist 'RemoveBackground-Setup.exe')"
