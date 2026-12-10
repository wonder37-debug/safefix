# SafeFix

**SafeFix 是一个个人维护的 Python Coding Agent。它在 Docker 沙箱里修复可复现的缺陷，并在独立副本中验证交付的 Git 补丁。**

## 产品目标

输入：一个本地 Git 仓库（或 Git URL）+ 自然语言 bug 报告 + 测试命令与预算。
输出：最小化 Git diff 补丁、修复前后测试证据、独立验证结论、完整执行轨迹、token 用量与耗时。
**原始仓库绝不会被自动修改**——所有操作发生在一次性隔离工作区中。

## 已实现特性（均有测试佐证）

- **自研 AgentLoop 状态机**（`src/safefix/agent/loop.py`）：显式任务状态、结构化 tool call、
  人工审批（HITL）、测试反馈回灌、有界重试、取消、7 种终止原因、资源预算
  （LLM 调用数 / 步数 / 墙钟 / token）。
- **动作协议**：```` ```action ```` 围栏 JSON + 原生 OpenAI tool calling 双通道；
  Pydantic **严格模式**校验所有模型生成的工具参数，未知/畸形调用绝不执行。
- **8 个结构化工具**：`list_files / search_code / read_file / apply_patch / run_tests /
  git_status / git_diff / finish`。`apply_patch` 为纯 Python unified-diff 最小补丁应用器。
- **可强制执行的 Docker 沙箱**（`runtime/docker_executor.py`）：非 root、cap-drop ALL、
  no-new-privileges、无网络、CPU/内存/进程数限额、仅挂载任务工作区、无 Docker socket、
  不透传宿主环境变量、`--rm` 清理。**Docker 不可用 → 显式报错，绝不静默宿主执行。**
- **护栏 + 审批纵深防御**（`security/policy.py`）：整词匹配、子壳解包、Windows 规则、
  拒绝后升级；明确声明其**不是安全边界**（边界是沙箱）。
- **测试反馈分类**：pytest / Jest / 未知输出兜底；六类错误
  （pass / assertion / syntax / timeout / infrastructure / unexpected）。
- **独立验证器**（`repair/verifier.py`）：`finish` 只是声明，成功必须由证据判定——
  复现测试由红转绿、回归通过、独立 eval 测试通过、禁止修改/删除测试、空补丁拒绝。
- **LLM Provider**：OpenAI 兼容端点，指数退避 + 半抖动、Retry-After、429/5xx 可重试、
  4xx AuthError 不重试、token 用量记录；real / mock / demo 三模式**显式分离**，
  real 模式缺凭据显式报错，绝不静默降级演示。
- **加密凭据存储**：AES-256-GCM + PBKDF2-HMAC-SHA256（100k 迭代、随机盐、版本化 blob），
  `safefix creds set/status/clear` 隐藏输入，永不回显明文。
- **可复现评估**：5 个真实缺陷 fixture（off-by-one / 校验 / 边界 / 数据处理），
  A/B/C 基线（单发 / 基础循环 / 完整 SafeFix），JSON + CSV + Markdown 报告。
- **CLI（Typer + Rich）**：`demo / fix / eval / report / creds / ui`；
  可选 Streamlit 运行查看器。
- **自然语言修复入口**：自然语言 issue 位置参数
  （与 `--issue` / `--issue-file` 三者必须恰好提供一个，校验在读文件前）、
  仓库根自动发现（向上查找 `.git`）、`--max-calls` / `--max-steps` / `--wall-seconds`
  预算、`--setup-command`（可重复）沙箱依赖准备、一次性唯一报告目录
  （默认位于目标仓库同级的 `.safefix-runs/fix-<uuid>`，绝不写入目标仓库内部）；
  修复首轮模型消息携带 ≤2KB 脱敏基线证据；
  评测变体 B/C（工具循环）首轮同样携带该证据，A 保持单轮源码+证据
  （与 docs/evaluation.md 对齐）；终端仪表含 calls/tokens/elapsed 与按 halt
  原因建议，非 verified 退出码 2。
- **离线单元测试（部分权限相关用例在 Windows 上可能跳过）
  + 8 个真实 Docker 沙箱集成测试**，核心机制全部可在
  无网络、无真实 LLM 条件下用 ScriptedMock 验证。
- **真实模型验证已完成**（qwen3.8-flash，OpenAI 兼容端点）：验收测试强制
  verified（paginate + held-out querystring，2 passed）；修正方法学后的真实 A/B/C
  基准 **A 2/5 · B 5/5 · C 5/5**。详见 [docs/verification/](docs/verification/real-llm-validation.md)。

## 架构

```
safefix CLI (cli.py)
  → RepairTask / run_repair (repair/workflow.py)
      1. prepare_workspace：克隆目标仓库 → 一次性副本，记录 base commit
      2. 可信准备（可选，受控网络）→ 复现失败（证据留存）
      3. AgentLoop (agent/loop.py)
           LLMProvider (llm/) ⇄ 动作协议 (agent/protocol.py)
           → 护栏评级 (security/policy.py) → 高危人工审批 (security/approval.py)
           → ToolRegistry 严格校验 (tools/registry.py) → 工具执行
               文件/补丁/git：工作区内受控操作
               run_tests：Docker 沙箱 (runtime/docker_executor.py)
           → 反馈分类 (feedback/) 回灌 → 预算/进展感知重试
      4. 输出 git diff → 在基准副本重放补丁并验证 (repair/verifier.py)
      5. outcome.json / patch.diff / events.jsonl → 清理工作区
