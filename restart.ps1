<#
.SYNOPSIS
    Restarts all OsteoAI services (Backend, ngrok tunnel, Frontend).

.DESCRIPTION
    Stops all currently running OsteoAI services using endup.ps1,
    waits for ports to be completely released, and boots them up fresh using startup.ps1.

.EXAMPLE
    .\restart.ps1
    .\restart.ps1 -NoFrontend
#>

[CmdletBinding()]
param (
    [switch]$NoFrontend,
    [switch]$NoNgrok,
    [switch]$NoBackend,
    [string]$NgrokDomain = "kick-caloric-cough.ngrok-free.dev",
    [ValidateSet("auto", "production", "development")]
    [string]$Mode = "auto",
    [switch]$Headless,
    [switch]$Help
)

if ($Help) {
    Get-Help $MyInvocation.MyCommand.Path -Full
    exit 0
}

$rootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$endupScript = Join-Path $rootDir "endup.ps1"
$startupScript = Join-Path $rootDir "startup.ps1"

Write-Host ""
Write-Host "============================================================" -ForegroundColor Magenta
Write-Host "                🔄 Restarting OsteoAI Stack                  " -ForegroundColor Magenta
Write-Host "============================================================" -ForegroundColor Magenta

# Step 1: Stop existing services
& $endupScript

Write-Host "  ⏳ Waiting 2 seconds for OS socket cleanup..." -ForegroundColor DarkGray
Start-Sleep -Seconds 2

# Step 2: Start services back up with forwarded parameters
$startupArgs = @{}
if ($NoFrontend) { $startupArgs["NoFrontend"] = $true }
if ($NoNgrok)    { $startupArgs["NoNgrok"] = $true }
if ($NoBackend)  { $startupArgs["NoBackend"] = $true }
if ($Headless)   { $startupArgs["Headless"] = $true }
if ($NgrokDomain) { $startupArgs["NgrokDomain"] = $NgrokDomain }
$startupArgs["Mode"] = $Mode

& $startupScript @startupArgs
