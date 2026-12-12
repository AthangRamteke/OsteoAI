<#
.SYNOPSIS
    Starts all OsteoAI components (Backend, ngrok tunnel, Frontend) in a single command.

.DESCRIPTION
    Launches:
      1. FastAPI Backend (127.0.0.1:8000 only - never on the LAN)
      2. ngrok tunnel (static domain kick-caloric-cough.ngrok-free.dev, request inspection OFF)
      3. React/Vite Frontend (port 5173)

    Mode (-Mode):
      auto         (default) production when the ngrok tunnel is started, development with -NoNgrok
      production   no auto-reload, no API docs, CORS = production Vercel origins only
      development  auto-reload, API docs, CORS also allows localhost; never allowed with ngrok

.EXAMPLE
    .\startup.ps1
    .\startup.ps1 -NoFrontend
    .\startup.ps1 -NoNgrok
    .\startup.ps1 -NoNgrok -Mode production
    .\startup.ps1 -Headless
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

$ErrorActionPreference = "Continue"

$rootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$backendDir = Join-Path $rootDir "backend"
$venvPython = Join-Path $backendDir ".venv\Scripts\python.exe"

# If environment variable overrides domain
if ($env:NGROK_DOMAIN) {
    $NgrokDomain = $env:NGROK_DOMAIN
}

# ----------------- RUN MODE (R1/R3/R4) -----------------
if ($Mode -eq "auto") {
    $Mode = if ($NoNgrok) { "development" } else { "production" }
}
if ($Mode -eq "development" -and -not $NoNgrok) {
    Write-Host "❌ Refusing to start: development mode must never be exposed through ngrok." -ForegroundColor Red
    Write-Host "   Use -Mode production for a public run, or add -NoNgrok for local development." -ForegroundColor Yellow
    exit 1
}
# Inherited by the backend process; read by backend/app/security.py.
$env:OSTEOAI_ENV = $Mode

# Backend always binds to loopback only. Auto-reload only in development.
$uvicornArgs = "-m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-server-header"
if ($Mode -eq "development") { $uvicornArgs += " --reload" }

function Test-BackendSafeForTunnel {
    # Every listener on 8000 must be loopback, and the backend must be in production
    # mode (API docs disabled -> /openapi.json returns 404).
    $listeners = @(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -eq 0) { return "nothing is listening on port 8000" }
    $exposed = @($listeners | Where-Object { $_.LocalAddress -notin @("127.0.0.1", "::1") })
    if ($exposed.Count -gt 0) { return "port 8000 is bound to a non-loopback address ($(($exposed.LocalAddress | Sort-Object -Unique) -join ', '))" }
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:8000/openapi.json" -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
        return "the backend is running in development mode (API docs are enabled, HTTP $($r.StatusCode))"
    } catch {
        $code = $null
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        if ($code -eq 404) { return $null }
        return "could not confirm production mode on port 8000 ($($_.Exception.Message))"
    }
}

function Write-Header {
    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host "                🦴 OsteoAI All-in-One Startup                " -ForegroundColor Cyan
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host ""
}

function Test-PortListening([int]$port) {
    try {
        $conns = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
        return ($conns.Count -gt 0)
    } catch {
        return $false
    }
}

function Wait-PortOnline([int]$port, [string]$label, [int]$timeoutSec = 10) {
    $elapsed = 0
    Write-Host -NoNewline "  ⏳ Waiting for $label (port $port) to be ready" -ForegroundColor DarkGray
    while ($elapsed -lt $timeoutSec) {
        if (Test-PortListening $port) {
            Write-Host " -> Ready! ✅" -ForegroundColor Green
            return $true
        }
        Start-Sleep -Milliseconds 600
        $elapsed += 0.6
        Write-Host -NoNewline "." -ForegroundColor DarkGray
    }
    Write-Host " -> Still initializing (check console window) ⚠️" -ForegroundColor Yellow
    return $false
}

