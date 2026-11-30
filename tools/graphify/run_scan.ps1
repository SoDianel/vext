# Builds / refreshes the VEXT CODE graph with graphify (no documentation graph).
#
#   .\tools\graphify\run_scan.ps1                 # first full scan, local AST only (free: no LLM, no API key)
#   .\tools\graphify\run_scan.ps1 -Update         # incremental refresh after edits (also free)
#   .\tools\graphify\run_scan.ps1 -Semantic       # adds LLM relation inference: COSTS TOKENS, ask first
#
# What is scanned is decided by .graphifyignore at the repo root (plus .gitignore).
# Output goes to graphify-out\ (git-ignored): graph.json, GRAPH_REPORT.md, graph.html.
# Query it afterwards:
#   graphify path "loadOrganize" "api"          shortest path between two nodes
#   graphify explain "FileTransaction"          what a node is and what it touches
param(
    [switch]$Update,
    [switch]$Semantic,
    [string]$Backend = ""
)
$ErrorActionPreference = "Stop"
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
Set-Location $root

if (-not (Get-Command graphify -ErrorAction SilentlyContinue)) {
    throw "graphify is not on PATH (expected ~/.local/bin/graphify)."
}
if (-not (Test-Path (Join-Path $root ".graphifyignore"))) {
    throw ".graphifyignore is missing: without it the scan would walk release\, target*\ and node_modules."
}

if ($Update) {
    Write-Host "==> graphify update (re-extract code, no LLM)"
    graphify update .
} elseif ($Semantic) {
    Write-Host "==> graphify extract (AST + semantic LLM) - this spends tokens"
    $extra = @()
    if ($Backend) { $extra += "--backend"; $extra += $Backend }
    graphify extract . @extra
} else {
    Write-Host "==> graphify extract --code-only (local AST, no LLM)"
    graphify extract . --code-only --cargo
}
if ($LASTEXITCODE -ne 0) { throw "graphify failed (exit $LASTEXITCODE)" }

$report = Join-Path $root "graphify-out\GRAPH_REPORT.md"
if (Test-Path $report) { Write-Host "Report: $report" }
