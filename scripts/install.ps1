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
    $dirFull = (Get-Item -LiteralPath $Dir).FullName
    $destination = Join-Path $dirFull 'mar.exe'
    $old = "$destination.old"
    Get-ChildItem -LiteralPath $dirFull -File -Filter 'mar.exe.old*' -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    $oldDaemonActive = $false
    $replacing = Test-Path -LiteralPath $destination -PathType Leaf
    if ($replacing) {
        # Use the installed client while it still speaks the running daemon's protocol.
        try {
            $statusOut = & $destination daemon status 2>$null
            if ($LASTEXITCODE -eq 0 -and $statusOut) {
                $info = ($statusOut -join "`n") | ConvertFrom-Json
                $isIdle = if ($null -eq $info.active_turns) {
                    $info.active_sessions -eq 0
                } else {
                    $info.active_turns -eq 0 -and $info.attached_peers -eq 0
                }
                if ($isIdle) {
                    & $destination daemon stop 2>$null | Out-Null
                } else {
                    $oldDaemonActive = $true
                }
            }
        } catch {}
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
    if ($oldDaemonActive) {
        Write-Warning "Active sessions were left running. If upgrading from <=0.1.9, wait for work to finish, then run & `"$old`" daemon stop or Stop-Process -Id <PID> for the old daemon."
    } elseif ($replacing) {
        Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
    }
    Write-Host "Installed mar $Version to $destination"
} finally {
    Remove-Item -LiteralPath $temp -Recurse -Force
}