```

详见 [docs/architecture.md](docs/architecture.md)。

## 快速开始：从 bug 到 verified 补丁

需要 Python 3.12+、Git 和 [uv](https://docs.astral.sh/uv/)。可从 [GitHub Releases](https://github.com/wonder37-debug/safefix/releases) 下载 wheel，用 `uv tool install ./safefix-0.1.0-py3-none-any.whl` 安装。开发和评测从源码检出运行。

```bash
git clone https://github.com/wonder37-debug/safefix.git
cd safefix
uv sync --frozen
```

按投入程度分三级：先 30 秒看到全部核心机制，再跑真实修复，离线开发另有脚本替身选项。

### 第 1 级：30 秒体验 `demo`（零 Docker、零凭据）

```bash
uv run safefix demo
```

脚本化离线回放：护栏拦截危险动作 → 拒绝反馈回灌改变下一步动作 → 最小修复 → 独立验证器判定 `status: verified`。不需要 Docker、不需要 API 密钥，产物写入唯一目录 `.safefix-runs/demo-<id>/`。

### 第 2 级：真实修复流（`fix` 默认 real 模式）

前置条件（三者缺一不可）：Docker daemon 运行中、沙箱镜像、模型凭据。

```bash
docker build -t safefix-sandbox:latest .
```

将 `.env.example` 复制到已忽略的 `.env`，填写 `API_BASE_URL` 和 `MODEL`。选择一种 API Key 来源。

- **加密存储**。运行 `uv run safefix creds set`，按提示录入 API Key 和主密码。运行 `fix` 前临时设置进程环境中的 `MASTER_PASSWORD`。PowerShell 7 可用 `$env:MASTER_PASSWORD = Read-Host "SafeFix 主密码" -MaskInput`，运行结束后用 `Remove-Item Env:MASTER_PASSWORD` 清除。自定义存储路径时，`creds set` 使用 `--file`，`fix` 和 `eval` 使用 `--creds-file`。
- **本地明文**。在 `.env` 中填写 `API_KEY`，并保留 Git 忽略规则。

进入任意 Git 仓库（根目录或子目录均可，仓库根自动发现；也可用 `--repo` 显式指定本地路径或 Git URL），用一句自然语言启动修复：

```powershell
uv run --project "D:/path/to/SafeFix" safefix fix "第一页漏了前两项" --env-file "D:/path/to/SafeFix/.env"
```

将示例中的 `D:/path/to/SafeFix` 替换为 SafeFix 的实际路径。也可在 SafeFix 目录中执行 `uv tool install .`，之后在目标仓库直接运行 `safefix fix`。

- **issue 入口**：位置参数 / `--issue` / `--issue-file` 三者必须恰好提供一个（校验在读文件前，违反 exit 1）。预算用 `--max-calls` / `--max-steps` / `--wall-seconds` 控制。
- **沙箱边界**：`fix` 的**全部测试执行**（含修复前的基线复现 pytest）都在沙箱内，因此无 Docker 时流程不会到达 `not_reproducible`——即使目标仓库里有可复现的失败测试，也只会得到落盘的 `sandbox_unavailable` outcome 与建议文案（`Start Docker and run 'docker build -t safefix-sandbox:latest .' ...`）。这是设计行为，非崩溃。
- **修复入口要求**：可复现的失败测试。基线全绿时在调用模型前即以 `not_reproducible` 结束（零次模型调用）——请用 `--repro-command` 指定一个现有的失败用例，或先在仓库中提交复现测试；可信 pytest 收集/依赖失败则记为 `baseline_runner_error`（同样零次调用）。目标仓库缺第三方依赖时用可重复的 `--setup-command` 带入（如 `--setup-command "pip install requests"`）；SafeFix **不会自动执行用户仓库中的安装脚本**。
- **修复流程**：先可信 pytest 复现（基线必须已红），首轮模型消息携带 ≤2KB 脱敏 JSON 基线证据（复现命令、失败 nodeid、断言摘要）；交付补丁必须在独立副本上重放并通过“原失败用例逐字通过”验收，才判定 `verified`。

### 第 3 级：离线开发选项 `--mode mock`（开发者替身，非真实模型）

mock 模式让脚本化 LLM 替身走完整修复管线（无需 API 密钥），适合离线开发与管线验证。`--script` **必填**——JSON 字符串列表，每项是一条模型响应（可用 ```` ```action ```` 围栏 JSON 发起工具调用）；缺失时 CLI 报用法错误（exit 1），照抄不带 `--script` 的 mock 命令无法运行：

