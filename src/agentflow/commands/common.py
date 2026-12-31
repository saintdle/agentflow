"""Shared CLI constants, formatting, Git, Beads, and acceptance utilities."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Iterable, Mapping
from agentflow import checkpoint as checkpoint_backend
from agentflow import model_policy as model_policy_backend
from agentflow import memory_runtime as memory_runtime_backend
from agentflow import project_config as project_config_backend


PROVIDERS = ("codex", "claude", "copilot")

ACCEPTANCE_LANES = (
    "static",
    "rendered",
    "local-runtime",
    "architecture-specific",
    "hosted-runtime",
    "manual-ui",
    "approved-untested",
)

# Rows on these lanes pass only on evidence observed in that same lane.
LIVE_EVIDENCE_LANES = ("architecture-specific", "hosted-runtime")

ACCEPTANCE_SCOPES = ("component", "whole-chain")

EVIDENCE_BOUNDARY = "lane-and-scope@1"

TASK_CLASSES = project_config_backend.TASK_CLASSES

WORKFLOW_STAGES = (
    "plan",
    "spec",
    "dispatch",
    "code",
    "review",
    "security",
    "ci",
    "ci-triage",
    "fix",
    "integration",
    "delivery",
)

REVIEW_DISPOSITIONS = (
    "accepted",
    "rejected-factual",
    "rejected-preference",
    "duplicate",
    "deferred",
)

SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

SKILL_REFERENCE_PATTERN = re.compile(
    r"(?P<path>(?:\.\.?/)+(?:[A-Za-z0-9._-]+/)*SKILL\.md)"
)

SKILL_PIN_SCHEMA = "agentflow.skill-pin@2"

LIVE_USAGE = {
    "codex": "Run /status; verify at https://chatgpt.com/codex/settings/usage",
    "claude": "Run /usage (or /cost for API auth); verify in Settings > Usage",
    "copilot": "Run /usage; open GitHub Billing > AI usage; use /limits for a session cap",
}

GITIGNORE_BEGIN = "# BEGIN agentflow local artifacts"

GITIGNORE_END = "# END agentflow local artifacts"

GITIGNORE_BLOCK = "\n".join(
    (
        GITIGNORE_BEGIN,
        ".agentflow/controller/",
        ".agentflow/herdr/",
        ".agentflow/claims/",
        ".agentflow/runtime/",
        ".agentflow/handoffs/",
        ".agentflow/tmp/",
        ".agentflow/logs/",
        ".agentflow/worktrees/",
        ".agentflow/config.local.json",
        ".agentflow/managed-skill-links.json",
        GITIGNORE_END,
    )
)

def _state_dir() -> Path:
    return memory_runtime_backend.state_home()

def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

def _safe_cwd(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        path = Path(value).expanduser()
        home = Path.home()
        return "~/" + str(path.relative_to(home)) if path != home else "~"
    except (ValueError, OSError):
        return value

def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")

def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows

def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")

def _json_or_status(value: dict[str, Any], *, as_json: bool, title: str = "") -> None:
    """Print one stable JSON object or a compact deterministic status."""

    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True))
        return
    if title:
        print(title)
    for key, item in value.items():
        if key in {"operation", "ok"}:
            continue
        if isinstance(item, (dict, list)):
            print(f"{key}: {json.dumps(item, sort_keys=True)}")
        else:
            print(f"{key}: {item}")

def _root_arg(args: argparse.Namespace) -> Path:
    value = getattr(args, "root", "") or getattr(args, "cwd", "") or Path.cwd()
    return Path(value).expanduser().resolve()

def _resolve_model_policy(args: argparse.Namespace, root: Path | None = None) -> Any:
    """Resolve explicit legacy policy, then project routing, then controller selection."""

    project_root = (root or _root_arg(args)).resolve()
    explicit = str(getattr(args, "policy", "") or "")
    if explicit:
        candidate = Path(explicit).expanduser()
        candidate = candidate if candidate.is_absolute() else project_root / candidate
        if candidate.is_symlink():
            raise model_policy_backend.ModelPolicyError(f"policy path must not be a symlink: {candidate}")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise model_policy_backend.ModelPolicyError(f"explicit policy cannot be resolved: {candidate}") from exc
        if not resolved.is_file():
            raise model_policy_backend.ModelPolicyError(f"explicit policy is not a regular file: {resolved}")
        return resolved

    config_path = project_config_backend.config_path(project_root)
    if config_path.exists() or config_path.is_symlink():
        config = project_config_backend.load(project_root)
        if "modelrouter" in config:
            return model_policy_backend.parse_router(config["modelrouter"])
        raw = Path(str(config["model_policy"])).expanduser()
        candidate = raw if raw.is_absolute() else project_root / raw
        if candidate.is_symlink():
            raise model_policy_backend.ModelPolicyError(f"configured policy path must not be a symlink: {candidate}")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise model_policy_backend.ModelPolicyError(f"configured policy cannot be resolved: {candidate}") from exc
        if not resolved.is_file():
            raise model_policy_backend.ModelPolicyError(f"configured policy is not a regular file: {resolved}")
        return resolved
    return model_policy_backend.parse_router(model_policy_backend.default_router())

def _bound_acceptance_ids(
    issue: Mapping[str, Any], task_id: str
) -> tuple[str, ...]:
    """Return canonical row IDs only when the matrix is bound to this task."""
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    acceptance = agentflow.get("acceptance") if isinstance(agentflow, Mapping) else None
    if (
        not isinstance(acceptance, Mapping)
        or str(issue.get("id") or "") != task_id
        or str(acceptance.get("task_id") or "") != task_id
        or _validate_acceptance_data(dict(acceptance))
    ):
        return ()
    return tuple(
        str(row.get("id"))
        for row in acceptance.get("rows", [])
        if isinstance(row, Mapping) and str(row.get("id") or "")
    )

_WORKSPACE_CONTRACT_SCHEMA = "agentflow.workspace@1"

def _workspace_contract_errors(
    manifest: Mapping[str, Any], *, observed_root: Path, allow_sterile: bool = False,
    allow_sterile_candidate: bool = False,
) -> list[str]:
    """Validate the durable typed workspace binding in a handoff manifest.

    A normal launch must match the actual Git repository or directory. A
    sterile launch is the sole exception: its isolated execution root is not
    the source workspace, so the manifest must bind the source root while its
    sterile-package pointer stays at the exact package-manifest location.
    """
    errors: list[str] = []
    contract = manifest.get("workspace_contract")
    if not isinstance(contract, Mapping) or contract.get("schema") != _WORKSPACE_CONTRACT_SCHEMA:
        return ["typed workspace contract is missing or unsupported"]
    kind = str(contract.get("kind") or "")
    workspace_root_value = str(contract.get("root") or "")
    if kind not in {"git", "directory"}:
        errors.append("workspace contract kind must be 'git' or 'directory'")
        return errors
    workspace_root = Path(workspace_root_value).expanduser()
    if (
        not workspace_root_value
        or not workspace_root.is_absolute()
        or str(workspace_root.resolve()) != workspace_root_value
    ):
        errors.append("workspace contract root must be a canonical absolute path")
        return errors
    if manifest.get("workspace_kind") != kind:
        errors.append("workspace kind does not match the typed workspace contract")
    if kind == "git":
        base = manifest.get("base")
        if not isinstance(base, str) or not base:
            errors.append("Git workspace contract requires a non-empty base")
        if not isinstance(base, str) or "@" not in base or not all(base.split("@", 1)):
            errors.append("Git workspace contract requires an exact branch@revision base")
        if contract.get("base") != base:
            errors.append("Git base does not match the typed workspace contract")
    else:
        if manifest.get("base", "") not in ("", None):
            errors.append("directory workspace must not carry a Git base")
        if contract.get("base") is not None:
            errors.append("directory workspace contract must not contain a Git base")
        if manifest.get("branch", "") not in ("", None):
            errors.append("directory workspace must not carry a Git branch")

    sterile_marker = str(manifest.get("sterile_package") or "")
    is_sterile = bool(sterile_marker)
    if is_sterile:
        expected_marker = (observed_root.resolve() / ".agentflow/sterile-manifest.json").resolve()
        if not allow_sterile or Path(sterile_marker).expanduser().resolve() != expected_marker:
            errors.append("sterile workspace marker is not bound to this execution root")
        elif not allow_sterile_candidate and not expected_marker.is_file():
            errors.append("sterile package manifest is missing")
        if workspace_root == observed_root.resolve():
            errors.append("sterile workspace binding must name the source, not package, root")
    else:
        actual_kind = "git" if _is_git_repository(observed_root) else "directory"
        actual_root = _repository_root(observed_root).resolve() if actual_kind == "git" else observed_root.resolve()
        if actual_kind != kind:
            errors.append("workspace kind does not match the target workspace")
        if workspace_root != actual_root:
            errors.append("workspace root does not match the exact target workspace")
        if kind == "git" and isinstance(manifest.get("base"), str) and manifest.get("base"):
            if not _git_base_matches(observed_root, str(manifest["base"])):
                errors.append("Git base does not resolve to the approved revision in the target workspace")
    if not workspace_root.is_dir():
        errors.append("workspace contract root is not an existing directory")
    return errors

def _git_base_matches(root: Path, base: str) -> bool:
    if not _is_git_repository(root):
        return False
    reference, separator, expected_revision = base.partition("@")
    if (
        not reference.strip()
        or not separator
        or not re.fullmatch(r"[0-9a-fA-F]{12,40}", expected_revision)
    ):
        return False
    try:
        resolved = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", f"{reference}^{{commit}}"],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if resolved.returncode != 0:
        return False
    resolved_revision = resolved.stdout.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", resolved_revision):
        return False
    return resolved_revision.lower().startswith(expected_revision.lower())

def _private_atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        os.chmod(path, 0o600)
        try:
            directory = os.open(path.parent, os.O_RDONLY)
        except OSError:
            directory = -1
        if directory >= 0:
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise

def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def _canonical_json_digest(value: Mapping[str, Any]) -> str:
    """Digest a launch contract without depending on JSON formatting."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

