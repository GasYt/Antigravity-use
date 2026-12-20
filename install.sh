#!/usr/bin/env bash
# ==============================================================================
# AGYUse 原生 Google Antigravity 插件 macOS & Linux 一键安装/卸载脚本
# 对标 install.ps1：
#   - 同步仓库文件至 $HOME/.gemini/config/plugins/agyuse/
#   - 使用 uv 创建独立的 Python 3.12 虚拟环境 (.venv)
#   - 生成锁定 .venv/bin/python 绝对路径的 mcp_config.json（保留 5 个 eager 工具）
#   - 修正 hooks.json 中的命令以兼容跨平台 python3 / .venv/bin/python
#   - 在 macOS 上输出 TCC 辅助功能与屏幕录制权限引导
# ==============================================================================

set -euo pipefail

TARGET_DIR="${HOME}/.gemini/config/plugins/agyuse"
SKIP_SYNC=0
UNINSTALL=0

usage() {
  cat <<'EOF'
用法: ./install.sh [选项]

选项:
  --target <dir>   指定安装目标目录（默认: $HOME/.gemini/config/plugins/agyuse）
  --skip-sync      跳过 uv sync 依赖安装步骤
  -u, --uninstall  卸载已安装的 AGYUse 插件目录
  -h, --help       显示本帮助信息
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --target)
      if [ "$#" -lt 2 ]; then
        echo "[AGYUse] 错误: --target 需要指定目录参数。" >&2
        exit 1
      fi
      TARGET_DIR="$2"
      shift 2
      ;;
    --skip-sync)
      SKIP_SYNC=1
      shift
      ;;
    -u|--uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[AGYUse] 未知参数: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$UNINSTALL" -eq 1 ]; then
  if [ -d "$TARGET_DIR" ]; then
    rm -rf "$TARGET_DIR"
    echo "[AGYUse] 已卸载插件目录: $TARGET_DIR"
  else
    echo "[AGYUse] 未发现已安装的插件目录: $TARGET_DIR"
  fi
  exit 0
fi

# 检查 uv 是否已安装
if ! command -v uv >/dev/null 2>&1; then
  echo "[AGYUse] 错误: 未找到 uv 命令，请先安装 uv：" >&2
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi

# 检查 Python 3.12+（优先检查系统 python3，其次由 uv 托管探测）
PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
  if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    PYTHON_BIN="$(command -v python3)"
  fi
fi

if [ -z "$PYTHON_BIN" ]; then
  if uv python find ">=3.12" >/dev/null 2>&1; then
    PYTHON_BIN="$(uv python find ">=3.12" 2>/dev/null | head -n 1)"
  else
    echo "[AGYUse] 警告: 系统 python3 版本低于 3.12 或未安装，将由 uv sync --python 3.12 自动获取 Python 3.12。"
  fi
fi

echo "[AGYUse] 正在部署插件到: $TARGET_DIR"
mkdir -p "$TARGET_DIR"

ITEMS_TO_COPY=(
  "plugin.json"
  "mcp_config.json"
  "hooks.json"
  "pyproject.toml"
  "uv.lock"
  "README.md"
  "README_EN.md"
  "SECURITY.md"
  "CHANGELOG.md"
  "CONTRIBUTING.md"
  "LICENSE"
  "assets"
  "hooks"
  "rules"
  "skills"
  "src"
)

for item in "${ITEMS_TO_COPY[@]}"; do
  src_path="${SCRIPT_DIR}/${item}"
  dst_path="${TARGET_DIR}/${item}"
  if [ -e "$src_path" ]; then
    rm -rf "$dst_path"
    cp -R "$src_path" "$dst_path"
  fi
done

# 清理可能残留的 __pycache__ 缓存目录
find "$TARGET_DIR" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

VENV_PYTHON="${TARGET_DIR}/.venv/bin/python"

if [ "$SKIP_SYNC" -eq 0 ]; then
  echo "[AGYUse] 正在使用 uv 同步 Python 3.12 依赖..."
  if ! uv --directory "$TARGET_DIR" sync --python 3.12 --no-dev; then
    if [ -x "$VENV_PYTHON" ]; then
      echo "[AGYUse] 警告: uv sync 返回非零状态（可能因 Antigravity 正在占用进程），静态资源与源码已同步，重启 Antigravity 后生效。" >&2
    else
      echo "[AGYUse] 错误: uv sync 失败。" >&2
      exit 1
    fi
  fi
