# Creates the desktop shortcut (custom icon, no console window).
# Run:  powershell -ExecutionPolicy Bypass -File make_shortcut.ps1
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = (Get-Command python -ErrorAction Stop).Source
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { throw "pythonw.exe not found next to $py" }
$desktop = [Environment]::GetFolderPath("Desktop")
$name = [string]::Join("", [char[]](0x53D1, 0x5E03, 0x52A9, 0x624B))
$lnk = Join-Path $desktop "$name.lnk"
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($lnk)
$s.TargetPath = $pyw
$s.Arguments = "`"$root\launcher.pyw`""
$s.WorkingDirectory = $root
$s.IconLocation = "$root\static\ship.ico,0"
$s.WindowStyle = 7
$s.Save()
Write-Output "created: $lnk"
