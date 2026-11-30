param([Parameter(Mandatory=$true)][string]$Output)
$ErrorActionPreference = "Stop"

$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$midi = Join-Path $root "desktop\vextmidi"
$target64 = "x86_64-pc-windows-msvc"
$target32 = "i686-pc-windows-msvc"
$version = (Select-String -Path (Join-Path $midi "Cargo.toml") -Pattern '^version = "([0-9.]+)"' | Select-Object -First 1).Matches.Groups[1].Value
if (-not $version) { throw "Could not read vextmidi workspace version" }

function Run-Cargo([string]$label, [string[]]$cargoArgs) {
    Write-Host "==> $label"
    Push-Location $midi
    try { & cargo @cargoArgs; if ($LASTEXITCODE -ne 0) { throw "$label failed (exit $LASTEXITCODE)" } }
    finally { Pop-Location }
}
function Assert-PE([string]$path, [int]$machine) {
    $bytes = [IO.File]::ReadAllBytes($path)
    if ($bytes.Length -lt 64 -or $bytes[0] -ne 0x4d -or $bytes[1] -ne 0x5a) { throw "$path is not a PE file" }
    $off = [BitConverter]::ToInt32($bytes, 0x3c)
    if ($off -lt 0 -or $off + 6 -gt $bytes.Length -or $bytes[$off] -ne 0x50 -or $bytes[$off+1] -ne 0x45) { throw "$path has no PE signature" }
    $actual = [BitConverter]::ToUInt16($bytes, $off + 4)
    if ($actual -ne $machine) { throw "$path machine 0x$('{0:x4}' -f $actual), expected 0x$('{0:x4}' -f $machine)" }
    $text = [Text.Encoding]::ASCII.GetString($bytes).ToLowerInvariant()
    foreach ($bad in @('vcruntime','ucrtbase','msvcp140','msvcr')) { if ($text.Contains($bad)) { throw "$path imports or embeds forbidden CRT name '$bad'" } }
}

$out = [IO.Path]::GetFullPath($Output)
if (Test-Path $out) { Remove-Item $out -Recurse -Force }
$payload = Join-Path $out "payload"
New-Item -ItemType Directory -Force -Path $payload | Out-Null
Run-Cargo "Building MIDI installer" @('build','--release','-p','vextmidi-setup','--target',$target64)
Run-Cargo "Building MIDI driver (x64)" @('build','--release','-p','vextmidi-driver','--target',$target64)
if (-not (rustup target list --installed | Select-String -SimpleMatch $target32)) {
    if (-not (Get-Command rustup -ErrorAction SilentlyContinue)) { throw "Rust target $target32 is missing and rustup is unavailable" }
    & rustup target add $target32
    if ($LASTEXITCODE -ne 0) { throw "Could not install Rust target $target32" }
}
Run-Cargo "Building MIDI driver (x86)" @('build','--release','-p','vextmidi-driver','--target',$target32)
Run-Cargo "Building MIDI host" @('build','--release','-p','vextmidi-host','--target',$target64)

$setup = Join-Path $midi "target\$target64\release\vextmidi-setup.exe"
$dll64 = Join-Path $midi "target\$target64\release\vextmidi.dll"
$dll32 = Join-Path $midi "target\$target32\release\vextmidi.dll"
$hostDll = Join-Path $midi "target\$target64\release\vextmidi_host.dll"
foreach ($f in @($setup,$dll64,$dll32,$hostDll)) { if (-not (Test-Path $f)) { throw "Missing vextmidi output: $f" } }
Assert-PE $setup 0x8664; Assert-PE $dll64 0x8664; Assert-PE $hostDll 0x8664; Assert-PE $dll32 0x14c
Copy-Item $setup (Join-Path $out "vextmidi-setup.exe")
Copy-Item $dll64 (Join-Path $payload "vextmidi64.dll")
Copy-Item $dll32 (Join-Path $payload "vextmidi32.dll")
Copy-Item $hostDll (Join-Path $out "vextmidi_host.dll")
$files = [ordered]@{}
foreach ($name in @('vextmidi64.dll','vextmidi32.dll')) { $p = Join-Path $payload $name; $files[$name] = [ordered]@{ sha256=(Get-FileHash $p -Algorithm SHA256).Hash.ToLowerInvariant(); arch=if ($name -like '*64*') {'x64'} else {'x86'} } }
$manifestPath = Join-Path $payload 'MANIFEST.json'
$manifestJson = [ordered]@{ schema=1; version=$version; port_table_version=1; files=$files } | ConvertTo-Json -Depth 5
# UTF-8 WITHOUT BOM: the Rust installer's JSON parser rejects a leading BOM.
[IO.File]::WriteAllText($manifestPath, $manifestJson, (New-Object Text.UTF8Encoding($false)))
$head = [IO.File]::ReadAllBytes($manifestPath) | Select-Object -First 3
if (($head.Count -eq 3) -and $head[0] -eq 0xEF -and $head[1] -eq 0xBB -and $head[2] -eq 0xBF) { throw "MANIFEST.json must not start with a UTF-8 BOM: $manifestPath" }
Write-Host "VEXT MIDI package ready: $out"
Get-ChildItem $out -Recurse -File | Select-Object FullName,Length
