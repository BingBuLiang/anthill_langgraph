# ===== 修改这里 =====
$BaseUrl = "http://ip:port"   # 例如 http://192.168.1.100:3080
$Username = "your_username"
$Password = "your_password"
# ===================

$ErrorActionPreference = "Stop"

function Test-Gns3V2 {
    param($Url, $User, $Pass)
    $pair = "${User}:${Pass}"
    $base64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pair))
    $headers = @{ Authorization = "Basic $base64" }

    Write-Host "`n[测试 v2 Basic Auth]" -ForegroundColor Cyan
    try {
        $ver = Invoke-RestMethod -Uri "$Url/v2/version" -Headers $headers -TimeoutSec 10
        Write-Host "✅ v2 认证成功，版本: $($ver.version)" -ForegroundColor Green
        $projects = Invoke-RestMethod -Uri "$Url/v2/projects" -Headers $headers -TimeoutSec 10
        Write-Host "📁 项目数量: $($projects.Count)"
        return $true
    } catch {
        Write-Host "❌ v2 失败: $($_.Exception.Message)" -ForegroundColor Red
        return $false
    }
}

function Test-Gns3V3 {
    param($Url, $User, $Pass)
    Write-Host "`n[测试 v3 JWT Auth]" -ForegroundColor Cyan
    try {
        $body = @{ username = $User; password = $Pass } | ConvertTo-Json
        $tokenResp = Invoke-RestMethod -Uri "$Url/v3/access/users/authenticate" `
            -Method Post -ContentType "application/json" -Body $body -TimeoutSec 10
        $token = $tokenResp.access_token
        if (-not $token) { throw "未返回 access_token" }

        $headers = @{ Authorization = "Bearer $token" }
        $ver = Invoke-RestMethod -Uri "$Url/v3/version" -Headers $headers -TimeoutSec 10
        Write-Host "✅ v3 认证成功，版本: $($ver.version)" -ForegroundColor Green
        $projects = Invoke-RestMethod -Uri "$Url/v3/projects" -Headers $headers -TimeoutSec 10
        Write-Host "📁 项目数量: $($projects.Count)"
        return $true
    } catch {
        Write-Host "❌ v3 失败: $($_.Exception.Message)" -ForegroundColor Red
        return $false
    }
}

# 先探活（不认证）
Write-Host "[探活]" -ForegroundColor Yellow
try {
    $ping = Invoke-RestMethod -Uri "$BaseUrl/v3/version" -TimeoutSec 5
    Write-Host "服务可达，/v3/version 返回: $($ping.version)"
} catch {
    Write-Host "服务可能不可达或需要认证: $($_.Exception.Message)"
}

# 依次尝试 v3 和 v2
$ok = Test-Gns3V3 -Url $BaseUrl -User $Username -Pass $Password
if (-not $ok) {
    $ok = Test-Gns3V2 -Url $BaseUrl -User $Username -Pass $Password
}

if ($ok) {
    Write-Host "`n🎉 API 测试通过" -ForegroundColor Green
} else {
    Write-Host "`n⚠️ 两种方式均失败，请检查地址、端口、账号密码" -ForegroundColor Yellow
}