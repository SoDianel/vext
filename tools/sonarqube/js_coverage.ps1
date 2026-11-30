# Runs the browser-driven UI test drivers with V8/CDP coverage collection
# enabled (js_coverage_client.mjs), then merges the raw dumps into
# coverage/lcov.info for SonarQube (sonar.javascript.lcov.reportPaths).
#
# Browser drivers collect CDP coverage; Node tests loading full source with its
# real filename collect V8 coverage. Both are merged into the same report.
#
#   .\tools\sonarqube\js_coverage.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent

Push-Location $root
try {
    $rawDir = Join-Path $root "coverage\raw"
    $rawV8Dir = Join-Path $root "coverage\raw-v8"
    if (Test-Path $rawDir) { Remove-Item $rawDir -Recurse -Force }
    if (Test-Path $rawV8Dir) { Remove-Item $rawV8Dir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $rawDir | Out-Null
    New-Item -ItemType Directory -Force -Path $rawV8Dir | Out-Null

    $failed = @()
    $env:VEXT_JS_COVERAGE = "1"
    $env:NODE_V8_COVERAGE = $rawV8Dir
    $tests = @(
        "tools/tests/test_library_browser_ui.mjs",
        "tools/tests/test_frontend_modules_ui.mjs",
        "tools/tests/test_metadata_ui.mjs",
        "tools/tests/test_js_dsp_and_audio.mjs",
        "tools/tests/test_patcher_gc_ui.mjs",
        "tools/tests/test_patcher_gb_frame.mjs"
    )
    $tests += Get-ChildItem tools/tests/test_sonar_goal_* -File |
        Where-Object { $_.Extension -in '.js', '.mjs' } |
        Sort-Object Name | ForEach-Object { $_.FullName }
    foreach ($test in $tests) {
        Write-Host "==> $test"
        cmd /c "node `"$test`" 2>&1"
        if ($LASTEXITCODE -ne 0) {
            $failed += $test
            Write-Host "    FAILED (exit $LASTEXITCODE)" -ForegroundColor Red
        }
    }
    Remove-Item Env:\VEXT_JS_COVERAGE -ErrorAction SilentlyContinue
    Remove-Item Env:\NODE_V8_COVERAGE -ErrorAction SilentlyContinue

    Write-Host "==> Merging coverage"
    cmd /c "node `"tools\sonarqube\merge_js_coverage.mjs`" 2>&1"
    if ($LASTEXITCODE -ne 0) { throw "merge_js_coverage.mjs failed (exit $LASTEXITCODE)" }

    if ($failed.Count) { throw "Failed: $($failed -join ', ')" }
    Write-Host "==> coverage\lcov.info written"
} finally { Pop-Location }
