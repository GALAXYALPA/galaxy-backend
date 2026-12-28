param(
    [switch]$SkipRedisCheck,
    [switch]$PaymentSandbox,
    [switch]$BigisubCatalogueReadOnly
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Python = Join-Path $ProjectRoot '.venv312\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python)) {
    throw 'Python 3.12 environment .venv312 is missing.'
}

$DatabaseName = 'alpa_galaxy_local'
$DatabaseUser = 'alpa_local_user'
$DatabaseHost = '127.0.0.1'
$DatabasePort = 5432
$securePassword = Read-Host "Password for local PostgreSQL user $DatabaseUser" -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($securePassword)
try {
    $plainPassword = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
    $escapedUser = [Uri]::EscapeDataString($DatabaseUser)
    $escapedPassword = [Uri]::EscapeDataString($plainPassword)
    $env:DATABASE_URL = "postgresql+psycopg2://${escapedUser}:${escapedPassword}@${DatabaseHost}:${DatabasePort}/${DatabaseName}"
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
    $plainPassword = $null
    $securePassword.Dispose()
}

# Force a local-only process configuration. No production .env file is edited.
$randomBytes = [byte[]]::new(32)
$randomGenerator = [Security.Cryptography.RandomNumberGenerator]::Create()
try { $randomGenerator.GetBytes($randomBytes) }
finally { $randomGenerator.Dispose() }
$env:SECRET_KEY = [BitConverter]::ToString($randomBytes).Replace('-', '').ToLowerInvariant()
[Array]::Clear($randomBytes, 0, $randomBytes.Length)
$env:DEBUG = 'true'
$env:ALPA_HOSTED_SECURITY = 'false'
$env:ALPA_DEPLOYMENT_PREVIEW = 'false'
$env:ALPA_CORS_ORIGINS = 'http://localhost:3000,http://127.0.0.1:3000'
$env:ALPA_TRUSTED_HOSTS = 'localhost,127.0.0.1,testserver'
$env:FRONTEND_URL = 'http://localhost:3000'
$env:REDIS_URL = 'redis://127.0.0.1:6379/0'
$env:SUPPORT_ATTACHMENTS_ENABLED = 'false'
$env:ACCOUNTING_POSTING_ENABLED = 'false'
$env:REFERRALS_MONETARY_ENABLED = 'false'
$env:PAYSTACK_ENABLED = 'false'
$env:PAYSTACK_LIVE_ENABLED = 'false'
$env:PAYSTACK_DVA_ENABLED = 'false'
$env:PAYSTACK_WITHDRAWALS_ENABLED = 'false'
$env:MONNIFY_WITHDRAWALS_ENABLED = 'false'
$env:TOPIFY_SANDBOX_ENABLED = 'false'
$env:BIGISUB_PURCHASES_ENABLED = 'false'
$env:BIGISUB_LIVE_DISPATCH_ENABLED = 'false'
$env:BIGISUB_VERIFIED_SERVICES = ''
$env:CHANGENOW_LIVE_ENABLED = 'false'
$env:CHANGENOW_WEBHOOK_ALLOW_UNSIGNED = 'false'
$env:LEGACY_OPENING_FIXTURE_ENABLED = 'false'
$env:RAILWAY_ENVIRONMENT_ID = ''
$env:RAILWAY_PUBLIC_DOMAIN = ''
$verificationExitCode = 0

# Override all provider credentials inherited from the caller or read from .env.
@(
    'PAYSTACK_SECRET_KEY','PAYSTACK_PUBLIC_KEY','PAYSTACK_WEBHOOK_SECRET',
    'TOPIFY_SECRET_KEY','TOPIFY_WEBHOOK_SECRET',
    'MONNIFY_API_KEY','MONNIFY_SECRET_KEY','MONNIFY_CONTRACT_CODE',
    'BTPASS_BASE_URL','BTPASS_API_KEY','BYTID_API_KEY','BYTID_WEBHOOK_SECRET',
    'CHANGENOW_API_KEY','CHANGENOW_WEBHOOK_SECRET','CRYPTO_API_BASE_URL','CRYPTO_API_KEY',
    'BIGISUB_MERCHANT_PIN','BIGISUB_VOUCHER_KEY',
    'SMTP_HOST','SMTP_USERNAME','SMTP_PASSWORD','SMTP_FROM_EMAIL'
) | ForEach-Object { Set-Item -Path "Env:$_" -Value '' }

if ($BigisubCatalogueReadOnly) {
    # Remove only inherited values so Pydantic can read the existing local .env.
    # Provider purchases remain explicitly disabled and all other provider
    # credentials remain blank in this process.
    Remove-Item Env:BIGISUB_API_KEY -ErrorAction SilentlyContinue
    Remove-Item Env:BIGISUB_BASE_URL -ErrorAction SilentlyContinue
    $env:BIGISUB_PURCHASES_ENABLED = 'false'
    $env:BIGISUB_LIVE_DISPATCH_ENABLED = 'false'
    $env:BIGISUB_VERIFIED_SERVICES = ''
    Write-Host 'BigiSub catalogue-only mode selected. Existing local configuration may perform documented catalogue GETs; purchases remain disabled.' -ForegroundColor Yellow
}
else {
    Set-Item -Path 'Env:BIGISUB_API_KEY' -Value ''
    Set-Item -Path 'Env:BIGISUB_BASE_URL' -Value ''
}

