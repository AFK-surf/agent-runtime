[CmdletBinding()]
param(
    [string]$Version = $env:MAR_VERSION,
    [string]$Dir = (Join-Path $env:LOCALAPPDATA 'Programs\mar\bin'),
    [string]$FromDir
)
$ErrorActionPreference = 'Stop'
$repo = 'AFK-surf/agent-runtime'
$cpu = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
$arch = switch ($cpu) {
    'AMD64' { 'x64' }
    'ARM64' { 'arm64' }
    default { throw "Unsupported architecture $cpu" }
}
if (!$Version) {
    if ($FromDir) { throw 'Specify -Version with -FromDir' }
    $Version = (Invoke-RestMethod "https://api.github.com/repos/$repo/releases/latest").tag_name
}
if ($Version -cnotmatch '^v?[0-9]+\.[0-9]+\.[0-9]+$') { throw "Invalid version $Version" }
if (!$Version.StartsWith('v')) { $Version = "v$Version" }
$archive = "mar-$Version-windows-$arch.zip"
$temp = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $temp | Out-Null
try {
    foreach ($file in @($archive, 'SHA256SUMS')) {
        $out = Join-Path $temp $file
        if ($FromDir) {
            Copy-Item -LiteralPath (Join-Path $FromDir $file) -Destination $out
        } else {
            Invoke-WebRequest -UseBasicParsing "https://github.com/$repo/releases/download/$Version/$file" -OutFile $out
        }
    }
    $pattern = '^([0-9a-fA-F]{64})  ' + [regex]::Escape($archive) + '$'
    $hashes = @(Get-Content (Join-Path $temp 'SHA256SUMS') | ForEach-Object {
        if ($_ -cmatch $pattern) { $Matches[1] }
    })
    $zip = Join-Path $temp $archive
    if ($hashes.Count -ne 1 -or (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $hashes[0]) {
        throw "Missing, duplicate or incorrect checksum for $archive"
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $package = [IO.Compression.ZipFile]::OpenRead($zip)
    try {
        if ($package.Entries.Count -ne 1 -or $package.Entries[0].FullName -cne 'mar.exe') { throw 'Unexpected archive contents' }
        $exe = Join-Path $temp 'mar.exe'
        [IO.Compression.ZipFileExtensions]::ExtractToFile($package.Entries[0], $exe)
    } finally { $package.Dispose() }
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    $destination = Join-Path (Get-Item -LiteralPath $Dir).FullName 'mar.exe'
    $old = "$destination.old"
    Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
    $replacing = Test-Path -LiteralPath $destination -PathType Leaf
    if ($replacing) {
        # A previous daemon may still have the old image mapped.
        if (Test-Path -LiteralPath $old) { $old = "$old.$([guid]::NewGuid())" }
        [IO.File]::Move($destination, $old)
    }
    try {
        Copy-Item -LiteralPath $exe -Destination $destination -Force
    } catch {
        if ($replacing) {
            Remove-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue
            [IO.File]::Move($old, $destination)
        }
        throw
    }
    if ($replacing) { Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }
    Write-Host "Installed mar $Version to $destination"
} finally {
    Remove-Item -LiteralPath $temp -Recurse -Force
}
