"""Strict, safe Frontmatter parser for Agent-Hub v2.1 org-pack assets.

Supports only simple scalars (str, bool, int) and flat lists of strings.
Rejects YAML tags, nested mappings, expressions, anchors, or unknown fields.
"""
from __future__ import annotations

import re
from typing import Any

ROLE_ALLOWED_FIELDS = {"id", "layer", "model"}
ROLE_REQUIRED_FIELDS = {"id", "layer"}
ROLE_VALID_LAYERS = {"core", "biz"}

WORKFLOW_ALLOWED_FIELDS = {
    "id",
    "version",
    "trigger",
    "executor_type",
    "role",
    "script",
    "next",
    "red_line_approval",
    "timeout_sec",
    "max_retries",
    "concurrency",
}
WORKFLOW_REQUIRED_FIELDS = {"id", "version", "trigger", "executor_type", "next"}
VALID_EXECUTOR_TYPES = {"llm_agent", "rule_worker", "patrol_worker"}

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TRIGGER_CRON_RE = re.compile(r'^cron\("([^"]+)"\)$')
TRIGGER_EVENT_RE = re.compile(r'^event\("([a-zA-Z0-9._:-]{1,80})"\)$')
FORBIDDEN_YAML_RE = re.compile(r"(^|\s)(!!|![a-zA-Z]|&[a-zA-Z]|\*[a-zA-Z])")


class FrontmatterError(ValueError):
    """Raised when frontmatter syntax or schema validation fails."""


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if FORBIDDEN_YAML_RE.search(s):
        raise FrontmatterError(f"forbidden YAML construct in value: {s!r}")
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if len(s) < 2:
            raise FrontmatterError(f"unterminated quoted string: {s!r}")
        return s[1:-1]
    if s in ("true", "True"):
        return True
    if s in ("false", "False"):
        return False
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items = []
        for part in inner.split(","):
            val = _parse_scalar(part.strip())
            if not isinstance(val, str) or not val:
                raise FrontmatterError(f"list items must be non-empty strings: {part!r}")
            items.append(val)
        return items
    if s.startswith("{") or s.startswith("[") or s.startswith("|") or s.startswith(">"):
        raise FrontmatterError(f"unsupported complex YAML value: {s!r}")
    return s


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse strictly-bounded frontmatter from markdown text."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise FrontmatterError("missing opening '---' frontmatter delimiter")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise FrontmatterError("missing closing '---' frontmatter delimiter")

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")

    data: dict[str, Any] = {}
    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if raw_line.startswith((" ", "\t")):
            raise FrontmatterError(f"unexpected indentation at line {i + 2}: {raw_line!r}")
        if ":" not in raw_line:
            raise FrontmatterError(f"invalid frontmatter line {i + 2}: {raw_line!r}")
        key, val_part = raw_line.split(":", 1)
        key = key.strip()
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", key):
            raise FrontmatterError(f"invalid field name: {key!r}")
        if key in data:
            raise FrontmatterError(f"duplicate frontmatter field: {key!r}")
        val_str = val_part.strip()
        if val_str == "":
            # Expect a flat list of strings on subsequent lines
            items: list[str] = []
            j = i + 1
            while j < len(fm_lines):
                sub = fm_lines[j]
                if not sub.strip() or sub.strip().startswith("#"):
                    j += 1
                    continue
                if re.match(r"^\s+-\s+", sub):
                    item_raw = re.sub(r"^\s+-\s+", "", sub).strip()
                    val = _parse_scalar(item_raw)
                    if not isinstance(val, str) or not val:
                        raise FrontmatterError(f"list item for {key!r} must be non-empty string")
                    items.append(val)
                    j += 1
                else:
                    break
            data[key] = items
            i = j
        else:
            data[key] = _parse_scalar(val_str)
            i += 1
    return data, body


def validate_role_frontmatter(meta: dict[str, Any], filename_stem: str) -> dict[str, Any]:
    unknown = set(meta) - ROLE_ALLOWED_FIELDS
    if unknown:
        raise FrontmatterError(f"unknown role fields: {sorted(unknown)}")
    missing = ROLE_REQUIRED_FIELDS - set(meta)
    if missing:
        raise FrontmatterError(f"missing required role fields: {sorted(missing)}")
    rid = meta["id"]
    if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
        raise FrontmatterError(f"invalid role id: {rid!r}")
    if rid != filename_stem:
        raise FrontmatterError(f"role id {rid!r} must match filename stem {filename_stem!r}")
    layer = meta["layer"]
    if layer not in ROLE_VALID_LAYERS:
        raise FrontmatterError(f"invalid role layer: {layer!r}")
    model = meta.get("model", "default")
    if not isinstance(model, str) or not model.strip():
        raise FrontmatterError(f"invalid role model hint: {model!r}")
    return {"id": rid, "layer": layer, "model": model}