function Find-Ngrok {
    $cmd = Get-Command ngrok -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }

    $candidates = @(
        "C:\Users\Athang\AppData\Local\Microsoft\WinGet\Packages\Ngrok.Ngrok_Microsoft.Winget.Source_8wekyb3d8bbwe\ngrok.exe",
        (Join-Path $env:LOCALAPPDATA "ngrok\ngrok.exe"),
        (Join-Path $env:ProgramFiles "ngrok\ngrok.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "ngrok\ngrok.exe")
    )

    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path)) {
            return $path
        }
    }

    $wingetDir = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
    if (Test-Path $wingetDir) {
        $found = Get-ChildItem -Path $wingetDir -Filter "ngrok.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) {
            return $found.FullName
        }
    }

    return $null
}

Write-Header

# 1. Check Python / Virtualenv
if (-not (Test-Path $venvPython)) {
    Write-Host "⚠️ Python venv not found at $venvPython" -ForegroundColor Yellow
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd) {
        $venvPython = $pyCmd.Source
        Write-Host "   Using system python: $venvPython" -ForegroundColor DarkGray
    } else {
        Write-Host "❌ Python executable could not be found. Please check backend\.venv." -ForegroundColor Red
        exit 1
    }
}

# 2. Check ngrok
$ngrokPath = Find-Ngrok

# ----------------- SERVICE LAUNCH -----------------

# (A) BACKEND
if (-not $NoBackend) {
    if (Test-PortListening 8000) {
        Write-Host "[1/3] Backend:" -ForegroundColor Cyan -NoNewline
        Write-Host " Already running on port 8000 ✅" -ForegroundColor Green
    } else {
        Write-Host "[1/3] Backend:" -ForegroundColor Cyan -NoNewline
        Write-Host " Launching FastAPI server (127.0.0.1:8000, $Mode mode)..." -ForegroundColor White

        $backendCmd = "title OsteoAI - Backend (Port 8000, $Mode) && cd /d `"$backendDir`" && `"$venvPython`" $uvicornArgs"
        if ($Headless) {
            Start-Process -FilePath $venvPython -ArgumentList $uvicornArgs -WorkingDirectory $backendDir -WindowStyle Hidden
        } else {
            Start-Process cmd.exe -ArgumentList "/c", "($backendCmd) || (echo. && echo [ERROR] Backend exited unexpectedly. && pause)"
        }
        Wait-PortOnline -port 8000 -label "Backend" -timeoutSec 30 | Out-Null
    }
} else {
    Write-Host "[1/3] Backend: Skipped (-NoBackend passed)" -ForegroundColor DarkGray
}

