# First-time (and idempotent) bring-up of the local SonarQube stack for VEXT:
# starts the containers, waits for the server to come up, replaces the default
# admin password, creates the VEXT project and a scanner token.
#
# Run once, then use run_scan.ps1 for every scan. Safe to run again later
# (it reuses the token already saved in tools/sonarqube/.env, git-ignored,
# instead of generating a new one).
#
#   .\tools\sonarqube\setup.ps1
#   .\tools\sonarqube\setup.ps1 -AdminPassword 'choose-your-own'

param(
    [string]$AdminPassword = "",
    [string]$ProjectKey = "vext",
    [string]$ProjectName = "VEXT"
)
$ErrorActionPreference = "Stop"
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$envFile = Join-Path $PSScriptRoot ".env"

function New-SonarPassword {
    # SonarQube's default policy requires upper, lower, digit and special chars
    # (minimum length ~12): guarantee one of each, then fill and shuffle.
    $lower = 97..122 | Get-Random -Count 1 | ForEach-Object { [char]$_ }
    $upper = 65..90 | Get-Random -Count 1 | ForEach-Object { [char]$_ }
    $digit = 48..57 | Get-Random -Count 1 | ForEach-Object { [char]$_ }
    $special = '!@#$%^&*-_=+' -split '' | Where-Object { $_ } | Get-Random -Count 1
    $rest = (48..57) + (65..90) + (97..122) | Get-Random -Count 16 | ForEach-Object { [char]$_ }
    return -join (($lower, $upper, $digit, $special) + $rest | Get-Random -Count 20)
}
if (-not $AdminPassword) { $AdminPassword = New-SonarPassword }
$baseUrl = "http://localhost:9000"

function Invoke-SonarApi([string]$Path, [string]$Method = "POST", [hashtable]$Body, [string]$User, [string]$Pass) {
    $pair = "${User}:${Pass}"
    $auth = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($pair))
    $headers = @{ Authorization = "Basic $auth" }
    $uri = "$baseUrl$Path"
    if ($Body) {
        return Invoke-RestMethod -Uri $uri -Method $Method -Headers $headers -Body $Body -ContentType "application/x-www-form-urlencoded"
    }
    return Invoke-RestMethod -Uri $uri -Method $Method -Headers $headers
}

Write-Host "==> Starting the SonarQube containers"
# Docker writes routine progress to stderr; under $ErrorActionPreference = "Stop"
# PowerShell would turn that into a terminating error even on success, so this
# runs through cmd and judges success by exit code only (see build_release.ps1).
$composeFile = Join-Path $PSScriptRoot "docker-compose.yml"
cmd /c "docker compose -f `"$composeFile`" up -d 2>&1"
if ($LASTEXITCODE -ne 0) { throw "docker compose up failed (exit $LASTEXITCODE)" }

Write-Host "==> Waiting for SonarQube to come up (first boot can take a couple of minutes)"
$deadline = (Get-Date).AddMinutes(5)
$up = $false
while ((Get-Date) -lt $deadline) {
    try {
        $status = Invoke-RestMethod -Uri "$baseUrl/api/system/status" -TimeoutSec 5
        if ($status.status -eq "UP") { $up = $true; break }
        Write-Host "    status: $($status.status)"
    } catch { }
    Start-Sleep -Seconds 5
}
if (-not $up) { throw "SonarQube did not come up in time; check: docker compose -f tools\sonarqube\docker-compose.yml logs sonarqube" }
Write-Host "==> SonarQube is up"

$existing = if (Test-Path $envFile) { Get-Content $envFile -Raw } else { "" }
$hasToken = $existing -match "SONAR_TOKEN="

if (-not $hasToken) {
    Write-Host "==> First-time setup: replacing the default admin password"
    try {
        Invoke-SonarApi -Path "/api/users/change_password" -Body @{ login = "admin"; previousPassword = "admin"; password = $AdminPassword } -User "admin" -Pass "admin" | Out-Null
        Write-Host "    admin password set (saved to tools\sonarqube\.env, git-ignored)"
    } catch {
        $detail = $_.ErrorDetails.Message
        # A partial earlier run may have already changed it to this same value;
        # confirm that before assuming success, rather than silently guessing.
        # (/api/authentication/validate always answers 200 with {valid: bool}.)
        $check = Invoke-SonarApi -Path "/api/authentication/validate" -Method "GET" -User "admin" -Pass $AdminPassword
        if ($check.valid) {
            Write-Host "    admin password was already set to this value (an earlier run got this far)"
        } else {
            throw "Could not set the admin password: $detail"
        }
    }

    Write-Host "==> Creating the $ProjectName project"
    try {
        Invoke-SonarApi -Path "/api/projects/create" -Body @{ project = $ProjectKey; name = $ProjectName } -User "admin" -Pass $AdminPassword | Out-Null
    } catch {
        $detail = $_.ErrorDetails.Message
        if ($detail -match "already exists") {
            Write-Host "    (project already exists)"
        } else {
            throw "Could not create the project: $detail"
        }
    }

    Write-Host "==> Generating a scanner token"
    $tokenName = "vext-scanner-$(Get-Date -Format yyyyMMddHHmmss)"
    $tokenResp = Invoke-SonarApi -Path "/api/user_tokens/generate" -Body @{ name = $tokenName } -User "admin" -Pass $AdminPassword
    $token = $tokenResp.token

    @"
# Generated by tools\sonarqube\setup.ps1. Not committed (see .gitignore: .env, .env.*).
SONAR_HOST_URL=$baseUrl
SONAR_TOKEN=$token
SONAR_ADMIN_PASSWORD=$AdminPassword
SONAR_PROJECT_KEY=$ProjectKey
"@ | Set-Content -Encoding utf8 $envFile

    Write-Host "==> Saved tools\sonarqube\.env with the scanner token and admin password"
} else {
    Write-Host "==> tools\sonarqube\.env already has a token; reusing it (delete the file to redo setup)"
}

Write-Host "==> Done. Web UI: $baseUrl (login admin / the password in tools\sonarqube\.env)"
Write-Host "    Run a scan with: .\tools\sonarqube\run_scan.ps1"
