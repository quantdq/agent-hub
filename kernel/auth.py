"""Authentication, authorization, and emergency security policy (SHA256 token digests)."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import secrets
from typing import Iterable


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class Principal:
    principal_id: str
    kind: str  # "human_owner" | "agent" | "system"
    role: str  # matches ROLES/<id>.md or "owner" / "kernel"
    layer: str  # "all" | "core" | "biz"
    token_sha256: str
    can_approve: bool = False
    can_review: bool = False
    allowed_workflows: tuple[str, ...] = ()  # empty => all workflows in layer/role
    active: bool = True


@dataclass
class SecurityPolicy:
    """Real-time security overrides that apply immediately across all asset_revs."""

    emergency_halt: bool = False
    revoked_principals: set[str] = field(default_factory=set)
    revoked_token_hashes: set[str] = field(default_factory=set)
    redline_operations: set[str] = field(default_factory=lambda: {
        "payment",
        "billing_change",
        "account_create",
        "credential_access",
        "compliance_change",
        "external_announcement",
        "homepage_positioning",
        "infra_network_change",
        "crontab_change",
        "irreversible_delete",
        "org_policy_modify",
        "contract_quote",
    })

    def is_redline_operation(self, operation: str) -> bool:
        return operation.strip().lower() in self.redline_operations


class AuthManager:
    """Authenticates tokens by SHA256 digest and enforces role/owner/approval boundaries."""

    def __init__(self, policy: SecurityPolicy | None = None):
        self._principals_by_id: dict[str, Principal] = {}
        self._principals_by_hash: dict[str, Principal] = {}
        self.policy = policy or SecurityPolicy()

    def register(self, principal: Principal) -> None:
        if principal.can_approve and principal.kind != "human_owner":
            raise ValueError("only human_owner principals may hold approval permission")
        self._principals_by_id[principal.principal_id] = principal
        self._principals_by_hash[principal.token_sha256] = principal

    def register_raw_token(
        self,
        *,
        principal_id: str,
        kind: str,
        role: str,
        layer: str,
        raw_token: str,
        can_approve: bool = False,
        can_review: bool = False,
        allowed_workflows: Iterable[str] = (),
        active: bool = True,
    ) -> Principal:
        p = Principal(
            principal_id=principal_id,
            kind=kind,
            role=role,
            layer=layer,
            token_sha256=hash_token(raw_token),
            can_approve=can_approve,
            can_review=can_review,
            allowed_workflows=tuple(allowed_workflows),
            active=active,
        )
        self.register(p)
        return p

    def authenticate(self, raw_token: str) -> Principal | None:
        if not raw_token:
            return None
        digest = hash_token(raw_token)
        if digest in self.policy.revoked_token_hashes:
            return None
        for stored_hash, principal in self._principals_by_hash.items():
            if hmac.compare_digest(stored_hash, digest):
                if not principal.active or principal.principal_id in self.policy.revoked_principals:
                    return None
                return principal
        return None

    def revoke_principal(self, principal_id: str) -> None:
        self.policy.revoked_principals.add(principal_id)
        p = self._principals_by_id.get(principal_id)
        if p:
            self.policy.revoked_token_hashes.add(p.token_sha256)

    def can_claim_workflow(self, principal: Principal, workflow_id: str, workflow_role: str | None, workflow_layer: str) -> bool:
        if self.policy.emergency_halt:
            return False
        if not principal.active or principal.principal_id in self.policy.revoked_principals:
            return False
        if principal.kind == "system":
            return True
        if principal.allowed_workflows and workflow_id not in principal.allowed_workflows:
            return False
        if principal.layer != "all" and principal.layer != workflow_layer:
            return False
        if workflow_role and principal.role not in (workflow_role, "coordinator", "owner", "kernel"):
            return False
        return True

    def can_approve(self, principal: Principal) -> bool:
        if self.policy.emergency_halt:
            return False
        if not principal.active or principal.principal_id in self.policy.revoked_principals:
            return False
        return principal.kind == "human_owner" and principal.can_approve

    def can_review(self, principal: Principal, task_owner: str) -> bool:
        if self.policy.emergency_halt:
            return False
        if not principal.active or principal.principal_id in self.policy.revoked_principals:
            return False
        if principal.kind == "human_owner":
            return True
        if principal.can_review and principal.role in ("coordinator", "owner"):
            return True
        if principal.can_review and principal.principal_id == task_owner:
            return True
        return False

    def save_digest_file(self, path: Path) -> None:
        """Persist principals with SHA256 token digests only (never raw tokens)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "principals": [
                {
                    "principal_id": p.principal_id,
                    "kind": p.kind,
                    "role": p.role,
                    "layer": p.layer,
                    "token_sha256": p.token_sha256,
                    "can_approve": p.can_approve,
                    "can_review": p.can_review,
                    "allowed_workflows": list(p.allowed_workflows),
                    "active": p.active,
                }
                for p in self._principals_by_id.values()
            ]
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)

    @classmethod
    def from_digest_file(cls, path: Path, policy: SecurityPolicy | None = None) -> "AuthManager":
        mgr = cls(policy=policy)
        data = json.loads(path.read_text(encoding="utf-8"))
        for rec in data.get("principals", []):
            mgr.register(Principal(
                principal_id=rec["principal_id"],
                kind=rec["kind"],
                role=rec["role"],
                layer=rec["layer"],
                token_sha256=rec["token_sha256"],
                can_approve=bool(rec.get("can_approve", False)),
                can_review=bool(rec.get("can_review", False)),
                allowed_workflows=tuple(rec.get("allowed_workflows") or ()),
                active=bool(rec.get("active", True)),
            ))
        return mgr
