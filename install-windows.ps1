# Installs YouTube to MP3 on Windows. Run it again to update the app.
$ErrorActionPreference = 'Stop'

function Update-Path {
    # Programs installed a moment ago aren't on this window's PATH yet.
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
        [Environment]::GetEnvironmentVariable('Path', 'User')
}

function Find-Python {
    foreach ($hive in 'HKCU:', 'HKLM:') {
        $key = Get-ItemProperty "$hive\Software\Python\PythonCore\3.14\InstallPath" -ErrorAction SilentlyContinue
        if ($key.WindowedExecutablePath -and (Test-Path $key.WindowedExecutablePath)) {
            return $key.WindowedExecutablePath
        }
    }
}

function Install-Tool($id) {
    winget install --id $id --exact --source winget --accept-source-agreements --accept-package-agreements
}

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host 'This needs "App Installer", a free app from Microsoft.'
    Write-Host 'Get it from the Microsoft Store, then run this again.'
    exit 1
}

Write-Host 'Installing what the app needs. The first time can take several minutes.'
Update-Path
if (-not (Find-Python)) { Install-Tool 'Python.Python.3.14' }
$tools = [ordered]@{ 'yt-dlp' = 'yt-dlp.yt-dlp'; 'ffmpeg' = 'Gyan.FFmpeg'; 'deno' = 'DenoLand.Deno' }
if (Get-Command node -ErrorAction SilentlyContinue) { $tools.Remove('deno') }  # either one will do
foreach ($name in $tools.Keys) {
    if (Get-Command $name -ErrorAction SilentlyContinue) {
        # YouTube changes often, so an old yt-dlp stops working.
        if ($name -eq 'yt-dlp') { winget upgrade --id $tools[$name] --exact --source winget --accept-source-agreements --accept-package-agreements }
    } else {
        Install-Tool $tools[$name]
    }
}
Update-Path

$python = Find-Python
$missing = @($tools.Keys | Where-Object { -not (Get-Command $_ -ErrorAction SilentlyContinue) })
if (-not $python) { $missing += 'Python 3.14' }
if ($missing) {
    Write-Host "Couldn't install: $($missing -join ', '). Restart the computer and run this again."
    exit 1
}

$folder = Join-Path $env:LOCALAPPDATA 'Programs\YouTube to MP3'
New-Item -ItemType Directory -Force $folder | Out-Null
Copy-Item "$PSScriptRoot\YouTube to MP3.pyw", "$PSScriptRoot\YouTube to MP3.ico" $folder -Force
$shell = New-Object -ComObject WScript.Shell
foreach ($place in 'Desktop', 'Programs') {
    $shortcut = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath($place)) 'YouTube to MP3.lnk'))
    $shortcut.TargetPath = $python
    $shortcut.Arguments = "`"$folder\YouTube to MP3.pyw`""
    $shortcut.IconLocation = "$folder\YouTube to MP3.ico"
    $shortcut.Save()
}
Write-Host 'Done. YouTube to MP3 is on your desktop and in the Start menu.'
