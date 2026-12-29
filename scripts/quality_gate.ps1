<#
.SYNOPSIS
  RailMind regression quality gate (offline). Exit code 0 only if every mandatory check passes.

.DESCRIPTION
  Steps (all mandatory): preflight, unit, agent (mocked LLM), evaluation framework, database integration,
  golden dataset, full-snapshot regression, deterministic evaluation, fault-injection + adversarial,
  architecture comparison, API, QA/contract/security, published OpenAPI, frontend tests and build. Each step has a hard timeout; a timed-out step is killed and reported TIMEOUT.

  No paid LLM calls: GROQ_API_KEY is blanked for every child process, the real-API smoke test
  (tests/smoke, marker "groq") is never collected, and every LLM in these steps is mocked.
  Logs go to logs/quality_gate/<timestamp>/ and are scrubbed of anything shaped like an API key.
  The application database is only read; tests use TEST_DATABASE_URL.

  CI (GitHub Actions, windows runner): set DATABASE_URL / TEST_DATABASE_URL to a reachable PostgreSQL
  with the pinned snapshot loaded, then run:  pwsh -File scripts/quality_gate.ps1 -PythonExe python

.PARAMETER PythonExe
  Python interpreter (default: .venv\Scripts\python.exe of the repository).
#>
param(
    [string]$PythonExe = "",
    [double]$TimeoutScale = 1.0
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $PythonExe) { $PythonExe = Join-Path $Root ".venv\Scripts\python.exe" }
$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$LogDir = Join-Path $Root "logs\quality_gate\$Stamp"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$env:GROQ_API_KEY = ""            # no paid calls, whatever .env contains
$env:PYTHONIOENCODING = "utf-8"

$Steps = @(
    @{ Name = "preflight";          Timeout = 60;  Junit = $false
       Args = @("-c", "import psycopg; from railmind.config import load_settings as L; s=L(); [psycopg.connect(u, connect_timeout=5).close() for u in (s.database_url, s.test_database_url)]; print('databases reachable')") },
    @{ Name = "unit";               Timeout = 300; Junit = $true;  Args = @("-m", "pytest", "tests/unit") },
    @{ Name = "agent_mocked_llm";   Timeout = 600; Junit = $true;  Args = @("-m", "pytest", "tests/agent") },
    @{ Name = "evaluation";         Timeout = 300; Junit = $true;  Args = @("-m", "pytest", "tests/evaluation") },
    @{ Name = "db_integration";     Timeout = 900; Junit = $true;  Args = @("-m", "pytest", "tests/integration") },
    @{ Name = "golden";             Timeout = 600; Junit = $true;  Args = @("-m", "pytest", "tests/golden") },
    @{ Name = "regression_full";    Timeout = 900; Junit = $true;  Args = @("-m", "pytest", "tests/regression") },
    @{ Name = "eval_deterministic"; Timeout = 900; Junit = $false; Args = @("scripts/eval/gate_eval.py", "deterministic") },
    @{ Name = "eval_fault_adversarial"; Timeout = 900; Junit = $false; Args = @("scripts/eval/gate_eval.py", "fault_adversarial") },
    @{ Name = "eval_architectures"; Timeout = 900; Junit = $false; Args = @("scripts/eval/compare_architectures.py", "--split", "dev") },
    # MVP: API (own test database), QA/contract/security suite (own test database), frontend unit tests + build
    @{ Name = "api";                Timeout = 600; Junit = $true;  Env = @{ RAILMIND_TEST_DB_NAME = "railmind_test_api" }; Args = @("-m", "pytest", "tests/api") },
    @{ Name = "qa";                 Timeout = 900; Junit = $true;  Env = @{ RAILMIND_TEST_DB_NAME = "railmind_test_qa" };  Args = @("-m", "pytest", "tests/qa") },
    @{ Name = "openapi_published";  Timeout = 120; Junit = $false; Args = @("scripts/api/export_openapi.py", "--check") },
    @{ Name = "frontend_test";      Timeout = 300; Junit = $false; Exe = "npm.cmd"; Dir = "frontend"; Args = @("test") },
    @{ Name = "frontend_build";     Timeout = 300; Junit = $false; Exe = "npm.cmd"; Dir = "frontend"; Args = @("run", "build") }
)

function Protect-Log([string]$Path) {
    if (Test-Path $Path) {
        $text = [IO.File]::ReadAllText($Path)
        $clean = [regex]::Replace($text, "gsk_[A-Za-z0-9]{20,}", "[REDACTED]")
        if ($clean -ne $text) { [IO.File]::WriteAllText($Path, $clean) }
    }
}

