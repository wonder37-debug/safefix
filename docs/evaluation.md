# SafeFix 评估方法

## 数据集

`benchmarks/suite.yaml`（safefix-python-v1）：5 个 Python/pytest 任务，全部为
**自研 fixture 复现的常见缺陷类**（off-by-one、输入校验、边界处理、数据处理），
MIT 许可，**不是外部项目的 CVE**。每个任务含：

- `repo/`：带 bug 的项目 + agent 可见测试；
- `eval/`：独立评估测试（生成期对 agent 不可见）；
- `task.yaml`：issue 文本、复现/测试命令、预算、缺陷类、许可。

base commit SHA 在每次运行时物化 fixture 后记录于 `outcome.json`
（fixture 以 `git init + commit` 物化，SHA 随物化确定，可复现缺陷内容）。

## 基线（A/B/C）

| 变体 | 含义 | 实现差异 |
|---|---|---|
| A-single-shot | 单发补丁，无迭代反馈 | `max_llm_calls=1, max_steps=1` |
| B-basic-loop | 基础循环 + 测试反馈 | 工具集缩减为 read_file/apply_patch/run_tests |
| C-safefix | 完整 SafeFix | 全工具集 + 沙箱 + 独立验证 |

三者共享同一执行后端与验证器（比较的是循环/工具能力，不是安全网）；
模型、数据集、环境、预算保持可比。

B/C 的首轮模型消息携带最多 2 KB 脱敏基线证据，包括复现命令、失败 nodeid 和断言摘要。A 的单次调用预置源码和复现证据。

## 指标

`evaluation/metrics.py`：resolved/verified 数、复现成功率、补丁生成率、
验证修复率、平均 LLM 调用数、token 总量、平均耗时、失败类别分布
（not_reproducible / empty_patch / test_tampering / stuck / budget_exhausted /
provider_error / aborted / verification_failed）、审批拒绝次数。

输出：`results.json`（逐运行）+ `summary.csv` + `report.md`。

## 复现与结果

- `uv run python examples/run_mock_suite.py` 以脚本模型对 5 个任务运行 A/B/C。已记录的 15 次管线检查均得到 `verified`。
- 启用有效凭据后，`uv run safefix eval --suite benchmarks/suite.yaml --mode real --variants A,B,C` 使用真实模型。
- 真实模型的记录、指标和样本限制见 [真实 LLM 验证](verification/real-llm-validation.md#3-真实-abc-基准)。当前运行的数据由该次命令生成，历史汇总用于说明已观测结果。

## 局限与混杂因素

- 5 个自研小任务用于观察典型缺陷，样本规模不足以外推到大型仓库。
- 采样和容器启动均可能引入运行间差异。报告记录 token 与耗时，成本估算仍需模型定价数据。
