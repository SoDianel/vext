# Runs the Python test suite exactly like CI (tools\tests\test_*.py, one file
# per process, same VEXT_ROOT/LOCALAPPDATA isolation per tools/README.md and
# .github/workflows/ci.yml), but instrumented with coverage.py in parallel
# mode, then combines every process's data into one coverage.xml at the repo
# root for SonarQube (sonar.python.coverage.reportPaths, sonar-project.properties).
#
#   .\tools\sonarqube\python_coverage.ps1
#
# Plugin/device checks that require explicit installed-hardware opt-in remain
# skipped here, matching CI; the suite uses synthetic fixtures by default.

$ErrorActionPreference = "Stop"
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$venvPython = Join-Path $root ".venv-native\Scripts\python.exe"

Push-Location $root
try {
    Get-ChildItem -Path . -Filter ".coverage*" -Force -ErrorAction SilentlyContinue | Remove-Item -Force
    if (Test-Path coverage.xml) { Remove-Item coverage.xml -Force }

    # Python processes write routine progress/warnings to stderr; under
    # $ErrorActionPreference = "Stop" PowerShell turns that into a terminating
    # error even on success (see build_release.ps1's Invoke-Native), so every
    # call here runs through cmd and is judged by exit code only.
    $failed = @()
    foreach ($test in Get-ChildItem tools/tests -Filter "test_*.py" | Sort-Object Name) {
        Write-Host "==> $($test.Name)"
        $env:VEXT_ROOT = Join-Path $env:TEMP "vext-cov-$($test.BaseName)"
        $env:LOCALAPPDATA = Join-Path $env:VEXT_ROOT "local"
        $env:COVERAGE_FILE = Join-Path $root ".coverage"
        cmd /c "`"$venvPython`" -m coverage run --parallel-mode --source=app -m pytest `"$($test.FullName)`" -q 2>&1"
        $code = $LASTEXITCODE
        if ($code -eq 5) {
            cmd /c "`"$venvPython`" -m coverage run --parallel-mode --source=app `"$($test.FullName)`" 2>&1"
            $code = $LASTEXITCODE
        }
        if ($code -ne 0) {
            $failed += $test.Name
            Write-Host "    FAILED (exit $code)" -ForegroundColor Red
        }
    }

    Write-Host "==> Combining coverage data"
    cmd /c "`"$venvPython`" -m coverage combine 2>&1"
    cmd /c "`"$venvPython`" -m coverage xml -o coverage.xml 2>&1"
    cmd /c "`"$venvPython`" -m coverage report 2>&1" | Select-Object -Last 3

    if ($failed.Count) {
        throw "Failed: $($failed -join ', ')"
    }
    Write-Host "==> coverage.xml written to $root\coverage.xml"
} finally { Pop-Location }
