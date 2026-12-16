# check-manage slow-degradation field diagnostics (run ON the slow machine, WHILE it is slow)
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\prod-slow-diag\prod_slow_diag.ps1
#        Optional: -BaseUrl http://127.0.0.1:8080  -WorkspaceRoot <workspace root>
# Evidence: memory/paging, processes(threads/handles/uptime), TCP shape, disk, API latency, log tails
# ASCII-only on purpose: PowerShell 5.1 reads BOM-less files as ANSI; Chinese strings would mangle parsing.
param(
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [string]$WorkspaceRoot = ''
)
$ErrorActionPreference = 'Continue'
Write-Output "==== check-manage slow-diag  $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===="

# ---------- 1. system memory / paging ----------
Write-Output ""
Write-Output "== 1. system memory / paging =="
$os = Get-CimInstance Win32_OperatingSystem
$totalGB = [math]::Round($os.TotalVisibleMemorySize/1MB, 1)
$freeGB  = [math]::Round($os.FreePhysicalMemory/1MB, 1)
$pct = 0
if ($totalGB -gt 0) { $pct = [math]::Round($freeGB/$totalGB*100) }
Write-Output ("physical: total {0}GB, free {1}GB ({2}%)" -f $totalGB, $freeGB, $pct)
Get-CimInstance Win32_PageFileUsage | ForEach-Object {
    Write-Output ("pagefile: {0}  used {1}MB / {2}MB" -f $_.Name, $_.CurrentUsage, $_.AllocatedBaseSize)
}
if ($pct -lt 15) {
    Write-Output "[!] free physical memory <15% -- paging-type degradation suspected (memory leak / opencode orphan instances); every process slows down"
}

# ---------- 2. stack process snapshot ----------
Write-Output ""
Write-Output "== 2. process snapshot (python/opencode/postgres/node) =="
Get-Process -Name python, opencode, postgres, node -ErrorAction SilentlyContinue |
    Sort-Object WorkingSet64 -Descending | Select-Object -First 20 | ForEach-Object {
        $up = '?'
        try { $up = '{0:0.1}h' -f ((Get-Date) - $_.StartTime).TotalHours } catch {}
        Write-Output ("{0,-9} pid={1,-7} mem={2,7}MB threads={3,4} handles={4,7} up={5}" -f `
            $_.ProcessName, $_.Id, [math]::Round($_.WorkingSet64/1MB), $_.Threads.Count, $_.HandleCount, $up)
    }
$ocCount = @(Get-Process opencode -ErrorAction SilentlyContinue).Count
$pyCount = @(Get-Process python  -ErrorAction SilentlyContinue).Count
if ($ocCount -gt 1) {
    Write-Output "[!] opencode.exe count=${ocCount} (>1 = orphan serve instances suspected; each eats 800MB+ RAM)"
}
if ($pyCount -gt 7) {
    Write-Output "[!] python process count=${pyCount} (normal: proxy + backend + openapi backend (if OPENAPI_SPLIT=1) + mcp + batch-worker children; way more = leftovers from past restarts)"
}

# ---------- 3. TCP shape ----------
Write-Output ""
Write-Output "== 3. TCP shape (:8080 proxy / :3001 backend / :3004 openapi backend) =="
$ports = 8080, 3001, 3004
$conns = Get-NetTCPConnection -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in $ports -or $_.RemotePort -in $ports }
if ($conns) {
    $conns | Group-Object State | ForEach-Object { Write-Output ("  {0}: {1}" -f $_.Name, $_.Count) }
    $cw  = @($conns | Where-Object { $_.State -eq 'CloseWait' }).Count
    $est = @($conns | Where-Object { $_.State -eq 'Established' }).Count
    if ($cw -gt 20) {
        Write-Output "[!] CLOSE_WAIT=${cw} -- peer closed, we never did (connection/SSE leak signature)"
    }
    if ($est -gt 120) {
        Write-Output "[!] ESTABLISHED=${est} -- unusually many live connections (tabs piled up or dead conns not reaped)"
    }
} else {
    Write-Output "  (no connections on :8080/:3001 -- stack probably not running)"
}

# ---------- 4. disk ----------
Write-Output ""
Write-Output "== 4. disk =="
Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | ForEach-Object {
    $freePct = 0
    if ($_.Size -gt 0) { $freePct = [math]::Round($_.FreeSpace/$_.Size*100) }
    $mark = ''
    if ($freePct -lt 10) { $mark = '  [!] <10% free -- near-full disk; NTFS write amplification slows everything (workspaces/logs/DB)' }
    Write-Output ("  {0} free {1}GB / {2}GB ({3}%){4}" -f $_.DeviceID, [math]::Round($_.FreeSpace/1GB,1), [math]::Round($_.Size/1GB,1), $freePct, $mark)
}
if ($WorkspaceRoot -and (Test-Path $WorkspaceRoot)) {
    $n = @(Get-ChildItem $WorkspaceRoot -Directory -ErrorAction SilentlyContinue).Count
    Write-Output ("  workspace session dirs: {0}  ({1})" -f $n, $WorkspaceRoot)
    if ($n -gt 500) {
        Write-Output "[!] ${n} workspace dirs -- TTL recycling off or not effective (AI_WORKSPACE_TTL)"
    }
}

# ---------- 5. API latency probe (unauthenticated 401 endpoint: tests process health, not DB) ----------
Write-Output ""
Write-Output "== 5. API latency probe (valid only if HTTP 401 comes back; connect failure does NOT count) =="
$url = "$BaseUrl/api/ai/chat/sessions/running-states"
$ms = New-Object System.Collections.ArrayList
$ok401 = 0; $fail = 0
1..5 | ForEach-Object {
    $code = $null
    $t = Measure-Command {
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 30
            $code = $r.StatusCode
        } catch {
            if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        }
    }
    if ($code -eq 401) { $ok401++ } else { $fail++ }
    [void]$ms.Add([math]::Round($t.TotalMilliseconds))
}
$avg = ($ms | Measure-Object -Average).Average
Write-Output ("  5 probes: {0} ms  (avg {1} ms)  http401={2} failed={3}" -f ($ms -join ', '), [math]::Round($avg), $ok401, $fail)
if ($ok401 -eq 0) {
    Write-Output "  (no HTTP 401 -- stack not running or wrong port; latency numbers above are connect-failure noise, IGNORE them)"
} elseif ($avg -gt 500) {
    Write-Output "[!] avg ${avg}ms on real 401 responses -- backend process itself is sick (401 path touches no DB; slowness = threads/memory/scheduling layer)"
} elseif ($avg -gt 100) {
    Write-Output "  (avg ${avg}ms elevated; >1000ms is the clearly-sick threshold)"
}

# ---------- 6. log tails ----------
Write-Output ""
Write-Output "== 6. backend log tails (PoolError / exception storms / restart marks) =="
$serverDir = Join-Path $PSScriptRoot '..\..\server'
foreach ($f in @('proxy-backend.log', 'proxy-openapi.log', 'ai-chat.log')) {
    $p = Join-Path $serverDir $f
    if (Test-Path $p) {
        $size = [math]::Round((Get-Item $p).Length/1MB, 1)
        Write-Output ("  --- {0} ({1}MB) last 12 lines ---" -f $f, $size)
        Get-Content $p -Tail 12 -ErrorAction SilentlyContinue | ForEach-Object { Write-Output ("    " + $_) }
    }
}
Write-Output ""
Write-Output "==== done: send the whole output back; run once while slow + once while healthy, then diff ===="