function Read-Junit([string]$Path) {
    $c = @{ tests = 0; failures = 0; errors = 0; skipped = 0 }
    if (-not (Test-Path $Path)) { return $null }
    [xml]$x = Get-Content -Raw -Encoding UTF8 $Path
    foreach ($s in $x.SelectNodes("//testsuite")) {
        foreach ($k in @("tests", "failures", "errors", "skipped")) { $c[$k] += [int]$s.GetAttribute($k) }
    }
    return $c
}

$Results = @()
Push-Location $Root
try {
    foreach ($s in $Steps) {
        $name = $s.Name
        $out = Join-Path $LogDir "$name.log"
        $err = Join-Path $LogDir "$name.err.log"
        $junit = Join-Path $LogDir "$name.junit.xml"
        $pyArgs = @($s.Args)
        if ($s.Junit) { $pyArgs += @("-q", "-p", "no:cacheprovider", "-rfEs", "--junitxml=$junit") }
        $limit = [int]($s.Timeout * $TimeoutScale)
        Write-Host ("[{0}] {1} (timeout {2} s) ..." -f (Get-Date -Format "HH:mm:ss"), $name, $limit)
        $t0 = Get-Date
        $quoted = $pyArgs | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } }
        $exe = if ($s.Exe) { $s.Exe } else { $PythonExe }
        $dir = if ($s.Dir) { Join-Path $Root $s.Dir } else { $Root }
        $saved = @{}; if ($s.Env) { foreach ($k in $s.Env.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, $s.Env[$k]) } }
        $p = Start-Process -FilePath $exe -ArgumentList $quoted -WorkingDirectory $dir -NoNewWindow -PassThru `
             -RedirectStandardOutput $out -RedirectStandardError $err
        $null = $p.Handle      # PS 5.1: without reading Handle now, ExitCode is $null after exit
        foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) }
        $finished = $p.WaitForExit($limit * 1000)
        if (-not $finished) {
            & taskkill.exe /PID $p.Id /T /F | Out-Null       # kill the whole process tree
            $status = "TIMEOUT"; $code = $null
        } else {
            $p.WaitForExit(); $code = $p.ExitCode
            $status = if ($code -eq 0) { "PASS" } else { "FAIL" }
        }
        Protect-Log $out; Protect-Log $err
        $c = if ($s.Junit) { Read-Junit $junit } else { $null }
        if ($s.Junit -and $status -eq "PASS" -and ($null -eq $c -or $c.tests -eq 0)) { $status = "FAIL" }   # nothing ran
        $row = [ordered]@{ step = $name; status = $status; exit = $code; seconds = [math]::Round(((Get-Date) - $t0).TotalSeconds, 1)
                           passed = ""; failed = ""; errors = ""; skipped = "" }
        if ($c) {
            $row.passed = $c.tests - $c.failures - $c.errors - $c.skipped
            $row.failed = $c.failures; $row.errors = $c.errors; $row.skipped = $c.skipped
        }
        $Results += New-Object PSObject -Property $row
        if ($status -ne "PASS") { Write-Host "    -> $status (see $out)" -ForegroundColor Red }
    }
} finally {
    Pop-Location
}

$Results | Format-Table step, status, exit, seconds, passed, failed, errors, skipped -AutoSize | Out-String | Write-Host
$Results | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $LogDir "summary.json")
$bad = @($Results | Where-Object { $_.status -ne "PASS" })
$tot = @{ passed = 0; failed = 0; errors = 0; skipped = 0 }
foreach ($r in $Results) { foreach ($k in @("passed", "failed", "errors", "skipped")) { if ($r.$k -ne "") { $tot[$k] += [int]$r.$k } } }
Write-Host ("tests: {0} passed, {1} failed, {2} errors, {3} skipped | steps: {4} PASS, {5} FAIL, {6} TIMEOUT" -f `
    $tot.passed, $tot.failed, $tot.errors, $tot.skipped, @($Results | Where-Object status -eq "PASS").Count, `
    @($Results | Where-Object status -eq "FAIL").Count, @($Results | Where-Object status -eq "TIMEOUT").Count)
Write-Host "logs: $LogDir"
if ($bad.Count -gt 0) {
    Write-Host "QUALITY GATE: FAILED" -ForegroundColor Red
    exit 1
}
Write-Host "QUALITY GATE: PASSED" -ForegroundColor Green
exit 0
