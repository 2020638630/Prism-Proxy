param(
    [Parameter(Mandatory = $true)][string]$ProjectRoot,
    [Parameter(Mandatory = $true)][ValidateRange(1, 65535)][int]$Port
)
$ErrorActionPreference = 'Stop'
try {
    $root = [IO.Path]::GetFullPath($ProjectRoot)
    $scriptPath = Join-Path $root 'prism_gateway.py'
    $venvPython = Join-Path $root '.venv\Scripts\python.exe'
    $pidFile = Join-Path $root 'logs\proxy.pid'
    $listenerIds = @(& netstat -ano | ForEach-Object {
        if ($_ -match ('^\s*TCP\s+\S+:' + $Port + '\s+\S+\s+LISTENING\s+(\d+)\s*$')) {
            [int]$Matches[1]
        }
    } | Select-Object -Unique)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot query listening ports.' }
    $candidateIds = @($listenerIds)
    if (Test-Path -LiteralPath $pidFile) {
        $savedId = 0
        if ([int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$savedId)) {
            $candidateIds += $savedId
        }
    }
    $owned = @()
    foreach ($candidateId in ($candidateIds | Select-Object -Unique)) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $candidateId"
        if (-not $proc) { continue }
        $command = [string]$proc.CommandLine
        $tokens = @([regex]::Matches($command, '"([^"]*)"|(\S+)') | ForEach-Object {
            if ($_.Groups[1].Success) { $_.Groups[1].Value } else { $_.Groups[2].Value }
        })
        # Only the script argument counts; a filename passed to another program does not.
        $scriptArgument = if ($tokens.Count -ge 2) { $tokens[1] } else { '' }
        $isOurs = $proc.Name -in @('python.exe', 'pythonw.exe') -and (
            $scriptArgument -eq $scriptPath -or (
                $proc.ExecutablePath -eq $venvPython -and $scriptArgument -eq 'prism_gateway.py'
            )
        )
        if (-not $isOurs) {
            if ($candidateId -in $listenerIds) {
                throw "Port $Port belongs to another or unverified process (PID $candidateId); refusing to stop it."
            }
            continue
        }
        $owned += $proc
    }
    foreach ($proc in $owned) {
        Stop-Process -Id $proc.ProcessId -Force
        Write-Output ("Stopped proxy PID " + $proc.ProcessId)
    }
    foreach ($proc in $owned) {
        Wait-Process -Id $proc.ProcessId -Timeout 10 -ErrorAction SilentlyContinue
        if (Get-Process -Id $proc.ProcessId -ErrorAction SilentlyContinue) {
            throw "Process $($proc.ProcessId) has not exited."
        }
    }
    if (Test-Path -LiteralPath $pidFile) { Remove-Item -LiteralPath $pidFile }
    if ($owned.Count -eq 0) { Write-Output 'No verified project proxy is running.' }
    exit 0
} catch {
    Write-Error $_ -ErrorAction Continue
    exit 1
}
