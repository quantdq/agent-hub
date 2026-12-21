"""Immutable org-pack Asset Loader, Validator, README Index Generator & Git Publisher."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import Any

from .frontmatter import (
    FrontmatterError,
    parse_frontmatter,
    validate_role_frontmatter,
    validate_workflow_frontmatter,
)


class AssetValidationError(ValueError):
    """Raised when an org-pack fails validation."""


@dataclass(frozen=True)
class RoleAsset:
    id: str
    layer: str
    model: str
    path: Path
    body: str
    sha256: str


@dataclass(frozen=True)
class WorkflowAsset:
    id: str
    version: str
    trigger: str
    executor_type: str
    role: str | None
    script: str | None
    script_path: Path | None
    next: tuple[str, ...]
    red_line_approval: bool
    timeout_sec: int
    max_retries: int
    concurrency: int
    path: Path
    body: str
    sha256: str


@dataclass(frozen=True)
class KnowledgeAsset:
    name: str
    path: Path
    body: str
    roles: tuple[str, ...]
    tags: tuple[str, ...]
    sha256: str


@dataclass(frozen=True)
class AssetBundle:
    asset_rev: str
    root: Path
    org_md: str
    readme_md: str
    roles: dict[str, RoleAsset]
    workflows: dict[str, WorkflowAsset]
    knowledge: dict[str, KnowledgeAsset]
    file_hashes: dict[str, str]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _first_heading(text: str, fallback: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    return fallback


def _extract_meta_list(text: str, prefix: str) -> tuple[str, ...]:
    for line in text.splitlines()[:12]:
        if line.strip().startswith(prefix):
            rest = line.strip()[len(prefix):]
            items = re.findall(r"`([a-z0-9_-]+)`", rest)
            return tuple(items)
    return ()


def _check_safe_script_path(scripts_root: Path, rel_script: str) -> Path:
    if os.path.isabs(rel_script) or ".." in Path(rel_script).parts:
        raise AssetValidationError(f"script path escapes SCRIPTS/: {rel_script!r}")
    candidate = scripts_root / rel_script
    if not candidate.exists():
        raise AssetValidationError(f"referenced script does not exist: {rel_script!r}")
    if candidate.is_symlink():
        raise AssetValidationError(f"symlink scripts are forbidden: {rel_script!r}")
    resolved_root = scripts_root.resolve()
    resolved_candidate = candidate.resolve()
    try:
        resolved_candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise AssetValidationError(f"script path escapes SCRIPTS/ after resolve: {rel_script!r}") from exc
    if not resolved_candidate.is_file():
        raise AssetValidationError(f"script path is not a regular file: {rel_script!r}")
    mode = resolved_candidate.stat().st_mode
    if mode & stat.S_IWOTH:
        raise AssetValidationError(f"insecure world-writable script permissions: {rel_script!r}")
    return resolved_candidate


def generate_readme_index(org_pack_dir: Path) -> str:
    """Regenerate the AUTO-INDEX table in README.md and return updated README content."""
    readme_path = org_pack_dir / "README.md"
    if not readme_path.is_file():
        raise AssetValidationError("missing README.md")
    text = readme_path.read_text(encoding="utf-8")
    rows: list[tuple[str, str, str]] = []

    org_path = org_pack_dir / "ORG.md"
    if org_path.is_file():
        rows.append(("宪法", "ORG.md", _first_heading(org_path.read_text(encoding="utf-8"), "组织宪法")))

    for p in sorted((org_pack_dir / "ROLES").glob("*.md")):
        rows.append(("岗位", f"ROLES/{p.name}", _first_heading(p.read_text(encoding="utf-8"), p.stem)))

    for p in sorted((org_pack_dir / "WORKFLOWS").glob("*.md")):
        rows.append(("流程", f"WORKFLOWS/{p.name}", _first_heading(p.read_text(encoding="utf-8"), p.stem)))

    scripts_dir = org_pack_dir / "SCRIPTS"
    if scripts_dir.is_dir():
        for p in sorted(scripts_dir.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                rows.append(("脚本", f"SCRIPTS/{p.name}", f"受控执行脚本 {p.name}"))

    know_dir = org_pack_dir / "KNOWLEDGE"
    if know_dir.is_dir():
        for p in sorted(know_dir.glob("*.md")):
            if p.name == "_inbox.md":
                continue
            rows.append(("知识", f"KNOWLEDGE/{p.name}", _first_heading(p.read_text(encoding="utf-8"), p.stem)))

    table_lines = [
        "| 类型 | 文件 | 一句话 |",
        "|---|---|---|",
    ]
    for kind, rel, desc in rows:
        table_lines.append(f"| {kind} | {rel} | {desc} |")
    table = "\n".join(table_lines)

    start_marker = "<!-- AUTO-INDEX-START -->"
    end_marker = "<!-- AUTO-INDEX-END -->"
    if start_marker in text and end_marker in text:
        before = text.split(start_marker, 1)[0]
        after = text.split(end_marker, 1)[1]
        new_text = f"{before}{start_marker}\n{table}\n{end_marker}{after}"
    else:
        new_text = text.rstrip() + f"\n\n## 索引\n{start_marker}\n{table}\n{end_marker}\n"

    readme_path.write_text(new_text, encoding="utf-8")
    return new_text


def validate_org_pack(root_dir: Path, asset_rev: str = "uncommitted") -> AssetBundle:
    """Strictly validate an org-pack directory and return an immutable AssetBundle."""
    root = root_dir.resolve()
    readme_path = root / "README.md"
    org_path = root / "ORG.md"
    roles_dir = root / "ROLES"
    workflows_dir = root / "WORKFLOWS"
    scripts_dir = root / "SCRIPTS"
    know_dir = root / "KNOWLEDGE"

    for req_file in (readme_path, org_path):
        if not req_file.is_file() or req_file.is_symlink():
            raise AssetValidationError(f"missing required file: {req_file.name}")
    for req_dir in (roles_dir, workflows_dir, scripts_dir, know_dir):
        if not req_dir.is_dir() or req_dir.is_symlink():
            raise AssetValidationError(f"missing required directory: {req_dir.name}")

    readme_md = readme_path.read_text(encoding="utf-8")
    org_md = org_path.read_text(encoding="utf-8")
    file_hashes: dict[str, str] = {
        "README.md": sha256_file(readme_path),
        "ORG.md": sha256_file(org_path),
    }

    # Validate README index references actually exist
    for m in re.finditer(r"^\|\s*[^|]+\|\s*([A-Za-z0-9_./-]+\.(?:md|py|sh))\s*\|", readme_md, re.M):
        ref = m.group(1).strip()
        if not (root / ref).is_file():
            raise AssetValidationError(f"README index references missing file: {ref}")

    roles: dict[str, RoleAsset] = {}
    for p in sorted(roles_dir.glob("*.md")):
        if p.is_symlink():
            raise AssetValidationError(f"symlink role file forbidden: {p.name}")
        raw = p.read_text(encoding="utf-8")
        try:
            meta, body = parse_frontmatter(raw)
            v = validate_role_frontmatter(meta, p.stem)
        except FrontmatterError as exc:
            raise AssetValidationError(f"ROLES/{p.name}: {exc}") from exc
        if v["id"] in roles:
            raise AssetValidationError(f"duplicate role id: {v['id']}")
        h = sha256_file(p)
        file_hashes[f"ROLES/{p.name}"] = h
        roles[v["id"]] = RoleAsset(
            id=v["id"],
            layer=v["layer"],
            model=v["model"],
            path=p,
            body=body,
            sha256=h,
        )

    if not roles:
        raise AssetValidationError("ROLES/ must contain at least one role")

    raw_workflows: list[tuple[dict[str, Any], Path, str, str]] = []
    seen_wf_ids: set[str] = set()
    for p in sorted(workflows_dir.glob("*.md")):
        if p.is_symlink():
            raise AssetValidationError(f"symlink workflow file forbidden: {p.name}")
        raw = p.read_text(encoding="utf-8")
        try:
            meta, body = parse_frontmatter(raw)
            v = validate_workflow_frontmatter(meta, p.stem)
        except FrontmatterError as exc:
            raise AssetValidationError(f"WORKFLOWS/{p.name}: {exc}") from exc
        if v["id"] in seen_wf_ids:
            raise AssetValidationError(f"duplicate workflow id: {v['id']}")
        seen_wf_ids.add(v["id"])
        h = sha256_file(p)
        file_hashes[f"WORKFLOWS/{p.name}"] = h
        raw_workflows.append((v, p, body, h))

    if not raw_workflows:
        raise AssetValidationError("WORKFLOWS/ must contain at least one workflow")

    workflows: dict[str, WorkflowAsset] = {}
    for v, p, body, h in raw_workflows:
        if v["role"] is not None and v["role"] not in roles:
            raise AssetValidationError(f"WORKFLOWS/{p.name}: unknown role {v['role']!r}")
        script_path = None
        if v["script"] is not None:
            script_path = _check_safe_script_path(scripts_dir, v["script"])
            rel_s = script_path.relative_to(root).as_posix()
            file_hashes[rel_s] = sha256_file(script_path)
        for nxt in v["next"]:
            if nxt != "done" and nxt not in seen_wf_ids:
                raise AssetValidationError(f"WORKFLOWS/{p.name}: unknown next workflow {nxt!r}")
        workflows[v["id"]] = WorkflowAsset(
            id=v["id"],
            version=v["version"],
            trigger=v["trigger"],
            executor_type=v["executor_type"],
            role=v["role"],
            script=v["script"],
            script_path=script_path,
            next=tuple(v["next"]),
            red_line_approval=v["red_line_approval"],
            timeout_sec=v["timeout_sec"],
            max_retries=v["max_retries"],
            concurrency=v["concurrency"],
            path=p,
            body=body,
            sha256=h,
        )

    knowledge: dict[str, KnowledgeAsset] = {}
    for p in sorted(know_dir.glob("*.md")):
        if p.name == "_inbox.md":
            continue
        if p.is_symlink():
            raise AssetValidationError(f"symlink knowledge file forbidden: {p.name}")
        body = p.read_text(encoding="utf-8")
        h = sha256_file(p)
        file_hashes[f"KNOWLEDGE/{p.name}"] = h
        knowledge[p.stem] = KnowledgeAsset(
            name=p.stem,
            path=p,
            body=body,
            roles=_extract_meta_list(body, "适用角色："),
            tags=_extract_meta_list(body, "标签："),
            sha256=h,
        )

    return AssetBundle(
        asset_rev=asset_rev,
        root=root,
        org_md=org_md,
        readme_md=readme_md,
        roles=roles,
        workflows=workflows,
        knowledge=knowledge,
        file_hashes=file_hashes,
    )


def _git(org_pack_dir: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(org_pack_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip()


def _chmod_readonly(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        for fn in filenames:
            fp = dp / fn
            mode = fp.stat().st_mode
            fp.chmod(mode & ~0o222)
        for dn in dirnames:
            sub = dp / dn
            sub.chmod(0o555)
    root.chmod(0o555)


def _chmod_writable_for_cleanup(root: Path) -> None:
    if not root.exists():
        return
    root.chmod(0o755)
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        dp.chmod(0o755)
        for dn in dirnames:
            (dp / dn).chmod(0o755)
        for fn in filenames:
            (dp / fn).chmod(0o644)


class AssetManager:
    """Manages git-backed immutable asset_rev publishing and read-only snapshot loading."""

    def __init__(self, org_pack_dir: Path, snapshots_dir: Path, on_alert=None):
        self.org_pack_dir = org_pack_dir.resolve()
        self.snapshots_dir = snapshots_dir.resolve()
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._on_alert = on_alert
        self._cache: dict[str, AssetBundle] = {}
        self._active_rev: str | None = None

    @property
    def active_rev(self) -> str | None:
        return self._active_rev

    @property
    def active_bundle(self) -> AssetBundle | None:
        if not self._active_rev:
            return None
        return self._cache.get(self._active_rev)

    def ensure_git_repo(self) -> None:
        if not (self.org_pack_dir / ".git").is_dir():
            _git(self.org_pack_dir, "init")
            _git(self.org_pack_dir, "config", "user.name", "Agent-Hub Publisher")
            _git(self.org_pack_dir, "config", "user.email", "hub-publisher@local")

    def publish(self, message: str = "publish org-pack") -> AssetBundle:
        """Regenerate README index, validate strictly, commit to Git, and materialize read-only snapshot."""
        self.ensure_git_repo()
        generate_readme_index(self.org_pack_dir)
        # Validate workspace before committing
        validate_org_pack(self.org_pack_dir, asset_rev="staging")

        gitignore = self.org_pack_dir / ".gitignore"
        if not gitignore.is_file():
            gitignore.write_text("STATE/\nKNOWLEDGE/_inbox.md\n__pycache__/\n*.pyc\n", encoding="utf-8")
        _git(self.org_pack_dir, "add", "-A", "README.md", "ORG.md", "ROLES", "WORKFLOWS", "SCRIPTS", "KNOWLEDGE", ".gitignore")
        # Ensure _inbox.md and STATE/ are never staged
        status = _git(self.org_pack_dir, "status", "--porcelain")
        if status:
            _git(self.org_pack_dir, "commit", "-m", message)
        rev = _git(self.org_pack_dir, "rev-parse", "HEAD")
        bundle = self.load_revision(rev)
        self._active_rev = rev
        return bundle

    def load_latest(self) -> AssetBundle:
        """Load current Git HEAD revision; on validation error alert and keep previous active_rev."""
        try:
            if not (self.org_pack_dir / ".git").is_dir():
                raise AssetValidationError("org-pack is not a git repository; publish required")
            # Reject dirty working tree as active version: only committed HEAD is loaded via git archive
            rev = _git(self.org_pack_dir, "rev-parse", "HEAD")
            bundle = self.load_revision(rev)
            self._active_rev = rev
            return bundle
        except Exception as exc:
            if self._on_alert:
                self._on_alert("资产校验失败", f"加载最新资产版本失败，保持旧版本运行：{exc}")
            raise

    def load_revision(self, asset_rev: str) -> AssetBundle:
        """Materialize (if needed) and load an immutable read-only snapshot for asset_rev."""
        if asset_rev in self._cache:
            return self._cache[asset_rev]
        if not re.fullmatch(r"[0-9a-f]{7,40}", asset_rev):
            raise AssetValidationError(f"invalid asset_rev format: {asset_rev!r}")

        snap_dir = self.snapshots_dir / asset_rev
        manifest_path = snap_dir / ".manifest.json"
        if not snap_dir.is_dir() or not manifest_path.is_file():
            tmp_dir = self.snapshots_dir / f".tmp-{asset_rev}-{os.getpid()}"
            if tmp_dir.exists():
                _chmod_writable_for_cleanup(tmp_dir)
                shutil.rmtree(tmp_dir)
            tmp_dir.mkdir(parents=True, exist_ok=True)
            try:
                proc_arch = subprocess.Popen(
                    ["git", "-C", str(self.org_pack_dir), "archive", "--format=tar", asset_rev],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                proc_tar = subprocess.Popen(
                    ["tar", "-xf", "-", "-C", str(tmp_dir)],
                    stdin=proc_arch.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                assert proc_arch.stdout is not None
                proc_arch.stdout.close()
                _, tar_err = proc_tar.communicate()
                _, arch_err = proc_arch.communicate()
                if proc_arch.returncode != 0 or proc_tar.returncode != 0:
                    raise AssetValidationError(
                        f"failed to export git archive {asset_rev}: {arch_err.decode()} {tar_err.decode()}"
                    )
                bundle = validate_org_pack(tmp_dir, asset_rev=asset_rev)
                manifest = {"asset_rev": asset_rev, "file_hashes": bundle.file_hashes}
                (tmp_dir / ".manifest.json").write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                _chmod_readonly(tmp_dir)
                if snap_dir.exists():
                    _chmod_writable_for_cleanup(tmp_dir)
                    shutil.rmtree(tmp_dir)
                else:
                    tmp_dir.rename(snap_dir)
            except Exception:
                _chmod_writable_for_cleanup(tmp_dir)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        bundle = validate_org_pack(snap_dir, asset_rev=asset_rev)
        self._cache[asset_rev] = bundle
        return bundle

    def tag_weekly(self, yyyymmdd: str) -> str:
        if not self._active_rev:
            raise AssetValidationError("no active published revision to tag")
        tag = f"weekly-{yyyymmdd}"
        _git(self.org_pack_dir, "tag", "-f", tag, self._active_rev)
        return tag
