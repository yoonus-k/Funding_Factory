<#
.SYNOPSIS
    Upload the `tradesync` package to the VPS and run tradesync/live/deploy.sh on it.

.DESCRIPTION
    One command from Windows. It locates the repo from its own path, so it can
    be invoked from anywhere:

        .\tradesync\live\push.ps1 -VpsHost 203.0.113.10
        .\tradesync\live\push.ps1 -VpsHost 203.0.113.10 -Domain sync.example.com

    The runbook is docs/guide/deploy_hostinger.md; this is the step it automates.

    IT SHIPS A TARBALL, NOT `scp -r tradesync`. The recursive copy the README used to
    give sent everything in the tree, and three of those things must never reach
    a server:

      * `tradesync/live/tradesync.db` -- the DEVELOPER's fleet. Landing next to the
        real one is at best confusing and at worst the file the service opens.
      * `tradesync/live/bootstrap_admin_key.txt` and any `*.env` -- working live
        credentials, in cleartext, uploaded on every deploy.
      * `__pycache__` -- a .pyc whose source no longer exists still imports.

    A tarball also makes the upload one transfer instead of a few hundred, which
    over a home connection is the difference between seconds and minutes.

    Idempotent: run it again to redeploy. deploy.sh stages and swaps, keeps the
    previous tree at /opt/tradesync/tradesync.old, and preserves tradesync.env.

.PARAMETER VpsHost
    IP or hostname of the VPS.

.PARAMETER Domain
    The name Caddy should get a certificate for. Omit it and the API is plain
    HTTP on :8080: the dashboard key crosses the internet in cleartext and the
    EA endpoints, which carry no credential at all, are open to the world --
    fine for a first look, not for real accounts.

.PARAMETER User
    SSH user. Defaults to root, which is what a fresh Hostinger box gives you.

.PARAMETER Port
    SSH port. Defaults to 22.

.PARAMETER DashboardKey
    Set TRADESYNC_DASHBOARD_KEY on the server, replacing whatever is there. Leave it
    off: deploy.sh mints one on the first install and never touches it again,
    because rotating it on a redeploy logs the operator out of their own control
    centre with no warning. Pass it only when you mean to change the key.

.PARAMETER MasterKey
    Set TRADESYNC_MASTER_KEY on the server, replacing whatever is there. Same rule:
    deploy.sh mints one on the first install, and rotating it silently stops
    every trade being copied -- the master EA goes on posting into a 401 and
    the fleet just looks quiet. Pass it only when you mean to change the key,
    and re-paste it into the master EA when you do.

.PARAMETER AllowPorts
    Ports to keep open when ufw is enabled, beyond SSH and the API's own.
    Comma-separated, ufw syntax: "3389/tcp,5900/tcp".

    THIS IS NOT OPTIONAL ON A BOX THAT ALSO RUNS THE MT5 TERMINALS. The deploy
    turns ufw on, and a firewall that has only heard of SSH and the API takes
    XRDP down with it -- which you discover when the RDP client stops
    connecting, long after the deploy that "only touched the API".

.PARAMETER SkipDnsCheck
    Deploy with -Domain even though the A record does not yet point here. Only
    for a proxy in front; otherwise the certificate will not issue.
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$VpsHost,
    [string]$Domain = "",
    [string]$User = "root",
    [int]$Port = 22,
    [string]$DashboardKey = "",
    [string]$MasterKey = "",
    [string]$AllowPorts = "",
    [switch]$SkipDnsCheck
)

$ErrorActionPreference = "Stop"

