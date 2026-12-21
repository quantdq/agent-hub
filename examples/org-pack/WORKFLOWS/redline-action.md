---
id: redline-action
version: "2026.12.21"
trigger: manual
executor_type: llm_agent
role: coordinator
next:
  - done
red_line_approval: true
timeout_sec: 120
max_retries: 1
concurrency: 1
---
# Workflow: Red-Line Controlled Action (redline-action)

Prepare a single structured `action` (`target`, `operation`, `params`, `idempotency_key`) and return `status: "approval_required"`.
The kernel freezes the action digest and executes it directly only after explicit Human Owner approval.
