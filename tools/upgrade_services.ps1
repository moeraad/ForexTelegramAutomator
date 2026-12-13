# CopyTrades - stop and restart this install's services around an upgrade.
#
# Run by the installer (CopyTrades.iss). A running service keeps the app's
# files locked, so they must be stopped before the files are replaced.
#
#   List   write the running CT-* services of this install to ListFile
#          (no admin needed)
#   Stop   stop the services named in ListFile          (needs admin)
#   Start  start the services named in ListFile         (needs admin)
#
# Exit code 0 = done, 1 = at least one service did not stop or start.

param(
    [Parameter(Mandatory)][ValidateSet("List", "Stop", "Start")][string]$Action,
    [Parameter(Mandatory)][string]$ListFile,
    [string]$AppDir
)

$ErrorActionPreference = "Stop"

if ($Action -eq "List") {
    $prefix = $AppDir.TrimEnd('\') + '\'
    $names = @(
        Get-Service -Name "CT-*" -ErrorAction SilentlyContinue |
            Where-Object { "$($_.Status)" -ne "Stopped" } |
            Where-Object {
                # NSSM records the program it runs here. A service running
                # something outside this install holds none of its files.
                $p = Get-ItemProperty -ErrorAction SilentlyContinue `
                    "HKLM:\SYSTEM\CurrentControlSet\Services\$($_.Name)\Parameters"
                $p -and "$($p.Application)".StartsWith($prefix, "OrdinalIgnoreCase")
            } |
            ForEach-Object { $_.Name }
    )
    Set-Content -LiteralPath $ListFile -Value $names -Encoding ascii
    exit 0
}

$failed = $false
foreach ($name in @(Get-Content -LiteralPath $ListFile | Where-Object { $_ })) {
    try {
        # Both cmdlets wait for the service to reach the new state.
        if ($Action -eq "Stop") { Stop-Service -Name $name -Force }
        else { Start-Service -Name $name }
    } catch {
        $failed = $true
    }
}
if ($failed) { exit 1 }
exit 0
