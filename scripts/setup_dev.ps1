# 開発環境（.venv）を用意する。VS Code の F5 が起動前に毎回呼ぶ。
# 準備済みなら何もせずすぐ終わる。.venv が無い・壊れているときは作り、
# pyproject.toml が前回から変わっていれば依存を入れ直す。
$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $root '.venv'
$python = Join-Path $venv 'Scripts\python.exe'
$stamp = Join-Path $venv '.nodivra-dev-stamp'
$check = 'import sys; sys.exit(sys.version_info < (3, 11))'

function Stop-Setup([string]$message) {
    Write-Host "開発環境を準備できませんでした: $message" -ForegroundColor Red
    exit 1
}

function Test-Python([string]$exe, [string[]]$prefix) {
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { return $false }
    & $exe @prefix -c $check *> $null
    return $LASTEXITCODE -eq 0
}

$hash = (Get-FileHash (Join-Path $root 'pyproject.toml') -Algorithm SHA256).Hash
if (-not (Test-Python $python @())) {
    $found = $false
    foreach ($candidate in @(@('py', '-3'), @('python'))) {
        $exe = $candidate[0]
        $prefix = @($candidate | Select-Object -Skip 1)
        if (Test-Python $exe $prefix) {
            Write-Host '.venv を作成しています...'
            & $exe @prefix -m venv --clear $venv
            if ($LASTEXITCODE -ne 0) { Stop-Setup '.venv を作成できませんでした。' }
            $found = $true
            break
        }
    }
    if (-not $found) { Stop-Setup 'Python 3.11 以上が見つかりません。https://www.python.org/ から入れてください。' }
}

if ((Test-Path $stamp) -and ((Get-Content $stamp -Raw).Trim() -eq $hash)) { exit 0 }

Write-Host '依存パッケージを入れています（初回は数分かかります）...'
& $python -m pip install --disable-pip-version-check -e "$root[pdf,dev]"
if ($LASTEXITCODE -ne 0) { Stop-Setup '依存パッケージを入れられませんでした。上の表示を確認してください。' }
Set-Content -Path $stamp -Value $hash -Encoding ASCII
Write-Host '開発環境の準備ができました。'
