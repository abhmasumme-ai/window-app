param(
  [Parameter(Mandatory = $true)]
  [string]$RelayUrl,
  [string]$IsccPath = "",
  [ValidateRange(1, 65535)]
  [int]$LocalPort = 5000
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$relay = $RelayUrl.Trim().TrimEnd("/")
if ($relay -notmatch '^wss?://[^/]+/relay$') {
  throw "RelayUrl must look like wss://relay.example.com/relay"
}

if (-not $IsccPath) {
  $command = Get-Command ISCC.exe -ErrorAction SilentlyContinue
  if ($command) {
    $IsccPath = $command.Source
  } else {
    $knownPaths = @(
      (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
      (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
      (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
    )
    $knownPath = $knownPaths | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $knownPath) {
      throw "Inno Setup 6 was not found. Install it or pass -IsccPath."
    }
    $IsccPath = $knownPath
  }
}
if (-not (Test-Path $IsccPath)) {
  throw "Inno Setup compiler not found: $IsccPath"
}

$stage = Join-Path $env:TEMP ("DarkMullingSystemBuild-" + [guid]::NewGuid().ToString("N"))
$output = Join-Path $root "downloads"
New-Item -ItemType Directory -Path $stage | Out-Null
New-Item -ItemType Directory -Path $output -Force | Out-Null
try {
  $files = @(
    "auth_store.py", "bootstrap.pyw", "clicker_manager.py", "desktop.py",
    "entity_stream.py",
    "index.css", "index.html", "launch.vbs", "main.py", "requirements.txt",
    "run.bat", "script.js"
  )
  foreach ($file in $files) {
    Copy-Item -LiteralPath (Join-Path $root $file) -Destination $stage
  }
  Copy-Item -LiteralPath (Join-Path $root "clickers") -Destination $stage -Recurse
  Copy-Item -LiteralPath (Join-Path $root "assets") -Destination $stage -Recurse
  New-Item -ItemType Directory -Path (Join-Path $stage "installer") | Out-Null
  Copy-Item -LiteralPath (Join-Path $root "installer\setup.iss") `
    -Destination (Join-Path $stage "installer\setup.iss")
  Copy-Item -LiteralPath (Join-Path $root "installer\app_icon.ico") `
    -Destination (Join-Path $stage "installer\app_icon.ico")
  Copy-Item -LiteralPath (Join-Path $root "installer\installer_image.bmp") `
    -Destination (Join-Path $stage "installer\installer_image.bmp")
  Copy-Item -LiteralPath (Join-Path $root "installer\progress_track.png") `
    -Destination (Join-Path $stage "installer\progress_track.png")
  Copy-Item -LiteralPath (Join-Path $root "installer\progress_fill.png") `
    -Destination (Join-Path $stage "installer\progress_fill.png")

  $config = @{ relay_url = $relay; local_port = $LocalPort } | ConvertTo-Json
  [System.IO.File]::WriteAllText(
    (Join-Path $stage "config.json"),
    $config,
    (New-Object System.Text.UTF8Encoding($false))
  )

  $iss = Join-Path $root "installer\setup.iss"
  & $IsccPath "/Qp" "/DSourceDir=`"$stage`"" "/O$output" $iss
  if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup failed with exit code $LASTEXITCODE"
  }

  $installer = Join-Path $output "DarkMullingSystemSetup.exe"
  if (-not (Test-Path $installer)) {
    throw "Installer build completed but output was not found: $installer"
  }
  Write-Output "Installer created: $installer"
} finally {
  if (Test-Path $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
  }
}
