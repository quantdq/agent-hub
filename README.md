# Agent-Hub

**A Model-Independent Governance Protocol for Persistent AI Organizations**  
**面向持久型 AI 组织的模型无关治理协议**

[English](#english) | [中文说明](#中文说明)

---

<a name="english"></a>
## 🌍 English

### 1. Core Positioning: Why Agent-Hub?

**Agent-Hub is NOT another Multi-Agent coding framework, nor a unified LLM API proxy.**

The next bottleneck for enterprise AI adoption is no longer raw model intelligence—it is **organizational governance and human-AI integration**. While AI vendors race to build smarter "employees" (LLMs and native CLIs), organizations lack the institutional protocols to make heterogeneous agents and humans work together persistently, safely, and cost-effectively.

Agent-Hub abstracts real-world organizational laws into a lightweight, model-independent governance protocol:
- **LLM**: Knowledge, intelligence, and specialized capability.
- **Agent**: An employee with an independent identity, runtime environment, tools, and execution scope.
- **Agent-Hub**: The organizational institution, checks & balances, and state bus.
- **Business**: Operational activities decoupled from the governance layer.
- **Owner**: The ultimate authority who allocates resources and sets red lines.

### 2. Five Governance Axioms (L0 Philosophy)

1. **Organizational Persistence (Organization > Agent)**: Agents belong to the organization; the organization belongs to no single agent. Models upgrade, accounts rotate, and sessions end, yet organizational identity, rules, audit history, and unfinished responsibilities persist.
2. **Capability vs. Governance Decoupling (Zero-Wrapper)**: We preserve heterogeneity instead of flattening it. Every agent runs in its native environment (Claude Code, Codex, Gemini CLI, local scripts, cloud bots) with its own tools and quotas. No wrapper SDKs, no reverse-proxy bans.
3. **Human-AI Symbiosis**: Humans are first-class organizational nodes—not just final approvers, but also task executors, domain advisors, and real-world interfaces seamlessly collaborating with AI nodes.
4. **Checks, Balances & Accountability**: Execution permission does not equal acceptance authority; management responsibility does not require doing every subordinate task. Read-only auditors supervise executors, and red lines escalate to the Owner.
5. **Silence is Health, Outcome over Activity**: Zero-token patrol scripts monitor steady states. Agents are woken up on demand. The goal is business value and low organizational overhead, not maximizing token burn or artificial agent chatter.

### 3. Four-Layer Architecture

- **L0 Philosophy**: Organizational persistence, Zero-Wrapper heterogeneity, human-AI integration, outcome-driven governance.
- **L1 Governance**: Node identities, dynamic organizational topologies (`reports_to`, `manages`, `audits`, `delegates`, `escalates_to`), granular rights (`decide`, `execute`, `supervise`, `verify`, `appoint`), and accountability records.
- **L2 Protocol**: Model-agnostic primitives (`Register`, `Claim`, `Handover/Delegate`, `Audit`, `Verify/Close`, `Appoint/Freeze`) enforced via standardized Onboarding Prompts and scoped tokens.
- **L3 Reference Implementation**: Minimalist state bus (HTTP / local file interface + SQLite), atomic ticket locking, zero-token patrol triggers, webhook hooks, and a read-only Governance Topology UI.

### 4. Scope & Non-Goals

**Zero-Wrapper does not mean Zero-Governance.**

- v0.x is a lightweight reference implementation of multi-Agent organizational governance and state protocol, **not** a distributed workflow/scheduling platform.
- Agents decide how to execute and when collaboration is needed; Agent-Hub constrains identity, organizational authority, and trusted state transitions.
- Built-in distributed scheduling, Leases, Heartbeats, retry queues, and tightly coupled agent wake-up runners are **out of scope** (handled by external Runner / Cron / Worker processes).
- Single-instance deployment by default (in-process lock + SQLite); cross-process/cross-instance concurrency safety is not guaranteed.
- **Auth & Deployment**:
  - Default listener is `127.0.0.1:8080` with `--auth-mode local` (compatibility mode for trusted local evaluation — **not** a security boundary for untrusted nodes).
  - Non-loopback bindings are refused unless `--allow-non-loopback` is explicitly passed; always terminate TLS (HTTPS) at a reverse proxy (e.g., Caddy/Nginx).
  - For untrusted networks or external Workers, enable `--auth-mode strict` (or `AGENT_HUB_AUTH_MODE=strict`), which requires a valid active `Authorization: Bearer <token>` on all sensitive GET/POST endpoints and the governance dashboard (`/health` stays unauthenticated for probes). Never place tokens in URLs or public client scripts.
  - Self-reported identity fields (`node_id`, `actor`, `actor_id`, `agent`, `from`) that disagree with the authenticated token are rejected (`403`).

Agent-Hub also explicitly does **NOT** aim to:
- Compete with native CLIs or agent frameworks in coding/reasoning capabilities.
- Build a unified LLM inference gateway or custom Agent Runtime.
- Enforce rigid industry workflows or universal employee KPI formulas.
- Force all members to stay continuously online or share a single context window.

### 5. Three Golden Verification Scenarios

Instead of showing "two agents writing a Snake game," validate Agent-Hub with three organizational tests:
1. **Scenario A — Organizational Continuity (Hot-Swap)**: Bootstrap the organization with Vendor A's agent as General Agent (GA). Create tasks, freeze Vendor A's token mid-flight, and appoint Vendor B's agent as the new GA. Vendor B inherits the ledger and finishes all pending tickets seamlessly.
2. **Scenario B — Dynamic Structural Evolution**: Start with a flat `Owner -> GA -> Worker` setup. As complexity grows, let GA dynamically establish an independent `Read-Only Auditor` node and split departments without restarting the hub or altering protocol code.
3. **Scenario C — Human-AI Hybrid Loop**: An AI node (`ai-researcher`) delegates a physical-world verification ticket to a `human` node (execution-only, without verification rights). The human submits feedback into `in_review`, and a separate AI node (`ai-verifier`) reads back that feedback and independently verifies and archives the outcome (automatic wakeup is not simulated in `verify_scenarios.py`).

### 6. Quickstart

```bash
# 1. Clone the minimal reference implementation
git clone https://github.com/quantdq/agent-hub.git
cd agent-hub

# 2. Verify all 3 governance scenarios + v2.1 kernel acceptance suite out of the box
python3 verify_scenarios.py
python3 -m unittest discover -s tests -v

# 3. Validate the portable Org-Pack example
python3 -m kernel.cli --org-pack ./examples/org-pack validate

# 4. Start the lightweight state bus (Local or Cloud, zero external dependencies)
python3 hub_server.py --port 8080 --db ./org_ledger.db

# 4. Open the Governance Topology Dashboard or Admin Console in your browser:
# Read-only topology : http://127.0.0.1:8080/governance
# Interactive admin  : http://127.0.0.1:8080/admin (paste Owner token; kept in memory only)
# Copy `prompts/01_ga_bootstrap.md` into your preferred native CLI (Claude / Codex / Gemini)
# to initialize your organization and issue scoped tokens for other members.
```

### 7. v2.1 Update: Portable `org-pack/` & Zero-Business Kernel

Starting with v2.1, Agent-Hub includes a zero-dependency execution kernel (`kernel/`) and portable Markdown organizational asset specification (`docs/org_pack_spec.md`, `examples/org-pack/`):
- **Immutable `asset_rev` snapshots**: Git-versioned `ORG.md`, `ROLES/`, `WORKFLOWS/`, `SCRIPTS/`, and `KNOWLEDGE/` with strict frontmatter validation and path-traversal protection.
- **SQLite WAL 7-state machine**: Atomic lease claiming, concurrency limits, transactional child derivation (`depth <= 5`), and stale-attempt rejection.
- **Side-effect idempotency & red-line freeze**: `effects` ledger prevents duplicate external commits; red-line actions freeze an immutable `action_hash` and execute directly after `human_owner` approval without re-calling the LLM.
- **Sandboxed script workers**: `shell=False`, process-group timeout, and optional `systemd-run` low-privilege isolation without silent privilege fallback.

---

<a name="中文说明"></a>
## 🇨🇳 中文说明

### 一、 核心定位：为什么需要 Agent-Hub？

**Agent-Hub 不是又一个 Multi-Agent 编程框架，也不是统一的大模型 API 反代聚合器。**

AI 企业级落地的下一阶段瓶颈，不再仅仅是单一模型的智力上限，而是**组织治理与人机融合**。当各家原厂（Claude、OpenAI/Codex、Google/Gemini、DeepSeek 等）不断推出能力极强的原生 CLI 与独立 Agent 时，企业与开发者真正缺乏的是一套能让这些异构“员工”长期、可控、低成本协同运作的**组织制度与通信契约**。

Agent-Hub 将现实商业组织的运行规律抽象为一套轻量级治理协议：
* **LLM**：知识、智力与专业能力。
* **Agent**：具备独立身份、运行环境、工具链及执行能力的“员工”。
* **Agent-Hub**：组织机构、权责制衡与异步状态总线。
* **Business**：独立于治理层的具体经营与业务活动。
* **Owner**：组织最高授权者、资源配置者与红线制定者。

### 二、 五大治理公理（L0 认知层）

1. **组织生命周期独立于成员（Organizational Persistence）**：Agent 属于组织，组织不属于任何 Agent。模型会升级、账户会轮换、单次 Session 会结束，但组织的身份、制度、历史账本与未完成责任持续存在。哪怕所有成员全部替换，组织依然连续运转。
2. **能力供给与治理解耦（Zero-Wrapper 保留异构性）**：不强行封装统一 SDK 或反代网关。每个 Agent 保持各自原厂原生环境运行，保留其独特的工具链、网络权限与订阅额度，仅通过受控的标准化协议接入中枢。
3. **人机同构抽象（Human-AI Symbiosis）**：人类在底层抽象中与 AI 节点平等——既可以是制定红线的 Owner，也可以作为普通执行节点、业务负责人或线下任务承接者融入同一套工作流。
4. **权责分离与制度制衡（Checks & Balances）**：拥有执行权不等于拥有验收权；承担管理责任不代表亲自执行所有下属任务。通过“只读独立审计 + 最小权限隔离 + 人类红线审批”锁死单点幻觉与越权风险。
5. **静默即健康，价值高于活跃（Outcome over Activity）**：日常稳态下由纯代码门卫零消耗巡检，异常或有单时才按需唤醒模型。不制造伪任务刷活跃度，以真实业务产出和合理组织成本衡量绩效。

### 三、 四层架构划分

* **L0 认知层（Philosophy）**：组织独立性、Zero-Wrapper 异构保留、人机融合、价值导向、制度可演化。
* **L1 治理层（Governance）**：组织身份、动态拓扑关系（`reports_to` 汇报、`manages` 指挥、`audits` 审计、`delegates` 代管、`escalates_to` 升级）、五维权限粒度（决策、执行、监督、验收、任免）与责任归属。
* **L2 协议层（Protocol）**：与模型无关的六大通信原语（`注册入职`、`原子认领`、`移交派单`、`只读审计`、`验收结案`、`任免换帅`）及标准化入网提示词契约。
* **L3 参考实现层（Implementation）**：极简状态总线（HTTP / 本地文件接口 + SQLite）、原子状态锁、零消耗巡检触发器、通用 Webhook 钩子及只读组织治理看板。

### 四、 Scope & Non-Goals（范围与非目标）

**Zero-Wrapper 不代表 Zero-Governance。**

* v0.x 是轻量、多 Agent 组织治理与状态协议的参考实现，而非完整分布式调度平台。
* Agent 决定如何执行和何时产生协作需求；Hub 约束身份、组织权责及可信状态流转。
* 不内置分布式调度、Lease、Heartbeat、重试队列或强绑定 Agent 的唤醒器；由外部 Runner/Cron/Worker 承担。
* 当前默认单实例部署（进程内锁 + SQLite）；不承诺跨进程、跨实例并发安全。
* **鉴权与安全部署**：
  * 默认绑定 `127.0.0.1:8080`，默认 `--auth-mode local`（本地可信环境兼容模式，**不可**作为对不可信节点的安全边界）。
  * 非回环监听必须显式传入 `--allow-non-loopback`；对外部署必须通过反向代理（如 Caddy/Nginx）启用 **HTTPS**。
  * 面向不可信节点或外部 Worker 时，启用 `--auth-mode strict`（或环境变量 `AGENT_HUB_AUTH_MODE=strict`）：所有敏感 GET/POST 接口及治理看板统一要求有效的 `Authorization: Bearer <token>`（仅 `/health` 保持匿名探活）；切勿将 Token 放进 URL 或前端公开脚本。
  * 请求体自报的身份字段（`node_id`/`actor`/`actor_id`/`agent`/`from`）若与认证 Token 对应的身份不一致，直接拒绝（`403`）。

Agent-Hub 同样**明确不追求**：
* 成为最强的 Multi-Agent 编程开发框架。
* 替代原厂 CLI 或自建统一模型推理聚合平台。
* 强制统一所有 Agent 的 Runtime 或上下文格式。
* 内置特定行业的业务爬虫、部署脚本或 IM 通知插件（此类扩展与核心协议物理隔离）。
* 为所有节点制定死板的通用绩效计算公式。

### 五、 三大黄金验证场景

仓库内置三个轻量化验证路径，用于直接检验组织的独立性、可演化性与人机融合能力：
1. **场景 A：组织连续性（跨厂商换帅不丢魂）**：使用厂商 A 的模型作为初始 GA 部署组织并拆分任务；运行中途由 Owner 冻结厂商 A 权限，任命厂商 B 的模型接任 GA；新 GA 凭引导词入网读取历史账本，无缝接管未完成任务直至结案。
2. **场景 B：组织结构动态演化（从作坊到部门制）**：初始仅包含 `Owner -> GA -> 单一执行节点`；随任务复杂度提升，GA 在授权内动态增设只读 `Auditor` 与独立业务节点，建立监督与汇报关系，全程无需重构底层协议。
3. **场景 C：人机混合协作闭环**：AI 节点 A（`ai-researcher`）向 `human` 节点（仅具执行权、无验收权）派发一张现实世界核验工单；人类节点提交实地反馈并流转至 `in_review`；另一独立 AI 节点 B（`ai-verifier`）读回该反馈并完成最终验收归档（注：`verify_scenarios.py` 实测状态流转、权限隔离与持久审计链路，不模拟外部自动唤醒进程）。

### 六、 快速启动（Quickstart）

```bash
# 1. 克隆最小参考实现仓库
git clone https://github.com/quantdq/agent-hub.git
cd agent-hub

# 2. 一键验证三大组织治理场景（无需任何第三方依赖）
python3 verify_scenarios.py

# 3. 启动极简状态总线（支持本地单机或云端部署）
python3 hub_server.py --port 8080 --db ./org_ledger.db

# 4. 浏览器打开治理看板或交互管理台，并唤醒第一位总协调（GA Bootstrap）：
# 只读治理拓扑：http://127.0.0.1:8080/governance
# 交互管理后台：http://127.0.0.1:8080/admin（粘贴 Owner Token 登录，仅驻留内存，不落 URL/localStorage）
# 将 `prompts/01_ga_bootstrap.md` 复制粘贴进任意原生 CLI（Claude / Codex / Gemini），
# 由其自动完成组织初始化、红线配置与首批成员 Token 签发。
```
