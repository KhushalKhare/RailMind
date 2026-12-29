<#
.SYNOPSIS
  Start, verify or stop RailMind's local monitoring (metrics exporter, Prometheus, Grafana).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 up       # build + start + wait healthy
  powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 verify   # end-to-end checks, exit 1 on failure
  powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 down     # stop; volumes and metrics are kept

  Only the monitoring services are touched; the postgres service and its volume are never stopped or
  removed. "down" stops containers but keeps the prometheus-data and grafana-data volumes and the metrics
  store (data/metrics/store). The Grafana admin password is generated once into
  monitoring/secrets/grafana_admin_password.txt (git-ignored) and never printed.
#>
param([ValidateSet("up", "verify", "down")][string]$Action = "verify")
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Services = @("metrics-exporter", "prometheus", "grafana")
$Secret = Join-Path $Root "monitoring\secrets\grafana_admin_password.txt"
$Store = Join-Path $Root "data\metrics\store"

function Invoke-Compose([string[]]$ComposeArgs) {
    & docker compose --project-directory $Root --profile monitoring @ComposeArgs
    if ($LASTEXITCODE -ne 0) { throw "docker compose $($ComposeArgs -join ' ') failed ($LASTEXITCODE)" }
}

function New-SecretFile {
    if (Test-Path $Secret) { return }
    New-Item -ItemType Directory -Force -Path (Split-Path $Secret) | Out-Null
    $bytes = New-Object byte[] 24
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $pw = [Convert]::ToBase64String($bytes).Replace("+", "-").Replace("/", "_").TrimEnd("=")
    [IO.File]::WriteAllText($Secret, $pw)                 # no trailing newline
    Write-Host "generated Grafana admin password -> $Secret (not printed)"
}

function Wait-Healthy([int]$Seconds = 180) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $states = foreach ($s in $Services) {
            $id = (& docker compose --project-directory $Root --profile monitoring ps -q $s)
            if ($id) { (& docker inspect --format "{{.State.Health.Status}}" $id) } else { "missing" }
        }
        if (@($states | Where-Object { $_ -ne "healthy" }).Count -eq 0) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

$Results = New-Object System.Collections.ArrayList
function Test-Step([string]$Name, [scriptblock]$Check) {
    try { $detail = & $Check; $ok = $true } catch { $detail = $_.Exception.Message; $ok = $false }
    [void]$Results.Add([pscustomobject]@{ check = $Name; status = $(if ($ok) { "PASS" } else { "FAIL" }); detail = "$detail" })
}

switch ($Action) {
    "up" {
        New-SecretFile
        New-Item -ItemType Directory -Force -Path $Store | Out-Null
        Invoke-Compose (@("up", "-d", "--build") + $Services)
        if (-not (Wait-Healthy)) { Invoke-Compose @("ps"); throw "monitoring services did not become healthy" }
        Write-Host "healthy: Grafana http://127.0.0.1:3000  Prometheus http://127.0.0.1:9090  exporter http://127.0.0.1:9464/metrics"
    }
    "down" {
        Invoke-Compose (@("stop") + $Services)
        Write-Host "stopped (volumes and data/metrics/store kept)"
    }
    "verify" {
        $user = if ($env:GRAFANA_ADMIN_USER) { $env:GRAFANA_ADMIN_USER } else { "admin" }
        $pw = if (Test-Path $Secret) { [IO.File]::ReadAllText($Secret) } else { "" }
        $auth = @{ Authorization = "Basic " + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("${user}:$pw")) }
        Test-Step "containers healthy" { if (Wait-Healthy 30) { "3/3 healthy" } else { throw "not all healthy" } }
        Test-Step "promtool check config" {
            $out = & docker compose --project-directory $Root --profile monitoring exec -T prometheus promtool check config /etc/prometheus/prometheus.yml 2>&1
            if ($LASTEXITCODE -ne 0) { throw ($out -join " ") }; "SUCCESS"
        }
        Test-Step "ports bound to localhost only" {
            $ports = foreach ($s in $Services) { & docker compose --project-directory $Root --profile monitoring port $s $(switch ($s) { "metrics-exporter" { 9464 } "prometheus" { 9090 } "grafana" { 3000 } }) }
            if (@($ports | Where-Object { $_ -notmatch "^127\.0\.0\.1:" }).Count) { throw "non-local binding: $ports" }; ($ports -join ", ")
        }
        Test-Step "exporter serves the store" {
            $m = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:9464/metrics").Content
            if ($m -notmatch "railmind_metrics_store_read_ok 1") { throw "store read not ok" }
            ($m -split "`n" | Where-Object { $_ -match "^railmind_metrics_store_files " })
        }
        Test-Step "Prometheus target railmind up" {
            $r = Invoke-RestMethod "http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22railmind%22%7D"
            if ($r.data.result.Count -ne 1 -or $r.data.result[0].value[1] -ne "1") { throw "up != 1" }; "up=1"
        }
        Test-Step "Grafana healthy and datasource provisioned" {
            $h = Invoke-RestMethod "http://127.0.0.1:3000/api/health"
            $ds = Invoke-RestMethod -Headers $auth "http://127.0.0.1:3000/api/datasources/uid/railmind-prometheus"
            $q = Invoke-RestMethod -Headers $auth "http://127.0.0.1:3000/api/datasources/uid/railmind-prometheus/health"
            if ($q.status -ne "OK") { throw "datasource health: $($q.message)" }
            "grafana $($h.version), database $($h.database), datasource $($ds.name) $($q.status)"
        }
        Test-Step "dashboard provisioned" {
            $d = Invoke-RestMethod -Headers $auth "http://127.0.0.1:3000/api/dashboards/uid/railmind-agent"
            "$($d.dashboard.title): $(@($d.dashboard.panels).Count) panels, folder $($d.meta.folderTitle)"
        }
        Test-Step "every dashboard query is valid PromQL" {
            $dash = Get-Content -Raw -Encoding UTF8 (Join-Path $Root "monitoring\grafana\dashboards\railmind_agent.json") | ConvertFrom-Json
            $n = 0; $bad = @()
            foreach ($p in $dash.panels) { foreach ($t in @($p.targets)) { if ($t.expr) {
                $n++
                try { $r = Invoke-RestMethod ("http://127.0.0.1:9090/api/v1/query?query=" + [uri]::EscapeDataString($t.expr))
                      if ($r.status -ne "success") { $bad += $p.title } } catch { $bad += $p.title }
            } } }
            if ($bad.Count) { throw "invalid: $($bad -join '; ')" }; "$n queries accepted by Prometheus"
        }
        $Results | Format-Table -AutoSize -Wrap | Out-String -Width 200 | Write-Host
        if (@($Results | Where-Object status -ne "PASS").Count) { Write-Host "MONITORING VERIFY: FAILED" -ForegroundColor Red; exit 1 }
        Write-Host "MONITORING VERIFY: PASSED" -ForegroundColor Green
    }
}
