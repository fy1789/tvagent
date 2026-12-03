# Ship tvagent from Windows to the Debian host and (re)build the container.
#
#   .\scripts\ship.ps1              # sync + build + up + verify
#   .\scripts\ship.ps1 -NoBuild     # sync only
#   .\scripts\ship.ps1 -Logs        # tail container logs after up
#   .\scripts\ship.ps1 -RequireOnline # require live TV checks
param(
    [string]$HostAlias = "my-debian2",
    [string]$RemoteDir = "/opt/tvagent",
    [switch]$NoBuild,
    [switch]$Logs,
    [switch]$RequireOnline
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    if (-not (Test-Path "build")) { New-Item -ItemType Directory "build" | Out-Null }

    Write-Host "[1/5] packaging" -ForegroundColor Cyan
    $ctx = "build/ctx.tgz"
    if (Test-Path $ctx) { Remove-Item $ctx -Force }
    tar -czf $ctx app tests Dockerfile docker-compose.yml requirements.txt .env.example docs scripts
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }

    Write-Host "[2/5] uploading to ${HostAlias}:$RemoteDir" -ForegroundColor Cyan
    ssh $HostAlias "mkdir -p $RemoteDir" | Out-Null
    scp -q $ctx "${HostAlias}:$RemoteDir/ctx.tgz"
    if ($LASTEXITCODE -ne 0) { throw "scp failed" }

    Write-Host "[3/5] unpacking" -ForegroundColor Cyan
    # The container runs as uid 10001; data/ is bind-mounted, so its ownership
    # on the host decides whether SQLite and logcat can write at all.
    ssh $HostAlias "set -e; tar -xzf $RemoteDir/ctx.tgz -C $RemoteDir; rm -f $RemoteDir/ctx.tgz; mkdir -p $RemoteDir/data; chown -R 10001:10001 $RemoteDir/data"
    if ($LASTEXITCODE -ne 0) { throw "unpack failed" }

    Write-Host "[4/5] ensuring .env" -ForegroundColor Cyan
    ssh $HostAlias "test -f $RemoteDir/.env || cp $RemoteDir/.env.example $RemoteDir/.env"

    if ($NoBuild) {
        Write-Host "done (sync only)" -ForegroundColor Green
        return
    }

    Write-Host "[5/5] docker compose up --build" -ForegroundColor Cyan
    # Keep the last good image tagged so a bad build can be rolled back.
    $stamp = Get-Date -Format "yyyyMMdd-HHmm"
    ssh $HostAlias "docker image inspect tvagent:0.1.0 >/dev/null 2>&1 && docker tag tvagent:0.1.0 tvagent:rollback-$stamp || true"
    ssh $HostAlias "cd $RemoteDir && docker compose up -d --build"
    if ($LASTEXITCODE -ne 0) { throw "compose failed" }

    $verifyCommand = "bash $RemoteDir/scripts/verify.sh"
    if ($RequireOnline) { $verifyCommand += " --require-online" }
    ssh $HostAlias $verifyCommand
    $verifyExit = $LASTEXITCODE

    if ($Logs) {
        Write-Host "`n--- logs ---" -ForegroundColor Cyan
        ssh $HostAlias "docker logs --tail 60 tvagent" 2>&1 | ForEach-Object { Write-Host $_ }
    }
    if ($verifyExit -ne 0) { throw "tvagent self-check failed (exit $verifyExit)" }
}
finally {
    Pop-Location
}
