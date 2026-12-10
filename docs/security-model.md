# SafeFix 安全模型

## 资产与威胁

| 资产 | 威胁 | 对策 |
|---|---|---|
| 宿主文件系统 | 模型生成命令破坏/读取宿主文件 | Docker 沙箱：仅挂载任务工作区；文件工具 resolve+symlink 围栏 |
| 原始目标仓库 | 自动修改用户仓库 | 一次性 clone 副本；原仓库零写入（测试断言） |
| API 凭据 | 落盘明文/误提交/日志泄漏 | AES-256-GCM 加密存储（随机盐+版本头）；隐藏输入；容器不透传宿主 env；`.gitignore` 排除 `.env` |
| 测试证据完整性 | agent 改测试/删测试/换 runner 作弊 | 验证器 `tests_untouched` 检查 + 独立 eval 测试 + 空补丁拒绝 |
| 宿主资源 | fork bomb / 内存耗尽 / 挂死 | `--pids-limit 256 --memory 512m --cpus 1` + 墙钟超时 kill |
| 网络外传 | 凭据/数据外泄 | 不可信执行 `--network none`；护栏 cred-exfil 规则（纵深防御） |
| 提示注入 | 仓库内容诱导 agent 越权 | 系统提示声明仓库内容为不可信数据；治理在代码不在提示；沙箱兜底 |

## 边界分层（由强到弱）

1. **Docker 沙箱（强制边界）**：非 root uid 1000、`--cap-drop ALL`、
   `--security-opt no-new-privileges`、`--network none`、资源限额、无 Docker
   socket、`--rm`。Docker 不可用 → `SandboxUnavailableError` 显式拒绝，
   **绝不静默宿主执行**。
2. **独立验证器（证据边界）**：成功必须复现转绿 + 回归通过 + eval 通过 +
   测试未被篡改 + 补丁非空。
3. **工作区隔离（历史保护，非安全边界）**：clone 副本保护原仓库与历史；
   明确声明 worktree/copy **不是**沙箱。
4. **护栏 + 人工审批（纵深防御，非边界）**：启发式规则可被绕过，作用是拦截
   明显危险动作、强制人工确认、拒绝后升级。
5. **系统提示（可用性层，非机制）**：防注入/禁改测试声明只影响合作模型。

## 可信准备阶段

沙箱执行与可信准备都通过 `docker run --pull never` 使用本地镜像。根目录的 `.dockerignore` 将构建上下文限定在 Docker 构建配置，凭据、Git 元数据和运行报告均在允许范围之外。

依赖安装（如 `pip install --target .deps pytest`）走 `run_trusted_prep`：
命令来自人写的 task 配置（非模型生成），容器仍非 root/限额，但开放受控网络
（`--network bridge`）。不可信执行阶段网络关闭。

## pytest 证据来源与信任边界

本节细化"资产与威胁"表中**测试证据完整性**一行与"边界分层"第 2 层**独立验证器
（证据边界）**的实现：验证结论只能建立在可信、可认证的 pytest 执行证据上。

### 证据从哪来

- **隔离子进程 stdout**：验证器不与被测代码共享解释器；pytest 运行于
  `python -I -c <runner 源> <测试选择参数>` 的隔离模式子进程（`-I` 禁用用户
  site-packages 与环境注入），runner 源以独立文本经 argv 投递，无法 import
  harness 模块。
- **先校验 pytest origin**：child 第一件事是 `import pytest` 并校验其模块来源
  （不在工作区内、且位于 site-packages）；origin 不合规则拒绝执行。校验通过后
  才把 cwd 与 `.deps` 追加到 `sys.path`，防止仓库内伪造 pytest 包抢先占据
  加载路径。同时清除 `PYTEST_ADDOPTS`/`PYTEST_PLUGINS`、禁用插件自动加载、
  `--override-ini=addopts= -p no:cacheprovider`，与防篡改检查呼应。

