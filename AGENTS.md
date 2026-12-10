# SafeFix 仓库规范

## 项目与开发入口

SafeFix 是一个面向 Python/pytest Git 仓库的测试驱动 Coding Agent。内核和 CLI 位于 `src/safefix/`，单元测试和容器集成测试分别在 `tests/unit/` 与 `tests/integration/`。运行 `uv run safefix demo` 可查看确定性机制演示。

## 维护约定

- 讨论与项目文档使用中文。技术名词、代码标识符和 Git 提交信息保留英文。
- 跨模块变更先明确范围和验证步骤。行为变更遵循 TDD，先确认测试因预期缺陷失败，再实现修复。
- 保持最小修改并遵循既有模块边界。关键机制可用 mock LLM 离线验证。
- 通过 `uv sync --frozen` 安装依赖。提交前运行 `uv run ruff check src/safefix tests`、`uv run ruff format --check src/safefix tests` 和 `uv run pytest tests/unit`。影响沙箱的变更还需跑 Docker 集成测试。
- 凭据通过已忽略的 `.env` 或加密存储加载。源码、Git 历史、构建包和日志不得含明文凭据。
- 对受测代码的执行走 Docker 沙箱。宿主执行器用于可信 fixture 和显式离线评测。
- Git 提交使用 Conventional Commits。按模块隔离工作并验证后提交。

功能约定见 [SPEC.md](SPEC.md)，工作计划见 [PLAN.md](PLAN.md)，安全边界见 [安全模型](docs/security-model.md)。
