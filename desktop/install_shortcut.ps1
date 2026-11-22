<#
.SYNOPSIS
    Put "Funding Factory" on the Desktop and in the Start menu.

.DESCRIPTION
    Run once, from anywhere:

        powershell -ExecutionPolicy Bypass -File Tools\install_shortcut.ps1

    The shortcut points at `Funding Factory.bat` in the repository, so it keeps
    working after a `git pull` and there is no copy of anything to go stale.

    It carries `factory.ico`, because a shortcut wearing the generic batch-file
    icon is one nobody can find at a glance -- and it starts MINIMISED, so the
    console the batch file needs for its first run does not sit behind the
    window on every run after it.

.PARAMETER Remove
    Delete both shortcuts instead of creating them.
#>
[CmdletBinding()]
param([switch]$Remove)

$ErrorActionPreference = 'Stop'

$repo   = Split-Path -Parent $PSScriptRoot
$target = Join-Path $repo 'desktop\Funding Factory.bat'
$icon   = Join-Path $repo 'desktop\factory.ico'

$places = @(
    (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Funding Factory.lnk'),
    (Join-Path ([Environment]::GetFolderPath('StartMenu')) 'Programs\Funding Factory.lnk')
)

if ($Remove) {
    foreach ($p in $places) {
        if (Test-Path $p) { Remove-Item $p -Force; Write-Host "removed $p" }
    }
    exit 0
}

if (-not (Test-Path $target)) { throw "not found: $target" }
if (-not (Test-Path $icon)) {
    Write-Warning "factory.ico is missing - run: python desktop\make_icon.py"
    $icon = $null
}

$shell = New-Object -ComObject WScript.Shell
foreach ($p in $places) {
    $dir = Split-Path -Parent $p
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

    $lnk = $shell.CreateShortcut($p)
    $lnk.TargetPath       = $target
    $lnk.WorkingDirectory = $repo
    $lnk.Description      = 'Funding Factory - prop hedge setup and control'
    $lnk.WindowStyle      = 7          # minimised: see the note above
    if ($icon) { $lnk.IconLocation = "$icon,0" }
    $lnk.Save()
    Write-Host "created $p"
}

Write-Host ''
Write-Host '  Double-click "Funding Factory" on your desktop.' -ForegroundColor Green
Write-Host '  It opens the setup window; everything else is in there.'