```powershell
uv run --project "D:/path/to/SafeFix" python -c "import json, pathlib; from safefix.llm.demo import demo_responses; pathlib.Path('script.json').write_text(json.dumps(demo_responses()), encoding='utf-8')"
uv run --project "D:/path/to/SafeFix" safefix fix "第一页漏了前两项" --mode mock --script script.json
```

`script.json` 即 `safefix demo` 内部使用的脚本化轨迹（见 `src/safefix/llm/demo.py`），对 paginate 类目标仓库可得 verified；其他仓库按同格式编写脚本即可。跑全 5 任务 × A/B/C 离线管线验证：`uv run python examples/run_mock_suite.py`。

每次运行生成唯一产物目录，默认位于**目标仓库同级**的 `.safefix-runs/fix-<uuid>/`——绝不写入目标仓库内部（包括从仓库子目录启动时），不污染目标仓库的 `git status`；无法定位本地 Git 仓库时（如 Git URL）退回当前目录的 `.safefix-runs/`。显式指定 `--report-dir` 行为不变：必须是新目录或空目录，非空即拒绝，防旧结果冒充：

- `outcome.json`：结论（verified 与否）、halt 原因、预算与 token 用量；
- `events.jsonl`：完整执行轨迹（工具调用、审批、反馈回灌）；
- `patch.diff`：交付补丁（未产出补丁时明示 `patch: empty`）。

独立复验：把 `patch.diff` 应用到一份干净副本（`git apply patch.diff`）后运行回归测试确认通过；或直接查看 `safefix report .safefix-runs/fix-<uuid>` / `safefix ui`——`safefix report` 兼容读取任意历史运行目录下的 `outcome.json`。终端仪表实时显示 status/halt、repro cases、`calls: n/max`、`tokens: p in / c out`、`elapsed: X total / Y loop` 与 report/patch 路径，并按 halt 原因给出建议；非 `verified` 以退出码 2 结束。

