<#
.SYNOPSIS
  Start, verify, demonstrate or stop the full local RailMind MVP stack.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 up      # secrets, backup+migrate, build, start, wait healthy
  powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 verify  # service checks, exit 1 on failure
  powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 demo    # end-to-end mocked demonstration, exit 1 on failure
  powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 down    # stop app + monitoring; volumes and data kept
  powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 up -Local  # build api/frontend from this checkout even
                                                                         # when scripts\deploy.ps1 has deployed a release

  The postgres service is never stopped, recreated or reset. The API key is generated once into
  secrets/railmind_api_key.txt (git-ignored) and never printed. The API runs with RAILMIND_LLM_MODE=mock:
  no paid LLM calls. Disruptions are SIMULATED; a decision is recorded only, no railway operation is executed.
#>
param([ValidateSet("up", "verify", "demo", "down")][string]$Action = "verify", [switch]$Local)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$KeyFile = Join-Path $Root "secrets\railmind_api_key.txt"
$Services = @("metrics-exporter", "prometheus", "grafana", "jaeger", "api", "frontend")
$Api = "http://127.0.0.1:8000"; $Web = "http://127.0.0.1:8080"
$Prom = "http://127.0.0.1:9090"; $Jaeger = "http://127.0.0.1:16686"

function New-Key([string]$Path) {
    if (Test-Path $Path) { return }
    New-Item -ItemType Directory -Force -Path (Split-Path $Path) | Out-Null
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    [IO.File]::WriteAllText($Path, [Convert]::ToBase64String($bytes).Replace("+", "-").Replace("/", "_").TrimEnd("="))
    Write-Host "generated API key -> $Path (not printed)"
}
if (Test-Path $KeyFile) { $env:RAILMIND_API_KEY = [IO.File]::ReadAllText($KeyFile).Trim() }

function Invoke-Compose([string[]]$ComposeArgs) {
    & docker compose --project-directory $Root --profile monitoring --profile app @ComposeArgs
    if ($LASTEXITCODE -ne 0) { throw "docker compose $($ComposeArgs -join ' ') failed ($LASTEXITCODE)" }
}

function Get-Health([string]$Service) {
    $id = (& docker compose --project-directory $Root --profile monitoring --profile app ps -q $Service)
    if ($id) { (& docker inspect --format "{{.State.Health.Status}}" $id) } else { "missing" }
}

function Wait-Healthy([int]$Seconds = 300) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (@($Services | Where-Object { (Get-Health $_) -ne "healthy" }).Count -eq 0) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

# HTTP helper that returns status + parsed body for every status code (PS 5.1 throws on 4xx/5xx).
function Invoke-Http([string]$Method, [string]$Url, $Body = $null, [switch]$NoKey) {
    $req = [Net.HttpWebRequest]::Create($Url); $req.Method = $Method; $req.Timeout = 30000
    if (-not $NoKey -and $Url.StartsWith($Api)) { $req.Headers.Add("X-API-Key", $env:RAILMIND_API_KEY) }
    if ($null -ne $Body) {
        $bytes = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 10 -Compress))
        $req.ContentType = "application/json"; $s = $req.GetRequestStream(); $s.Write($bytes, 0, $bytes.Length); $s.Close()
    }
    try { $resp = $req.GetResponse() } catch [Net.WebException] { $resp = $_.Exception.Response; if (-not $resp) { throw } }
    $text = (New-Object IO.StreamReader($resp.GetResponseStream())).ReadToEnd()
    $code = [int]$resp.StatusCode; $ctype = "$($resp.ContentType)"; $resp.Close()
    $json = $null; if ($ctype -match "json" -and $text) { $json = $text | ConvertFrom-Json }
    [pscustomobject]@{ code = $code; json = $json; text = $text; ctype = $ctype }
}

$Results = New-Object System.Collections.ArrayList
function Test-Step([string]$Name, [scriptblock]$Check) {
    try { $detail = & $Check; $ok = $true } catch { $detail = $_.Exception.Message; $ok = $false }
    [void]$Results.Add([pscustomobject]@{ check = $Name; status = $(if ($ok) { "PASS" } else { "FAIL" }); detail = "$detail" })
    return $ok
}
function Show-Results([string]$Title) {
    $Results | Format-Table -AutoSize -Wrap | Out-String -Width 220 | Write-Host
    if (@($Results | Where-Object status -ne "PASS").Count) { Write-Host "${Title}: FAILED" -ForegroundColor Red; exit 1 }
    Write-Host "${Title}: PASSED" -ForegroundColor Green
}
function Assert($cond, [string]$msg) { if (-not $cond) { throw $msg } }

