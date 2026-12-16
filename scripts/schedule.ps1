# Register JobFinder's scheduled tasks (Windows Task Scheduler).
#
#   powershell -ExecutionPolicy Bypass -File scripts\schedule.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\schedule.ps1 -Remove
#
# Cadence rationale:
#   scan every 6h   - ATS endpoints are cheap; catches same-day requisitions.
#                     A scan writes the brief itself, so there is no separate
#                     render step to forget.
#   daily 06:30     - the same scan plus the JobSpy sweep, which is rate-limited
#                     and belongs once a day rather than every 6h
#   daily 07:00     - the browser tier, which renders 21 JS-heavy portals with
#                     Playwright and so takes minutes rather than seconds
#   weekly Sunday   - verify_sources, which catches an ATS migration before it
#                     costs a week of silence from an employer

param([switch]$Remove)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = (Get-Command python).Source
$Prefix = "JobFinder"

$Tasks = @(
    @{ Name = "$Prefix-Scan";    Args = "-m jobfinder poll";
       Trigger = "sixhourly"; Desc = "Collect, score, tag and write the brief" },
    @{ Name = "$Prefix-Daily";   Args = "-m jobfinder poll --jobspy";
       Trigger = "daily0630"; Desc = "Same, plus the rate-limited JobSpy sweep" },
    @{ Name = "$Prefix-Watches"; Args = "-m jobfinder watches check";
       Trigger = "daily0700"; Desc = "Browser tier: portals with no public API" },
    @{ Name = "$Prefix-Verify";  Args = "scripts\verify_sources.py --against jobs.db";
       Trigger = "weekly";    Desc = "Re-probe every source and report drift" }
)

if ($Remove) {
    foreach ($t in $Tasks) {
        if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
            Write-Host "removed  $($t.Name)"
        }
    }
    exit 0
}

foreach ($t in $Tasks) {
    $action = New-ScheduledTaskAction -Execute $Python -Argument $t.Args -WorkingDirectory $Root

    switch ($t.Trigger) {
        "sixhourly" {
            $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours(7) `
                -RepetitionInterval (New-TimeSpan -Hours 6)
        }
        "daily0630" { $trigger = New-ScheduledTaskTrigger -Daily -At 6:30am }
        "daily0700" { $trigger = New-ScheduledTaskTrigger -Daily -At 7:00am }
        "weekly"    { $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 8:00am }
    }

    # Battery-powered laptops otherwise skip these silently.
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

    if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
    }
    Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $trigger `
        -Settings $settings -Description $t.Desc | Out-Null
    Write-Host "registered  $($t.Name)  ($($t.Desc))"
}

Write-Host ""
Write-Host "Check them with:  Get-ScheduledTask -TaskName 'JobFinder-*'"
Write-Host "Remove them with: scripts\schedule.ps1 -Remove"
