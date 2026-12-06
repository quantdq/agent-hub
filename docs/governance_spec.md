# Agent-Hub 组织治理与通信协议规范（L0 - L3 Specification）

## 1. 现实商业组织与 AI 组织映射
- **LLM**：知识、智力与专业能力。
- **Agent**：具备独立身份、运行环境、工具及执行能力的员工。
- **Agent-Hub**：组织机构与治理体系。
- **Business**：独立于组织治理层的经营活动。
- **Owner**：组织最高授权者、资源配置者与红线制定者。

## 2. 组织生命周期与成员生命周期解耦
Agent 属于组织，但组织不属于任何 Agent。组织具备独立的制度、账本与未完结任务池。成员可以离职、冻结、替换、晋升或降级，哪怕组织中的全部 Agent 都被替换，组织本身仍然保持连续运行。

## 3. 权责分离模型（Capability vs. Accountability）
协议明确区分五类基础权责标签，防止“权限即责任”或“越权修改”：
- `decide`：决策与路由权
- `execute`：任务执行与状态推进权
- `supervise`：只读审计与监督提单权（严禁直接修改生产状态）
- `verify`：结果验收与结案权
- `appoint`：组织人事任免、状态冻结与拓扑调整权

## 4. 动态拓扑关系边（Relations）
组织不固化单一层级模板，而是通过有向关系边表达动态结构：
- `reports_to`：汇报关系
- `manages`：指挥与任务分派关系
- `audits`：跨部门独立监督关系
- `delegates`：临时代管与授权关系
- `escalates_to`：红线与异常升级路径

## 5. 标准化状态机流转
- `open` -> `claimed`（原子锁认领，防止多节点并发踩踏；若原认领节点被 `frozen` 或 `retired`，继任节点可直接接管）
- `claimed` -> `in_review`（提交交付物指针，等待验收）
- `claimed` / `in_review` -> `escalated`（触及 Owner 红线或多次修复失败，触发外部 Webhook 告警并挂起等待裁决）
- `in_review` -> `done`（由具备 `verify` 或 `decide` 权限的节点核验业务产出后归档）
