# Starts the dashboard detached from this terminal (created by WMI), so it survives closing it.
$ErrorActionPreference = 'Stop'
if (Get-NetTCPConnection -LocalPort 8791 -State Listen -ErrorAction SilentlyContinue) {
    Write-Output 'Port 8791 is already in use: http://localhost:8791'; return
}
$python = (& python -c "import sys,pathlib;print(pathlib.Path(sys.executable).with_name('pythonw.exe'))").Trim()
$script = Join-Path $PSScriptRoot 'dashboard.py'
$made = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = "`"$python`" `"$script`""; CurrentDirectory = $PSScriptRoot }
if ($made.ReturnValue -ne 0) { throw "Could not start (code $($made.ReturnValue))" }
Write-Output "Started (process $($made.ProcessId)): http://localhost:8791"
