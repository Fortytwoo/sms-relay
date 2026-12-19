[CmdletBinding()]
param(
    [switch] $Unsigned,
    [switch] $TestSigning,
    [string] $AndroidSdk = $env:ANDROID_HOME,
    [string] $BuildToolsVersion = '36.0.0'
)

$ErrorActionPreference = 'Stop'
if ($Unsigned -and $TestSigning) {
    throw 'Choose either -Unsigned or -TestSigning.'
}
if (-not $AndroidSdk) { $AndroidSdk = $env:ANDROID_SDK_ROOT }
if (-not $AndroidSdk) { throw 'Set ANDROID_HOME or supply -AndroidSdk.' }

$projectRoot = $PSScriptRoot
$androidJar = Join-Path $AndroidSdk 'platforms\android-34\android.jar'
$buildTools = Join-Path $AndroidSdk "build-tools\$BuildToolsVersion"
$d8Jar = Join-Path $buildTools 'lib\d8.jar'
$signerJar = Join-Path $buildTools 'lib\apksigner.jar'
$aapt = Join-Path $buildTools 'aapt2.exe'
$zipalign = Join-Path $buildTools 'zipalign.exe'
$required = @($androidJar, $d8Jar, $aapt, $zipalign)
if (-not $Unsigned) { $required += $signerJar }
foreach ($tool in $required) {
    if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) { throw "Missing SDK file: $tool" }
}

$manifestPath = Join-Path $projectRoot 'AndroidManifest.xml'
[xml]$xml = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8
$androidNamespace = 'http://schemas.android.com/apk/res/android'
$version = $xml.manifest.GetAttribute('versionName', $androidNamespace)
$versionCode = $xml.manifest.GetAttribute('versionCode', $androidNamespace)
$minSdk = $xml.manifest.'uses-sdk'.GetAttribute('minSdkVersion', $androidNamespace)
$moduleProperties = Join-Path $projectRoot 'magisk\module.prop'
$metadata = Get-Content -LiteralPath $moduleProperties -Encoding UTF8
if ($metadata -cnotcontains "version=$version" -or $metadata -cnotcontains "versionCode=$versionCode") {
    throw 'The Magisk and Android manifest versions must match.'
}

$runId = [guid]::NewGuid().ToString('N')
$variant = if ($Unsigned) { 'unsigned' } elseif ($TestSigning) { 'test' } else { 'release' }
if ($variant -eq 'release') {
    # Never create a substitute key when the upgrade identity is missing.
    $expectedCert = $env:SMS_OUTBOX_CERT_SHA256 -replace '[:\s]', ''
    if ($expectedCert -notmatch '^[0-9A-Fa-f]{64}$') {
        throw 'Set SMS_OUTBOX_CERT_SHA256 to the approved signing certificate SHA-256 digest.'
    }
    if (-not $env:SMS_OUTBOX_STORE_PASSWORD -or -not $env:SMS_OUTBOX_KEY_PASSWORD) {
        throw 'Set SMS_OUTBOX_STORE_PASSWORD and SMS_OUTBOX_KEY_PASSWORD in the signing environment.'
    }
    $keystore = $env:SMS_OUTBOX_KEYSTORE
    if (-not $keystore) { $keystore = Join-Path $projectRoot 'signing\sms-reliable-outbox.jks' }
    if (-not (Test-Path -LiteralPath $keystore -PathType Leaf)) {
        throw 'Missing release keystore. Restore the original or set SMS_OUTBOX_KEYSTORE.'
    }
    $keyAlias = $env:SMS_OUTBOX_KEY_ALIAS
    if (-not $keyAlias) { $keyAlias = 'sms-reliable-outbox' }
    $storePassName = 'SMS_OUTBOX_STORE_PASSWORD'
    $keyPassName = 'SMS_OUTBOX_KEY_PASSWORD'
}

