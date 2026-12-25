# Stops only this dashboard's own python processes.
$script = Join-Path $PSScriptRoot 'dashboard.py'
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*$script*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Output "Stopped process $($_.ProcessId)" }
