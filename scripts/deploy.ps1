<#
.SYNOPSIS
  Continuous deployment of RailMind to this Windows PC (pull-based; GitHub never connects to the PC).

.DESCRIPTION
  On every green build of main, GitHub Actions promotes the API + frontend images of that commit to the
  "stable" tags on ghcr.io (.github/workflows/ci.yml, job "promote", environment "production").
  "check" runs one deployment cycle:
    1. pull ghcr.io/<owner>/railmind-api:stable and railmind-frontend:stable; stop if they are already running
    2. back up the database (pg_dump -Fc into data/backups/, verified with pg_restore --list; last 5 kept)
    3. apply pending migrations with the NEW API image (railmind.db.migrate: checksum-guarded, additive)
    4. recreate only the api and frontend containers with the new images (postgres is never restarted)
    5. run scripts/stack.ps1 verify; on failure roll back to the previous images and verify again
  The cycle is skipped while Docker is not running or the stack was stopped on purpose (stack.ps1 down).
  Database migrations are not rolled back automatically (they are additive); the pre-deploy backup is kept.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 install    # scheduled task: every 5 min + at logon
  powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 check      # one cycle now
  powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 status     # what is deployed, last log lines
  powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 uninstall  # remove the scheduled task
#>
param([ValidateSet("check", "status", "install", "uninstall")][string]$Action = "status",
      [string]$Owner = "khushalkhare")
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$TaskName = "RailMind auto-deploy"
$StateFile = Join-Path $Root "data\deploy\state.json"
$LogFile = Join-Path $Root "logs\deploy\deploy.log"
$BackupDir = Join-Path $Root "data\backups"
$Images = @{ api = "ghcr.io/$Owner/railmind-api:stable"; frontend = "ghcr.io/$Owner/railmind-frontend:stable" }
$Containers = @{ api = "railmind-api-1"; frontend = "railmind-frontend-1" }
New-Item -ItemType Directory -Force -Path (Split-Path $StateFile), (Split-Path $LogFile), $BackupDir | Out-Null

function Write-Log([string]$Msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Msg
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    Write-Host $line
}
function Invoke-Native([string]$Exe, [string[]]$ArgList) {
    $ErrorActionPreference = "Continue"   # PS 5.1 turns native stderr into terminating errors under Stop
    $out = & $Exe @ArgList 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($ArgList[0]) failed ($LASTEXITCODE): $(($out | Select-Object -Last 3) -join ' ')" }
    return $out
}
function Read-DotEnv {
    $vals = @{}
    foreach ($l in Get-Content (Join-Path $Root ".env") -Encoding UTF8) {
        if ($l -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') { $vals[$Matches[1]] = $Matches[2].Trim().Trim('"') }
    }
    return $vals
}
function Get-Running([string]$Name) {
    $ErrorActionPreference = "Continue"
    $s = & docker inspect -f "{{.State.Running}}|{{.Config.Image}}" $Name 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $s) { return $null }
    $p = "$s".Split("|"); return [pscustomobject]@{ running = ($p[0] -eq "true"); image = $p[1] }
}
function Set-AppImages([string]$Api, [string]$Frontend) {
    $env:RAILMIND_API_IMAGE = $Api; $env:RAILMIND_FRONTEND_IMAGE = $Frontend
    Invoke-Native docker @("compose", "--project-directory", $Root, "--profile", "monitoring", "--profile", "app",
                           "up", "-d", "--no-build", "--no-deps", "api", "frontend") | Out-Null
}
function Wait-AppHealthy([int]$Seconds = 180) {
    $ErrorActionPreference = "Continue"
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $h = foreach ($c in $Containers.Values) { & docker inspect -f "{{.State.Health.Status}}" $c 2>$null }
        if (@($h | Where-Object { $_ -ne "healthy" }).Count -eq 0) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}
function Test-Docker { $ErrorActionPreference = "Continue"; & docker info *> $null; return ($LASTEXITCODE -eq 0) }
function Test-Stack {
    $ErrorActionPreference = "Continue"
    if (-not (Wait-AppHealthy)) { return $false }
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root "scripts\stack.ps1") verify *> $null
    return ($LASTEXITCODE -eq 0)
}
function Backup-Database {
    $file = Join-Path $BackupDir ("railmind_pre_deploy_{0}.dump" -f (Get-Date -Format "yyyyMMdd-HHmmss"))
    $tmp = "/tmp/railmind_pre_deploy.dump"
    Invoke-Native docker @("exec", "railmind-postgres-1", "sh", "-c", "pg_dump -U `"`$POSTGRES_USER`" -d `"`$POSTGRES_DB`" -Fc -f $tmp") | Out-Null
    $list = Invoke-Native docker @("exec", "railmind-postgres-1", "pg_restore", "--list", $tmp)
    if (-not (@($list) -match "TABLE DATA")) { throw "backup failed verification (no table data)" }
    Invoke-Native docker @("cp", "railmind-postgres-1:$tmp", $file) | Out-Null
    Invoke-Native docker @("exec", "railmind-postgres-1", "rm", "-f", $tmp) | Out-Null
    if ((Get-Item $file).Length -lt 1024) { throw "backup file is too small: $file" }
    # keep the 5 newest pre-deploy backups (only files this script created)
    Get-ChildItem $BackupDir -Filter "railmind_pre_deploy_*.dump" | Sort-Object Name -Descending |
        Select-Object -Skip 5 | Remove-Item -Force
    return $file
}

