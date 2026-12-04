# Build the one-click Windows executable.
#
# Usage (from this folder):
#   powershell -ExecutionPolicy Bypass -File build.ps1
#
# Needs Python 3.8+ and PyInstaller:
#   pip install pyinstaller
#
# Output:
#   release\wifi6-oneclick.exe
#   release\wifi6-oneclick-src.zip

$ErrorActionPreference = "Stop"

$root = $PSScriptRoot
Push-Location $root
try {
    Write-Host "== cleaning =="
    Remove-Item -Recurse -Force "build", "dist", "release" -ErrorAction SilentlyContinue

    Write-Host "== building wifi6-oneclick.exe =="
    python -m PyInstaller --noconfirm --clean --onefile --windowed `
        --name wifi6-oneclick `
        --paths . `
        --hidden-import fake_acs `
        --hidden-import build_cfg_tar `
        --distpath dist `
        --workpath build `
        wifi6_oneclick.py

    Write-Host "== staging release =="
    New-Item -ItemType Directory -Force -Path "release" | Out-Null
    Copy-Item "dist\wifi6-oneclick.exe" -Destination "release"

    $src = Join-Path $root "release\src"
    New-Item -ItemType Directory -Force -Path $src | Out-Null
    Copy-Item "README.md", "LICENSE", "wifi6_oneclick.py", "fake_acs.py", `
        "build_cfg_tar.py", "build.ps1" -Destination $src
    Copy-Item "docs" -Destination $src -Recurse -Force
    Compress-Archive -Path $src -DestinationPath "release\wifi6-oneclick-src.zip" -Force
    Remove-Item -Recurse -Force $src

    Write-Host "== done =="
    Get-ChildItem "release" | Select-Object Name, Length | Format-Table -AutoSize
}
finally {
    Pop-Location
}