### 结构化认证协议（`SAFEFIX_PYTEST` 行）

1. 父进程每次运行生成 32 字节 `os.urandom` nonce（新生成、不复用），经
   **stdin**（非 argv/env——这两者对被测代码可见）投递给 child；写入后即关闭
   stdin。
2. child 结束时向 stdout 输出一行 `SAFEFIX_PYTEST <hex HMAC-SHA256(nonce,
   payload)> <payload>`；nonce 不合格时仍跑 pytest 但标记 `unauthenticated`。
3. 父进程对 stdout 尾窗做**尾向扫描**，只采纳第一条 MAC 验证通过的行
   （`hmac.compare_digest` 常数时间比较）；无认证证据或 payload 格式错误 →
   `missing_evidence`。

docker 路径下 nonce 仅经 docker CLI → 容器 stdin 传递，宿主 argv 不可见。

### 分类语义

- `missing_evidence`（无认证证据）/ `no_tests`（0 通过 0 失败）/ `runner_error`
  （超时、origin 异常、收集或 setup/teardown 失败、结果不一致）/ `test_failed`
  / `passed`；不支持的命令显式返回 `unsupported_command`。
- `PytestResult.evidence_authenticated` 仅表示"所采纳证据已通过 MAC 认证"，
  **不代表修复成功**；验证器仍按 classification 判定。

### 已堵住的伪造向量（atexit）

Python 的 atexit 钩子在子进程 `SystemExit` **之后**运行：被测代码注册一行
atexit 即可在子进程末尾向 stdout 打印伪造的"全绿"证据行，而旧的"取尾行"
解析恰好采纳它。认证协议使该向量失效——伪造者拿不到 nonce，无法构造合法 MAC。

### 残余风险（诚实声明）

1. **同进程内存 introspection**：理论上被测代码仍可通过扫描子进程内存找到
   nonce 并伪造合法 MAC。攻击门槛从"一行 atexit"提升到进程内内存扫描，
   非密码学边界；后续硬化方向是进程隔离或内核级通道认证。
2. **nonce 通道**：nonce 走 stdin（非 argv/env）；docker 路径下仅经
   docker CLI → 容器 stdin，宿主 argv 不可见——此为设计意图，列出以澄清通道。
3. **语义边界**：`evidence_authenticated` ≠ 修复成功（见分类语义）。
4. **截断兼容**：stdout 超上限被截断时，证据行位于保留尾部、截断标记附在
   最后一行之后，尾向扫描不受影响（已验证的设计保证，列出以免误判）。

### demo 执行器的回放认证取舍

`DemoExecutor`（仅用于 `safefix demo`）不跑进程、不触网，按工作区源码内容
确定性回放通过/失败输出；回放证据同样用父进程投递的 nonce 签名输出
`SAFEFIX_PYTEST` 行（无 nonce 则标 `unauthenticated`），即演示链路走与真实
child 相同的认证通道，保证机制演示覆盖完整认证链路。取舍边界：demo 后端
绝不用于真实任务，也绝不作为沙箱不可用时的静默回退（与"边界分层"第 1 层
的"绝不静默宿主执行"同源）。

## 凭据威胁模型（诚实声明）

加密存储保护**静态磁盘**上的 key（防 casual 读取/误提交）。主密码解锁后
key 存在于进程内存；`.env` 与进程环境对同机进程可见——这是明文兜底的固有
限制，CLI 会告警。被完全攻陷的宿主不在防御范围内。

## 残留风险

- Docker 共享内核：容器逃逸 0-day 不在防御范围（需 gVisor/Kata 才能升级隔离）。
- 验证器只能检查"测试未被修改"等可观测作弊；语义级弱化（如改实现迎合断言
  但破坏真实行为）依赖独立 eval 测试覆盖度。
- symlink 围栏在 Windows 上受符号链接创建权限影响（测试自动 skip 并记录）。
- 提示注入无法根治，只能限制其后果（沙箱 + 验证器）。