# (B) NGROK TUNNEL
if (-not $NoNgrok) {
    if (-not $ngrokPath) {
        Write-Host "[2/3] ngrok Tunnel:" -ForegroundColor Yellow -NoNewline
        Write-Host " ngrok.exe not found on system. Skipping public tunnel." -ForegroundColor Yellow
    } elseif (@(Get-Process ngrok -ErrorAction SilentlyContinue).Count -gt 0) {
        Write-Host "[2/3] ngrok Tunnel:" -ForegroundColor Cyan -NoNewline
        Write-Host " An ngrok process is already running - not starting another ✅" -ForegroundColor Green
    } elseif ($problem = Test-BackendSafeForTunnel) {
        Write-Host "[2/3] ngrok Tunnel:" -ForegroundColor Red -NoNewline
        Write-Host " NOT started: $problem." -ForegroundColor Red
        Write-Host "      Stop the backend (.\endup.ps1) and rerun .\startup.ps1 (production mode) to publish it." -ForegroundColor Yellow
    } else {
        Write-Host "[2/3] ngrok Tunnel:" -ForegroundColor Cyan -NoNewline
        Write-Host " Launching tunnel to domain $NgrokDomain (inspection off)..." -ForegroundColor White

        # R2: --inspect=false disables local request capture (no :4040 inspector).
        # R5: explicit loopback upstream - the tunnel can only reach the local FastAPI service.
        $upstream = "http://127.0.0.1:8000"
        $tunnelArg = if ($NgrokDomain) { "--url=$NgrokDomain --inspect=false $upstream" } else { "--inspect=false $upstream" }
        $ngrokCmd = "title OsteoAI - ngrok Tunnel && `"$ngrokPath`" http $tunnelArg"
        if ($Headless) {
            Start-Process -FilePath $ngrokPath -ArgumentList "http $tunnelArg" -WindowStyle Hidden
        } else {
            Start-Process cmd.exe -ArgumentList "/c", "($ngrokCmd) || (echo. && echo [ERROR] ngrok exited unexpectedly. && pause)"
        }
        # Inspection is off, so there is no :4040 port to wait for; check the process instead.
        Start-Sleep -Seconds 3
        if (@(Get-Process ngrok -ErrorAction SilentlyContinue).Count -gt 0) {
            Write-Host "  ✅ ngrok process running (check its window for 'online')" -ForegroundColor Green
        } else {
            Write-Host "  ⚠️ ngrok is not running - check its console window" -ForegroundColor Yellow
        }
    }
} else {
    Write-Host "[2/3] ngrok Tunnel: Skipped (-NoNgrok passed)" -ForegroundColor DarkGray
}

# (C) FRONTEND
if (-not $NoFrontend) {
    if (Test-PortListening 5173) {
        Write-Host "[3/3] Frontend:" -ForegroundColor Cyan -NoNewline
        Write-Host " Already running on port 5173 ✅" -ForegroundColor Green
    } else {
        Write-Host "[3/3] Frontend:" -ForegroundColor Cyan -NoNewline
        Write-Host " Launching Vite dev server (port 5173)..." -ForegroundColor White

        $frontendCmd = "title OsteoAI - Frontend (Port 5173) && cd /d `"$rootDir`" && npm run dev"
        if ($Headless) {
            Start-Process cmd.exe -ArgumentList "/c", "cd /d `"$rootDir`" && npm run dev" -WindowStyle Hidden
        } else {
            Start-Process cmd.exe -ArgumentList "/c", "($frontendCmd) || (echo. && echo [ERROR] Frontend exited unexpectedly. && pause)"
        }
        Wait-PortOnline -port 5173 -label "Frontend" -timeoutSec 20 | Out-Null
    }
} else {
    Write-Host "[3/3] Frontend: Skipped (-NoFrontend passed)" -ForegroundColor DarkGray
}

# ----------------- STATUS SUMMARY -----------------

Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "                🎉 OsteoAI Services Running!                 " -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  💻 Local Frontend:    " -NoNewline -ForegroundColor White
Write-Host "http://localhost:5173" -ForegroundColor Cyan
Write-Host "  ⚙️ Local Backend API:  " -NoNewline -ForegroundColor White
Write-Host "http://127.0.0.1:8000  ($Mode mode)" -ForegroundColor Cyan
if ($Mode -eq "development") {
    Write-Host "  📖 API Swagger Docs:  " -NoNewline -ForegroundColor White
    Write-Host "http://127.0.0.1:8000/docs" -ForegroundColor Cyan
}

if (-not $NoNgrok -and $ngrokPath) {
    Write-Host "  🌐 Public ngrok URL:  " -NoNewline -ForegroundColor White
    Write-Host "https://$NgrokDomain" -ForegroundColor Magenta
    Write-Host "  🔍 ngrok Inspector:   " -NoNewline -ForegroundColor White
    Write-Host "disabled (--inspect=false)" -ForegroundColor DarkCyan
}

Write-Host "  🚀 Live Vercel App:   " -NoNewline -ForegroundColor White
Write-Host "https://osteo-ai-ten.vercel.app" -ForegroundColor Yellow
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  Management Commands:" -ForegroundColor White
Write-Host "    - Stop all services:    " -NoNewline -ForegroundColor DarkGray
Write-Host ".\endup.bat   " -ForegroundColor Yellow -NoNewline
Write-Host "(or npm run endup)" -ForegroundColor DarkGray
Write-Host "    - Restart all services: " -NoNewline -ForegroundColor DarkGray
Write-Host ".\restart.bat " -ForegroundColor Cyan -NoNewline
Write-Host "(or npm run restart)" -ForegroundColor DarkGray
Write-Host "============================================================" -ForegroundColor Green
Write-Host ""
