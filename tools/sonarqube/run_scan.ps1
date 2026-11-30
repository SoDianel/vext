# Runs a SonarQube scan of the whole VEXT repo against the local server
# (tools\sonarqube\docker-compose.yml) using the dockerized scanner CLI, so
# nothing extra (a JVM, the scanner itself) needs installing on this machine.
#
#   .\tools\sonarqube\run_scan.ps1
#
# Requires tools\sonarqube\setup.ps1 to have run at least once (for the token)
# and the SonarQube containers to be up (setup.ps1 also starts them).

$ErrorActionPreference = "Stop"
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$envFile = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path $envFile)) { throw "tools\sonarqube\.env not found; run .\tools\sonarqube\setup.ps1 first" }

$vars = @{}
Get-Content $envFile | ForEach-Object {
    if ($_ -match '^\s*([A-Z_]+)=(.*)$') { $vars[$matches[1]] = $matches[2] }
}
$token = $vars["SONAR_TOKEN"]
$projectKey = $vars["SONAR_PROJECT_KEY"]
if (-not $token) { throw "SONAR_TOKEN missing from tools\sonarqube\.env; delete the file and run setup.ps1 again" }

# Docker writes routine progress to stderr; under $ErrorActionPreference = "Stop"
# PowerShell would turn that into a terminating error even on success, so every
# docker call here runs through cmd and is judged by exit code only.
$running = cmd /c 'docker ps --filter "name=vext-sonarqube" --filter "status=running" --format "{{.Names}}" 2>&1'
if (-not ($running -contains "vext-sonarqube")) {
    Write-Host "==> SonarQube isn't running; starting it"
    $composeFile = Join-Path $PSScriptRoot "docker-compose.yml"
    cmd /c "docker compose -f `"$composeFile`" up -d 2>&1"
    if ($LASTEXITCODE -ne 0) { throw "docker compose up failed (exit $LASTEXITCODE)" }
    Write-Host "    give it a minute to finish starting if this is its first run today"
}

Write-Host "==> Scanning $root (project key: $projectKey)"
# The JS/TS analyzer's own project-detection walk isn't governed by sonar.exclusions
# (that only filters which files get analyzed, not the directory walk itself), and it
# can run out of memory readdir-ing huge, irrelevant trees (Rust build output, Python
# venvs). Shadow them with anonymous volumes so the container sees them as empty,
# without touching anything on the host.
$maskMounts = @(
    "-v /usr/src/desktop/src-tauri/target",
    "-v /usr/src/.venv-native",
    "-v /usr/src/.python-x86",
    "-v /usr/src/dist",
    "-v /usr/src/release",
    "-v /usr/src/build"
) -join " "
cmd /c "docker run --rm --network vext-sonarqube-net -e SONAR_HOST_URL=http://vext-sonarqube:9000 -e SONAR_TOKEN=$token -v `"${root}:/usr/src`" $maskMounts sonarsource/sonar-scanner-cli 2>&1"
if ($LASTEXITCODE -ne 0) { throw "Scan failed (exit $LASTEXITCODE)" }

Write-Host "==> Done. Results: $($vars['SONAR_HOST_URL'])/dashboard?id=$projectKey"
