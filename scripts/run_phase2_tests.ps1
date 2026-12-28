[CmdletBinding()]
param(
    [ValidateSet('Integration', 'Unit', 'All')]
    [string]$Suite = 'All',
    [string]$TestName = '',
    [string]$Container = 'alpa-payment-test',
    [string]$RepositoryPath = '',
    [string]$PythonExecutable = ''
)

$ErrorActionPreference = 'Stop'
$repo = if ([string]::IsNullOrWhiteSpace($RepositoryPath)) { Split-Path -Parent $PSScriptRoot } else { (Resolve-Path -LiteralPath $RepositoryPath).Path }
Set-Location $repo
if ($Container -ne 'alpa-payment-test') { throw 'Refusing test run: only the dedicated alpa-payment-test container is permitted.' }

if ($Suite -eq 'All') {
    Write-Host 'Running the complete suite in isolated unit and PostgreSQL integration processes to prevent cached application settings from leaking between suites.' -ForegroundColor Cyan
    $unitArguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath,
        '-Suite', 'Unit', '-Container', $Container, '-RepositoryPath', $repo)
    $integrationArguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath,
        '-Suite', 'Integration', '-Container', $Container, '-RepositoryPath', $repo)
    if (-not [string]::IsNullOrWhiteSpace($PythonExecutable)) {
        $unitArguments += @('-PythonExecutable', $PythonExecutable)
        $integrationArguments += @('-PythonExecutable', $PythonExecutable)
    }
    & powershell.exe @unitArguments
    if ($LASTEXITCODE -ne 0) { throw "Backend unit suite failed with exit code $LASTEXITCODE." }
    & powershell.exe @integrationArguments
    if ($LASTEXITCODE -ne 0) { throw "PostgreSQL integration suite failed with exit code $LASTEXITCODE." }
    Write-Host 'Complete backend regression passed: unit and PostgreSQL integration suites both succeeded on separate fresh databases.' -ForegroundColor Green
    exit 0
}
$ownedEnvironmentNames = @(
    'DATABASE_URL', 'PHASE2_TEST_DATABASE_URL', 'SECRET_KEY', 'ALPA_HOSTED_SECURITY',
    'ALPA_DEPLOYMENT_PREVIEW', 'PAYSTACK_TEST_WALLET_CREDIT_ENABLED', 'TOPIFY_SANDBOX_ENABLED',
    'TOPIFY_TEST_WALLET_CREDIT_ENABLED', 'PAYSTACK_SECRET_KEY', 'TOPIFY_SECRET_KEY',
    'TOPIFY_WEBHOOK_SECRET', 'CHANGENOW_BASE_URL', 'CHANGENOW_API_KEY', 'CHANGENOW_LIVE_ENABLED',
    'CHANGENOW_WEBHOOK_ALLOW_UNSIGNED', 'CHANGENOW_WEBHOOK_SECRET', 'BYTID_ENVIRONMENT',
    'BYTID_API_KEY', 'BYTID_WEBHOOK_SECRET', 'LEGACY_OPENING_FIXTURE_ENABLED',
    'MONNIFY_WITHDRAWALS_ENABLED', 'MONNIFY_SECRET_KEY', 'PAYSTACK_PUBLIC_KEY',
    'PHASE2_TEST_PATTERN', 'PHASE2_TEST_NAME', 'PHASE2_TEST_EXCLUDE', 'ALPA_TEST_PROJECT_ROOT',
    'BIGISUB_CATALOGUE_AUTO_SYNC_ENABLED', 'BIGISUB_LIVE_DISPATCH_ENABLED', 'BIGISUB_PURCHASES_ENABLED',
    'BIGISUB_RECONCILIATION_BATCH', 'BIGISUB_RECONCILIATION_MAX_ATTEMPTS', 'BIGISUB_RECONCILIATION_BASE_SECONDS',
    'BIGISUB_LOW_BALANCE_THRESHOLD_KOBO',
    'NGN_BYTID_REQUIRED',
    'ALPA_CRON_BIGISUB_READBACK'
)
$previousEnvironment = @{}
foreach ($name in $ownedEnvironmentNames) {
    $item = Get-Item "Env:$name" -ErrorAction SilentlyContinue
    $previousEnvironment[$name] = if ($null -ne $item) { [pscustomobject]@{ Present = $true; Value = $item.Value } } else { [pscustomobject]@{ Present = $false; Value = $null } }
}