# Run from the repo root whatever directory the user invoked from: the script
# lives at tradesync/live/push.ps1, so the root is two levels up. deploy.sh asserts
# the same thing server-side, but failing here costs no upload.
# Two levels up from tradesync/live is now the repo`s src/ directory, not
# the repo root. That is exactly where we want to be: `tar ... tradesync`
# from here puts `tradesync/` at the root of the archive, which is the
# layout /opt/tradesync already has -- so deploy.sh and the systemd unit
# needed no change when the packages moved under src/.
$srcDir = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Push-Location $srcDir
try {
    if (-not (Test-Path "tradesync\live\deploy.sh")) {
        throw "tradesync\live\deploy.sh not found under $srcDir -- expected the repo`s src/ directory"
    }
    foreach ($exe in @("ssh", "scp", "tar")) {
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) {
            throw "$exe is not on PATH. Windows 10+ ships all three; enable the OpenSSH Client feature."
        }
    }

    $target = "${User}@${VpsHost}"
    $ssh = @("-p", "$Port", $target)
    $tgz = Join-Path $env:TEMP "tradesync-deploy-$(Get-Date -Format yyyyMMdd-HHmmss).tgz"

    Write-Host "=== Push to $target ===" -ForegroundColor Cyan
    if (-not $Domain) {
        Write-Host "  !! No -Domain: plain HTTP on :8080. The dashboard key crosses" -ForegroundColor Yellow
        Write-Host "  !! the internet in cleartext and the EA endpoints are open." -ForegroundColor Yellow
    }

    # --- 1. Pack ------------------------------------------------------------
    # bsdtar (the `tar` shipped with Windows) honours --exclude, and the
    # patterns are matched against the stored path, so `tradesync/live/tradesync.db`
    # is caught by the bare filename.
    Write-Host "[1/4] Packing tradesync/ ..."
    $excludes = @(
        "--exclude=__pycache__",
        "--exclude=*.pyc",
        "--exclude=tradesync.db",
        "--exclude=tradesync.db-wal",
        "--exclude=tradesync.db-shm",
        # ANY dated copy of it too. The three names above are the live file and
        # its journals; a `.bak` or `.local-<stamp>` beside them is an operator's
        # archive of a real fleet, and it tripped the guard below on 17 Nov
        # instead of being excluded here. Blocking a deploy over a file nobody
        # meant to ship is the guard working and the packer not keeping up.
        "--exclude=tradesync.db.*",
        "--exclude=bootstrap_admin_key.txt",
        "--exclude=*.env",
        "--exclude=.stage"
    )
    # **GNU TAR READS `C:\...` AS A REMOTE HOST, AND WHICH TAR IS ON PATH IS
    # NOT A CONSTANT.** `$tgz` is under $env:TEMP, so it carries a drive
    # letter, and the colon makes GNU tar try to resolve a machine called "C":
    #
    #   tar (child): Cannot connect to C: resolve failed
    #   tar: C:\Users\...\tradesync-deploy-....tgz: Cannot write: Broken pipe
    #
    # Windows ships bsdtar as `tar.exe`, which is fine with the path and does
    # NOT understand `--force-local`; Git for Windows puts GNU tar 1.34 ahead
    # of it on PATH, which needs the flag and is what a dev box with git
    # installed actually resolves. So the flavour is detected rather than
    # assumed -- the deploy must not depend on which shell happened to set up
    # this session's PATH.
    $forceLocal = @()
    if ((& tar --version 2>&1 | Select-Object -First 1) -match 'GNU tar') {
        $forceLocal = @("--force-local")
    }
    & tar -czf $tgz @forceLocal @excludes tradesync
    if ($LASTEXITCODE -ne 0) { throw "tar failed with exit code $LASTEXITCODE" }
    $mb = [math]::Round((Get-Item $tgz).Length / 1MB, 2)
    Write-Host "      $mb MB"

    # A packed tarball is the last chance to catch a credential before it is on
    # someone else's disk. Cheap to check, and the failure it prevents is one
    # you cannot undo by deleting the file afterwards.
    $listing = & tar -tzf $tgz
    $leaked = $listing | Where-Object {
        $_ -match "tradesync\.db|bootstrap_admin_key|\.env$|__pycache__"
    }
    if ($leaked) {
        throw "Refusing to upload -- these should have been excluded:`n  $($leaked -join "`n  ")"
    }

    # --- 2. Upload ----------------------------------------------------------
    Write-Host "[2/4] Uploading..."
    & scp -P $Port $tgz "${target}:/tmp/tradesync-deploy.tgz"
    if ($LASTEXITCODE -ne 0) { throw "scp failed with exit code $LASTEXITCODE" }

    # --- 3. Unpack and deploy ----------------------------------------------
    # Into a scratch directory that is emptied first, so a module deleted from
    # the repo is not still sitting in the staging area to be re-shipped.
    Write-Host "[3/4] Running deploy.sh on the server..."
    $env_prefix = ""
    if ($DashboardKey){ $env_prefix += " TRADESYNC_DASHBOARD_KEY=$DashboardKey" }
    if ($MasterKey)   { $env_prefix += " TRADESYNC_MASTER_KEY=$MasterKey" }
    if ($Domain)      { $env_prefix += " DOMAIN=$Domain" }
    if ($AllowPorts)  { $env_prefix += " TRADESYNC_ALLOW_PORTS=$AllowPorts" }
    if ($SkipDnsCheck){ $env_prefix += " SKIP_DNS_CHECK=1" }

    $remote = @(
        "set -e",
        "rm -rf /root/tradesync-deploy && mkdir -p /root/tradesync-deploy",
        "tar -xzf /tmp/tradesync-deploy.tgz -C /root/tradesync-deploy",
        "rm -f /tmp/tradesync-deploy.tgz",
        "cd /root/tradesync-deploy",
        "$($env_prefix.Trim()) bash tradesync/live/deploy.sh"
    ) -join "; "

    # **DEPLOY.SH WRITES TO STDERR AND THAT IS NOT AN ERROR.** apt says
    # "WARNING: apt does not have a stable CLI interface" twice, pip chatters,
    # and Windows PowerShell 5.1 wraps every stderr line from a native exe in
    # an ErrorRecord -- which under the default ErrorActionPreference ends the
    # whole script at this line, AFTER the tarball has been extracted and
    # deleted. The deploy then had to be finished by hand, twice, before this
    # was spotted: the push reported a failure while the box sat holding a
    # correct, unused staging tree.
    #
    # The exit code is the only thing that says whether it worked, so that is
    # what is read. `$ErrorActionPreference` is set around the call rather than
    # at the top of the file so nothing else loses its error handling.
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try   { & ssh @ssh $remote }
    finally { $ErrorActionPreference = $prevEAP }
    $deployCode = $LASTEXITCODE

    # --- 4. Verify from HERE ------------------------------------------------
    # deploy.sh already curls 127.0.0.1 on the box. This is the different
    # question: can the machine that will actually be talking to it reach it?
    # A service that is up but firewalled off answers the first check and not
    # this one, and the terminals only care about this one.
    Write-Host "[4/4] Checking reachability from this machine..."
    $base = if ($Domain) { "https://$Domain" } else { "http://${VpsHost}:8080" }
    try {
        $r = Invoke-RestMethod -Uri "$base/health" -TimeoutSec 15
        Write-Host "      $base/health -> $($r | ConvertTo-Json -Compress)" -ForegroundColor Green
    } catch {
        Write-Host "      $base/health unreachable: $($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host "      If the box says it is healthy, this is the firewall --" -ForegroundColor Yellow
        Write-Host "      check the Hostinger panel firewall as well as ufw." -ForegroundColor Yellow
    }

    if ($deployCode -ne 0) {
        throw "deploy.sh exited $deployCode -- see the output above, and journalctl -u tradesync -n 50 on the box."
    }
    Write-Host "=== Done. Control centre: $base ===" -ForegroundColor Cyan
}
finally {
    if ($tgz -and (Test-Path $tgz)) { Remove-Item $tgz -Force }
    Pop-Location
}
