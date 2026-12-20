# 贡献指南 (Contributing)

感谢你关注并参与 **AGYUse** 的建设！

## 开发环境搭建

```powershell
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
uv sync --python 3.12 --extra dev
```

## 运行测试与静态检查

在提交 Pull Request 前，请确保全量静态检查与单元测试通过：

```powershell
uv run --no-sync --python 3.12 ruff check src hooks tests
uv run --no-sync --python 3.12 pytest -v
```

如需在本地验证真实桌面交互（将自动拉起并关闭一个空白记事本窗口）：

```powershell
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

## 代码规范
- 所有 `src/agyuse/` 模块需保持 `Python 3.12+` 类型注解与清晰的函数 Docstring；
- 不得引入未签名的第三方二进制 `.exe` 依赖；
- 所有涉及安全边界（Failsafe、PolicyEngine、`PreToolUse` hook）的改动必须补充对应的单元测试。
