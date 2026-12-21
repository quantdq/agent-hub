"""Agent-Hub v2.1 Core Kernel Orchestrator."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .assets import AssetBundle, AssetManager, AssetValidationError, WorkflowAsset
from .auth import AuthManager, Principal
from .executor import (
    ExternalActionHandler,
    LLMAdapter,
    OutputProtocolError,
    ScriptExecConfig,
    ScriptExecutor,
    build_llm_messages,
    parse_unified_output,
)
from .store import HubStore, IdempotencyConflictError, StateConflictError, action_digest


class PermissionDeniedError(PermissionError):
    """Raised when principal lacks permission or hits emergency security policy."""


class HubKernel:
    """Zero-business execution kernel implementing Spec v2.1."""

    def __init__(
        self,
        *,
        org_pack_dir: Path,
        db_path: Path,
        snapshots_dir: Path,
        auth: AuthManager,
        llm_adapter: LLMAdapter | None = None,
        script_config: ScriptExecConfig | None = None,
        action_handler: ExternalActionHandler | None = None,
        alert_fn: Callable[[str, str], None] | None = None,
        alert_prefix: str = "[Agent-Hub] ",
    ):
        self.org_pack_dir = org_pack_dir.resolve()
        self.store = HubStore(db_path)
        self.auth = auth
        self.alert_fn = alert_fn
        self.alert_prefix = alert_prefix
        self.assets = AssetManager(self.org_pack_dir, snapshots_dir, on_alert=self._safe_alert)
        self.script_executor = ScriptExecutor(script_config)
        self.llm_adapter = llm_adapter
        self.action_handler = action_handler

    def _safe_alert(self, title: str, body: str) -> None:
        if not self.alert_fn:
            return
        try:
            full_title = title if title.startswith(self.alert_prefix) else f"{self.alert_prefix}{title}"
            self.alert_fn(full_title, body)
        except Exception:
            # Notification failure must never roll back committed business transactions
            pass

    def _sync_state_files(self) -> None:
        try:
            self.store.export_handoff_md(self.org_pack_dir / "STATE" / "handoff.md")
            self.store.sync_decisions_jsonl(self.org_pack_dir / "STATE" / "decisions.jsonl")
        except Exception as exc:
            self._safe_alert("状态文件导出异常", f"同步 STATE 文件失败（不影响已提交事务）：{exc}")

    def publish_assets(self, message: str = "publish org-pack") -> AssetBundle:
        return self.assets.publish(message)

    def load_latest_assets(self) -> AssetBundle:
        return self.assets.load_latest()

    def _require_principal(self, raw_token: str) -> Principal:
        p = self.auth.authenticate(raw_token)
        if not p:
            raise PermissionDeniedError("invalid or revoked token")
        return p

    def _workflow_layer(self, bundle: AssetBundle, wf: WorkflowAsset) -> str:
        if wf.role and wf.role in bundle.roles:
            return bundle.roles[wf.role].layer
        return "core"

    def enqueue_task(
        self,
        *,
        workflow_id: str,
        payload: dict[str, Any],
        idempotency_key: str,
        actor: str = "scheduler",
    ) -> tuple[dict[str, Any], bool]:
        if self.auth.policy.emergency_halt:
            raise PermissionDeniedError("emergency halt active; scheduling disabled")
        bundle = self.assets.active_bundle
        if bundle is None:
            raise AssetValidationError("no valid published asset version loaded; refusing to schedule")
        if workflow_id not in bundle.workflows:
            raise ValueError(f"unknown workflow_id: {workflow_id}")
        task, created = self.store.create_task(
            workflow_id=workflow_id,
            payload=payload,
            asset_rev=bundle.asset_rev,
            idempotency_key=idempotency_key,
            actor=actor,
        )
        if created:
            self._sync_state_files()
        return task, created

    def enqueue_cron(self, *, workflow_id: str, scheduled_slot: str, payload: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
        return self.enqueue_task(
            workflow_id=workflow_id,
            payload=payload or {},
            idempotency_key=f"cron:{workflow_id}:{scheduled_slot}",
            actor="cron",
        )

    def enqueue_event(self, *, workflow_id: str, event_id: str, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return self.enqueue_task(
            workflow_id=workflow_id,
            payload=payload,
            idempotency_key=f"event:{workflow_id}:{event_id}",
            actor="event",
        )

    def claim_and_execute(
        self,
        *,
        task_id: str,
        raw_token: str,
        lease_sec: int | None = None,
        inject_crash_mid_derive: bool = False,
    ) -> dict[str, Any]:
        principal = self._require_principal(raw_token)
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"task not found: {task_id}")
        bundle = self.assets.load_revision(task["asset_rev"])
        wf = bundle.workflows[task["workflow_id"]]
        wf_layer = self._workflow_layer(bundle, wf)
        if not self.auth.can_claim_workflow(principal, wf.id, wf.role, wf_layer):
            self._safe_alert("权限阻断", f"{principal.principal_id} 尝试认领未授权工作流 {wf.id}")
            raise PermissionDeniedError(f"principal {principal.principal_id} cannot claim workflow {wf.id}")

        claimed = self.store.claim_task(
            task_id=task_id,
            actor=principal.principal_id,
            concurrency_limit=wf.concurrency,
            lease_sec=lease_sec or wf.timeout_sec,
        )
        if not claimed:
            return {"task_id": task_id, "claimed": False}
        attempt_id = claimed["attempt_id"]
        payload = json.loads(claimed["payload_json"] or "{}")

        try:
            if wf.executor_type in ("rule_worker", "patrol_worker"):
                out = self.script_executor.execute(bundle, wf, payload)
            else:
                if self.llm_adapter is None:
                    raise RuntimeError("no llm_adapter configured")
                assert wf.role is not None
                role_asset = bundle.roles[wf.role]
                sys_prompt, user_prompt = build_llm_messages(
                    bundle, wf, payload, last_error=claimed.get("last_error") or ""
                )
                raw_out = self.llm_adapter.invoke(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    model_hint=role_asset.model,
                    timeout_sec=wf.timeout_sec,
                    task_id=task_id,
                    workflow_id=wf.id,
                )
                out = parse_unified_output(raw_out, wf.next)
        except (OutputProtocolError, TimeoutError, RuntimeError) as exc:
            next_state = self.store.transition_on_failure(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=principal.principal_id,
                error=str(exc),
                max_retries=wf.max_retries,
                safe_to_retry=not bool(claimed.get("has_uncertain_effect")),
            )
            if next_state == "dead_letter":
                self._safe_alert("任务进入死信队列", f"任务 {task_id} ({wf.id}) 重试耗尽进入 dead_letter：{exc}")
            elif next_state == "review":
                self._safe_alert("外部副作用待复核", f"任务 {task_id} ({wf.id}) 失败且副作用不确定，进入 review：{exc}")
            self._sync_state_files()
            return {"task_id": task_id, "claimed": True, "state": next_state, "error": str(exc)}

        return self._apply_execution_output(
            task=claimed,
            bundle=bundle,
            wf=wf,
            principal=principal,
            out=out,
            inject_crash_mid_derive=inject_crash_mid_derive,
        )

    def _apply_execution_output(
        self,
        *,
        task: dict[str, Any],
        bundle: AssetBundle,
        wf: WorkflowAsset,
        principal: Principal,
        out: dict[str, Any],
        inject_crash_mid_derive: bool = False,
    ) -> dict[str, Any]:
        task_id = task["id"]
        attempt_id = task["attempt_id"]
        status = out["status"]
        result = out["result"]
        action = out.get("action") or (result.get("action") if isinstance(result.get("action"), dict) else None)

        # Enforce real red-line interception regardless of whether agent claims status=="ok"
        hits_redline = False
        if wf.red_line_approval and status == "ok":
            hits_redline = True
        if isinstance(action, dict):
            op = str(action.get("operation", ""))
            if self.auth.policy.is_redline_operation(op):
                hits_redline = True

        if status == "approval_required" or hits_redline:
            if not isinstance(action, dict) or not all(k in action for k in ("target", "operation", "params", "idempotency_key")):
                # Agent tried to bypass red-line without structured action -> block into review
                self.store.transition_to_review(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    actor=principal.principal_id,
                    result={"reason": "红线动作缺少结构化 action，已强制拦截", "raw_result": result},
                    reason="redline_missing_structured_action",
                )
                self._safe_alert("红线拦截", f"任务 {task_id} ({wf.id}) 命中红线但未提供规范冻结动作，已拦截至 review")
                self._sync_state_files()
                return {"task_id": task_id, "claimed": True, "state": "review"}

            apr = self.store.freeze_for_approval(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=principal.principal_id,
                reason=str(result.get("reason") or f"红线动作审批：{action['operation']}"),
                action=action,
            )
            self._safe_alert("待审批红线动作", f"审批 {apr['id']} / 任务 {task_id}：{apr['reason']}")
            self._sync_state_files()
            return {"task_id": task_id, "claimed": True, "state": "awaiting_approval", "approval_id": apr["id"]}

        if status == "review":
            self.store.transition_to_review(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=principal.principal_id,
                result=result,
                reason=str(result.get("reason") or "agent_requested_review"),
            )
            self._sync_state_files()
            return {"task_id": task_id, "claimed": True, "state": "review"}

        if status == "error":
            next_state = self.store.transition_on_failure(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=principal.principal_id,
                error=str(result.get("error") or "executor_returned_error"),
                max_retries=wf.max_retries,
                safe_to_retry=not bool(task.get("has_uncertain_effect")),
            )
            if next_state == "dead_letter":
                self._safe_alert("任务进入死信队列", f"任务 {task_id} ({wf.id}) 连续失败进入 dead_letter")
            self._sync_state_files()
            return {"task_id": task_id, "claimed": True, "state": next_state}

        # Non-redline external side-effect action executed via controlled handler with idempotency
        if isinstance(action, dict) and self.action_handler is not None:
            eff_res = self._execute_controlled_effect(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=principal.principal_id,
                action=action,
            )
            if eff_res["state"] != "succeeded":
                self._sync_state_files()
                return {"task_id": task_id, "claimed": True, "state": eff_res["state"], "detail": eff_res}
            result = {**result, "effect_ref": eff_res["result_ref"]}

        res = self.store.complete_and_derive(
            task_id=task_id,
            attempt_id=attempt_id,
            actor=principal.principal_id,
            result=result,
            next_workflow_id=out["next"],
            next_payload=result,
            inject_crash_after_parent_update=inject_crash_mid_derive,
        )
        if out.get("lesson"):
            self.store.append_lesson_inbox(
                self.org_pack_dir / "KNOWLEDGE" / "_inbox.md",
                task_id=task_id,
                asset_rev=bundle.asset_rev,
                source=principal.principal_id,
                lesson=out["lesson"],
            )
        self._sync_state_files()
        return {"task_id": task_id, "claimed": True, "state": "done", "child_task_id": res["child_task_id"]}

    def _execute_controlled_effect(
        self,
        *,
        task_id: str,
        attempt_id: str,
        actor: str,
        action: dict[str, Any],
    ) -> dict[str, Any]:
        assert self.action_handler is not None
        idem_key = str(action["idempotency_key"])
        try:
            eff = self.store.begin_effect(idempotency_key=idem_key, task_id=task_id, action=action)
        except IdempotencyConflictError as exc:
            self._safe_alert("幂等冲突告警", f"任务 {task_id} 幂等键 {idem_key} 对应不同动作内容：{exc}")
            self.store.transition_to_review(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                result={"reason": str(exc), "idempotency_key": idem_key},
                reason="idempotency_conflict",
                uncertain_effect=True,
            )
            return {"state": "review", "reason": str(exc)}

        if eff["status"] == "succeeded":
            return {"state": "succeeded", "result_ref": eff["result_ref"], "reused": True}

        # Check external system first on retry/recovery
        try:
            exists, existing_ref = self.action_handler.check_existing(idem_key, action)
        except Exception as exc:
            self.store.finish_effect(idempotency_key=idem_key, status="uncertain")
            self.store.transition_to_review(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                result={"reason": f"无法核验外部副作用状态：{exc}", "idempotency_key": idem_key},
                reason="unverifiable_external_effect",
                uncertain_effect=True,
            )
            self._safe_alert("外部副作用无法核验", f"任务 {task_id} 无法核验 {idem_key}，已暂停进入 review")
            return {"state": "review", "reason": str(exc)}

        if exists:
            self.store.finish_effect(idempotency_key=idem_key, status="succeeded", result_ref=existing_ref)
            return {"state": "succeeded", "result_ref": existing_ref, "reused": True}

        try:
            ref = self.action_handler.execute(idem_key, action)
        except Exception as exc:
            # After execution call throws, we cannot assume it didn't happen unless verifiable
            try:
                exists_after, ref_after = self.action_handler.check_existing(idem_key, action)
                if exists_after:
                    self.store.finish_effect(idempotency_key=idem_key, status="succeeded", result_ref=ref_after)
                    return {"state": "succeeded", "result_ref": ref_after, "reused": True}
            except Exception:
                pass
            self.store.finish_effect(idempotency_key=idem_key, status="uncertain")
            self.store.transition_to_review(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=actor,
                result={"reason": f"外部执行异常且结果未确认：{exc}", "idempotency_key": idem_key},
                reason="effect_execution_uncertain",
                uncertain_effect=True,
            )
            self._safe_alert("外部副作用异常待复核", f"任务 {task_id} 执行 {idem_key} 异常，已进入 review")
            return {"state": "review", "reason": str(exc)}

        self.store.finish_effect(idempotency_key=idem_key, status="succeeded", result_ref=ref)
        return {"state": "succeeded", "result_ref": ref, "reused": False}

    def approve_action(
        self,
        *,
        approval_id: str,
        raw_token: str,
        approve: bool,
        expected_action_hash: str | None = None,
    ) -> dict[str, Any]:
        """Human-only approval endpoint. On approve, executes frozen action directly without re-calling LLM."""
        principal = self._require_principal(raw_token)
        if not self.auth.can_approve(principal):
            self._safe_alert("非法审批尝试", f"{principal.principal_id} 尝试调用审批接口 {approval_id}")
            raise PermissionDeniedError("only human_owner token may approve or deny actions")

        dec = self.store.decide_approval(
            approval_id=approval_id,
            actor=principal.principal_id,
            approve=approve,
            expected_action_hash=expected_action_hash,
        )
        if not approve:
            self._sync_state_files()
            return dec

        # Execute the frozen action directly without re-calling LLM
        task_id = dec["task_id"]
        attempt_id = dec["attempt_id"]
        action = dec["action"]
        if action_digest(action) != dec["action_hash"]:
            raise StateConflictError("frozen action digest mismatch before execution")

        if self.action_handler is not None:
            eff_res = self._execute_controlled_effect(
                task_id=task_id,
                attempt_id=attempt_id,
                actor=principal.principal_id,
                action=action,
            )
            if eff_res["state"] != "succeeded":
                self._sync_state_files()
                return {"approval_id": approval_id, "task_id": task_id, "state": eff_res["state"]}
            result_obj = {"approved_by": principal.principal_id, "action": action, "effect_ref": eff_res["result_ref"]}
        else:
            result_obj = {"approved_by": principal.principal_id, "action": action}

        self.store.mark_approval_executed(approval_id)
        self.store.complete_and_derive(
            task_id=task_id,
            attempt_id=attempt_id,
            actor=principal.principal_id,
            result=result_obj,
            next_workflow_id="done",
        )
        self._sync_state_files()
        return {"approval_id": approval_id, "task_id": task_id, "state": "done", "result": result_obj}

    def review_task(
        self,
        *,
        task_id: str,
        raw_token: str,
        decision: str,
        note: str = "",
        confirmed_no_side_effect: bool = False,
        next_workflow_id: str = "done",
    ) -> dict[str, Any]:
        principal = self._require_principal(raw_token)
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"task not found: {task_id}")
        if not self.auth.can_review(principal, task["owner"]):
            self._safe_alert("非法复核尝试", f"{principal.principal_id} 尝试复核任务 {task_id}")
            raise PermissionDeniedError("principal not authorized to review this task")
        bundle = self.assets.load_revision(task["asset_rev"])
        wf = bundle.workflows[task["workflow_id"]]
        if decision == "done" and next_workflow_id not in wf.next:
            raise ValueError(f"next_workflow_id {next_workflow_id!r} not allowed by {wf.id}")
        # Red-line review cannot bypass human approval
        if wf.red_line_approval and decision == "done" and principal.kind != "human_owner":
            raise PermissionDeniedError("red-line task review cannot replace human_owner approval")

        res = self.store.resolve_review(
            task_id=task_id,
            actor=principal.principal_id,
            decision=decision,
            note=note,
            confirmed_no_side_effect=confirmed_no_side_effect,
            next_workflow_id=next_workflow_id,
        )
        self._sync_state_files()
        return res

    def reap(self) -> dict[str, list[str]]:
        res = self.store.reap_expired()
        if res["expired_approvals"]:
            self._safe_alert("审批超时", f"以下审批已超时失效：{', '.join(res['expired_approvals'])}")
        if res["review_tasks"]:
            self._safe_alert("租约过期且副作用不确定", f"以下任务已转入 review：{', '.join(res['review_tasks'])}")
        if any(res.values()):
            self._sync_state_files()
        return res
