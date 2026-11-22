<#
.SYNOPSIS
    Pull a consistent snapshot of the VPS trade-copier database to this machine.

.DESCRIPTION
    SQLite is a file, not a server, so a SQL client cannot connect to the fleet
    database over the network. This takes a snapshot and copies it down.

    It uses `VACUUM INTO` rather than `scp`ing tradesync.db, and that is the
    whole point of the script. The database runs in WAL mode, so recent writes
    live in tradesync.db-wal -- routinely megabytes of them -- and a plain copy
    of the .db alone is a database missing its most recent trades, which is the
    worst possible failure because it opens cleanly and looks fine.
    `VACUUM INTO` writes one self-contained file with the WAL folded in.

    The snapshot is READ-ONLY in the sense that matters: it is a detached copy.
    Editing it in a SQL client changes nothing on the VPS, and there is no path
    back. To change live state use fleetctl.py or the control API, never this.

.PARAMETER VpsHost
    SSH target. Defaults to the host in ~/.ssh/config.

.PARAMETER Out
    Where to write it. Defaults to snapshots/tradesync_vps.db, which .gitignore
    covers -- this file holds live account numbers and real trade history.

.EXAMPLE
    ./src/tradesync/live/pull_db.ps1
#>
param(
    [string]$VpsHost = '',
    [string]$Out     = ''
)

$ErrorActionPreference = 'Stop'

# THREE, not two: this file is at src/tradesync/live, so stepping up twice
# lands on src/ and the snapshot was being written to src/snapshots/.
$repo = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
if ($Out -eq '') { $Out = Join-Path $repo 'storage/snapshots/tradesync_vps.db' }

# **THE DEFAULT USED TO BE ONE OPERATOR'S IP.** It comes from operator.yaml
# now, and through python rather than a regex over the YAML -- PowerShell has
# no parser and a hand-rolled one that quietly matched the wrong `host:` would
# snapshot the wrong box. -VpsHost still wins, which is what makes this a
# default and not a configuration.
if ($VpsHost -eq '') {
    Push-Location $repo
    try {
        $VpsHost = (& python -c "import sys; sys.path.insert(0, 'src'); from tradesync import operator; print(operator.value('control', 'host', fallback=''))").Trim()
    } finally { Pop-Location }
}
if ($VpsHost -eq '') {
    throw "no control host: set control.host in operator.yaml (copy operator.example.yaml), or pass -VpsHost"
}

$dir = Split-Path -Parent $Out
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }

$remote = '/tmp/tradesync_snapshot.db'

# The remote work goes over stdin as a here-string rather than as an ssh
# argument. `VACUUM INTO 'path'` needs both quote characters, and passing those
# through PowerShell's native-command quoting into ssh into the remote shell
# loses them -- sqlite3 receives `VACUUM` and `INTO` as separate arguments and
# reports a syntax error. A single-quoted here-string is literal on this side
# and `bash -s` reads it verbatim on the other, so there is no escaping layer.
# The `test -f` is not belt-and-braces. sqlite3 CREATES a database file it is
# pointed at and does not have, so a wrong source path does not fail -- it
# snapshots a brand new empty database, passes integrity_check, downloads, and
# opens in the SQL client showing a fleet with no accounts and no trades. Ask
# for the file first and the mistake is an error instead of a wrong answer.
$script = @'
set -e
test -f /opt/tradesync/tradesync.db
rm -f /tmp/tradesync_snapshot.db
sqlite3 /opt/tradesync/tradesync.db "VACUUM INTO '/tmp/tradesync_snapshot.db'"
sqlite3 /tmp/tradesync_snapshot.db 'PRAGMA integrity_check;'
'@

# Shipped as base64, which dodges two separate PowerShell 5.1 problems at once.
#
# `VACUUM INTO 'path'` needs both quote characters, and passing those as an ssh
# ARGUMENT loses them somewhere between PowerShell's native-command quoting and
# the remote shell -- sqlite3 receives `VACUUM` and `INTO` as separate words and
# reports a syntax error.
#
# Piping the script to `bash -s` instead fixes the quoting but breaks something
# quieter: PowerShell puts a UTF-8 BOM on the front of a pipe to a native
# command, with no supported way to suppress it ($OutputEncoding does not reach
# it), so bash fails on line 1 and `set -e` never takes effect. A failed VACUUM
# would then fall through to the download and ship a STALE snapshot with no
# error -- the worst outcome available, because it opens cleanly.
#
# Base64 is alphanumeric plus `+/=`, so it survives both layers untouched.
$payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($script))

Write-Host "Snapshotting /opt/tradesync/tradesync.db on $VpsHost ..."
# integrity_check on the snapshot, not the source: a torn copy is the failure
# this is guarding against, and checking the original would not detect it.
ssh $VpsHost "echo $payload | base64 -d | bash"
if ($LASTEXITCODE -ne 0) { throw "snapshot failed on the server" }

Write-Host "Downloading to $Out ..."
scp "${VpsHost}:$remote" $Out
if ($LASTEXITCODE -ne 0) { throw "download failed" }

ssh $VpsHost "rm -f $remote"

$mb = [math]::Round((Get-Item $Out).Length / 1MB, 1)
Write-Host ""
Write-Host "$Out  ($mb MB)" -ForegroundColor Green
Write-Host "Detached copy -- edits here do not reach the VPS."