fi

# 优先使用目标 .venv/bin/python 解析与生成配置，若跳过 sync 则回退到系统 python3
CONFIG_GEN_PYTHON="$VENV_PYTHON"
if [ ! -x "$CONFIG_GEN_PYTHON" ]; then
  CONFIG_GEN_PYTHON="${PYTHON_BIN:-python3}"
fi

if ! command -v "$CONFIG_GEN_PYTHON" >/dev/null 2>&1 && [ ! -x "$CONFIG_GEN_PYTHON" ]; then
  echo "[AGYUse] 错误: 未找到可用的 Python 解释器来生成配置文件。" >&2
  exit 1
fi

# 生成锁定 .venv/bin/python 绝对路径的 mcp_config.json（保留 5 个核心工具 eager: true）
MCP_CONFIG_PATH="${TARGET_DIR}/mcp_config.json"
HOOKS_JSON_PATH="${TARGET_DIR}/hooks.json"

"$CONFIG_GEN_PYTHON" - "$TARGET_DIR" "$VENV_PYTHON" "$MCP_CONFIG_PATH" "$HOOKS_JSON_PATH" <<'PYEOF'
import json
import os
import sys

target_dir, venv_python, mcp_config_path, hooks_json_path = sys.argv[1:5]

mcp_config = {
    "mcpServers": {
        "agyuse_mcp": {
            "command": venv_python,
            "args": ["-m", "agyuse.server"],
            "tools": {
                "computer_observe": {"eager": True},
                "computer_act": {"eager": True},
                "computer_batch": {"eager": True},
                "computer_windows": {"eager": True},
                "computer_policy": {"eager": True},
            },
        }
    }
}

with open(mcp_config_path, "w", encoding="utf-8", newline="\n") as f:
    json.dump(mcp_config, f, indent=2, ensure_ascii=False)
    f.write("\n")

# 修正 hooks.json 中的命令，兼容 .venv/bin/python 与系统 python3
if os.path.exists(hooks_json_path):
    with open(hooks_json_path, "r", encoding="utf-8") as f:
        hooks_data = json.load(f)

    hook_script = os.path.join(target_dir, "hooks", "pre_tool_use.py")
    unix_hook_cmd = (
        f'if [ -x "{venv_python}" ]; then "{venv_python}" "{hook_script}"; '
        f'else python3 "{hook_script}"; fi'
    )

    guard = hooks_data.get("agyuse-safety-guard")
    if isinstance(guard, dict):
        for entry in guard.get("PreToolUse", []):
            if isinstance(entry, dict):
                for hook in entry.get("hooks", []):
                    if isinstance(hook, dict) and hook.get("type") == "command":
                        hook["command"] = unix_hook_cmd

    with open(hooks_json_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(hooks_data, f, indent=2, ensure_ascii=False)
        f.write("\n")
PYEOF

echo "[AGYUse] 安装成功！"
echo "  - 插件目录: $TARGET_DIR"
echo "  - Python 环境: $VENV_PYTHON"
echo "  - MCP 配置: $MCP_CONFIG_PATH"
echo "  - Hooks 配置: $HOOKS_JSON_PATH"
echo "  - 提示: 重启或刷新 Google Antigravity 后即可在 MCP Servers 中看到 agyuse_mcp。"

if [ "$(uname -s)" = "Darwin" ]; then
  cat <<'EOF'

+------------------------------------------------------------------------------+
|                      macOS 系统权限配置引导 (TCC 授权)                       |
+------------------------------------------------------------------------------+
| 为确保 AGYUse 能正常观测窗口、截取屏幕并执行键鼠操作，请前往：               |
|   「系统设置」 -> 「隐私与安全性」                                           |
|                                                                              |
| 为 Google Antigravity（以及运行插件的终端宿主，如 Terminal / iTerm2）勾选：  |
|   1. 辅助功能 (Accessibility)                                                |
|   2. 屏幕录制 (Screen Recording)                                             |
|                                                                              |
| 授权完成后请重启 Google Antigravity 以使权限生效。                           |
+------------------------------------------------------------------------------+
EOF
fi