function Invoke-CheckedDocker {
    param([Parameter(Mandatory)][string[]]$DockerArgs)
    $result = & docker @DockerArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Docker operation failed (exit $LASTEXITCODE). Output: $($result -join [Environment]::NewLine)"
    }
    return $result
}

# Confirm Docker is responding before looking up the exact disposable container.
$null = Invoke-CheckedDocker -DockerArgs @('info', '--format', '{{.ServerVersion}}')
$inspectJson = Invoke-CheckedDocker -DockerArgs @('inspect', $Container) | Out-String
$containerInfo = @($inspectJson | ConvertFrom-Json)[0]
if (-not $containerInfo.State.Running) { throw "The named local test container '$Container' is not running." }
if ($containerInfo.Config.Image -ne 'postgres:18.7' -or $containerInfo.Name.TrimStart('/') -ne 'alpa-payment-test') {
    throw 'Refusing test run: container identity must be the dedicated alpa-payment-test PostgreSQL 18.7 instance.'
}

# Docker can report a restarted container as running before PostgreSQL has
# completed crash recovery. Wait for the server before attempting createdb so
# a normal startup race does not fail an otherwise safe test run.
$postgresReady = $false
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    & docker exec $Container pg_isready -q -h 127.0.0.1 -p 5432 2>$null
    if ($LASTEXITCODE -eq 0) {
        $postgresReady = $true
        break
    }
    Start-Sleep -Seconds 2
}
if (-not $postgresReady) { throw 'The dedicated PostgreSQL test container did not become ready within 60 seconds.' }

$bindings = $containerInfo.NetworkSettings.Ports.'5432/tcp'
if (-not $bindings -or @($bindings | Where-Object { $_.HostIp -ne '127.0.0.1' }).Count -gt 0) {
    throw 'Refusing test run: PostgreSQL must be published exclusively on 127.0.0.1.'
}
$hostPort = [int]$bindings[0].HostPort
if ($hostPort -lt 1 -or $hostPort -gt 65535) { throw 'The test container has no valid published PostgreSQL port.' }

$envMap = @{}
foreach ($entry in $containerInfo.Config.Env) {
    $separator = $entry.IndexOf('=')
    if ($separator -gt 0) { $envMap[$entry.Substring(0, $separator)] = $entry.Substring($separator + 1) }
}
$dbUser = 'alpa_test'
if ($envMap.ContainsKey('POSTGRES_USER')) { $dbUser = $envMap['POSTGRES_USER'] }
if ($dbUser -ne 'alpa_test') { throw 'Refusing test run: container PostgreSQL role is not alpa_test.' }
$dbPassword = $envMap['POSTGRES_PASSWORD']
if ([string]::IsNullOrEmpty($dbPassword)) { throw 'The disposable PostgreSQL container has no configured test password.' }

$database = 'phase2_test_' + [Guid]::NewGuid().ToString('N')
if ($database -notmatch '^phase2_test_[a-f0-9]{32}$') { throw 'Internal test database name validation failed.' }
$null = Invoke-CheckedDocker -DockerArgs @('exec', $Container, 'createdb', '-U', $dbUser, $database)

