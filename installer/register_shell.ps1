param(
    [Parameter(Mandatory = $true)]
    [string]$AppDir,
    [Parameter(Mandatory = $true)]
    [ValidateSet("InstallCert", "RegisterShell", "UnregisterShell", "UninstallCert")]
    [string]$Action
)

$ErrorActionPreference = "Continue"
$cerPath = Join-Path $AppDir "RemoveBackground.cer"
$msixPath = Join-Path $AppDir "RemoveBackgroundShell.msix"
$pywExe = Join-Path $AppDir "venv\Scripts\pythonw.exe"
$script = Join-Path $AppDir "rembg_context.pyw"
$ico = Join-Path $AppDir "app.ico"
$pkgName = "RemoveBackground.ShellExtension"
$certThumb = "097EB7F2DB80A25198738FCCD17CE9565FD6B345"

function Remove-LegacyRegistryVerbs {
    try {
        $hkcu = [Microsoft.Win32.Registry]::CurrentUser
        $starShell = $hkcu.OpenSubKey("Software\Classes\*\shell", $true)
        if ($starShell) {
            try { $starShell.DeleteSubKeyTree("RemoveBackground", $false) } catch {}
            try { $starShell.DeleteSubKeyTree("ConvertImage", $false) } catch {}
            $starShell.Close()
        }
    } catch {}
}

function Install-FallbackClassicVerbs {
    $appliesTo = 'System.FileExtension:=".png" OR System.FileExtension:=".jpg" OR System.FileExtension:=".jpeg" OR System.FileExtension:=".jfif" OR System.FileExtension:=".webp" OR System.FileExtension:=".avif" OR System.FileExtension:=".heic" OR System.FileExtension:=".heif" OR System.FileExtension:=".jxl" OR System.FileExtension:=".bmp" OR System.FileExtension:=".gif" OR System.FileExtension:=".tiff" OR System.FileExtension:=".tif" OR System.FileExtension:=".ico" OR System.FileExtension:=".tga"'
    $hkcu = [Microsoft.Win32.Registry]::CurrentUser
    $starShell = $hkcu.CreateSubKey("Software\Classes\*\shell")
    try { $starShell.DeleteSubKeyTree("RemoveBackground", $false) } catch {}
    try { $starShell.DeleteSubKeyTree("ConvertImage", $false) } catch {}

    $rb = $starShell.CreateSubKey("RemoveBackground")
    $rb.SetValue("", "Remove Background")
    $rb.SetValue("AppliesTo", $appliesTo)
    $rb.SetValue("MultiSelectModel", "Player")
    $rb.SetValue("Icon", $ico)
    $rb.SetValue("Position", "Top")
    $rbCmd = $rb.CreateSubKey("command")
    $rbCmd.SetValue("", "`"$pywExe`" `"$script`" `"%1`"")
    $rbCmd.Close(); $rb.Close()

    $cv = $starShell.CreateSubKey("ConvertImage")
    $cv.SetValue("MUIVerb", "Convert Image")
    $cv.SetValue("SubCommands", "")
    $cv.SetValue("AppliesTo", $appliesTo)
    $cv.SetValue("Icon", $ico)
    $cv.SetValue("Position", "Top")
    $cvShell = $cv.CreateSubKey("shell")
    foreach ($entry in @(
        @("01toPNG",  "Convert to PNG",  "png"),
        @("02toJPG",  "Convert to JPG",  "jpg"),
        @("03toWEBP", "Convert to WebP", "webp")
    )) {
        $sub = $cvShell.CreateSubKey($entry[0])
        $sub.SetValue("", $entry[1])
        $sub.SetValue("MultiSelectModel", "Player")
        $subCmd = $sub.CreateSubKey("command")
        $subCmd.SetValue("", "`"$pywExe`" `"$script`" --convert $($entry[2]) `"%1`"")
        $subCmd.Close(); $sub.Close()
    }
    $cvShell.Close(); $cv.Close(); $starShell.Close()
}

if ($Action -eq "InstallCert") {
    if (Test-Path $cerPath) {
        & certutil.exe -addstore -f Root $cerPath | Out-Null
        & certutil.exe -addstore -f TrustedPeople $cerPath | Out-Null
    }
    exit 0
}

if ($Action -eq "RegisterShell") {
    $isWin11 = ([Environment]::OSVersion.Version.Build -ge 22000)
    $registered = $false
    if ($isWin11 -and (Test-Path $msixPath)) {
        try {
            Get-AppxPackage $pkgName -ErrorAction SilentlyContinue | Remove-AppxPackage -ErrorAction SilentlyContinue
            Add-AppxPackage -Path $msixPath -ExternalLocation $AppDir -ErrorAction Stop
            if (Get-AppxPackage $pkgName -ErrorAction SilentlyContinue) {
                $registered = $true
            }
        } catch {}
    }

    if ($registered) {
        Remove-LegacyRegistryVerbs
    } else {
        Install-FallbackClassicVerbs
    }
    exit 0
}

if ($Action -eq "UnregisterShell") {
    try {
        Get-AppxPackage -AllUsers $pkgName -ErrorAction SilentlyContinue | Remove-AppxPackage -AllUsers -ErrorAction SilentlyContinue
    } catch {}
    try {
        Get-AppxPackage $pkgName -ErrorAction SilentlyContinue | Remove-AppxPackage -ErrorAction SilentlyContinue
    } catch {}
    Remove-LegacyRegistryVerbs
    exit 0
}

if ($Action -eq "UninstallCert") {
    & certutil.exe -delstore Root $certThumb | Out-Null
    & certutil.exe -delstore TrustedPeople $certThumb | Out-Null
    exit 0
}