_SECRET_PATTERN = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth(?:orization)?|bearer|password|passwd|secret|private[_-]?key|client[_-]?secret)\b"
)

_SECRET_LABEL_PATTERN = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth(?:orization)?|bearer|password|passwd|secret|private[_-]?key|client[_-]?secret)\b\s*[:=]"
)

_MAX_ACCEPTANCE_FIELD_BYTES = 2_048

def _rejects_secret(text: str, *, key: bool = False) -> bool:
    """Reject both keyword-labeled secrets and real credential formats.

    The keyword regex alone misses unlabeled real tokens (``ghp_...``,
    ``AKIA...``, a JWT). Reuse the checkpoint scanner's format detectors
    (AFREL-018) so Herdr evidence is held to the same bar as checkpoints.
    """
    return bool((_SECRET_PATTERN if key else _SECRET_LABEL_PATTERN).search(text)) or bool(checkpoint_backend.scan_for_secrets(text))

def _safe_acceptance_text(value: Any, field: str, *, required: bool = False) -> str:
    text = str(value or "")
    if required and not text.strip():
        raise ValueError(f"acceptance result {field} is required")
    if len(text.encode("utf-8")) > _MAX_ACCEPTANCE_FIELD_BYTES or any(ord(char) < 32 for char in text):
        raise ValueError(f"acceptance result {field} is malformed or too large")
    if _rejects_secret(text):
        raise ValueError(f"acceptance result {field} contains secret-like content")
    return text