def _validate_trigger(trigger: Any) -> str:
    if not isinstance(trigger, str):
        raise FrontmatterError(f"trigger must be string, got {type(trigger).__name__}")
    if trigger == "manual":
        return trigger
    m_cron = TRIGGER_CRON_RE.fullmatch(trigger)
    if m_cron:
        expr = m_cron.group(1).strip()
        if len(expr.split()) != 5:
            raise FrontmatterError(f"cron trigger must have 5 fields: {expr!r}")
        return trigger
    if TRIGGER_EVENT_RE.fullmatch(trigger):
        return trigger
    raise FrontmatterError(f"invalid trigger format: {trigger!r}")


def validate_workflow_frontmatter(meta: dict[str, Any], filename_stem: str) -> dict[str, Any]:
    unknown = set(meta) - WORKFLOW_ALLOWED_FIELDS
    if unknown:
        raise FrontmatterError(f"unknown workflow fields: {sorted(unknown)}")
    missing = WORKFLOW_REQUIRED_FIELDS - set(meta)
    if missing:
        raise FrontmatterError(f"missing required workflow fields: {sorted(missing)}")

    wid = meta["id"]
    if not isinstance(wid, str) or not ID_RE.fullmatch(wid):
        raise FrontmatterError(f"invalid workflow id: {wid!r}")
    if wid != filename_stem:
        raise FrontmatterError(f"workflow id {wid!r} must match filename stem {filename_stem!r}")

    version = meta["version"]
    if not isinstance(version, str) or not version.strip():
        raise FrontmatterError(f"workflow version must be non-empty string: {version!r}")

    trigger = _validate_trigger(meta["trigger"])

    exec_type = meta["executor_type"]
    if exec_type not in VALID_EXECUTOR_TYPES:
        raise FrontmatterError(f"invalid executor_type: {exec_type!r}")

    role = meta.get("role")
    script = meta.get("script")
    if exec_type == "llm_agent":
        if not isinstance(role, str) or not ID_RE.fullmatch(role):
            raise FrontmatterError("llm_agent workflow requires valid 'role'")
        if script is not None:
            raise FrontmatterError("llm_agent workflow must not specify 'script'")
    else:
        if not isinstance(script, str) or not script.strip():
            raise FrontmatterError(f"{exec_type} workflow requires valid 'script'")
        if role is not None:
            raise FrontmatterError(f"{exec_type} workflow must not specify 'role'")

    nxt = meta["next"]
    if not isinstance(nxt, list) or not nxt or not all(isinstance(x, str) and x for x in nxt):
        raise FrontmatterError("'next' must be a non-empty list of workflow IDs or 'done'")

    red_line = meta.get("red_line_approval", False)
    if not isinstance(red_line, bool):
        raise FrontmatterError("'red_line_approval' must be bool")

    timeout_sec = meta.get("timeout_sec", 120)
    if not isinstance(timeout_sec, int) or isinstance(timeout_sec, bool) or not (1 <= timeout_sec <= 1800):
        raise FrontmatterError("'timeout_sec' must be integer in [1, 1800]")

    max_retries = meta.get("max_retries", 2)
    if not isinstance(max_retries, int) or isinstance(max_retries, bool) or not (0 <= max_retries <= 10):
        raise FrontmatterError("'max_retries' must be integer in [0, 10]")

    concurrency = meta.get("concurrency", 1)
    if not isinstance(concurrency, int) or isinstance(concurrency, bool) or not (1 <= concurrency <= 16):
        raise FrontmatterError("'concurrency' must be integer in [1, 16]")

    return {
        "id": wid,
        "version": version,
        "trigger": trigger,
        "executor_type": exec_type,
        "role": role,
        "script": script,
        "next": list(nxt),
        "red_line_approval": red_line,
        "timeout_sec": timeout_sec,
        "max_retries": max_retries,
        "concurrency": concurrency,
    }
