# Create a "PDM Viewer" shortcut on the current user's Desktop pointing at the packaged exe.
#
# Usage (after build.bat):
#   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\make_shortcut.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\make_shortcut.ps1 -ExePath "D:\Apps\PDMViewer\PDMViewer.exe"
#
# If you copy dist\PDMViewer\ somewhere else (e.g. C:\Program Files\PDMViewer), run this with
# -ExePath pointing at the copied PDMViewer.exe so the shortcut follows the installed copy.
param(
    [string]$ExePath = (Join-Path (Split-Path -Parent $PSScriptRoot) "dist\PDMViewer\PDMViewer.exe"),
    [string]$Name = "PDM Viewer"
)

$ErrorActionPreference = "Stop"
$ExePath = [System.IO.Path]::GetFullPath($ExePath)
if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
    Write-Error "Executable not found: $ExePath  (run build.bat first)"
    exit 1
}

$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "$Name.lnk"

$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($lnkPath)
$lnk.TargetPath = $ExePath
$lnk.WorkingDirectory = Split-Path -Parent $ExePath
$lnk.IconLocation = "$ExePath,0"
$lnk.Description = "PDM Viewer - STEP part/assembly viewer"
$lnk.Save()

Write-Host "Created $lnkPath -> $ExePath"