try {
    $escapedPassword = [Uri]::EscapeDataString($dbPassword)
    $testUrl = "postgresql+psycopg2://${dbUser}:${escapedPassword}@127.0.0.1:${hostPort}/${database}"

    # Establish both required variables before Python imports the application.
    $env:DATABASE_URL = $testUrl
    $env:PHASE2_TEST_DATABASE_URL = $testUrl
    $env:SECRET_KEY = 'local-phase2-synthetic-signing-key-never-for-deployment'
    $env:ALPA_HOSTED_SECURITY = 'false'
    $env:ALPA_DEPLOYMENT_PREVIEW = 'false'
    $env:PAYSTACK_TEST_WALLET_CREDIT_ENABLED = 'false'
    $env:TOPIFY_SANDBOX_ENABLED = 'false'
    $env:BIGISUB_CATALOGUE_AUTO_SYNC_ENABLED = 'false'
    $env:BIGISUB_LIVE_DISPATCH_ENABLED = 'false'
    $env:BIGISUB_PURCHASES_ENABLED = 'false'
    $env:BIGISUB_LOW_BALANCE_THRESHOLD_KOBO = '0'
    $env:ALPA_CRON_BIGISUB_READBACK = 'false'
    $env:TOPIFY_TEST_WALLET_CREDIT_ENABLED = 'false'
    $env:NGN_BYTID_REQUIRED = 'false'
    $env:PAYSTACK_SECRET_KEY = 'sk_test_synthetic_phase2_only'
    $env:PAYSTACK_PUBLIC_KEY = 'pk_test_synthetic_phase2_only'
    $env:TOPIFY_SECRET_KEY = 'sk_test_synthetic_phase2_only'
    $env:TOPIFY_WEBHOOK_SECRET = 'synthetic-phase2-topify-webhook-secret'
    $env:CHANGENOW_BASE_URL = 'https://api.changenow.io'
    $env:CHANGENOW_API_KEY = 'synthetic-phase2-changenow-key'
    $env:CHANGENOW_LIVE_ENABLED = 'false'
    $env:CHANGENOW_WEBHOOK_ALLOW_UNSIGNED = 'true'
    $env:CHANGENOW_WEBHOOK_SECRET = ''
    $env:BYTID_ENVIRONMENT = 'live'
    $env:BYTID_API_KEY = 'uvk_live_synthetic_phase2_fixture'
    $env:BYTID_WEBHOOK_SECRET = 'synthetic-phase2-bytid-webhook-secret'
    $env:LEGACY_OPENING_FIXTURE_ENABLED = 'true'
    $env:MONNIFY_WITHDRAWALS_ENABLED = 'true'
    $env:MONNIFY_SECRET_KEY = 'synthetic-phase2-monnify-signing-secret'
    if ($Suite -eq 'Unit') {
        # Unit tests that instantiate Settings(_env_file=None) assert secure defaults.
        # Their own test methods opt into synthetic provider settings explicitly.
        $env:MONNIFY_WITHDRAWALS_ENABLED = 'false'
        $env:MONNIFY_SECRET_KEY = ''
        $env:LEGACY_OPENING_FIXTURE_ENABLED = 'false'
        $env:BYTID_API_KEY = ''
        $env:BYTID_WEBHOOK_SECRET = ''
        $env:PAYSTACK_SECRET_KEY = ''
        $env:PAYSTACK_PUBLIC_KEY = ''
        $env:TOPIFY_SECRET_KEY = ''
        $env:TOPIFY_WEBHOOK_SECRET = ''
        $env:CHANGENOW_API_KEY = ''
        $env:CHANGENOW_WEBHOOK_ALLOW_UNSIGNED = 'false'
    }
    if ($Suite -eq 'Integration') {
        $env:PHASE2_TEST_PATTERN = 'test_phase2.py'
        $env:PHASE2_TEST_EXCLUDE = ''
    } elseif ($Suite -eq 'Unit') {
        $env:PHASE2_TEST_PATTERN = 'test*.py'
        $env:PHASE2_TEST_EXCLUDE = 'test_phase2.'
    } else {
        $env:PHASE2_TEST_PATTERN = 'test*.py'
        $env:PHASE2_TEST_EXCLUDE = ''
    }
    $env:PHASE2_TEST_NAME = $TestName

    # Make sure the URL being passed to Python is exactly the intended loopback database.
    $builder = [Uri]$testUrl.Replace('postgresql+psycopg2:', 'postgresql:')
    if ($builder.Host -ne '127.0.0.1' -or $builder.AbsolutePath.TrimStart('/') -ne $database -or $database -notlike 'phase2_test_*') {
        throw 'Refusing test run: generated database URL did not pass isolation checks.'
    }

    if (-not [string]::IsNullOrWhiteSpace($PythonExecutable)) {
        $python = (Resolve-Path -LiteralPath $PythonExecutable).Path
    } else {
        $python = Join-Path $repo '.venv312\Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $python)) { $python = 'python' }
    }
    $env:ALPA_TEST_PROJECT_ROOT = $repo
    Write-Host "Running $Suite suite against a fresh isolated PostgreSQL database ($database) on 127.0.0.1:$hostPort. Credentials are hidden." -ForegroundColor Cyan
    & $python (Join-Path $PSScriptRoot 'run_phase2_tests.py')
    if ($LASTEXITCODE -ne 0) { throw "Phase 2 $Suite tests failed with exit code $LASTEXITCODE. Database '$database' is retained for diagnosis." }
    Write-Host "Tests passed. Disposable database '$database' remains available for inspection; no database was dropped." -ForegroundColor Green
}
finally {
    # Restore the caller environment. The unique synthetic database is retained for diagnosis.
    foreach ($name in $ownedEnvironmentNames) {
        $prior = $previousEnvironment[$name]
        if ($prior.Present) { Set-Item "Env:$name" $prior.Value }
        else { Remove-Item "Env:$name" -ErrorAction SilentlyContinue }
    }
}
