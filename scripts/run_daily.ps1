<#
KRX Open API 일일 배치 래퍼 (Windows 작업 스케줄러용)

  run_daily.ps1                              # 어제까지 최근 7일 중 빠진 영업일 수집
  run_daily.ps1 -BaseDate 20261211           # 기준일 하루 (재수집·백필)
  run_daily.ps1 -StartDate 20261201 -EndDate 20261211

- 중복 실행 차단: 이름 있는 mutex (프로세스가 죽으면 자동 해제)
- 로그: logs\batch\krx_batch_<실행일>.log (UTF-8), 90일 지난 로그 삭제
- 종료 코드: 0 성공 / 1 실패 / 2 인자 오류 (batch.py 코드를 그대로 전달)
#>
[CmdletBinding()]
param(
    [ValidatePattern('^\d{8}$')][string]$BaseDate,
    [ValidatePattern('^\d{8}$')][string]$StartDate,
    [ValidatePattern('^\d{8}$')][string]$EndDate,
    [ValidateRange(1, 60)][int]$Lookback = 7,
    [string]$Python = $env:KRX_PYTHON,
    [int]$LogRetentionDays = 90
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root   = Split-Path -Parent $PSScriptRoot
$LogDir = Join-Path $Root 'logs\batch'
$Log    = Join-Path $LogDir ('krx_batch_{0:yyyyMMdd}.log' -f (Get-Date))
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Write-Log([string]$Level, [string]$Msg) {
    $line = '{0:yyyy-MM-dd HH:mm:ss},000 [{1}] wrapper: {2}' -f (Get-Date), $Level, $Msg
    Add-Content -LiteralPath $Log -Value $line -Encoding UTF8
    Write-Host $line
}

$mutex = New-Object System.Threading.Mutex($false, 'Global\KRX_OpenAPI_DailyBatch')
$owned = $false
$code = 1
try {
    try { $owned = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
    if (-not $owned) { throw [System.InvalidOperationException]'이전 배치가 실행 중 — 이번 실행은 건너뜀' }
    if ($EndDate -and -not $StartDate) { throw '-EndDate 는 -StartDate 와 함께 사용' }

    if (-not $Python) {
        $cmd = Get-Command python.exe -All -ErrorAction SilentlyContinue |
               Where-Object { $_.Source -notlike '*\WindowsApps\*' } | Select-Object -First 1
        if (-not $cmd) { throw 'python.exe 를 찾지 못함 (-Python 또는 KRX_PYTHON 지정)' }
        $Python = $cmd.Source
    }

    $pyArgs = @((Join-Path $Root 'batch.py'), '--log-file', $Log)
    if ($BaseDate)      { $pyArgs += @('--date', $BaseDate) }
    elseif ($StartDate) { $pyArgs += @('--start', $StartDate); if ($EndDate) { $pyArgs += @('--end', $EndDate) } }
    else                { $pyArgs += @('--lookback', $Lookback) }

    Write-Log 'INFO' ("시작: {0} {1}" -f $Python, ($pyArgs -join ' '))
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PYTHONUTF8 = '1'
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    Push-Location $Root
    try {
        & $Python @pyArgs | Out-Host
        $code = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    Write-Log ($(if ($code -eq 0) { 'INFO' } else { 'ERROR' })) "종료 코드 $code"

    Get-ChildItem -LiteralPath $LogDir -Filter 'krx_batch_*.log' |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$LogRetentionDays) } |
        Remove-Item -Force
}
catch [System.InvalidOperationException] {
    Write-Log 'WARNING' $_.Exception.Message   # 중복 실행: 실패로 보지 않음
    $code = 0
}
catch {
    Write-Log 'ERROR' $_.Exception.Message
    $code = 1
}
finally {
    if ($owned) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
exit $code
