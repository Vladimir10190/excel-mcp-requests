param([string]$Python = 'python', [switch]$SkipLocalModel)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Push-Location -LiteralPath $PSScriptRoot
try {
    if (-not (Test-Path -LiteralPath '.venv/Scripts/python.exe')) {
        & $Python -m venv .venv
        if ($LASTEXITCODE) { throw 'Could not create the Python environment.' }
    }
    & '.venv/Scripts/python.exe' -m pip install --disable-pip-version-check -r requirements.txt
    if ($LASTEXITCODE) { throw 'Could not install Python dependencies. Use Python 3.12 or 3.13.' }
    if ($SkipLocalModel) { return }

    New-Item -ItemType Directory -Path '.runtime' -Force | Out-Null

    function Get-CheckedFile($Uri, $Target, $Sha256) {
        if ((Test-Path -LiteralPath $Target) -and
            ((Get-FileHash -LiteralPath $Target -Algorithm SHA256).Hash -eq $Sha256)) { return }
        $partial = "$Target.part"
        Write-Host "Downloading $Target"
        Invoke-WebRequest -Uri $Uri -OutFile $partial -UseBasicParsing -TimeoutSec 900
        if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $Sha256) {
            throw "SHA-256 verification failed: $Target"
        }
        Move-Item -LiteralPath $partial -Destination $Target -Force
    }

    if (-not (Test-Path -LiteralPath '.runtime/llama/llama-server.exe')) {
        Get-CheckedFile 'https://github.com/ggml-org/llama.cpp/releases/download/b12808/llama-b12808-bin-win-cpu-x64.zip' `
            '.runtime/llama.zip' '841E8AEA2FC265A40F81347AED57902343FBA12918B0EAB024AE8FABF91D770A'
        Expand-Archive -LiteralPath '.runtime/llama.zip' -DestinationPath '.runtime/llama' -Force
    }
    Get-CheckedFile 'https://huggingface.co/Qwen/Qwen3-1.7B-GGUF/resolve/90862c4b9d2787eaed51d12237eafdfe7c5f6077/Qwen3-1.7B-Q8_0.gguf' `
        '.runtime/Qwen3-1.7B-Q8_0.gguf' '061B54DAADE076B5D3362DAC252678D17DA8C68F07560BE70818CACE6590CB1A'
} finally {
    Pop-Location
}
