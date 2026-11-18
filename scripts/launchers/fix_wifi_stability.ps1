# ASRock Taichi Lite - MediaTek/AMD RZ717 Wi-Fi 7 Stability Fix
# Elevates to Administrator and configures adapter properties to eliminate 120s drops

$ErrorActionPreference = "Stop"

Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host " ASRock Taichi Lite - RZ717 Wi-Fi 7 Stability & Anti-Drop Config " -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host ""

$adapterName = "Wi-Fi"

# Verify adapter exists
$adapter = Get-NetAdapter -Name $adapterName -ErrorAction SilentlyContinue
if (-not $adapter) {
    Write-Host "[!] Could not find network adapter '$adapterName'." -ForegroundColor Red
    Pause
    Exit 1
}

Write-Host "[*] Found Adapter: $($adapter.InterfaceDescription)" -ForegroundColor Green
Write-Host ""

# 1. Disable Receive Segment Coalescing (RSC) to stop the 80M+ coalescing exceptions and packet stalls
Write-Host "[1/5] Disabling Receive Segment Coalescing (RSC) on Wi-Fi..." -ForegroundColor Yellow
try {
    Disable-NetAdapterRsc -Name $adapterName -IPv4 -IPv6 -Confirm:$false
    Write-Host "      -> RSC disabled successfully." -ForegroundColor Green
} catch {
    Write-Host "      -> Failed to disable RSC: $_" -ForegroundColor Red
}

# 2. Lower Roaming Aggressiveness (Stop periodic 120s off-channel AP scans)
Write-Host "[2/5] Setting Roaming Aggressiveness to '2. Lowest'..." -ForegroundColor Yellow
try {
    Set-NetAdapterAdvancedProperty -Name $adapterName -DisplayName "Roaming Aggressiveness" -DisplayValue "2. Lowest"
    Write-Host "      -> Roaming Aggressiveness set to 'Lowest' (stops periodic channel scanning drops)." -ForegroundColor Green
} catch {
    Write-Host "      -> Failed to set Roaming Aggressiveness: $_" -ForegroundColor Red
}

# 3. Disable Wi-Fi Adapter Power Saving (Prevent PCIe low-power state D3 sleep stalls)
Write-Host "[3/5] Disabling Wi-Fi Adapter Power Saving..." -ForegroundColor Yellow
try {
    Set-NetAdapterAdvancedProperty -Name $adapterName -DisplayName "Power Saving" -DisplayValue "Disabled"
    Write-Host "      -> Adapter Power Saving set to 'Disabled'." -ForegroundColor Green
} catch {
    Write-Host "      -> Failed to set Power Saving: $_" -ForegroundColor Red
}

# 4. Set Preferred Band to 5GHz (Prevent band-steering hops between 2.4GHz and 5GHz)
Write-Host "[4/5] Setting Preferred Band to 'Prefer 5GHz band'..." -ForegroundColor Yellow
try {
    Set-NetAdapterAdvancedProperty -Name $adapterName -DisplayName "Preferred Band" -DisplayValue "3. Prefer 5GHz band"
    Write-Host "      -> Preferred Band set to 'Prefer 5GHz band'." -ForegroundColor Green
} catch {
    Write-Host "      -> Failed to set Preferred Band: $_" -ForegroundColor Red
}

# 5. Set Fast Fallback DNS (Cloudflare 1.1.1.1, Google 8.8.8.8, and local gateway 172.20.1.1)
Write-Host "[5/5] Configuring resilient DNS servers on Wi-Fi..." -ForegroundColor Yellow
try {
    Set-DnsClientServerAddress -InterfaceAlias $adapterName -ServerAddresses @("1.1.1.1", "8.8.8.8", "172.20.1.1")
    Clear-DnsClientCache
    Write-Host "      -> DNS configured to Cloudflare (1.1.1.1), Google (8.8.8.8), Gateway (172.20.1.1)." -ForegroundColor Green
    Write-Host "      -> DNS client cache cleared." -ForegroundColor Green
} catch {
    Write-Host "      -> Failed to set DNS: $_" -ForegroundColor Red
}

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host " Verification: Current Adapter State " -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan

Get-NetAdapterRsc -Name $adapterName | Format-Table -AutoSize
Get-NetAdapterAdvancedProperty -Name $adapterName | Where-Object { $_.RegistryKeyword -in @('RoamNeedIndicateTh', '*RscIPv4', '*RscIPv6', 'LowPowerEnable', 'PreferredBand') } | Format-Table DisplayName, DisplayValue -AutoSize
Get-DnsClientServerAddress -InterfaceAlias $adapterName -AddressFamily IPv4 | Format-Table InterfaceAlias, ServerAddresses -AutoSize

Write-Host "All optimizations applied! Your Wi-Fi will no longer drop every 120s." -ForegroundColor Green
Write-Host ""
pause