# Optional Paystack sandbox mode is opt-in and accepts only test credentials.
# Values are entered privately and exist only in this launcher process and its
# child backend process. Live keys are rejected before Uvicorn starts.
if ($PaymentSandbox) {
    $secretSecure = Read-Host 'Paystack TEST secret key (hidden)' -AsSecureString
    $secretPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secretSecure)
    try { $paystackTestKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretPtr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($secretPtr); $secretSecure.Dispose() }

    $publicSecure = Read-Host 'Paystack TEST public key (hidden)' -AsSecureString
    $publicPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($publicSecure)
    try { $paystackPublicKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($publicPtr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($publicPtr); $publicSecure.Dispose() }

    if (-not $paystackTestKey.StartsWith('sk_test_', [StringComparison]::Ordinal) -or
        -not $paystackPublicKey.StartsWith('pk_test_', [StringComparison]::Ordinal)) {
        $paystackTestKey = $null
        $paystackPublicKey = $null
        throw 'Payment sandbox requires Paystack sk_test_ and pk_test_ credentials. Live credentials are rejected.'
    }
    $env:PAYSTACK_SECRET_KEY = $paystackTestKey
    $env:PAYSTACK_PUBLIC_KEY = $paystackPublicKey
    $env:PAYSTACK_ENABLED = 'true'
    $env:PAYSTACK_LIVE_ENABLED = 'false'
    $env:PAYSTACK_DVA_ENABLED = 'false'
    $env:PAYSTACK_WITHDRAWALS_ENABLED = 'false'
    $env:ACCOUNTING_POSTING_ENABLED = 'false'
    $paystackTestKey = $null
    $paystackPublicKey = $null
}

Push-Location $ProjectRoot
try {
    $Verifier = Join-Path $ProjectRoot 'scripts\verify_local_environment.py'
    if (-not (Test-Path -LiteralPath $Verifier)) {
        throw 'Local environment verifier is missing.'
    }
    $verifyArgs = @($Verifier)
    if ($SkipRedisCheck) { $verifyArgs += '--skip-redis' }
    & $Python @verifyArgs
    $verificationExitCode = $LASTEXITCODE
    if ($verificationExitCode -ne 0) { throw 'Local environment verification failed. Backend was not started.' }

    Write-Host 'Starting local FastAPI on http://127.0.0.1:8000. Live financial capabilities are disabled.' -ForegroundColor Green
    & $Python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
}
catch {
    if ($verificationExitCode -eq 3) {
        Write-Host 'Database identity mismatch. Review the expected/actual fields printed above. No Docker startup advice is relevant, and the backend remains stopped.' -ForegroundColor Red
        throw
    }
    if ($verificationExitCode -notin @(2, 4)) { throw }
    $docker = Get-Command docker.exe -ErrorAction SilentlyContinue
    $daemonAvailable = $false
    if ($docker) {
        & $docker.Source info --format '{{.ServerVersion}}' *> $null
        $daemonAvailable = ($LASTEXITCODE -eq 0)
    }
    if (-not $daemonAvailable) {
        $desktop = Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop\Docker Desktop.exe'
        Write-Host ''
        if (Test-Path -LiteralPath $desktop) {
            Write-Host "Docker Desktop is installed but its engine is not available. Start it with:`nStart-Process -FilePath '$desktop'" -ForegroundColor Yellow
        }
        else {
            Write-Host 'Docker Desktop is not available. Start your locally installed PostgreSQL and Redis services, or install/start Docker Desktop using your approved workstation process. This launcher does not create or reset databases.' -ForegroundColor Yellow
        }
    }
    else {
        Write-Host 'Docker Desktop is running. Start the existing local PostgreSQL/Redis services and retry. No database was created or modified.' -ForegroundColor Yellow
    }
    throw
}
finally {
    Pop-Location
    $env:DATABASE_URL = $null
    $env:SECRET_KEY = $null
    @('PAYSTACK_SECRET_KEY','PAYSTACK_PUBLIC_KEY','PAYSTACK_WEBHOOK_SECRET',
      'TOPIFY_SECRET_KEY','TOPIFY_WEBHOOK_SECRET') | ForEach-Object { Set-Item -Path "Env:$_" -Value '' }
    Set-Item -Path 'Env:BIGISUB_API_KEY' -Value ''
    Set-Item -Path 'Env:BIGISUB_MERCHANT_PIN' -Value ''
    Set-Item -Path 'Env:BIGISUB_VOUCHER_KEY' -Value ''
}