# A clean work directory per run leaves previous builds and other tasks untouched.
$buildBase = Join-Path $projectRoot 'build'
if ((Test-Path -LiteralPath $buildBase) -and
        ((Get-Item -LiteralPath $buildBase -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Refusing to build through a link or junction.'
}
$buildRoot = Join-Path $buildBase "$variant-$runId"
New-Item -ItemType Directory -Path $buildRoot | Out-Null
$classes = Join-Path $buildRoot 'classes'
$testClasses = Join-Path $buildRoot 'test-classes'
$dex = Join-Path $buildRoot 'dex'
$dist = Join-Path $buildRoot 'dist'
foreach ($path in @($classes, $testClasses, $dex, $dist)) {
    New-Item -ItemType Directory -Path $path | Out-Null
}

Write-Output '=== run policy tests ==='
$backoffSource = Join-Path $projectRoot 'src\main\java\com\fortytwoo\smsoutbox\BackoffPolicy.java'
$testSource = Join-Path $projectRoot 'src\test\java\com\fortytwoo\smsoutbox\BackoffPolicyTest.java'
& javac -encoding UTF-8 -source 8 -target 8 -Xlint:-options -d $testClasses $backoffSource $testSource
if ($LASTEXITCODE -ne 0) { throw 'Test compilation failed' }
& java -cp $testClasses com.fortytwoo.smsoutbox.BackoffPolicyTest
if ($LASTEXITCODE -ne 0) { throw 'Policy tests failed' }

Write-Output '=== compile Android application ==='
$sources = @(Get-ChildItem -LiteralPath (Join-Path $projectRoot 'src\main\java') -Recurse -Filter '*.java' | ForEach-Object FullName)
& javac -encoding UTF-8 -source 8 -target 8 -Xlint:-options -cp $androidJar -d $classes $sources
if ($LASTEXITCODE -ne 0) { throw 'Android compilation failed' }

$programJar = Join-Path $buildRoot 'program.jar'
& jar cf $programJar -C $classes .
if ($LASTEXITCODE -ne 0) { throw 'Class packaging failed' }

Write-Output '=== create DEX ==='
& java -XX:ActiveProcessorCount=2 -Xmx512m -cp $d8Jar com.android.tools.r8.D8 --min-api $minSdk --lib $androidJar --output $dex $programJar
if ($LASTEXITCODE -ne 0) { throw 'D8 failed' }

Write-Output '=== package APK ==='
$resourceApk = Join-Path $buildRoot 'resources.apk'
& $aapt link -o $resourceApk -I $androidJar --manifest $manifestPath --auto-add-overlay
if ($LASTEXITCODE -ne 0) { throw 'aapt2 link failed' }
& jar uf $resourceApk -C $dex classes.dex
if ($LASTEXITCODE -ne 0) { throw 'Unable to add classes.dex' }

$alignedApk = Join-Path $buildRoot 'aligned.apk'
& $zipalign 4 $resourceApk $alignedApk
if ($LASTEXITCODE -ne 0) { throw 'zipalign failed' }
& $zipalign -c 4 $alignedApk
if ($LASTEXITCODE -ne 0) { throw 'Alignment verification failed' }
if ($Unsigned) {
    $unsignedApk = Join-Path $dist "sms-reliable-outbox-v$version-unsigned.apk"
    Move-Item -LiteralPath $alignedApk -Destination $unsignedApk
    Write-Output "path=$unsignedApk"
    Write-Output "sha256=$((Get-FileHash -LiteralPath $unsignedApk -Algorithm SHA256).Hash.ToLowerInvariant())"
    return
}

Write-Output "=== sign and verify $variant APK ==="
$candidate = Join-Path $buildRoot 'candidate.apk'
try {
    if ($TestSigning) {
        $keystore = Join-Path $buildRoot 'ephemeral.p12'
        $keyAlias = 'test-only'
        $storePassName = "SMS_OUTBOX_TEMP_$runId"
        $keyPassName = $storePassName
        [Environment]::SetEnvironmentVariable($storePassName, [guid]::NewGuid().ToString('N'))
        $testKeyArgs = @(
            '-genkeypair', '-keystore', $keystore, '-storetype', 'PKCS12',
            '-storepass:env', $storePassName, '-alias', $keyAlias,
            '-keyalg', 'RSA', '-keysize', '2048', '-validity', '30',
            '-dname', 'CN=SMS Outbox Local Test Only', '-noprompt'
        )
        & keytool @testKeyArgs
        if ($LASTEXITCODE -ne 0) { throw 'Test key generation failed' }
    }
    $signArgs = @(
        'sign', '--ks', $keystore, '--ks-key-alias', $keyAlias,
        '--ks-pass', "env:$storePassName", '--key-pass', "env:$keyPassName",
        '--v4-signing-enabled', 'false', '--out', $candidate, $alignedApk
    )
    & java -jar $signerJar @signArgs
    if ($LASTEXITCODE -ne 0) { throw 'APK signing failed' }
} finally {
    if ($TestSigning) {
        [Environment]::SetEnvironmentVariable($storePassName, $null)
        if (Test-Path -LiteralPath $keystore -PathType Leaf) {
            Remove-Item -LiteralPath $keystore -Force
        }
    }
}
$verification = & java -jar $signerJar verify --verbose --print-certs $candidate
if ($LASTEXITCODE -ne 0) { throw 'APK verification failed' }
$certs = @($verification | ForEach-Object {
    if ($_ -match '^Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})$') { $Matches[1] }
})
if ($certs.Count -ne 1 -or (-not $TestSigning -and $certs[0] -ne $expectedCert)) {
    Remove-Item -LiteralPath $candidate -Force
    throw 'Unexpected APK signing certificate. No distribution files created.'
}
Write-Output "certificate_sha256=$($certs[0])"
$suffix = if ($TestSigning) { '-test' } else { '' }
$signedApk = Join-Path $dist "sms-reliable-outbox-v$version$suffix.apk"
Move-Item -LiteralPath $candidate -Destination $signedApk
Write-Output "path=$signedApk"
Write-Output "sha256=$((Get-FileHash -LiteralPath $signedApk -Algorithm SHA256).Hash.ToLowerInvariant())"

Write-Output '=== package Magisk systemizer payload ==='
$moduleZip = Join-Path $dist "sms-reliable-outbox-systemizer-v$version$suffix.zip"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::Open($moduleZip, [IO.Compression.ZipArchiveMode]::Create)
try {
    [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $moduleProperties, 'module.prop') | Out-Null
    $entry = 'system/priv-app/SmsReliableOutbox/SmsReliableOutbox.apk'
    [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $signedApk, $entry) | Out-Null
} finally {
    $archive.Dispose()
}
Write-Output "module_path=$moduleZip"
Write-Output "module_sha256=$((Get-FileHash -LiteralPath $moduleZip -Algorithm SHA256).Hash.ToLowerInvariant())"
