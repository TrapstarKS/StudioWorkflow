# One-step setup: .\setup.ps1 "$env:USERPROFILE\Roblox\MyGame" --place lobby=123456 --agent both --startup
$ErrorActionPreference = "Stop"
# Without arguments it is guided: asks the folder, places, agent, startup and API key.
$Folder = if ($args) { $args[0] } else { Read-Host "Game folder [$env:USERPROFILE\Roblox\MyGame]" }
if (-not $Folder) { $Folder = "$env:USERPROFILE\Roblox\MyGame" }
$Root = (New-Item -ItemType Directory -Force $Folder).FullName
$Rest = @($args | Select-Object -Skip 1)
Set-Location -LiteralPath $PSScriptRoot
if (-not (Test-Path .venv\Scripts\python.exe)) {
    py -3 -m venv .venv
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
# Verify this version's tools before pip replaces a working one, so a failed download leaves that one usable.
if ($env:STUDIOWORKFLOW_SKIP_BINARIES -ne "1") {
    .\.venv\Scripts\python.exe -I -c "import sys; sys.path.insert(0, sys.argv[1]); from studioworkflow.prebuilt import main; main([])" $PSScriptRoot
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
.\.venv\Scripts\python.exe -m pip install --quiet --upgrade .
if ($LASTEXITCODE) { exit $LASTEXITCODE }
if ($env:STUDIOWORKFLOW_SKIP_BINARIES -ne "1") {
    .\.venv\Scripts\python.exe -I -m studioworkflow.prebuilt
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
.\.venv\Scripts\python.exe -I -c "import sys; from pathlib import Path; from studioworkflow.play_video import encoder_status; print('Video encoder:', encoder_status(Path(sys.argv[1]))['status'], file=sys.stderr)" $Root
if ($LASTEXITCODE) { exit $LASTEXITCODE }
.\.venv\Scripts\python.exe -I -m studioworkflow --root $Root init @Rest
exit $LASTEXITCODE
