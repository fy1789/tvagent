# Ship tvagent from Windows to the Debian host and (re)build the container.
#
#   .\scripts\ship.ps1                # sync + build + up + unit tests + verify
#   .\scripts\ship.ps1 -NoBuild       # sync only
#   .\scripts\ship.ps1 -SkipTests     # skip in-container unit test gate
#   .\scripts\ship.ps1 -Logs          # tail container logs after up
#   .\scripts\ship.ps1 -RequireOnline # require live TV checks
param(
    [string]$HostAlias = "my-debian2",
    [string]$RemoteDir = "/opt/tvagent",
    [switch]$NoBuild,
    [switch]$SkipTests,
    [switch]$Logs,
    [switch]$RequireOnline
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    if (-not (Test-Path "build")) { New-Item -ItemType Directory "build" | Out-Null }

    $initText = Get-Content -Raw "app/__init__.py"
    if ($initText -match '__version__\s*=\s*"([^"]+)"') {
        $version = $Matches[1]
    } else {
        throw "Could not read __version__ from app/__init__.py"
    }
    $imageTag = "tvagent:$version"

    Write-Host "[1/6] packaging ($imageTag)" -ForegroundColor Cyan
    $ctx = "build/ctx.tgz"
    if (Test-Path $ctx) { Remove-Item $ctx -Force }
    tar --exclude="__pycache__" --exclude="*.pyc" --exclude="*.pyo" -czf $ctx app tests Dockerfile docker-compose.yml requirements.txt .env.example docs scripts
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }

    Write-Host "[2/6] uploading to ${HostAlias}:$RemoteDir" -ForegroundColor Cyan
    ssh $HostAlias "mkdir -p $RemoteDir" | Out-Null
    scp -q $ctx "${HostAlias}:$RemoteDir/ctx.tgz"
    if ($LASTEXITCODE -ne 0) { throw "scp failed" }

    Write-Host "[3/6] unpacking" -ForegroundColor Cyan
    # The container runs as uid 10001; data/ is bind-mounted, so its ownership
    # on the host decides whether SQLite and logcat can write at all.
    ssh $HostAlias "set -e; tar -xzf $RemoteDir/ctx.tgz -C $RemoteDir; rm -f $RemoteDir/ctx.tgz; mkdir -p $RemoteDir/data; chown -R 10001:10001 $RemoteDir/data"
    if ($LASTEXITCODE -ne 0) { throw "unpack failed" }

    Write-Host "[4/6] ensuring .env" -ForegroundColor Cyan
    ssh $HostAlias "test -f $RemoteDir/.env || cp $RemoteDir/.env.example $RemoteDir/.env"

    if ($NoBuild) {
        Write-Host "done (sync only)" -ForegroundColor Green
        return
    }

    Write-Host "[5/6] docker compose up --build ($imageTag)" -ForegroundColor Cyan
    # Keep the last 3 good images tagged so a bad build can be rolled back.
    $stamp = Get-Date -Format "yyyyMMdd-HHmm"
    ssh $HostAlias "set -e; current=`$(docker inspect --format '{{.Config.Image}}' tvagent 2>/dev/null || echo $imageTag); docker image inspect `"`$current`" >/dev/null 2>&1 && docker tag `"`$current`" tvagent:rollback-$stamp || true; docker images --format '{{.Repository}}:{{.Tag}}' 'tvagent:rollback-*' | sort -r | tail -n +4 | xargs -r docker rmi >/dev/null 2>&1 || true"
    ssh $HostAlias "cd $RemoteDir && TVAGENT_VERSION=$version docker compose up -d --build"
    if ($LASTEXITCODE -ne 0) { throw "compose failed" }

    Write-Host "[6/6] running unit tests and self-check" -ForegroundColor Cyan
    if (-not $SkipTests) {
        ssh $HostAlias "set -e; trap 'docker exec -u 0 tvagent rm -rf /tmp/tests >/dev/null 2>&1 || true' EXIT; docker exec -u 0 tvagent rm -rf /tmp/tests; docker cp $RemoteDir/tests tvagent:/tmp/tests; docker exec -w /app -e PYTHONPATH=/app tvagent python -m unittest discover -s /tmp/tests -v"
        if ($LASTEXITCODE -ne 0) { throw "in-container unit tests failed (exit $LASTEXITCODE)" }
    }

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
