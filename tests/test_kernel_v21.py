"""Agent-Hub v2.1 Kernel Acceptance & Fault-Injection Test Suite (zero external deps)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from kernel.assets import AssetValidationError, validate_org_pack
from kernel.auth import AuthManager, generate_token
from kernel.engine import HubKernel, PermissionDeniedError
from kernel.executor import ScriptExecConfig
from kernel.store import HubStore, StateConflictError

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_ORG_PACK = REPO_ROOT / "examples" / "org-pack"


class ScriptedLLMAdapter:
    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def invoke(self, *, system_prompt, user_prompt, model_hint, timeout_sec, task_id, workflow_id) -> str:
        self.calls.append({
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "model_hint": model_hint,
            "task_id": task_id,
            "workflow_id": workflow_id,
        })
        if not self.responses:
            raise RuntimeError("no scripted LLM response left")
        return self.responses.pop(0)


class MockExternalHandler:
    def __init__(self, *, fail_check: bool = False, fail_execute_after_apply: bool = False):
        self.executed: dict[str, str] = {}
        self.execute_calls = 0
        self.fail_check = fail_check
        self.fail_execute_after_apply = fail_execute_after_apply

    def check_existing(self, idempotency_key: str, action: dict) -> tuple[bool, str]:
        if self.fail_check:
            raise RuntimeError("external verification endpoint unreachable")
        if idempotency_key in self.executed:
            return True, self.executed[idempotency_key]
        return False, ""

    def execute(self, idempotency_key: str, action: dict) -> str:
        self.execute_calls += 1
        ref = f"EXT-{self.execute_calls}-{idempotency_key}"
        self.executed[idempotency_key] = ref
        if self.fail_execute_after_apply:
            raise RuntimeError("network_drop_after_external_commit")
        return ref


class KernelV21AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-hub-v21-test-"))
        self.org_pack = self.tmp / "org-pack"
        shutil.copytree(EXAMPLE_ORG_PACK, self.org_pack, ignore=shutil.ignore_patterns(".git"))
        self.snapshots = self.tmp / "snapshots"
        self.db_path = self.tmp / "data" / "hub.db"

        self.alerts: list[tuple[str, str]] = []
        self.auth = AuthManager()
        self.owner_tok = generate_token()
        self.coord_tok = generate_token()
        self.code_tok = generate_token()
        self.biz_tok = generate_token()

        self.auth.register_raw_token(
            principal_id="owner", kind="human_owner", role="owner", layer="all",
            raw_token=self.owner_tok, can_approve=True, can_review=True,
        )
        self.auth.register_raw_token(
            principal_id="ga-coordinator", kind="agent", role="coordinator", layer="all",
            raw_token=self.coord_tok, can_approve=False, can_review=True,
        )
        self.auth.register_raw_token(
            principal_id="code-patrol", kind="agent", role="code", layer="core",
            raw_token=self.code_tok, can_approve=False, can_review=False,
        )
        self.auth.register_raw_token(
            principal_id="biz-lead", kind="agent", role="biz", layer="biz",
            raw_token=self.biz_tok, can_approve=False, can_review=False,
        )

    def tearDown(self):
        for p in self.tmp.rglob("*"):
            try:
                p.chmod(0o755 if p.is_dir() else 0o644)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_kernel(self, llm=None, action_handler=None, script_config=None) -> HubKernel:
        k = HubKernel(
            org_pack_dir=self.org_pack,
            db_path=self.db_path,
            snapshots_dir=self.snapshots,
            auth=self.auth,
            llm_adapter=llm,
            action_handler=action_handler,
            script_config=script_config,
            alert_fn=lambda t, b: self.alerts.append((t, b)),
        )
        k.publish_assets("test publish")
        return k

    def test_01_patrol_llm_and_redline_approval_e2e(self):
        llm = ScriptedLLMAdapter([
            json.dumps({
                "status": "ok",
                "next": "redline-action",
                "result": {"summary": "Pricing change requires human approval"},
                "lesson": "All billing changes must go through redline approval",
            }),
            json.dumps({
                "status": "approval_required",
                "next": "done",
                "result": {
                    "reason": "Update subscription tier price",
                    "action": {
                        "target": "billing-api",
                        "operation": "billing_change",
                        "params": {"price_usd": 9.99},
                        "idempotency_key": "act-price-001",
                    },
                },
            }),
        ])
        handler = MockExternalHandler()
        k = self._make_kernel(llm=llm, action_handler=handler)

        t_patrol, created = k.enqueue_cron(
            workflow_id="daily-patrol",
            scheduled_slot="2026-12-21T08:10",
            payload={"open_tickets": [{"id": "TICKET-1", "title": "Pricing update"}]},
        )
        self.assertTrue(created)
        r1 = k.claim_and_execute(task_id=t_patrol["id"], raw_token=self.code_tok)
        self.assertEqual(r1["state"], "done")
        t_ga_id = r1["child_task_id"]

        r2 = k.claim_and_execute(task_id=t_ga_id, raw_token=self.coord_tok)
        self.assertEqual(r2["state"], "done")
        t_red_id = r2["child_task_id"]
        inbox_text = (self.org_pack / "KNOWLEDGE" / "_inbox.md").read_text(encoding="utf-8")
        self.assertIn("All billing changes must go through redline approval", inbox_text)

        r3 = k.claim_and_execute(task_id=t_red_id, raw_token=self.coord_tok)
        self.assertEqual(r3["state"], "awaiting_approval")
        apr_id = r3["approval_id"]
        self.assertEqual(handler.execute_calls, 0)

        with self.assertRaises(PermissionDeniedError):
            k.approve_action(approval_id=apr_id, raw_token=self.coord_tok, approve=True)

        llm_calls_before = len(llm.calls)
        r4 = k.approve_action(approval_id=apr_id, raw_token=self.owner_tok, approve=True)
        self.assertEqual(r4["state"], "done")
        self.assertEqual(len(llm.calls), llm_calls_before)
        self.assertEqual(handler.execute_calls, 1)

        with self.assertRaises(StateConflictError):
            k.approve_action(approval_id=apr_id, raw_token=self.owner_tok, approve=True)

        ok, cnt = HubStore.verify_decisions_chain(self.org_pack / "STATE" / "decisions.jsonl")
        self.assertTrue(ok)
        self.assertGreaterEqual(cnt, 1)

    def test_02_bad_json_retries_to_dead_letter(self):
        llm = ScriptedLLMAdapter(["not json", "{broken", '{"status":"invalid"}'])
        k = self._make_kernel(llm=llm)
        t, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-bad-1", payload={"x": 1})
        self.assertEqual(k.claim_and_execute(task_id=t["id"], raw_token=self.coord_tok)["state"], "pending")
        self.assertEqual(k.claim_and_execute(task_id=t["id"], raw_token=self.coord_tok)["state"], "pending")
        self.assertEqual(k.claim_and_execute(task_id=t["id"], raw_token=self.coord_tok)["state"], "dead_letter")

    def test_03_lease_expiry_and_stale_attempt_rejected(self):
        k = self._make_kernel()
        t1, _ = k.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="slot-lease-1", payload={})
        claimed = k.store.claim_task(task_id=t1["id"], actor="code-patrol", concurrency_limit=1, lease_sec=1)
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET lease_until = '2020-01-01T00:00:00Z' WHERE id = ?", (t1["id"],))
        conn.commit()
        conn.close()

        with self.assertRaises(StateConflictError):
            k.store.complete_and_derive(
                task_id=t1["id"], attempt_id=claimed["attempt_id"], actor="code-patrol",
                result={"ok": True}, next_workflow_id="done",
            )
        reaped = k.reap()
        self.assertIn(t1["id"], reaped["reaped_tasks"])
        self.assertEqual(k.store.get_task(t1["id"])["state"], "pending")

        t2, _ = k.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="slot-lease-2", payload={})
        k.store.claim_task(task_id=t2["id"], actor="code-patrol", concurrency_limit=1, lease_sec=10)
        k.store.begin_effect(idempotency_key="eff-crash-1", task_id=t2["id"], action={"op": "push"})
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET lease_until = '2020-01-01T00:00:00Z' WHERE id = ?", (t2["id"],))
        conn.commit()
        conn.close()
        reaped2 = k.reap()
        self.assertIn(t2["id"], reaped2["review_tasks"])
        self.assertEqual(k.store.get_task(t2["id"])["state"], "review")

    def test_04_external_effect_idempotency_and_crash_recovery(self):
        handler = MockExternalHandler(fail_execute_after_apply=True)
        llm = ScriptedLLMAdapter([
            json.dumps({
                "status": "ok", "next": "done",
                "result": {"msg": "sync", "action": {"target": "repo", "operation": "doc_sync", "params": {"f": "a.md"}, "idempotency_key": "eff-sync-1"}},
            }),
        ])
        k = self._make_kernel(llm=llm, action_handler=handler)
        t, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-eff-1", payload={})
        self.assertEqual(k.claim_and_execute(task_id=t["id"], raw_token=self.coord_tok)["state"], "done")
        self.assertEqual(handler.execute_calls, 1)

        k.llm_adapter = ScriptedLLMAdapter([
            json.dumps({
                "status": "ok", "next": "done",
                "result": {"msg": "tamper", "action": {"target": "repo", "operation": "doc_sync", "params": {"f": "OTHER.md"}, "idempotency_key": "eff-sync-1"}},
            }),
        ])
        t2, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-eff-2", payload={})
        self.assertEqual(k.claim_and_execute(task_id=t2["id"], raw_token=self.coord_tok)["state"], "review")

        handler_unverif = MockExternalHandler(fail_check=True)
        k.action_handler = handler_unverif
        k.llm_adapter = ScriptedLLMAdapter([
            json.dumps({
                "status": "ok", "next": "done",
                "result": {"msg": "x", "action": {"target": "ext", "operation": "doc_sync", "params": {"f": "b.md"}, "idempotency_key": "eff-unverif-1"}},
            }),
        ])
        t3, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-eff-3", payload={})
        self.assertEqual(k.claim_and_execute(task_id=t3["id"], raw_token=self.coord_tok)["state"], "review")
        self.assertEqual(handler_unverif.execute_calls, 0)

    def test_05_transactional_derivation_rollback_and_depth_limit(self):
        k = self._make_kernel()
        t, _ = k.enqueue_cron(
            workflow_id="daily-patrol", scheduled_slot="slot-tx-1",
            payload={"open_tickets": [{"id": "TICKET-1"}]},
        )
        with self.assertRaises(RuntimeError):
            k.claim_and_execute(task_id=t["id"], raw_token=self.code_tok, inject_crash_mid_derive=True)
        self.assertEqual(k.store.get_task(t["id"])["state"], "running")
        self.assertEqual(len([x for x in k.store.list_tasks() if x["parent_task_id"] == t["id"]]), 0)

        t_deep, _ = k.store.create_task(
            workflow_id="daily-patrol", payload={}, asset_rev=k.assets.active_rev,
            idempotency_key="deep-parent", depth=5,
        )
        c_deep = k.store.claim_task(task_id=t_deep["id"], actor="code-patrol", concurrency_limit=10, lease_sec=60)
        res = k.store.complete_and_derive(
            task_id=t_deep["id"], attempt_id=c_deep["attempt_id"], actor="code-patrol",
            result={"ok": True}, next_workflow_id="ga-triage",
        )
        self.assertEqual(k.store.get_task(res["child_task_id"])["state"], "dead_letter")

    def test_06_dedup_and_concurrency_limit(self):
        k = self._make_kernel()
        t1, c1 = k.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="2026-12-21T08:10")
        t1_dup, c1_dup = k.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="2026-12-21T08:10")
        self.assertTrue(c1)
        self.assertFalse(c1_dup)
        self.assertEqual(t1["id"], t1_dup["id"])

        t2, _ = k.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="2026-12-21T11:10")
        self.assertIsNotNone(k.store.claim_task(task_id=t1["id"], actor="code-patrol", concurrency_limit=1, lease_sec=60))
        self.assertIsNone(k.store.claim_task(task_id=t2["id"], actor="code-patrol", concurrency_limit=1, lease_sec=60))

    def test_07_approval_tamper_expiry_and_bypass_blocked(self):
        llm = ScriptedLLMAdapter([
            json.dumps({
                "status": "ok", "next": "done",
                "result": {"action": {"target": "proxy", "operation": "infra_network_change", "params": {"port": 443}, "idempotency_key": "act-net-1"}},
            }),
        ])
        k = self._make_kernel(llm=llm)
        t, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-bypass-1", payload={})
        r = k.claim_and_execute(task_id=t["id"], raw_token=self.coord_tok)
        self.assertEqual(r["state"], "awaiting_approval")

        with self.assertRaises(StateConflictError):
            k.approve_action(approval_id=r["approval_id"], raw_token=self.owner_tok, approve=True, expected_action_hash="0" * 64)

        k.approve_action(approval_id=r["approval_id"], raw_token=self.owner_tok, approve=False)
        self.assertEqual(k.store.get_task(t["id"])["state"], "failed")

    def test_08_immutable_asset_rev_and_emergency_security_override(self):
        llm = ScriptedLLMAdapter([
            json.dumps({"status": "ok", "next": "done", "result": {"v": 1}}),
            json.dumps({"status": "ok", "next": "done", "result": {"v": 2}}),
        ])
        k = self._make_kernel(llm=llm)
        rev1 = k.assets.active_rev
        t_old, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-rev-old", payload={})

        wf_path = self.org_pack / "WORKFLOWS" / "ga-triage.md"
        wf_path.write_text(wf_path.read_text(encoding="utf-8") + "\n<!-- MARKER_V2_SOP -->\n", encoding="utf-8")
        k.publish_assets("update ga-triage to v2")
        t_new, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-rev-new", payload={})

        k.claim_and_execute(task_id=t_old["id"], raw_token=self.coord_tok)
        k.claim_and_execute(task_id=t_new["id"], raw_token=self.coord_tok)
        self.assertNotIn("MARKER_V2_SOP", llm.calls[0]["user_prompt"])
        self.assertIn("MARKER_V2_SOP", llm.calls[1]["user_prompt"])

        t_revoked, _ = k.store.create_task(
            workflow_id="ga-triage", payload={}, asset_rev=rev1, idempotency_key="evt-rev-revoke"
        )
        self.auth.revoke_principal("ga-coordinator")
        with self.assertRaises(PermissionDeniedError):
            k.claim_and_execute(task_id=t_revoked["id"], raw_token=self.coord_tok)

    def test_09_review_guards_and_invalid_assets_rejected(self):
        llm = ScriptedLLMAdapter([json.dumps({"status": "review", "next": "done", "result": {"reason": "needs check"}})])
        k = self._make_kernel(llm=llm)
        t, _ = k.enqueue_event(workflow_id="ga-triage", event_id="evt-rev-1", payload={})
        k.claim_and_execute(task_id=t["id"], raw_token=self.coord_tok)

        with self.assertRaises(PermissionDeniedError):
            k.review_task(task_id=t["id"], raw_token=self.biz_tok, decision="done")

        bad_dir = self.tmp / "bad-pack"
        shutil.copytree(self.org_pack, bad_dir, ignore=shutil.ignore_patterns(".git"))
        wf_p = bad_dir / "WORKFLOWS" / "daily-patrol.md"
        wf_p.write_text(wf_p.read_text(encoding="utf-8").replace("patrol_example.py", "../ORG.md"), encoding="utf-8")
        with self.assertRaises(AssetValidationError):
            validate_org_pack(bad_dir)

    def test_10_org_only_and_runtime_migration(self):
        k1 = self._make_kernel()
        t, _ = k1.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="mig-slot-1", payload={})
        k1.claim_and_execute(task_id=t["id"], raw_token=self.code_tok)

        new_org_host = self.tmp / "new-org-host"
        shutil.copytree(self.org_pack, new_org_host / "org-pack")
        k_org = HubKernel(
            org_pack_dir=new_org_host / "org-pack",
            db_path=new_org_host / "data" / "hub.db",
            snapshots_dir=new_org_host / "snapshots",
            auth=self.auth,
        )
        self.assertIn("daily-patrol", k_org.load_latest_assets().workflows)
        self.assertEqual(len(k_org.store.list_tasks()), 0)

        new_rt_host = self.tmp / "new-rt-host"
        shutil.copytree(self.org_pack, new_rt_host / "org-pack")
        k1.store.backup_to(new_rt_host / "data" / "hub.db")
        k_rt = HubKernel(
            org_pack_dir=new_rt_host / "org-pack",
            db_path=new_rt_host / "data" / "hub.db",
            snapshots_dir=new_rt_host / "snapshots",
            auth=self.auth,
        )
        k_rt.load_latest_assets()
        self.assertEqual(k_rt.store.get_task(t["id"])["state"], "done")
        self.assertIsNone(k_rt.store.claim_task(task_id=t["id"], actor="code-patrol", concurrency_limit=1, lease_sec=60))

    def test_11_sandbox_failure_no_silent_fallback(self):
        k = self._make_kernel(script_config=ScriptExecConfig(use_systemd_sandbox=True, run_user="nonexistent_hubrun_user"))
        t, _ = k.enqueue_cron(workflow_id="daily-patrol", scheduled_slot="slot-sbx-1", payload={})
        res = k.claim_and_execute(task_id=t["id"], raw_token=self.code_tok)
        self.assertNotEqual(res["state"], "done")


if __name__ == "__main__":
    unittest.main()
