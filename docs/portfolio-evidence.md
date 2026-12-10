# 功能验证与案例复验

> 每条均链接到源码 / 测试 / 可复现演示。未实现的能力不在此列出。

## 可验证条目

1. **自研 Coding Agent 内核（Python 3.12，无高层 Agent 框架）**
   - 源码：`src/safefix/agent/loop.py`（状态机 + 预算 + 取消 + 进展感知重试）
   - 测试：`tests/unit/test_agent_loop.py`（16 个终止/审批/预算/取消用例）
   - 演示：`uv run safefix demo`（离线、确定性）

2. **可强制执行的 Docker 沙箱执行后端**
   - 源码：`src/safefix/runtime/docker_executor.py`（非 root/cap-drop/无网络/限额）
   - 测试：`tests/unit/test_docker_executor.py`（离线契约）+
     `tests/integration/test_docker_sandbox.py`（7 个真实容器断言，实测通过）
   - 演示：`uv run pytest tests/integration/test_docker_sandbox.py -v`

3. **独立验证的 bug 修复工作流（原仓库零改动）**
   - 源码：`src/safefix/repair/workflow.py` + `verifier.py`
   - 测试：`tests/unit/test_workflow.py`（verified/空补丁拒绝/改测试拒绝）+
     `tests/integration/test_sandboxed_repair.py`（沙箱内完整修复，实测 50.1s 通过）
   - 证据：运行产出 `outcome.json / patch.diff / events.jsonl`

4. **测试反馈闭环与六类错误分类**
   - 源码：`src/safefix/feedback/`
   - 测试：`tests/unit/test_feedback.py`（pytest/Jest/兜底/截断/timeout）

5. **OpenAI 兼容 Provider 的工程化重试语义**
   - 源码：`src/safefix/llm/openai_compatible.py`
   - 测试：`tests/unit/test_openai_provider.py`（12 用例：退避范围/Retry-After/
     AuthError 不重试/原生 tool calling/usage）

6. **加密凭据存储（AES-256-GCM + PBKDF2，随机盐）**
   - 源码：`src/safefix/creds/store.py`
   - 测试：`tests/unit/test_creds.py`（含"明文不落盘"断言）

7. **可复现评估管线（A/B/C 基线，JSON/CSV/MD 报告）**
   - 源码：`src/safefix/evaluation/`
   - 复现：`uv run python examples/run_mock_suite.py`（5 个任务 × 3 变体，标注 MOCK）
   - 测试：`tests/unit/test_evaluation.py`

8. **Windows 离线单元测试与覆盖率**
   - 复现：`uv run pytest tests/unit --cov=safefix`

9. **真实模型（qwen3.8-flash）独立验证的自动修复 ×3**
   - 证据：`docs/verification/evidence/real-fix-*-outcome.json` + `*.patch`
   - 含 held-out 缺陷 querystring（不在任何脚本答案中）；每次均复现转绿 +
     回归 + 独立 eval + 测试未篡改 + 原仓库零改动
   - 复现：`uv run safefix fix --repo ... --mode real`（需凭据）

10. **真实 A/B/C 基准**
     - 公开数据见 [真实 LLM 验证](verification/real-llm-validation.md#3-真实-abc-基准)。
   - 复现：`uv run safefix eval --suite benchmarks/suite.yaml --mode real --variants A,B,C`

11. **真实 LLM 验收测试强制 verified**（paginate + held-out querystring，2 passed）
    - 复现：`SAFEFIX_REAL_LLM=1 uv run pytest tests/integration/test_real_llm.py`

## 不可声明的事项（截至当前）

- 一般性 bug 修复能力（样本 5+1 个极小任务，观察性结论，无统计显著性）。
- 外部真实项目 CVE 修复（fixture 为自研缺陷复现）。
- 美元成本数字（token 已记录，定价表未内置）。

## 公开开源项目复验

```bash
uv sync --frozen
uv run python examples/replay_more_itertools.py
uv run safefix report .safefix-runs/more-itertools-1304
```

这个示例会下载固定版本的 more-itertools，并在本机运行它的 pytest 测试。样例源于 [issue #1304](https://github.com/more-itertools/more-itertools/issues/1304)，基准固定为 `790bb0bb2c03e7a07282e5f16f4b1fde35b8fcf5`。在临时克隆中提交两个复现用例后，脚本模型提出 [上游已发布的实现补丁](https://github.com/more-itertools/more-itertools/pull/1305)。SafeFix 导出补丁，在独立副本上用 Git 重新应用，再执行复现、项目测试与额外行为检查。

实测基线有 2 个失败，重放后复现用例 2 个通过，全项目 768 个测试、21,202 个 subtest 通过，额外行为检查 2 个通过。

此案例使用脚本模型和真实 pytest，验证的是补丁交付与复验流程。真实模型验收和小样本 A/B/C 结果是此前在 SafeFix 自建样例上的独立证据。
