# RenderDesk installer (Windows, PowerShell). Copies files into %LOCALAPPDATA% and installs Node packages.
# Run from the repo folder:  powershell -ExecutionPolicy Bypass -File install.ps1
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$base = $env:LOCALAPPDATA
foreach ($tool in 'python','node','npm.cmd') {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool was not found on PATH. Install it first." }
}
$three = Join-Path $base 'RenderDeskThreeJS'
$blender = Join-Path $base 'RenderDeskBlender'
$app = Join-Path $base 'RenderDeskApp'
foreach ($d in $three, (Join-Path $three 'runtime'), $blender, $app) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
Copy-Item (Join-Path $repo 'threejs\*.py') $three -Force
Copy-Item (Join-Path $repo 'runtime\*') (Join-Path $three 'runtime') -Force
Copy-Item (Join-Path $repo 'blender\*.py') $blender -Force
Copy-Item (Join-Path $repo 'app\*.py') $app -Force
# example configs are copied only if no config exists yet, so your settings are never overwritten
if (-not (Test-Path (Join-Path $three 'config.json'))) { Copy-Item (Join-Path $repo 'threejs\config.example.json') (Join-Path $three 'config.json') }
if (-not (Test-Path (Join-Path $blender 'config.json'))) { Copy-Item (Join-Path $repo 'blender\config.example.json') (Join-Path $blender 'config.json') }
Push-Location (Join-Path $three 'runtime')
try {
  & npm.cmd install
  if ($LASTEXITCODE -ne 0) { throw "npm install failed with exit code $LASTEXITCODE" }
} finally {
  Pop-Location
}
Write-Host ''
Write-Host "Done. Now edit these two files and set your own paths:"
Write-Host "  $three\config.json"
Write-Host "  $blender\config.json  (only if you use Blender jobs)"
