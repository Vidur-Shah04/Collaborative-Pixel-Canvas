$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$composePath = Join-Path $repoRoot "docker-compose.yml"
$overridePath = Join-Path $repoRoot "docker-compose.fault-isolated.yml"
$projectName = "canvas-fault-$([Guid]::NewGuid().ToString('N').Substring(0, 12))"
$testPort = Get-Random -Minimum 18080 -Maximum 19000
$adminToken = "fault-$([Guid]::NewGuid().ToString('N'))"
$coordinatorUrl = "http://127.0.0.1:$testPort"

$environmentNames = @(
    "COMPOSE_PROJECT_NAME", "COMPOSE_FILE", "FAULT_TEST_PORT", "ADMIN_TOKEN",
    "COORDINATOR_URL", "RUN_DOCKER_INTEGRATION", "RUN_FAULT_INJECTION"
)
$oldEnvironment = @{}
foreach ($name in $environmentNames) {
    $oldEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
}

$exitCode = 0
$cleanupRequired = $false
try {
    if ($projectName -notmatch '^canvas-fault-[0-9a-f]{12}$') {
        throw "Generated Compose project name failed its isolation check"
    }

    $env:COMPOSE_PROJECT_NAME = $projectName
    $env:COMPOSE_FILE = "$composePath;$overridePath"
    $env:FAULT_TEST_PORT = "$testPort"
    $env:ADMIN_TOKEN = $adminToken
    $env:COORDINATOR_URL = $coordinatorUrl
    $env:RUN_DOCKER_INTEGRATION = "1"
    $env:RUN_FAULT_INJECTION = "1"

    $existing = docker compose -p $projectName -f $composePath -f $overridePath ps --all --quiet
    if ($LASTEXITCODE -ne 0) { throw "Could not verify the isolated Compose project is empty" }
    $existingVolumes = docker volume ls --quiet --filter "label=com.docker.compose.project=$projectName"
    if ($LASTEXITCODE -ne 0) { throw "Could not verify the isolated Compose project has no volumes" }
    $existingNetworks = docker network ls --quiet --filter "label=com.docker.compose.project=$projectName"
    if ($LASTEXITCODE -ne 0) { throw "Could not verify the isolated Compose project has no networks" }
    if ($existing -or $existingVolumes -or $existingNetworks) {
        throw "Generated Compose project unexpectedly already has Docker resources"
    }

    $cleanupRequired = $true
    docker compose -p $projectName -f $composePath -f $overridePath up --build -d
    if ($LASTEXITCODE -ne 0) { throw "Could not start the isolated fault-test Compose project" }

    $deadline = [DateTime]::UtcNow.AddSeconds(90)
    $healthy = $false
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            $overview = Invoke-RestMethod "$coordinatorUrl/admin/shards" `
                -Headers @{ "X-Admin-Token" = $adminToken } -TimeoutSec 3
            if ($overview.shards.Count -eq 3 -and
                @($overview.shards | Where-Object { $_.status -ne "healthy" }).Count -eq 0) {
                $healthy = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 1
        }
        Start-Sleep -Seconds 1
    }
    if (-not $healthy) { throw "Isolated coordinator and shards did not become healthy" }

    & (Join-Path $repoRoot ".venv\Scripts\python.exe") -m pytest -v `
        tests/integration/test_docker_services.py::test_admin_hash_verification_survives_isolated_service_restarts `
        tests/integration/test_docker_services.py::test_transfer_recovers_after_coordinator_restart_and_destination_outage `
        tests/integration/test_docker_services.py::test_transfer_recovers_when_source_returns
    $exitCode = $LASTEXITCODE
} catch {
    Write-Error $_
    $exitCode = 1
} finally {
    if ($cleanupRequired) {
        docker compose -p $projectName -f $composePath -f $overridePath down --volumes --remove-orphans
        if ($LASTEXITCODE -ne 0) {
            Write-Error "Could not clean up isolated Compose project $projectName"
            if ($exitCode -eq 0) { $exitCode = 1 }
        }
    }
    foreach ($name in $environmentNames) {
        [Environment]::SetEnvironmentVariable($name, $oldEnvironment[$name], "Process")
    }
}

exit $exitCode