`verified` 表示已有 pytest 用例在基线上失败，且交付的 `patch.diff` 可在从同一基准预留的独立副本上应用并通过验证。查看[公开缺陷复验](docs/portfolio-evidence.md#公开开源项目复验)。

### CLI 示例

```bash
safefix demo                                    # 机制演示（护栏拦截 + 反馈闭环 + 独立验证），零 Docker 零凭据
safefix fix "第一页漏了前两项"                  # real 模式默认；需 Docker + 凭据（见第 2 级）
safefix fix --repo PATH --issue "bug 描述" --mode real --max-calls 12
safefix fix --repo PATH --issue-file issue.md --setup-command "pip install requests" --yes
safefix eval --suite benchmarks/suite.yaml --mode mock --variants A,B,C   # 管线验证（明确标注 MOCK）
safefix eval --suite benchmarks/suite.yaml --mode real                    # 真实模型评估（run 重跑幂等）
safefix report .safefix-runs/fix-<uuid>         # 查看运行结论与证据（兼容任意历史 outcome.json）
safefix ui --run-dir .safefix-runs/demo-<id>    # 可选 Streamlit 查看器（uv sync --extra ui）
```

## 测试与评估

以下评测命令在源码检出中运行。`uv sync --frozen` 会安装本地 mock 评测需要的 `pytest` 等开发依赖。

```bash
uv run pytest tests/unit                        # 离线、确定性、无网络
uv run pytest tests/integration -m integration  # 真实 Docker 沙箱（daemon 不可达则 skip）
uv run pytest tests/unit --cov=safefix          # 生成单元测试覆盖率
uv run python examples/run_mock_suite.py        # 5 任务 × A/B/C 管线验证（MOCK，非模型成绩）
uv run python examples/real_smoke.py            # 真实 API 冒烟（需 .env 凭据）
uv run safefix eval --suite benchmarks/suite.yaml --mode real --variants A,B,C  # 真实基准
```

真实 LLM 集成测试（`tests/integration/test_real_llm.py`）需要
`SAFEFIX_REAL_LLM=1` + 有效凭据，否则**明确标记 NOT RUN**。
配置凭据后已实测通过（真实修复 verified，62s）；真实结果与复现步骤见
[docs/verification/](docs/verification/real-llm-validation.md)。

## 安全限制（务必阅读）

- 沙箱隔离的是**命令执行**；Docker 共享内核，不是 VM 级隔离。
- 护栏是启发式纵深防御，可被创造性命令绕过；真正的边界是沙箱 + 验证器。
- 依赖安装（可信准备阶段）需要受控网络；模型生成命令执行时网络关闭。修复只使用本机预先准备的沙箱镜像，`docker run` 禁止自动拉取。
- `.env` 与进程环境是明文可见的；长期密钥请用加密存储。
- 提示注入无法根治：仓库内容被声明为不可信数据，验证器拒绝改测试等作弊行为。

详见 [docs/security-model.md](docs/security-model.md) 与 [docs/limitations.md](docs/limitations.md)。

## 已知问题与路线图

见 [docs/limitations.md](docs/limitations.md)。要点：真实模型样本小（5+1 任务，
观察性结论）；fixture 为自研缺陷复现（非外部 CVE）；Jest/Java/C++ 目标仓库适配器未实现；
Windows 宿主直接运行沙箱依赖 Docker Desktop（推荐 WSL2）。

## 文档索引

- [docs/architecture.md](docs/architecture.md) · [docs/security-model.md](docs/security-model.md)
- [docs/evaluation.md](docs/evaluation.md) · [docs/limitations.md](docs/limitations.md)
- [SPEC.md](SPEC.md) · [PLAN.md](PLAN.md)
- [docs/portfolio-evidence.md](docs/portfolio-evidence.md)（功能验证与案例复验）
- [docs/learning/](docs/learning/)（中文学习指南 00–09，含面试问答）

## 许可

SafeFix 使用 MIT 许可。