function Get-PromValue([string]$Query) {
    $r = Invoke-RestMethod ("$Prom/api/v1/query?query=" + [uri]::EscapeDataString($Query))
    if ($r.data.result.Count -eq 0) { return 0.0 }; return [double]$r.data.result[0].value[1]
}

switch ($Action) {
    "up" {
        New-Key $KeyFile; $env:RAILMIND_API_KEY = [IO.File]::ReadAllText($KeyFile).Trim()
        foreach ($d in @("data\metrics\store\api", "logs\api")) { New-Item -ItemType Directory -Force -Path (Join-Path $Root $d) | Out-Null }
        $gpw = Join-Path $Root "monitoring\secrets\grafana_admin_password.txt"
        if (-not (Test-Path $gpw)) {   # same generator as scripts/monitoring.ps1
            New-Item -ItemType Directory -Force -Path (Split-Path $gpw) | Out-Null
            $b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
            [IO.File]::WriteAllText($gpw, [Convert]::ToBase64String($b).Replace("+", "-").Replace("/", "_").TrimEnd("="))
        }
        Invoke-Compose @("up", "-d", "postgres")                      # no-op if already running
        $env:PYTHONPATH = Join-Path $Root "src"
        & $Py (Join-Path $Root "scripts\api\db_prepare.py"); if ($LASTEXITCODE -ne 0) { throw "migration step failed" }
        $deployed = Join-Path $Root "data\deploy\state.json"   # written by scripts\deploy.ps1
        if ((Test-Path $deployed) -and -not $Local) {
            # keep the deployed ghcr.io release instead of rebuilding (and so reverting) api/frontend
            $st = Get-Content $deployed -Raw | ConvertFrom-Json
            $env:RAILMIND_API_IMAGE = $st.api; $env:RAILMIND_FRONTEND_IMAGE = $st.frontend
            Write-Host "using deployed release $($st.revision) (pass -Local to build this checkout)"
            Invoke-Compose (@("up", "-d", "--build") + @($Services | Where-Object { $_ -notin @("api", "frontend") }))
            Invoke-Compose @("up", "-d", "--no-build", "api", "frontend")
        } else {
            Invoke-Compose (@("up", "-d", "--build") + $Services)
        }
        if (-not (Wait-Healthy)) { Invoke-Compose @("ps"); throw "services did not become healthy" }
        Write-Host "healthy:"
        Write-Host "  Frontend   $Web"
        Write-Host "  API        $Api/docs (X-API-Key from secrets\railmind_api_key.txt)"
        Write-Host "  Grafana    http://127.0.0.1:3000   Prometheus $Prom   Jaeger $Jaeger"
    }
    "down" {
        Invoke-Compose (@("stop") + $Services + @("jaeger-init"))
        Write-Host "stopped app + monitoring (postgres, volumes and data/ kept)"
    }
    "verify" {
        Assert $env:RAILMIND_API_KEY "no API key: run 'stack.ps1 up' first"
        [void](Test-Step "containers healthy" { if (Wait-Healthy 60) { "$($Services.Count)/$($Services.Count) healthy (+ postgres $(Get-Health postgres))" } else { throw (($Services | ForEach-Object { "$_=$(Get-Health $_)" }) -join " ") } })
        [void](Test-Step "ports bound to localhost only" {
            $ports = @(("api", 8000), ("frontend", 8080), ("jaeger", 16686), ("jaeger", 4318)) | ForEach-Object { & docker compose --project-directory $Root --profile monitoring --profile app port $_[0] $_[1] }
            if (@($ports | Where-Object { $_ -notmatch "^127\.0\.0\.1:" }).Count) { throw "non-local: $ports" }; ($ports -join ", ")
        })
        [void](Test-Step "API /health and /ready" {
            $h = Invoke-Http GET "$Api/health" -NoKey; $r = Invoke-Http GET "$Api/ready" -NoKey
            Assert ($h.code -eq 200 -and $r.code -eq 200) "health $($h.code) ready $($r.code): $($r.text)"
            "ready, llm_mode=$($r.json.llm_mode)"
        })
        [void](Test-Step "API rejects requests without key" {
            $r = Invoke-Http GET "$Api/api/v1/disruptions" -NoKey
            Assert ($r.code -eq 401 -and $r.json.error.code -eq "UNAUTHORIZED") "got $($r.code)"; "401 UNAUTHORIZED"
        })
        [void](Test-Step "frontend serves SPA" {
            $r = Invoke-Http GET "$Web/"; Assert ($r.code -eq 200 -and $r.text -match '<div id="root"') "got $($r.code)"
            $js = [regex]::Match($r.text, 'src="(/assets/[^"]+\.js)"').Groups[1].Value
            $b = Invoke-Http GET "$Web$js"
            Assert ($b.code -eq 200) "bundle $js -> $($b.code)"
            Assert (-not $b.text.Contains($env:RAILMIND_API_KEY)) "API key found in JS bundle"
            "index + $js ($([math]::Round($b.text.Length/1kb)) KiB), no key in bundle"
        })
        [void](Test-Step "map worker served as JavaScript" {
            # without this file maplibre draws markers but no route lines (see frontend RouteMap.tsx)
            $r = Invoke-Http GET "$Web/"; $js = [regex]::Match($r.text, 'src="(/assets/[^"]+\.js)"').Groups[1].Value
            $b = Invoke-Http GET "$Web$js"
            $w = [regex]::Match($b.text, '/assets/maplibre-gl-worker-[A-Za-z0-9_-]+\.mjs').Value
            Assert $w "no worker URL in bundle"
            $wr = Invoke-Http GET "$Web$w"
            Assert ($wr.code -eq 200 -and $wr.ctype -match "^text/javascript") "$w -> $($wr.code) $($wr.ctype)"
            "$w 200 $($wr.ctype)"
        })
        [void](Test-Step "frontend proxy injects key server-side" {
            $r = Invoke-Http GET "$Web/api/v1/disruptions?limit=1"; Assert ($r.code -eq 200) "got $($r.code)"; "200 via nginx (browser sends no key)"
        })
        [void](Test-Step "Jaeger UI and service" {
            $s = Invoke-RestMethod "$Jaeger/api/services"; "services: $(@($s.data) -join ', ')"
        })
        [void](Test-Step "monitoring.ps1 verify" {
            $out = & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root "scripts\monitoring.ps1") verify 2>&1
            if ($LASTEXITCODE -ne 0) { throw (($out | Select-String "FAIL") -join "; ") }; "MONITORING VERIFY: PASSED"
        })
        Show-Results "STACK VERIFY"
    }
    "demo" {
        Assert $env:RAILMIND_API_KEY "no API key: run 'stack.ps1 up' first"
        $eventId = "demo-" + (Get-Date -Format "yyyyMMdd-HHmmss")
        $ev = [ordered]@{ event_id = $eventId; source = "simulator"; service_date = "2027-01-07"; origin = "Peine"
                          destination = "Wolfsburg"; departure_time = "07:23"; line = "RE60"; kind = "delay"; delay_min = 30 }
        $script:runId = $null; $script:run = $null; $script:res = $null
        $promBefore = Get-PromValue "sum(railmind_agent_run_seconds_count)"
        Write-Host "SIMULATED disruption $eventId : RE60 Peine 07:23 -> Wolfsburg, +30 min (service date 2027-01-07)"

        $ok = Test-Step "1 POST simulated event -> 202" {
            $r = Invoke-Http POST "$Api/api/v1/disruptions" $ev; Assert ($r.code -eq 202) "got $($r.code): $($r.text)"
            $script:runId = $r.json.run_id; "run_id $($script:runId), data_class=$($r.json.data_class)"
        }
        if ($ok) {
            [void](Test-Step "2 identical replay -> 200, same run" {
                $r = Invoke-Http POST "$Api/api/v1/disruptions" $ev
                Assert ($r.code -eq 200 -and $r.json.run_id -eq $script:runId) "got $($r.code) run $($r.json.run_id)"; "200, no second run"
            })
            $ok = Test-Step "3 agent runs automatically -> RECOMMENDED" {
                $deadline = (Get-Date).AddSeconds(180)
                do { Start-Sleep -Milliseconds 700; $script:run = (Invoke-Http GET "$Api/api/v1/runs/$($script:runId)").json }
                while ($script:run.status -notin @("completed", "failed") -and (Get-Date) -lt $deadline)
                Assert ($script:run.final_status -eq "RECOMMENDED") "status=$($script:run.status) final=$($script:run.final_status) error=$($script:run.error)"
                "completed in $([math]::Round($script:run.metrics.latency_ms)) ms, $($script:run.metrics.llm_calls) mock LLM calls, llm_mode=$($script:run.llm_mode)"
            }
        }
        if ($ok) {
            [void](Test-Step "4 independent verification PASS, strategies A/B/C, map routes" {
                $script:res = (Invoke-Http GET "$Api/api/v1/runs/$($script:runId)/result").json
                $v = $script:res.verification; $rec = $script:res.recommendation
                Assert ($v.verdict -eq "PASS" -and $rec.verification.verdict -eq "PASS") "verdict $($v.verdict)"
                $strats = @($script:res.strategies | ForEach-Object { $_.strategy }) -join ","
                Assert ($strats -match "A" -and $strats -match "B" -and $strats -match "C") "strategies $strats"
                $stops = @($script:res.routes.recommended.stops)
                Assert ($stops.Count -ge 2 -and $stops[0].lat -and $stops[-1].lon) "no route coordinates"
                "PASS $($rec.verification.checks_passed)/$($rec.verification.checks_total) checks; recommended $($rec.strategy); strategies $strats; route $($stops[0].name) -> $($stops[-1].name) ($($stops.Count) stops); simulated pax-h saved vs A = $($rec.passenger_hours_saved_vs_A)"
            })
            [void](Test-Step "5 result visible through frontend proxy" {
                $r = Invoke-Http GET "$Web/api/v1/runs/$($script:runId)/result"
                Assert ($r.code -eq 200 -and $r.json.recommendation.strategy -eq $script:res.recommendation.strategy) "got $($r.code)"
                "200 via :8080, same recommendation"
            })
            [void](Test-Step "6 operator approves -> 201 audit record" {
                $r = Invoke-Http POST "$Api/api/v1/runs/$($script:runId)/approve" @{ operator = "demo-dispatcher"; comment = "stack.ps1 demo" }
                Assert ($r.code -eq 201 -and $r.json.decision -eq "approved") "got $($r.code): $($r.text)"
                "decision $($r.json.id) by $($r.json.operator) sha256 $($r.json.recommendation_sha256.Substring(0,12)).. note: $($r.json.note)"
            })
            [void](Test-Step "7 second decision -> 409" {
                $r = Invoke-Http POST "$Api/api/v1/runs/$($script:runId)/approve" @{ operator = "demo-dispatcher-2" }
                Assert ($r.code -eq 409 -and $r.json.error.code -eq "INVALID_STATE_TRANSITION") "got $($r.code)"; "409 INVALID_STATE_TRANSITION"
            })
            [void](Test-Step "8 Prometheus metrics increased" {
                $deadline = (Get-Date).AddSeconds(60)
                do { Start-Sleep -Seconds 5; $after = Get-PromValue "sum(railmind_agent_run_seconds_count)" }
                while ($after -le $promBefore -and (Get-Date) -lt $deadline)
                Assert ($after -gt $promBefore) "railmind_agent_run_seconds_count $promBefore -> $after"
                "railmind_agent_run_seconds_count $promBefore -> $after"
            })
            [void](Test-Step "9 Jaeger trace with API + agent spans" {
                $tid = (Invoke-Http GET "$Api/api/v1/runs/$($script:runId)").json.trace_id
                Assert $tid "run has no trace_id"
                $deadline = (Get-Date).AddSeconds(60)
                do { Start-Sleep -Seconds 3; try { $t = Invoke-RestMethod "$Jaeger/api/traces/$tid" } catch { $t = $null } }
                while ((-not $t -or -not $t.data) -and (Get-Date) -lt $deadline)
                $names = @($t.data[0].spans | ForEach-Object { $_.operationName })
                Assert ($names -contains "railmind.api.run" -and $names -contains "railmind.run") "spans: $($names | Select-Object -Unique)"
                "trace $tid : $($names.Count) spans ($((($names | Select-Object -Unique) | Select-Object -First 6) -join ', ') ..)"
            })
        }
        Write-Host "Data classes: timetable = real GTFS (active dataset); disruption = SIMULATED; passenger figures = SYNTHETIC assumptions; KPIs = simulated. No railway operation was executed."
        Show-Results "MVP DEMO"
    }
}
