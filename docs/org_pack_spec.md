# Agent-Hub v2.1: Org-Pack Asset Architecture & Zero-Business Kernel Spec

> **One-liner**: The Hub is only a replaceable executor; **the organization itself is a portable Markdown asset pack (`org-pack/`)**. Any human or LLM reading the pack can understand and continue operating the organization across machines, kernels, or model providers.

## 1. Core Principles

1. **Assets > Code**: Charter (`ORG.md`), roles (`ROLES/*.md`), workflows (`WORKFLOWS/*.md`), controlled scripts (`SCRIPTS/`), and reviewed knowledge (`KNOWLEDGE/`) live in human- and LLM-readable files.
2. **Zero-Business Kernel**: `kernel/` contains no business prompts, company names, hardcoded roles, or vendor lock-in.
3. **Immutable Asset Revisions**: Publishing validates all files, regenerates `README.md` index, commits to Git (`asset_rev`), and materializes read-only snapshots. In-flight tasks stay bound to their `asset_rev`; emergency security overrides (token revocation, kill switch, red-line rules) apply immediately across all versions.
4. **Transactional State Machine & Side-Effect Idempotency**:
   - SQLite WAL + `BEGIN IMMEDIATE` with 7 fixed states: `pending | running | awaiting_approval | review | done | failed | dead_letter`.
   - Parent completion, child derivation (`depth <= 5`), and audit logging commit or roll back atomically.
   - External side-effects register a stable `idempotency_key` + `action_hash` in `effects` prior to execution. Verifiable post-crash effects reuse their `result_ref`; unverifiable outcomes pause in `review`.
5. **Real Security Boundaries**:
   - Tokens are stored only as SHA256 digests (`hmac.compare_digest`).
   - Only `human_owner` tokens may approve/deny red-line actions; approved frozen actions execute directly without re-invoking the LLM.
   - Controlled scripts execute with `shell=False`, process-group timeout, and optional `systemd-run` low-privilege sandboxing (no silent fallback to privileged execution).

## 2. Directory Layout

```text
org-pack/
├── README.md            # Entrypoint & auto-generated index
├── ORG.md               # Charter, L0–L3 authority, red lines, untrusted-data policy
├── ROLES/*.md           # Role contracts (strict frontmatter: id, layer, model)
├── WORKFLOWS/*.md       # Strict frontmatter (kernel) + SOP body (LLM/human)
├── SCRIPTS/*            # Controlled rule/patrol scripts (stdin/stdout JSON)
├── KNOWLEDGE/*.md       # Reviewed organizational knowledge (+ _inbox.md)
└── STATE/
    ├── handoff.md       # Atomically replaced in-flight summary
    └── decisions.jsonl  # Append-only SHA256 hash-chained decision ledger
```

## 3. Quickstart CLI

```bash
# Validate the example org-pack
python3 -m kernel.cli --org-pack ./examples/org-pack validate

# Run the 11-scenario fault-injection & migration acceptance suite
python3 -m unittest discover -s tests -v
```