def _slug(value: str) -> str:
    slug = "".join(character.lower() if character.isalnum() else "-" for character in value)
    return "-".join(part for part in slug.split("-") if part) or "task"

def _task_cwd(args: argparse.Namespace) -> Path:
    value = getattr(args, "cwd", "") or Path.cwd()
    return Path(value).expanduser().resolve()

def _git_identity(cwd: Path) -> tuple[str, str]:
    if not _is_git_repository(cwd):
        return "not-applicable", ""

    def query(*arguments: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(cwd), *arguments],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    branch = query("symbolic-ref", "--quiet", "--short", "HEAD") or "detached"
    revision = query("rev-parse", "--short=12", "HEAD")
    return branch, f"{branch}@{revision}" if revision else ""

def _git_common_dir(cwd: Path) -> Path | None:
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(cwd),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None

def _is_git_repository(cwd: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"

def _ensure_git_local_exclude(cwd: Path) -> tuple[str, Path | None]:
    common_dir = _git_common_dir(cwd)
    if common_dir is None:
        return "unavailable", None
    path = common_dir / "info/exclude"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if GITIGNORE_BEGIN in text or GITIGNORE_END in text:
        begin_count = text.count(GITIGNORE_BEGIN)
        end_count = text.count(GITIGNORE_END)
        if begin_count != 1 or end_count != 1:
            return "manual-review", path
        start = text.index(GITIGNORE_BEGIN)
        end = text.index(GITIGNORE_END, start) + len(GITIGNORE_END)
        if text[start:end] == GITIGNORE_BLOCK:
            return "unchanged", path
        path.write_text(text[:start] + GITIGNORE_BLOCK + text[end:], encoding="utf-8")
        return "updated", path
    separator = "" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
    path.write_text(text + separator + GITIGNORE_BLOCK + "\n", encoding="utf-8")
    return "created", path

def _git_ignores(cwd: Path, path: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "check-ignore", "--quiet", "--no-index", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0

def _provider_command(command: str) -> str | None:
    candidates = (
        Path.home() / ".local/bin" / command,
        Path("/opt/homebrew/bin") / command,
        Path("/usr/local/bin") / command,
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(command)

def _issue_labels(issue: dict[str, Any]) -> list[str]:
    labels = issue.get("labels")
    return [str(label) for label in labels] if isinstance(labels, list) else []

def _issue_stage(issue: dict[str, Any]) -> str:
    stages = [
        label.removeprefix("af:stage:")
        for label in _issue_labels(issue)
        if label.startswith("af:stage:")
    ]
    if not stages:
        return "unlabelled"
    return max(
        stages,
        key=lambda stage: WORKFLOW_STAGES.index(stage)
        if stage in WORKFLOW_STAGES
        else -1,
    )

def _evidence_boundary_problems(row: Mapping[str, Any], status: Any, *, enforce_live: bool) -> list[str]:
    """Check that passing evidence came from the row's lane and scope.

    Matrices created before the evidence boundary keep validating; for them a
    live-lane row without a recorded evidence lane is not rejected here.
    """
    problems: list[str] = []
    lane = row.get("lane")
    scope = row.get("scope")
    evidence_lane = row.get("evidence_lane")
    evidence_scope = row.get("evidence_scope")
    if scope is not None and scope not in ACCEPTANCE_SCOPES:
        problems.append(f"has unsupported scope: {scope}")
    if evidence_lane is not None and evidence_lane not in ACCEPTANCE_LANES:
        problems.append(f"has unsupported evidence_lane: {evidence_lane}")
    if evidence_scope is not None and evidence_scope not in ACCEPTANCE_SCOPES:
        problems.append(f"has unsupported evidence_scope: {evidence_scope}")
    if status != "passed":
        return problems
    if evidence_lane is not None and evidence_lane != lane:
        problems.append(f"cannot pass on {evidence_lane} evidence; its authoritative lane is {lane}")
    elif evidence_lane is None and enforce_live and lane in LIVE_EVIDENCE_LANES:
        problems.append(f"requires evidence recorded from the {lane} lane to pass")
    if scope == "whole-chain" and evidence_scope != "whole-chain":
        problems.append("is whole-chain and cannot pass on component or unscoped evidence")
    return problems

def _validate_acceptance_data(data: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["matrix root must be an object"]
    if data.get("version") != 1:
        errors.append("version must be 1")
    if not isinstance(data.get("task_id"), str) or not data.get("task_id"):
        errors.append("task_id is required")
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        errors.append("at least one acceptance row is required")
        return errors
    boundary = data.get("evidence_boundary")
    if boundary is not None and boundary != EVIDENCE_BOUNDARY:
        errors.append(f"evidence_boundary must be {EVIDENCE_BOUNDARY}")
    seen: set[str] = set()
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            errors.append(f"row {index} must be an object")
            continue
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            errors.append(f"row {index} requires id")
        elif row_id in seen:
            errors.append(f"duplicate row id: {row_id}")
        else:
            seen.add(row_id)
        for field in ("outcome", "owner", "planned_evidence"):
            if not isinstance(row.get(field), str) or not row.get(field):
                errors.append(f"row {row_id or index} requires {field}")
            else:
                try:
                    _safe_acceptance_text(row.get(field), field, required=True)
                except ValueError as exc:
                    errors.append(f"row {row_id or index} {exc}")
        if row.get("lane") not in ACCEPTANCE_LANES:
            errors.append(f"row {row_id or index} has unsupported lane: {row.get('lane')}")
        status = row.get("status")
        errors.extend(
            f"row {row_id or index} {problem}"
            for problem in _evidence_boundary_problems(row, status, enforce_live=boundary is not None)
        )
        if status not in {"planned", "passed", "failed", "waived"}:
            errors.append(f"row {row_id or index} has unsupported status: {row.get('status')}")
        elif status in {"passed", "failed"} and not row.get("actual_evidence"):
            errors.append(f"row {row_id or index} requires actual_evidence for {status}")
        elif status in {"passed", "failed"}:
            try:
                _safe_acceptance_text(row.get("actual_evidence"), "actual_evidence", required=True)
            except ValueError as exc:
                errors.append(f"row {row_id or index} {exc}")
        elif status == "waived":
            if not row.get("note"):
                errors.append(f"row {row_id or index} requires note for waived status")
            if not row.get("approval_ref"):
                errors.append(f"row {row_id or index} requires approval_ref for waived status")
            for field in ("note", "approval_ref"):
                try:
                    _safe_acceptance_text(row.get(field), field, required=True)
                except ValueError as exc:
                    errors.append(f"row {row_id or index} {exc}")
    return errors

def _load_acceptance(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, [f"matrix not found: {path}"]
    except (json.JSONDecodeError, OSError) as exc:
        return None, [f"cannot read matrix {path}: {exc}"]
    errors = _validate_acceptance_data(data)
    return data if isinstance(data, dict) else None, errors

def _repository_root(cwd: Path) -> Path:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return cwd
    if result.returncode:
        return cwd
    candidate = Path(result.stdout.strip()).expanduser().resolve()
    try:
        cwd.relative_to(candidate)
    except ValueError:
        return cwd
    return candidate

def _agentflow_metadata(issue: dict[str, Any]) -> dict[str, Any]:
    metadata = issue.get("metadata")
    if not isinstance(metadata, dict):
        return {}
    agentflow = metadata.get("agentflow")
    return dict(agentflow) if isinstance(agentflow, dict) else {}

def _ensure_gitignore(target: Path) -> str:
    path = target / ".gitignore"
    if path.is_symlink() and not path.exists():
        return "manual-review"
    if path.exists() and not path.is_file():
        return "manual-review"

    if _is_git_repository(target):
        try:
            tracked = subprocess.run(
                ["git", "-C", str(target), "ls-files", "-z", "--cached"],
                capture_output=True, text=False, timeout=8, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "manual-review"
        if tracked.returncode == 0 and tracked.stdout:
            names = [item.decode("utf-8", "replace") for item in tracked.stdout.split(b"\0") if item]
            managed_prefixes = (
                ".agentflow/controller/", ".agentflow/herdr/", ".agentflow/claims/",
                ".agentflow/runtime/", ".agentflow/handoffs/", ".agentflow/tmp/",
                ".agentflow/logs/", ".agentflow/worktrees/",
            )
            if any(name.startswith(managed_prefixes) for name in names):
                return "manual-review-tracked"

    text = path.read_text(encoding="utf-8") if path.exists() else ""
    begin_count = text.count(GITIGNORE_BEGIN)
    end_count = text.count(GITIGNORE_END)
    if begin_count != end_count or begin_count > 1:
        return "manual-review"

    if begin_count == 1:
        start = text.index(GITIGNORE_BEGIN)
        end_start = text.find(GITIGNORE_END, start)
        if end_start == -1:
            return "manual-review"
        end = end_start + len(GITIGNORE_END)
        if text[start:end] == GITIGNORE_BLOCK:
            return "unchanged"
        path.write_text(text[:start] + GITIGNORE_BLOCK + text[end:], encoding="utf-8")
        return "updated"

    if not text:
        updated = GITIGNORE_BLOCK + "\n"
    else:
        separator = "" if text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
        updated = text + separator + GITIGNORE_BLOCK + "\n"
    path.write_text(updated, encoding="utf-8")
    return "created" if not text else "updated"

def _print_history(value: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True))
        return
    if isinstance(value, list):
        if not value:
            print("No history records found.")
            return
        for item in value:
            if "name" in item and "id" in item:
                print(f"{item['name']}  {item['id']}  {item.get('kind') or '-'}")
                print(f"title: {item.get('title') or '-'}")
                continue
            print(
                f"{item['session_id']}  {item['provider']}  "
                f"{item['event_count']} structural events"
            )
            print(f"fingerprint: {item['source_fingerprint']}")
            print("next: agentflow history apply-summary summary.json")
        return
    for key, item in value.items():
        if isinstance(item, dict):
            rendered = ", ".join(f"{name}={count}" for name, count in item.items()) or "none"
            print(f"{key}: {rendered}")
        elif isinstance(item, list):
            print(f"{key}: {', '.join(str(part) for part in item)}")
        else:
            print(f"{key}: {item}")
