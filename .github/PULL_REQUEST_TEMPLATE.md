## 变更说明 (Summary)

<!-- 简要描述本次 PR 的改动目的与核心内容 -->

## 关联 Issue (Related Issues)

<!-- Closes # -->

## 变更类型 (Type of Change)

- [ ] Bug 修复 (Bug fix)
- [ ] 新功能 (New feature)
- [ ] 文档 / 仓库页面优化 (Documentation)
- [ ] 安全策略 / 测试增强 (Security / Tests)

## 自检清单 (Checklist)

- [ ] 已运行 `uv run --no-sync --python 3.12 pytest -v` 且全部测试通过
- [ ] 若涉及安全边界（Failsafe / PolicyEngine / `PreToolUse`），已补充对应单元测试
- [ ] 未引入任何未签名的第三方 `.exe` 二进制文件
- [ ] 若修改了 MCP 工具或命名，已同步更新文档与契约测试