switch ($Action) {
    "install" {
        $ps = (Get-Command powershell.exe).Source
        $act = New-ScheduledTaskAction -Execute $ps -WorkingDirectory $Root `
               -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Root\scripts\deploy.ps1`" check"
        $every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
        $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $who = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
        $set = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
               -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger @($every, $logon) -Principal $who -Settings $set -Force | Out-Null
        Write-Host "installed scheduled task '$TaskName' (every 5 minutes and at logon, as $env:USERNAME, no stored password)"
    }
    "uninstall" {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "removed scheduled task '$TaskName' (deployed containers keep running)"
    }
    "status" {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        $i = if ($t) { Get-ScheduledTaskInfo -TaskName $TaskName } else { $null }
        Write-Host ("task:     {0}" -f $(if ($t) { "$($t.State), last run $($i.LastRunTime), next $($i.NextRunTime)" } else { "not installed" }))
        if (Test-Path $StateFile) { Get-Content $StateFile -Raw | ConvertFrom-Json | Format-List | Out-String | Write-Host }
        else { Write-Host "deployed: nothing yet (local build in use)" }
        foreach ($k in $Containers.Keys) { $r = Get-Running $Containers[$k]; Write-Host ("{0,-9} {1}" -f "${k}:", $(if ($r) { "$($r.image) running=$($r.running)" } else { "absent" })) }
        if (Test-Path $LogFile) { Write-Host "--- last log lines"; Get-Content $LogFile -Tail 8 | Write-Host }
    }
    "check" {
        $lock = $null
        try { $lock = [IO.File]::Open((Join-Path (Split-Path $StateFile) "deploy.lock"), "OpenOrCreate", "ReadWrite", "None") }
        catch { Write-Host "another deploy is running"; exit 0 }
        try {
            if (-not (Test-Docker)) { Write-Host "docker is not running; skipped"; exit 0 }
            $cur = @{ api = Get-Running $Containers.api; frontend = Get-Running $Containers.frontend }
            if (-not $cur.api -or -not $cur.api.running -or -not $cur.frontend -or -not $cur.frontend.running) {
                Write-Host "stack is stopped (stack.ps1 down or never started); skipped"; exit 0
            }
            foreach ($k in $Images.Keys) { Invoke-Native docker @("pull", "-q", $Images[$k]) | Out-Null }
            $new = @{}
            foreach ($k in $Images.Keys) { $new[$k] = "$(Invoke-Native docker @('image', 'inspect', '-f', '{{index .RepoDigests 0}}', $Images[$k]))".Trim() }
            if ($new.api -eq $cur.api.image -and $new.frontend -eq $cur.frontend.image) { Write-Host "up to date"; exit 0 }
            $labels = (Invoke-Native docker @("image", "inspect", "-f", "{{json .Config.Labels}}", $Images.api)) -join "" | ConvertFrom-Json
            $rev = "$($labels.'org.opencontainers.image.revision')"
            $short = if ($rev.Length -ge 7) { $rev.Substring(0, 7) } else { "unknown" }
            Write-Log "deploying $short (api $($new.api.Split('@')[1].Substring(0, 19)).., frontend $($new.frontend.Split('@')[1].Substring(0, 19))..)"

            $keyFile = Join-Path $Root "secrets\railmind_api_key.txt"
            if (-not (Test-Path $keyFile)) { throw "secrets\railmind_api_key.txt missing: run stack.ps1 up once" }
            $env:RAILMIND_API_KEY = [IO.File]::ReadAllText($keyFile).Trim()

            $backup = Backup-Database
            Write-Log "backup verified: $(Split-Path $backup -Leaf)"
            $e = Read-DotEnv
            $env:DATABASE_URL = "postgresql://$($e.POSTGRES_USER):$($e.POSTGRES_PASSWORD)@postgres:5432/$($e.POSTGRES_DB)"
            try {     # passed by name (-e DATABASE_URL), so the password never appears on a command line
                $m = Invoke-Native docker @("run", "--rm", "--network", "railmind_default", "-e", "DATABASE_URL", $new.api,
                                            "python", "-m", "railmind.db.migrate")
            } finally { Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue }
            Write-Log "migrations: $(($m | Select-Object -Last 1))"

            Set-AppImages $new.api $new.frontend
            if (Test-Stack) {
                [ordered]@{ revision = $rev; api = $new.api; frontend = $new.frontend; deployed_at = (Get-Date).ToString("s")
                            backup = (Split-Path $backup -Leaf); previous_api = $cur.api.image; previous_frontend = $cur.frontend.image } |
                    ConvertTo-Json | Set-Content -Path $StateFile -Encoding UTF8
                Write-Log "DEPLOYED ${short}: stack verify passed"
                exit 0
            }
            Write-Log "verify FAILED for $short; rolling back to the previous images"
            Set-AppImages $cur.api.image $cur.frontend.image
            if (Test-Stack) { Write-Log "ROLLED BACK: previous release verified ($($cur.api.image))" }
            else { Write-Log "ROLLBACK VERIFY FAILED: check 'stack.ps1 verify' by hand; backup $(Split-Path $backup -Leaf)" }
            exit 1
        } catch {
            Write-Log "ERROR: $($_.Exception.Message)"
            exit 1
        } finally {
            if ($lock) { $lock.Close() }
        }
    }
}
