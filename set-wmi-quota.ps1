# -*- coding: utf-8 -*-
# 提高 WMI 事件订阅配额（临时订阅的轮询内存）
#
#   改之前：PollingMemoryPerUser 5,000,000（约 5 MB）→ 只能同时挂 8~9 个 WITHIN 订阅
#   改之后：PollingMemoryPerUser 52,428,800（50 MB）→ 实测可挂 79 个
#           PollingMemoryTotal   524,288,000（500 MB）
#
# 流程：备份 → 打印现状 → 探针测基线 → 写新值 → 立刻复测
#      已经够大 / 热生效 / 复测变多 → 都不重启服务；只有确实没生效才重启
#
# 回滚：把 fix-kit\wmi-quota-backup.json 里的 PollingMemory* 写回去即可。

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$probe = Join-Path $here 'wmi_quota_probe.py'

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host '[X] 需要管理员权限。请右键这个脚本 -> 以管理员身份运行。' -ForegroundColor Red
    Read-Host '按回车退出'
    exit 1
}

function Show-Quota($tag) {
    $c = Get-CimInstance -Namespace root -ClassName __ArbitratorConfiguration -OperationTimeoutSec 15
    Write-Host ("  {0}  PollingMemoryPerUser={1:N0}  Total={2:N0}" -f $tag, $c.PollingMemoryPerUser, $c.PollingMemoryTotal) -ForegroundColor DarkGray
    return $c
}

# 边测边打点：-u 关掉 Python 缓冲，管道逐行透传，不再"憋到最后一起吐"
function Run-Probe {
    param([int]$Limit = 40)
    if (-not (Test-Path $probe)) {
        Write-Host '  （找不到探针 wmi_quota_probe.py）' -ForegroundColor Yellow
        return -1
    }
    $lines = New-Object System.Collections.Generic.List[string]
    & python -u $probe $Limit 2>&1 | ForEach-Object {
        $s = "$_"
        $lines.Add($s)
        Write-Host ('  ' + $s) -ForegroundColor DarkGray
    }
    $m = [regex]::Match(($lines -join "`n"), 'MAX[>=]+\s*(\d+)')
    if ($m.Success) { return [int]$m.Groups[1].Value }
    return -1
}

# 等 WMI 真能应答再往下走（刚才就是这里没等够，探针一调就卡）
function Wait-Wmi {
    param([int]$TimeoutSec = 60)
    for ($i = 0; $i -lt $TimeoutSec; $i++) {
        $c = Get-CimInstance -Namespace root -ClassName __ArbitratorConfiguration -OperationTimeoutSec 4 -ErrorAction SilentlyContinue
        if ($c) { return $true }
        Start-Sleep -Seconds 1
    }
    return $false
}

Write-Host ''
Write-Host '===== 1/4  当前状态 =====' -ForegroundColor Cyan
$old = Show-Quota '原值'
$backup = Join-Path $here 'wmi-quota-backup.json'
$old | Select-Object PollingMemoryPerUser, PollingMemoryTotal,
    PollingInstructionsPerUser, PollingInstructionsTotal,
    TemporarySubscriptionsPerUser, TemporarySubscriptionsTotal,
    PermanentSubscriptionsPerUser, PermanentSubscriptionsTotal,
    OutstandingTasksPerUser, OutstandingTasksTotal,
    TaskThreadsPerUser, TaskThreadsTotal,
    TotalCacheMemory, TotalCacheMemoryPerUser |
    ConvertTo-Json | Set-Content -Path $backup -Encoding UTF8
Write-Host ('  原值已备份到 ' + $backup) -ForegroundColor DarkGray

$wantUser  = [uint32]52428800
$wantTotal = [uint32]524288000
$alreadyOk = ($old.PollingMemoryPerUser -ge $wantUser) -and ($old.PollingMemoryTotal -ge $wantTotal)

$base = Run-Probe -Limit 40
if ($base -lt 0) {
    Write-Host '  → 没测出基线（WMI 忙或探针出错），后面按"已改大"处理' -ForegroundColor Yellow
} else {
    Write-Host ("  → 现在能同时挂 {0} 个订阅（含正常在用的）" -f $base) -ForegroundColor Gray
}

Write-Host ''
Write-Host '===== 2/4  写入新值 =====' -ForegroundColor Cyan
if ($alreadyOk) {
    Write-Host ("  已经是目标值（{0:N0} / {1:N0}），不用重复写" -f $old.PollingMemoryPerUser, $old.PollingMemoryTotal) -ForegroundColor Green
} else {
    Set-CimInstance -InputObject $old -Property @{
        PollingMemoryPerUser = $wantUser
        PollingMemoryTotal   = $wantTotal
    } -ErrorAction Stop | Out-Null
    Write-Host ("  已写入 PollingMemoryPerUser={0:N0} / Total={1:N0}" -f $wantUser, $wantTotal) -ForegroundColor Green
    Show-Quota '复核' | Out-Null
}

Write-Host ''
Write-Host '===== 3/4  复测（最多 40 个，会边测边打点）=====' -ForegroundColor Cyan
if ($alreadyOk) {
    Write-Host '  配额本来就是目标值，不做重启。' -ForegroundColor Green
    $now = $base
} else {
    Start-Sleep -Seconds 8              # 上一轮 Cancel 是异步的，等它回收
    $now = Run-Probe -Limit 40
    $hot = ($now -gt 0) -and (($base -lt 0) -or ($now -gt $base))
    if ($hot) {
        Write-Host ("  [OK] 热生效，不用重启服务：{0} -> {1} 个" -f $base, $now) -ForegroundColor Green
    } else {
        Write-Host ("  [..] 复测没变多（{0} -> {1}），重启 WMI 服务让它读新配置" -f $base, $now) -ForegroundColor Yellow
        Write-Host '       中断约 5~15 秒；事件订阅会失效，触发器会在 1~2 分钟内自己重建。' -ForegroundColor Yellow
        try {
            Restart-Service Winmgmt -Force -ErrorAction Stop
        } catch {
            Write-Host ('       （重启调用报错，但服务通常会自己起来，继续等）' + $_.Exception.Message.Split([char]10)[0]) -ForegroundColor Yellow
        }
        if (-not (Wait-Wmi -TimeoutSec 60)) {
            Write-Host '       [!] WMI 60 秒内没能应答，请稍后手动跑一次 python wmi_quota_probe.py 复查' -ForegroundColor Red
        } else {
            Start-Sleep -Seconds 5
            $now = Run-Probe -Limit 40
            Write-Host ("  → 重启后：{0} 个" -f $now) -ForegroundColor Green
        }
    }
}

Write-Host ''
Write-Host '===== 4/4  结论 =====' -ForegroundColor Cyan
Show-Quota '现值' | Out-Null
if ($base -ge 0 -and $now -ge 0) {
    Write-Host ("  订阅上限：{0} 个 → {1} 个（约 {2} 倍）" -f $base, $now, [Math]::Round($now / [Math]::Max($base, 1), 1)) -ForegroundColor Green
} else {
    Write-Host '  配额已写入；探针数字没取到，可随时单独跑 wmi_quota_probe.py 复核。' -ForegroundColor Green
}
Write-Host ''
Write-Host '注意：事件触发器只需 2 份订阅（启动一份、退出一份），跟挂多少盏铃无关，' -ForegroundColor Gray
Write-Host '      所以这个额度主要是给"以后接更多工具"留的余量，不必为了挂多盏铃才改。' -ForegroundColor Gray
Write-Host ''
Read-Host '按回车关闭'
