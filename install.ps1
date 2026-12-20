<#
.SYNOPSIS
    一键安装或卸载 AGYUse 原生 Google Antigravity 插件。
.DESCRIPTION
    将当前仓库同步至 C:\Users\<User>\.gemini\config\plugins\agyuse\，
    使用 uv 创建独立的 Python 3.12 虚拟环境，并生成锁定绝对路径的 mcp_config.json。
#>
param(
    [string]$TargetDir = "$env:USERPROFILE\.gemini\config\plugins\agyuse",
    [switch]$SkipSync,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Uninstall) {
    if (Test-Path $TargetDir) {
        Remove-Item -Recurse -Force $TargetDir
        Write-Host "[AGYUse] 已卸载插件目录: $TargetDir" -ForegroundColor Yellow
    } else {
        Write-Host "[AGYUse] 未发现已安装的插件目录: $TargetDir" -ForegroundColor Gray
    }
    exit 0
}

if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
    throw "未找到 uv 命令，请先安装 uv (https://docs.astral.sh/uv/)。"
}

Write-Host "[AGYUse] 正在部署插件到: $TargetDir" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

$ItemsToCopy = @(
    "plugin.json",
    "mcp_config.json",
    "hooks.json",
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "README_EN.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "assets",
    "hooks",
    "rules",
    "skills",
    "src"
)

foreach ($Item in $ItemsToCopy) {
    $SrcPath = Join-Path $RepoRoot $Item
    $DstPath = Join-Path $TargetDir $Item
    if (Test-Path $SrcPath) {
        if (Test-Path $DstPath) {
            Remove-Item -Recurse -Force $DstPath
        }
        Copy-Item -Path $SrcPath -Destination $DstPath -Recurse -Force
    }
}

# 清理可能残留的缓存目录
Get-ChildItem -Path $TargetDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# 将安装目录内的 hooks.json 相对命令替换为绝对路径，避免工作目录变化导致钩子失效
$InstalledHooksJson = Join-Path $TargetDir "hooks.json"
if (Test-Path $InstalledHooksJson) {
    $RunHookAbs = Join-Path $TargetDir "hooks\run_hook.cmd"
    $RunHookJson = $RunHookAbs.Replace("\", "\\")
    $HooksRaw = [System.IO.File]::ReadAllText($InstalledHooksJson, $Utf8NoBom)
    $HooksUpdated = $HooksRaw.Replace("hooks/run_hook.cmd", $RunHookJson)
    [System.IO.File]::WriteAllText($InstalledHooksJson, $HooksUpdated, $Utf8NoBom)
}

$VenvPython = Join-Path $TargetDir ".venv\Scripts\python.exe"
if (-not $SkipSync) {
    Write-Host "[AGYUse] 正在使用 uv 同步 Python 3.12 依赖..." -ForegroundColor Cyan
    & uv --directory $TargetDir sync --python 3.12 --no-dev
    if ($LASTEXITCODE -ne 0) {
        if (Test-Path $VenvPython) {
            Write-Warning "[AGYUse] uv sync 返回退出码 $LASTEXITCODE（通常因为 Antigravity 正在运行并占用 agyuse-mcp.exe）。静态资源、清单与源码已同步，重启 Antigravity 后即生效。"
        } else {
            throw "uv sync 失败 (退出码: $LASTEXITCODE)"
        }
    }
}

# 生成锁定安装目录的 mcp_config.json，确保 Antigravity 从任意工作目录启动都能正确找到环境
$McpConfigPath = Join-Path $TargetDir "mcp_config.json"
$McpConfig = @{
    mcpServers = @{
        agyuse_mcp = @{
            command = "uv"
            args    = @("--directory", $TargetDir, "run", "--no-sync", "--python", "3.12", "agyuse-mcp")
            tools   = @{
                computer_observe = @{ eager = $true }
                computer_act     = @{ eager = $true }
                computer_batch   = @{ eager = $true }
                computer_windows = @{ eager = $true }
                computer_policy  = @{ eager = $true }
            }
        }
    }
}

[System.IO.File]::WriteAllText(
    $McpConfigPath,
    ($McpConfig | ConvertTo-Json -Depth 6),
    $Utf8NoBom
)

Write-Host "[AGYUse] 安装成功！" -ForegroundColor Green
Write-Host "  - 插件目录: $TargetDir"
Write-Host "  - MCP 配置: $McpConfigPath"
Write-Host "  - 提示: 重启或刷新 Google Antigravity 后即可在 MCP Servers 中看到 agyuse_mcp。"
