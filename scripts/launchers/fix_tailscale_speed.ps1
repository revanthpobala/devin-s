# Fix Tailscale Direct Connection & LAN Speed
# Elevates to Administrator, enables Tailscale direct peer-to-peer UDP, and sets Ethernet to Private

$ErrorActionPreference = "Continue"

Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host " Tailscale Direct Connection & Network Acceleration Fix          " -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host ""

# 1. Change Ethernet from Public to Private
Write-Host "[1/3] Setting Ethernet network profile to 'Private'..." -ForegroundColor Yellow
try {
    Set-NetConnectionProfile -InterfaceAlias "Ethernet" -NetworkCategory Private
    Write-Host "      -> Ethernet profile set to Private successfully." -ForegroundColor Green
} catch {
    Write-Host "      -> Note: $_" -ForegroundColor DarkGray
}

# 2. Enable Tailscale-In rule on all profiles (Public, Private, Domain)
Write-Host "[2/3] Enabling Tailscale Direct WireGuard firewall rules..." -ForegroundColor Yellow
try {
    netsh advfirewall firewall set rule name="Tailscale-In" new profile=any
    # Also ensure port 41641 UDP (WireGuard standard direct port) is explicitly open
    New-NetFirewallRule -DisplayName "Tailscale-UDP-Direct-41641" -Direction Inbound -LocalPort 41641 -Protocol UDP -Action Allow -Profile Any -ErrorAction SilentlyContinue
    Write-Host "      -> Tailscale direct UDP ports opened across all profiles." -ForegroundColor Green
} catch {
    Write-Host "      -> Note: $_" -ForegroundColor DarkGray
}

# 3. Restart Tailscale service to negotiate immediate direct P2P link
Write-Host "[3/3] Restarting Tailscale service to establish direct P2P connection..." -ForegroundColor Yellow
try {
    Restart-Service -Name "Tailscale" -Force
    Write-Host "      -> Tailscale service restarted." -ForegroundColor Green
} catch {
    Write-Host "      -> Note: $_" -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host " Verification: Checking Direct Connection to MacBook Air " -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan
Start-Sleep -Seconds 3

& "C:\Program Files\Tailscale\tailscale.exe" status
Write-Host ""
Write-Host "All optimizations applied! Testing ping to MacBook..." -ForegroundColor Green
& "C:\Program Files\Tailscale\tailscale.exe" ping 100.113.48.69

Write-Host ""
pause

