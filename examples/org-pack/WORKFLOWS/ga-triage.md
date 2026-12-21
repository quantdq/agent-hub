---
id: ga-triage
version: "2026.12.21"
trigger: 'event("hub.core.ticket")'
executor_type: llm_agent
role: coordinator
next:
  - redline-action
  - done
red_line_approval: false
timeout_sec: 180
max_retries: 2
concurrency: 1
---
# Workflow: Coordinator Triage (ga-triage)

Evaluate incoming core tickets using verified facts only.
- Routine L1/L2 resolutions finish with `next: "done"`.
- Red-line requests route to `next: "redline-action"` or return `status: "approval_required"`.
- Uncertain external side-effects pause in `status: "review"`.
