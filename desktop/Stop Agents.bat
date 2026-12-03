@echo off
rem ===================================================================
rem  Stop Funding Factory agents on THIS PC, including ones left running
rem  by a window that has gone. Double-click. Nothing to type or paste.
rem  It stops processes only: settings, records and open trades stay.
rem ===================================================================
title Stop Funding Factory agents
powershell -NoProfile -ExecutionPolicy Bypass -Command "$f=@(Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%%'\" | Where-Object { $_.CommandLine -match '-m prop_hedge .*--config' }); $ids=$f.ProcessId; $f=@($f | Where-Object { $ids -notcontains $_.ParentProcessId }); if(-not $f.Count){ Write-Host ''; Write-Host '  No agent is running on this PC.'; exit }; Write-Host ''; Write-Host '  Running on this PC:'; $i=0; foreach($p in $f){ $i++; $null=$p.CommandLine -match '([^\/ ]+\.yaml)'; Write-Host ('    ' + $i + '.  ' + $Matches[1] + '   (process ' + $p.ProcessId + ')') }; Write-Host ''; Write-Host '  While an agent is stopped, its account is NOT hedged.'; $a=Read-Host '  Type a number to stop one, A for all, or Enter to cancel'; if($a -match '^[aA]$'){ $go=$f } elseif($a -match '^\d+$' -and [int]$a -ge 1 -and [int]$a -le $f.Count){ $go=@($f[[int]$a-1]) } else { Write-Host '  Nothing stopped.'; exit }; foreach($p in $go){ try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop; Write-Host ('  stopped ' + $p.ProcessId) } catch { Write-Host ('  COULD NOT stop ' + $p.ProcessId + ' - right-click this file, Run as administrator') } }"
echo.
pause
