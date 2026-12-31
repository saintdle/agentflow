"""Controller credentials, lease state, return-channel MACs, and execution ledgers."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import dataclasses
import fcntl
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping
from agentflow import beads as beads_backend
from agentflow import controller as controller_backend
from agentflow import execution as execution_backend
from agentflow import execution_limits as execution_limits_backend
from agentflow import model_policy as model_policy_backend
from agentflow import preflight as preflight_backend
from agentflow import provider_argv as provider_argv_backend
from agentflow import launch_recovery as launch_recovery_backend
from agentflow import reconciliation as reconciliation_backend
from agentflow import review_verdict as review_verdict_backend
from agentflow import session_control as session_control_backend
from agentflow import project_config as project_config_backend
from agentflow import workspace_binding as workspace_binding_backend

from agentflow.commands.common import (
    PROVIDERS,
    _WORKSPACE_CONTRACT_SCHEMA,
    _canonical_json_digest,
    _git_base_matches,
    _is_git_repository,
    _json_or_status,
    _load_acceptance,
    _now,
    _private_atomic_json,
    _provider_command,
    _rejects_secret,
    _repository_root,
    _resolve_model_policy,
    _root_arg,
    _safe_acceptance_text,
    _slug,
    _state_dir,
    _validate_acceptance_data,
    _workspace_contract_errors,
)
from agentflow.commands.handoff import (
    _handoff_manifest,
    handoff_from_bead,
    handoff_preflight,
)


def _controller_namespace(workflow_root: str) -> str:
    return hashlib.sha256((workflow_root or "default").encode("utf-8")).hexdigest()[:20]

def _controller_state_dir(root: Path, workflow_root: str) -> Path:
    """Directory holding one workflow root's private controller state.

    AFREL-036: namespaced by workflow_root, not just the filesystem
    workspace root -- a workspace-global checkpoint let a completed root A
    block dispatch for a later, unrelated root B run from the same repo.
    """
    return root / ".agentflow/controller" / _controller_namespace(workflow_root)

def _workspace_binding_path() -> Path:
    return _state_dir() / "workspace-bindings.json"

def _bind_current_controller_sessions(
    root: Path, workflow_root: str, lease: controller_backend.Lease,
) -> None:
    state_path = _controller_state_dir(root, workflow_root) / "state.json"
    for provider in PROVIDERS:
        for raw_session in workspace_binding_backend.current_sessions(provider):
            workspace_binding_backend.bind(
                _workspace_binding_path(), provider=provider,
                raw_session_id=raw_session, workspace_root=root,
                workflow_root=workflow_root, controller_id=lease.controller,
                continuity_id=lease.continuity_id, controller_state=state_path,
                bound_at=_now(),
            )

def _validated_bound_workspace(provider: str, payload: Mapping[str, Any]) -> Path | None:
    raw_session = str(
        payload.get("session_id") or payload.get("sessionId")
        or payload.get("sessionID") or payload.get("session") or ""
    ).strip()
    if not raw_session:
        return None
    try:
        record = workspace_binding_backend.lookup(
            _workspace_binding_path(), provider=provider, raw_session_id=raw_session,
        )
        if not isinstance(record, Mapping):
            return None
        root = Path(str(record["workspace_root"])).expanduser().resolve(strict=True)
        workflow_root = str(record["workflow_root"])
        expected_state = _controller_state_dir(root, workflow_root) / "state.json"
        recorded_state = Path(str(record["controller_state"])).expanduser()
        if recorded_state.is_symlink() or recorded_state.resolve() != expected_state.resolve():
            return None
        if not expected_state.is_file():
            return None
        state = json.loads(expected_state.read_text(encoding="utf-8"))
        lease = state.get("lease") if isinstance(state, Mapping) else None
        if not isinstance(lease, Mapping):
            return None
        for field in ("controller", "continuity_id"):
            if not hmac.compare_digest(
                str(lease.get(field) or ""), str(record.get(field if field != "controller" else "controller_id") or ""),
            ):
                return None
        return root
    except (KeyError, OSError, ValueError, json.JSONDecodeError):
        return None

def _controller_paths(args: argparse.Namespace, root: Path) -> tuple[Path, Path]:
    state = getattr(args, "state_path", "")
    checkpoint = getattr(args, "checkpoint_path", "")
    default_dir = _controller_state_dir(root, getattr(args, "workflow_root", ""))
    state_path = Path(state).expanduser() if state else default_dir / "state.json"
    checkpoint_path = (
        Path(checkpoint).expanduser()
        if checkpoint
        else state_path.with_name("checkpoint.json")
    )
    return state_path, checkpoint_path

def _resume_key_path(args: argparse.Namespace) -> Path:
    """The protected controller-credential path -- outside worker workspaces.

    Workspace-local credentials are not controller authority: every provider
    launched for that workspace can normally write the workspace.  The
    default therefore lives in the user state directory, namespaced by the
    canonical workspace and workflow-root hashes.  ``--resume-key-file``
    remains available for controlled test/automation environments.
    """
    value = getattr(args, "resume_key_file", "") or ""
    if value:
        candidate = Path(value).expanduser().resolve()
        root = _root_arg(args)
        try:
            candidate.relative_to(root)
        except ValueError:
            return candidate
        raise ValueError(
            "--resume-key-file must be outside the worker workspace; "
            "use the external default or another controller-only path"
        )
    root = _root_arg(args)
    workflow_root = getattr(args, "workflow_root", "")
    configured = os.environ.get("AGENTFLOW_STATE_HOME", "")
    if configured:
        state_home = Path(configured).expanduser()
    elif sys.platform == "darwin":
        state_home = Path.home() / "Library/Application Support/Agentflow"
    else:
        state_home = Path(
            os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
        ) / "agentflow"
    workspace_key = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:32]
    workflow_key = _controller_namespace(str(workflow_root))
    return state_home / "controller-credentials" / workspace_key / f"{workflow_key}.json"

def _legacy_resume_key_path(args: argparse.Namespace) -> Path | None:
    """Return the old workspace-local key path when the default is in use."""
    if str(getattr(args, "resume_key_file", "") or ""):
        return None
    root = _root_arg(args)
    return _controller_state_dir(
        root, str(getattr(args, "workflow_root", "") or "")
    ) / "resume.key"

def _read_controller_credentials(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        "resume_secret": str(value.get("resume_secret") or ""),
        "authority_secret": str(value.get("authority_secret") or ""),
        "continuity_id": str(value.get("continuity_id") or ""),
        "workspace_root": str(value.get("workspace_root") or ""),
        "workflow_root": str(value.get("workflow_root") or ""),
    }

def _read_resume_key(path: Path) -> str:
    return _read_controller_credentials(path).get("resume_secret", "")

def _write_resume_key(
    path: Path,
    secret: str,
    *,
    authority_secret: str = "",
    continuity_id: str = "",
    workspace_root: str = "",
    workflow_root: str = "",
) -> None:
    """Persist controller credentials to one protected 0600 file.

    The controller state in the worker workspace contains hashes and signed
    records only.  The signing secret is kept with the resume credential
    outside that workspace by default.
    """
    _private_atomic_json(path, {
        "schema": "agentflow.controller_credentials",
        "version": 2,
        "resume_secret": secret,
        "authority_secret": authority_secret,
        "continuity_id": continuity_id,
        "workspace_root": workspace_root,
        "workflow_root": workflow_root,
    })

def _accounting_key_archive_path(canonical_path: Path, continuity_id: str) -> Path:
    """Return a controller-derived archive path for one incarnation key."""
    continuity_hash = hashlib.sha256(continuity_id.encode("utf-8")).hexdigest()
    return canonical_path.parent / "accounting-verification" / f"{continuity_hash}.json"

def _credential_key_id(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:24]

def _require_external_accounting_storage(path: Path, workspace_root: str) -> None:
    """Refuse accounting key material stored inside a worker-writable tree."""
    try:
        workspace = Path(workspace_root).expanduser().resolve()
        resolved = path.expanduser().resolve()
        resolved.relative_to(workspace)
    except ValueError:
        return
    except (OSError, RuntimeError) as exc:
        raise controller_backend.ControllerError(
            "canonical accounting credential storage cannot be resolved safely"
        ) from exc
    raise controller_backend.ControllerError(
        "accounting verification material must be stored outside the worker workspace"
    )

def _archive_accounting_authority_key(
    canonical_path: Path,
    credentials: Mapping[str, str],
    *,
    workspace_root: str,
    workflow_root: str,
) -> None:
    """Retain a prior canonical key only for immutable accounting snapshots."""
    _require_external_accounting_storage(canonical_path, workspace_root)
    secret = str(credentials.get("authority_secret") or "")
    continuity_id = str(credentials.get("continuity_id") or "")
    if (
        not secret
        or not continuity_id
        or credentials.get("workspace_root") != workspace_root
        or credentials.get("workflow_root") != workflow_root
    ):
        return
    key_id = _credential_key_id(secret)
    archive_path = _accounting_key_archive_path(canonical_path, continuity_id)
    if archive_path.parent.is_symlink():
        raise controller_backend.ControllerError(
            "protected accounting verification directory must not be a symlink"
        )
    if archive_path.exists() or archive_path.is_symlink():
        archived = _read_accounting_authority_archive(
            archive_path, workspace_root=workspace_root,
            workflow_root=workflow_root, continuity_id=continuity_id,
            authority_key_id=key_id,
        )
        if not hmac.compare_digest(archived, secret):
            raise controller_backend.ControllerError(
                "protected accounting verification archive conflicts with the prior controller key"
            )
        return
    _private_atomic_json(archive_path, {
        "schema": "agentflow.accounting_verification_key",
        "version": 1,
        "authority_secret": secret,
        "authority_key_id": key_id,
        "continuity_id": continuity_id,
        "workspace_root": workspace_root,
        "workflow_root": workflow_root,
    })

def _read_accounting_authority_archive(
    path: Path,
    *,
    workspace_root: str,
    workflow_root: str,
    continuity_id: str,
    authority_key_id: str,
) -> str:
    """Load a protected accounting-only key after validating every binding."""
    if not re.fullmatch(r"[0-9a-f]{24}", authority_key_id):
        raise controller_backend.ControllerError("signed accounting authority key ID is malformed")
    if path.is_symlink() or not path.is_file() or path.parent.is_symlink():
        raise controller_backend.ControllerError("protected accounting verification key is unavailable")
    try:
        if os.name == "posix":
            file_mode = path.stat().st_mode & 0o777
            directory_mode = path.parent.stat().st_mode & 0o777
            if file_mode & 0o077 or directory_mode & 0o077:
                raise controller_backend.ControllerError(
                    "protected accounting verification key permissions are too broad"
                )
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise controller_backend.ControllerError(
            "protected accounting verification key cannot be read"
        ) from exc
    if not isinstance(value, Mapping):
        raise controller_backend.ControllerError("protected accounting verification key is malformed")
    secret = str(value.get("authority_secret") or "")
    stored_key_id = str(value.get("authority_key_id") or "")
    if (
        value.get("schema") != "agentflow.accounting_verification_key"
        or value.get("version") != 1
        or value.get("workspace_root") != workspace_root
        or value.get("workflow_root") != workflow_root
        or value.get("continuity_id") != continuity_id
        or not secret
        or not re.fullmatch(r"[0-9a-f]{24}", stored_key_id)
        or not hmac.compare_digest(stored_key_id, authority_key_id)
        or not hmac.compare_digest(_credential_key_id(secret), stored_key_id)
    ):
        raise controller_backend.ControllerError(
            "protected accounting verification key does not match the signed snapshot"
        )
    return secret

def _accounting_authority_secret(
    root: Path,
    workflow_root: str,
    *,
    continuity_id: str,
    authority_key_id: str,
) -> str:
    """Verify snapshot MACs using current or archived accounting-only material."""
    if not re.fullmatch(r"[0-9a-f]{24}", authority_key_id):
        raise controller_backend.ControllerError("signed accounting authority key ID is malformed")
    canonical_args = argparse.Namespace(
        root=str(root), workflow_root=workflow_root, resume_key_file=""
    )
    canonical_path = _resume_key_path(canonical_args)
    _require_external_accounting_storage(canonical_path, str(root.resolve()))
    credentials = (
        {} if canonical_path.is_symlink()
        else _read_controller_credentials(canonical_path)
    )
    if (
        credentials.get("workspace_root") == str(root.resolve())
        and credentials.get("workflow_root") == workflow_root
        and credentials.get("continuity_id") == continuity_id
        and credentials.get("authority_secret")
    ):
        current_secret = credentials["authority_secret"]
        current_key_id = _credential_key_id(current_secret)
        if hmac.compare_digest(current_key_id, authority_key_id):
            return current_secret

    archive_path = _accounting_key_archive_path(canonical_path, continuity_id)
    return _read_accounting_authority_archive(
        archive_path,
        workspace_root=str(root.resolve()), workflow_root=workflow_root,
        continuity_id=continuity_id, authority_key_id=authority_key_id,
    )

def _controller_credentials(
    args: argparse.Namespace,
    lease: controller_backend.Lease,
    *,
    key_path: Path | None = None,
    expected_resume_secret: str | None = None,
    expected_authority_secret: str | None = None,
) -> tuple[Path, dict[str, str]]:
    """Rotate resume proof while preserving one incarnation signing key."""
    path = key_path or _resume_key_path(args)
    credentials = _read_controller_credentials(path)
    if (
        expected_resume_secret is not None
        and not hmac.compare_digest(
            credentials.get("resume_secret", "").encode("utf-8"),
            expected_resume_secret.encode("utf-8"),
        )
    ):
        raise controller_backend.LeaseConflict(
            "canonical controller resume credential changed before candidate write"
        )
    if (
        expected_authority_secret is not None
        and not hmac.compare_digest(
            credentials.get("authority_secret", "").encode("utf-8"),
            expected_authority_secret.encode("utf-8"),
        )
    ):
        raise controller_backend.LeaseConflict(
            "canonical controller authority credential changed before candidate write"
        )
    legacy = _legacy_resume_key_path(args)
    if not credentials and legacy is not None and legacy.is_file():
        credentials = _read_controller_credentials(legacy)
    authority_secret = credentials.get("authority_secret", "")
    if (
        not authority_secret
        or credentials.get("continuity_id", "") != lease.continuity_id
    ):
        authority_secret = secrets.token_urlsafe(48)
    resume_secret = lease.resume_secret or credentials.get("resume_secret", "")
    if not lease.verify_resume_proof(resume_secret):
        raise controller_backend.ControllerError(
            "protected controller resume credential is unavailable or does not match this lease"
        )
    root = _root_arg(args)
    workflow_root = str(getattr(args, "workflow_root", "") or "")
    canonical_args = argparse.Namespace(
        root=str(root), workflow_root=workflow_root, resume_key_file=""
    )
    canonical_path = _resume_key_path(canonical_args)
    canonical_credentials = (
        {} if canonical_path.is_symlink()
        else _read_controller_credentials(canonical_path)
    )
    prior_canonical_secret = str(canonical_credentials.get("authority_secret") or "")
    if prior_canonical_secret and (
        canonical_credentials.get("continuity_id") != lease.continuity_id
        or not hmac.compare_digest(prior_canonical_secret, authority_secret)
    ):
        _archive_accounting_authority_key(
            canonical_path, canonical_credentials,
            workspace_root=str(root.resolve()), workflow_root=workflow_root,
        )
    if expected_resume_secret is not None or expected_authority_secret is not None:
        current_credentials = _read_controller_credentials(path)
        if path.is_symlink() or (
            expected_resume_secret is not None
            and not hmac.compare_digest(
                current_credentials.get("resume_secret", "").encode("utf-8"),
                expected_resume_secret.encode("utf-8"),
            )
        ):
            raise controller_backend.LeaseConflict(
                "canonical controller resume credential changed before candidate write"
            )
        if (
            expected_authority_secret is not None
            and not hmac.compare_digest(
                current_credentials.get("authority_secret", "").encode("utf-8"),
                expected_authority_secret.encode("utf-8"),
            )
        ):
            raise controller_backend.LeaseConflict(
                "canonical controller authority credential changed before candidate write"
            )
    _write_resume_key(
        path,
        resume_secret,
        authority_secret=authority_secret,
        continuity_id=lease.continuity_id,
        workspace_root=str(root),
        workflow_root=workflow_root,
    )
    if canonical_path != path:
        # Result/waiver verification never follows a worker-controlled path.
        # Keep a canonical authority-only copy outside the workspace even
        # when an operator chooses a custom resume-key location.
        _write_resume_key(
            canonical_path,
            "",
            authority_secret=authority_secret,
            continuity_id=lease.continuity_id,
            workspace_root=str(root),
            workflow_root=workflow_root,
        )
    if legacy is not None and legacy != path and legacy.is_file():
        legacy.unlink()
    return path, {
        "resume_secret": resume_secret,
        "authority_secret": authority_secret,
        "continuity_id": lease.continuity_id,
        "workspace_root": str(root),
        "workflow_root": workflow_root,
    }

def _authority_secret(
    root: Path,
    workflow_root: str,
    *,
    continuity_id: str = "",
    key_path: Path | None = None,
) -> str:
    """Load the controller-only signing key for one exact workflow root."""
    args = argparse.Namespace(
        root=str(root), workflow_root=workflow_root, resume_key_file=str(key_path or "")
    )
    credentials = _read_controller_credentials(_resume_key_path(args))
    if (
        not credentials.get("authority_secret")
        or credentials.get("workspace_root") != str(root.resolve())
        or credentials.get("workflow_root") != workflow_root
        or (
            continuity_id
            and credentials.get("continuity_id") != continuity_id
        )
    ):
        raise controller_backend.ControllerError(
            "controller authority credential is unavailable or does not match this workflow"
        )
    return credentials["authority_secret"]

def _controller_supervisor_lock_path(root: Path, workflow_root: str) -> Path:
    """Return a stable per-user lock path independent of credential storage.

    The lock namespace is the canonical workspace plus the exact Beads root.
    It intentionally ignores ``AGENTFLOW_STATE_HOME`` and custom resume-key
    locations so changing credential storage cannot let another CLI process
    fence an active supervisor.
    """
    canonical_root = str(Path(root).resolve())
    exact_workflow_root = str(workflow_root)
    if not canonical_root or not exact_workflow_root or exact_workflow_root.strip() != exact_workflow_root:
        raise ValueError("controller supervisor lock requires an exact workspace and workflow root")
    identity = json.dumps([canonical_root, exact_workflow_root], separators=(",", ":"))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    stable_user_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return stable_user_home / ".local" / "state" / "agentflow" / "controller-locks" / f"{digest}.lock"

def _controller_instance(args: argparse.Namespace) -> tuple[controller_backend.RootController, Path]:
    root = _root_arg(args)
    state_path, checkpoint_path = _controller_paths(args, root)
    supervisor_lock_path = getattr(args, "_supervisor_lock_path", None)
    if supervisor_lock_path is None:
        supervisor_lock_path = _controller_supervisor_lock_path(
            root, str(getattr(args, "workflow_root", "") or "")
        )
    return controller_backend.RootController(
        str(root),
        getattr(args, "controller", "") or "agentflow-controller",
        state_path=state_path,
        checkpoint_path=checkpoint_path,
        supervisor_lock_path=Path(supervisor_lock_path),
        stale_after=float(getattr(args, "stale_after", 300.0)),
    ), root

def _reject_custom_controller_state_path(args: argparse.Namespace) -> None:
    """Controller fencing is namespaced by workflow root and is not Herdr state."""
    if str(getattr(args, "state_path", "") or ""):
        raise ValueError(
            "controller --state-path is unsupported; use the namespaced controller state "
            "under .agentflow/controller or use --state-path only with herdr commands"
        )

def _reject_custom_controller_checkpoint(args: argparse.Namespace) -> None:
    """Keep controller authority bound to its canonical namespaced checkpoint."""
    if str(getattr(args, "checkpoint_path", "") or ""):
        raise ValueError(
            "controller mutations require the canonical namespaced controller checkpoint"
        )

def _root_acceptance_passed(issue: Mapping[str, Any], *, beads_cwd: Path | None = None) -> bool:
    """GOAL_COMPLETE requires the canonical acceptance matrix, not root status.

    AFREL-011: a closed root or a loosely-shaped acceptance status string
    ("complete"/"approved") is never accepted as proof by itself. The
    canonical matrix schema (see ``_validate_acceptance_data``) is the only
    source of truth: every row must be exactly ``passed`` with
    ``actual_evidence``, or exactly ``waived`` with a ``note`` and durable
    external ``approval_ref``. A matrix that fails the same structural validation
    used by ``acceptance validate``/``acceptance set`` is never treated as
    passed, even if the root issue itself is closed.
    """
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    acceptance = agentflow.get("acceptance") if isinstance(agentflow, Mapping) else None
    if not isinstance(acceptance, Mapping):
        return False
    if _validate_acceptance_data(dict(acceptance)):
        return False
    root_id = str(issue.get("id") or "")
    if not root_id or str(acceptance.get("task_id") or "") != root_id:
        return False
    rows = acceptance.get("rows")
    if not isinstance(rows, list) or not rows:
        return False
    for row in rows:
        if not isinstance(row, Mapping):
            return False
        status = row.get("status")
        if status == "passed" and row.get("actual_evidence"):
            continue
        if status == "waived" and row.get("note") and row.get("approval_ref"):
            metadata = issue.get("metadata")
            agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else {}
            actor = str(agentflow.get("actor") or "") if isinstance(agentflow, Mapping) else ""
            if _durable_waiver_approval(
                str(row.get("approval_ref")),
                {"actor": actor, "approved_waivers": [str(row.get("approval_ref"))]},
                beads_cwd=beads_cwd,
                task_id=root_id,
                workflow_root=root_id,
                acceptance_id=str(row.get("id") or ""),
            ):
                continue
        return False
    return True

def _herdr_session_record(root: Path, task_id: str) -> dict[str, Any] | None:
    """Read the raw Herdr session record for ``task_id``, if any."""
    state_path = root / ".agentflow/herdr/sessions.json"
    if not state_path.exists():
        return None
    state = _load_herdr_state(state_path)
    record = state.get("sessions", {}).get(task_id)
    return record if isinstance(record, dict) else None

def _herdr_task_result(root: Path, task_id: str) -> dict[str, Any] | None:
    """Read the real Herdr state file for ``task_id``'s structured result, if any.

    Always the default per-root Herdr session path: the controller's own
    ``--state-path`` (its lease/checkpoint file location) is an unrelated
    namespace and must not redirect this lookup.
    """
    state_path = root / ".agentflow/herdr/sessions.json"
    if not state_path.exists():
        return None
    state = _load_herdr_state(state_path)
    record = state.get("sessions", {}).get(task_id)
    if not isinstance(record, dict):
        return None
    result = record.get("result")
    return result if isinstance(result, dict) else None

def _has_authenticated_herdr_result(record: Mapping[str, Any]) -> bool:
    """True only for a bound result whose return channel was consumed."""

    result = record.get("result")
    binding = record.get("binding")
    channel = record.get("return_channel")
    if not (
        isinstance(result, Mapping)
        and isinstance(binding, Mapping)
        and isinstance(channel, Mapping)
        and channel.get("state") == "consumed"
    ):
        return False
    for field in ("task_id", "launch_id", "provider", "session_id"):
        result_value = str(result.get(field) or "")
        binding_value = str(binding.get(field) or "")
        if not result_value or not hmac.compare_digest(result_value, binding_value):
            return False
    recorded_digest = str(channel.get("result_sha256") or "")
    return bool(
        re.fullmatch(r"[0-9a-f]{64}", recorded_digest)
        and hmac.compare_digest(recorded_digest, _canonical_json_digest(result))
    )

def _consumed_outcome_disposition(
    contract: Mapping[str, Any],
    binding: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    authority_secret: str,
) -> dict[str, Any]:
    """Sign one consumed outcome while the authenticated result transaction is open."""
    value = {
        "schema": "agentflow.consumed-outcome-disposition@1",
        "status": "consumed",
        "workspace_root": str(contract.get("workspace_root") or ""),
        "workflow_root": str(contract.get("workflow_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "controller_id": str(contract.get("controller_id") or ""),
        "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
        "native_binding_sha256": _canonical_json_digest(dict(binding)),
        "contract_sha256": _canonical_json_digest(dict(contract)),
        "result_sha256": _canonical_json_digest(dict(result)),
        "outcome": str(result.get("outcome") or ""),
        "recorded_at": _now(),
        "authority_key_id": _credential_key_id(authority_secret),
    }
    value["authority_hmac"] = _authority_mac(
        authority_secret, value, domain="consumed-outcome-disposition-v1",
    )
    return value

def _verify_consumed_outcome_disposition(
    record: Mapping[str, Any],
    *,
    root: Path,
    workflow_root: str,
    authority_secret: str,
) -> Mapping[str, Any]:
    result = record.get("result")
    binding = record.get("binding")
    channel = record.get("return_channel")
    if not (
        isinstance(result, Mapping)
        and isinstance(binding, Mapping)
        and isinstance(channel, Mapping)
        and channel.get("state") == "consumed"
    ):
        raise ValueError("consumed outcome has no bound consumed result")
    task_id = str(record.get("task_id") or "")
    launch_id = str(record.get("launch_id") or "")
    contract = channel.get("contract_binding")
    contract_path = Path(str(channel.get("contract_path") or "")).expanduser()
    if not task_id or not launch_id or not isinstance(contract, Mapping):
        raise ValueError("consumed outcome has no canonical signed return contract")
    expected_path = _runtime_launch_dir(root, workflow_root, launch_id) / "return.contract.json"
    if contract_path.resolve() != expected_path.resolve():
        raise ValueError("consumed outcome return contract path is not canonical")
    verified_contract = _verify_return_contract_binding(
        contract, expected_path, task_id, record,
        root=root, authority_secret=authority_secret, require_issued=False,
    )
    if dict(verified_contract) != dict(contract):
        raise ValueError("consumed outcome return contract is not canonical")
    if (
        str(record.get("root") or "") != str(root.resolve())
        or str(record.get("workflow_root") or "") != workflow_root
        or str(record.get("claim_id") or "") != str(contract.get("claim_id") or "")
        or launch_id != str(contract.get("launch_id") or "")
        or str(binding.get("root") or "") != str(root.resolve())
        or str(binding.get("task_id") or "") != task_id
        or str(binding.get("claim_id") or "") != str(contract.get("claim_id") or "")
        or str(binding.get("lease_id") or "") != str(contract.get("lease_id") or "")
        or str(binding.get("launch_id") or "") != launch_id
        or str(binding.get("provider") or "") != str(contract.get("provider") or "")
        or not str(binding.get("session_id") or "")
        or str(result.get("task_id") or "") != task_id
        or str(result.get("launch_id") or "") != launch_id
        or str(result.get("provider") or "") != str(contract.get("provider") or "")
        or str(result.get("session_id") or "") != str(binding.get("session_id") or "")
    ):
        raise ValueError("consumed outcome identity differs from its signed launch")
    result_digest = _canonical_json_digest(dict(result))
    if not hmac.compare_digest(str(channel.get("result_sha256") or ""), result_digest):
        raise ValueError("consumed outcome result digest does not match its canonical result")
    disposition = record.get("consumed_outcome_disposition")
    if not isinstance(disposition, Mapping) or (
        disposition.get("schema") != "agentflow.consumed-outcome-disposition@1"
        or disposition.get("status") != "consumed"
        or disposition.get("authority_key_id") != _credential_key_id(authority_secret)
        or not _verify_authority_mac(
            authority_secret, disposition, domain="consumed-outcome-disposition-v1",
        )
    ):
        raise ValueError("consumed outcome disposition is not authenticated")
    expected = {
        "workspace_root": str(root.resolve()),
        "workflow_root": workflow_root,
        "task_id": task_id,
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": launch_id,
        "controller_id": str(contract.get("controller_id") or ""),
        "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
        "native_binding_sha256": _canonical_json_digest(dict(binding)),
        "contract_sha256": _canonical_json_digest(dict(contract)),
        "result_sha256": result_digest,
        "outcome": str(result.get("outcome") or ""),
    }
    if any(disposition.get(field) != value for field, value in expected.items()):
        raise ValueError("consumed outcome disposition does not match its signed launch and result")
    return disposition

def _has_authenticated_causal_herdr_result(
    record: Mapping[str, Any],
    *,
    root: Path,
    workflow_root: str,
    authority_secret: str,
) -> bool:
    """Require the atomic controller signature before a result supplies causality."""
    try:
        disposition = _verify_consumed_outcome_disposition(
            record, root=root, workflow_root=workflow_root,
            authority_secret=authority_secret,
        )
        return bool(
            _has_authenticated_herdr_result(record)
            and isinstance(record.get("result"), Mapping)
            and disposition.get("outcome") == record["result"].get("outcome")
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False

def _launch_task_metadata(issue: Mapping[str, Any]) -> dict[str, Any]:
    """Read the exact provider/model/effort/role route a ready task declares.

    A launchable descendant must carry ``metadata.agentflow.launch =
    {provider, model, effort, role}``; the controller never guesses or
    defaults a route (fail closed) -- an absent or partial route blocks the
    task instead of silently picking one.
    """
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    launch = agentflow.get("launch") if isinstance(agentflow, Mapping) else None
    if not isinstance(launch, Mapping):
        return {}
    return {
        "provider": str(launch.get("provider") or ""),
        "model": str(launch.get("model") or ""),
        "effort": str(launch.get("effort") or ""),
        "role": str(launch.get("role") or ""),
        "transport": str(launch.get("transport") or ""),
        "selective_model": launch.get("selective_model") is True,
        "delegation_depth": int(launch.get("delegation_depth") or 0),
        "fork_context": str(launch.get("fork_context") or ""),
        "approach": str(launch.get("approach") or ""),
        "sterile": launch.get("sterile") is True or str(launch.get("outbound_context") or "") == "restricted",
        "execution_limits": launch.get(
            "execution_limits", agentflow.get("execution_limits") if isinstance(agentflow, Mapping) else None,
        ),
    }

def _materialize_launch_handoff(
    cwd: Path, task_id: str, provider: str, *, role: str, transport: str = "herdr",
    execution_limits: Mapping[str, Any] | None = None,
) -> Path:
    """Materialize the real, full from-bead handoff contract for a launch.

    AFREL-030: every provider spawn must be gated by the SAME exact
    persisted handoff a real ``agentflow handoff from-bead`` invocation
    would produce -- title, goal/description, acceptance, boundary,
    context, checks, and return contract -- not a route-only stub with no
    title, description, acceptance, boundary, context, checks, or return
    contract. Reuses ``handoff_from_bead`` directly so the controller's
    automatic dispatch and an operator's manual handoff produce identical
    artifacts. Raises ValueError (never spawns) if the bead cannot be
    materialized into a valid handoff.
    """
    output = cwd / ".agentflow/tmp/handoffs" / f"{_slug(task_id)}-{provider}.md"
    handoff_args = argparse.Namespace(
        bead=task_id, to=provider, cwd=str(cwd), task_class="", role=role, lane="external",
        tool_profile="", output_boundary="", require_tool=[], require_skill=[],
        allow_delegation=False, return_type="", max_ai_credits=None, base="", branch="",
        context=[], constraint=[], check=[], budget=[], out=str(output),
        deadline_seconds=(execution_limits or {}).get("deadline_seconds"),
        max_retries=(execution_limits or {}).get("max_retries"),
    )
    # handoff_from_bead prints its own diagnostics; the controller's JSON
    # output must be the only thing on stdout, so capture rather than let
    # it interleave with the final _json_or_status payload.
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        exit_code = handoff_from_bead(handoff_args)
    if exit_code != 0:
        raise ValueError(f"cannot materialize the from-bead handoff contract for task {task_id!r}")
    preflight_args = argparse.Namespace(
        file=str(output), cwd=str(cwd), require_matrix=True, transport=transport,
    )
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        preflight_exit_code = handoff_preflight(preflight_args)
    if preflight_exit_code != 0:
        raise ValueError(f"materialized handoff failed its full preflight for task {task_id!r}")
    return output

def _preflight_payload_digest(payload: Mapping[str, Any]) -> str:
    stable = dict(payload)
    stable.pop("taken_at", None)
    stable.pop("completed_at", None)
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

def _run_actual_root_preflight(
    *,
    root: Path,
    workflow_root: str,
    task_id: str,
    actor: str,
    claim: str,
    lease: str,
    session_name: str,
    provider: str,
    role: str,
    model: str,
    effort: str,
    handoff: provider_argv_backend.ConfinedHandoff,
    selective_model: bool = False,
    execution_root: Path | None = None,
    provider_transport: str = "herdr",
) -> tuple[dict[str, Any], str]:
    """Run the public root preflight against the materialized launch inputs."""
    manifest = handoff.manifest
    workspace_contract = manifest.get("workspace_contract")
    if not isinstance(workspace_contract, Mapping) or workspace_contract.get("schema") != _WORKSPACE_CONTRACT_SCHEMA:
        raise ValueError("actual root-wide preflight requires a typed workspace contract")
    workspace_kind = str(workspace_contract.get("kind") or "")
    workspace_root = str(workspace_contract.get("root") or "")
    workspace_errors = _workspace_contract_errors(
        manifest, observed_root=execution_root or root,
        allow_sterile=execution_root is not None and execution_root.resolve() != root.resolve(),
    )
    if workspace_errors:
        raise ValueError("invalid handoff workspace contract: " + "; ".join(workspace_errors))
    machine_contract = manifest.get("machine_return_contract")
    acceptance_ids = tuple(
        str(value) for value in (
            machine_contract.get("acceptance_ids", [])
            if isinstance(machine_contract, Mapping) else []
        ) if str(value)
    )
    context_values = tuple(
        str(value) for value in manifest.get("context", [])
        if isinstance(value, str) and not value.startswith(("http://", "https://"))
    )
    required_tools = tuple(
        str(value) for value in manifest.get("required_tools", []) if isinstance(value, str)
    )
    boundary = Path(str(manifest.get("output_boundary") or ""))
    if not boundary.is_absolute():
        boundary = (execution_root or root) / boundary
    base = str(manifest.get("base") or "")
    namespace = argparse.Namespace(
        root=str(execution_root or root), authority_root=str(root), base=base,
        workspace_kind=workspace_kind, workspace_root=workspace_root, context=list(context_values),
        boundary=str(boundary), matrix=list(acceptance_ids),
        tool=list(required_tools), provider=provider, role=role, model=model, effort=effort,
        policy_version="", workflow_root=workflow_root, task=task_id, actor=actor,
        session_id=session_name if provider_transport == "herdr" else "",
        lease=lease, claim=claim, handoff=str(handoff.path),
        herdr_session=session_name if provider_transport == "herdr" else "",
        herdr_protocol="agentflow.herdr@1" if provider_transport == "herdr" else "",
        provider_transport=provider_transport,
        external=False, authenticated_confinement=True, json=True,
        selective_model=selective_model,
    )
    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(io.StringIO()):
        exit_code = preflight_root(namespace)
    try:
        payload = json.loads(output.getvalue())
    except json.JSONDecodeError as exc:
        raise ValueError("root preflight did not return its typed report") from exc
    if exit_code != 0 or not isinstance(payload, dict) or payload.get("launch_blocked"):
        raise ValueError("actual root-wide preflight blocked the provider spawn")
    return payload, _preflight_payload_digest(payload)

def _controller_execution_policy(
    cwd: Path,
    root: Path,
    workflow_root: str,
    *,
    root_issue: Mapping[str, Any] | None = None,
) -> execution_backend.ExecutionPolicy:
    """Resolve the root's explicit execution budget; legacy roots stay serial."""
    if project_config_backend.config_path(root).exists():
        config = project_config_backend.load(root)
        settings = project_config_backend.execution_settings(config)
        configured_execution = config.get("execution")
        if not isinstance(configured_execution, Mapping) or "max_parallel_workers" not in configured_execution:
            settings["max_parallel_workers"] = 1
    else:
        # Do not silently enable parallel provider spend for an older/unconfigured
        # workspace. A typed root policy or initialized project config opts in.
        settings = dict(project_config_backend.execution_settings(project_config_backend.default_data()))
        settings["max_parallel_workers"] = 1
    issue = root_issue if root_issue is not None else beads_backend.get_issue(cwd, workflow_root)
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    root_execution = agentflow.get("execution") if isinstance(agentflow, Mapping) else None
    return execution_backend.policy_from_root_metadata(root_execution, fallback=settings)

def _accounting_indeterminate(message: str) -> execution_backend.AccountingIndeterminate:
    return execution_backend.AccountingIndeterminate(execution_backend.AccountingFinding(
        "execution-accounting-indeterminate",
        message,
        "Verify the launch record and its signed workflow ancestry before dispatching another worker.",
    ))

def _history_bead_parent(issue: Mapping[str, Any]) -> str:
    for field in ("parent", "parent_id", "root_id", "workflow_root"):
        value = issue.get(field)
        if value not in (None, ""):
            return str(value)
    return ""

def _history_task_ancestry(cwd: Path, task_id: str) -> tuple[str, ...]:
    """Resolve complete Beads ancestry without readiness or assignee checks."""
    ancestry: list[str] = []
    current = task_id
    while current:
        if current in ancestry:
            raise _accounting_indeterminate(
                f"task {task_id!r} has cyclic Beads ancestry; launch ownership is unknown"
            )
        try:
            issue = beads_backend.get_issue(cwd, current)
        except (beads_backend.BeadsError, OSError, ValueError) as exc:
            raise _accounting_indeterminate(
                f"task {task_id!r} has incomplete Beads ancestry at {current!r}; launch ownership is unknown"
            ) from exc
        observed_id = str(issue.get("id") or "")
        if observed_id != current:
            raise _accounting_indeterminate(
                f"Beads returned {observed_id!r} while resolving task {task_id!r}; launch ownership is unknown"
            )
        ancestry.append(current)
        current = _history_bead_parent(issue)
    return tuple(ancestry)

def _workflow_session_records(
    cwd: Path,
    root: Path,
    workflow_root: str,
    sessions: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Select only records owned by this exact root, failing on unknown history."""
    if not isinstance(sessions, Mapping):
        raise _accounting_indeterminate("Herdr session history is malformed; workflow ownership is unknown")

    selected: list[Mapping[str, Any]] = []
    for raw_task_id, raw_record in sessions.items():
        task_id = str(raw_task_id or "")
        if not task_id or not isinstance(raw_record, Mapping):
            raise _accounting_indeterminate("Herdr session history contains an unidentified record")
        record = raw_record
        recorded_task = str(record.get("task_id") or task_id)
        if recorded_task != task_id:
            raise _accounting_indeterminate(
                f"Herdr task identity conflicts with session key {task_id!r}; launch ownership is unknown"
            )
        recorded_workspace = str(record.get("root") or "")
        if recorded_workspace and recorded_workspace != str(root.resolve()):
            raise _accounting_indeterminate(
                f"Herdr workspace identity conflicts for task {task_id!r}; launch ownership is unknown"
            )

        channel = record.get("return_channel")
        if channel is not None and not isinstance(channel, Mapping):
            raise _accounting_indeterminate(
                f"task {task_id!r} has a malformed return-contract snapshot; launch ownership is unknown"
            )
        snapshot_fields = ("contract_binding", "contract_sha256", "contract_path")
        snapshot_present = isinstance(channel, Mapping) and any(field in channel for field in snapshot_fields)
        if snapshot_present:
            binding = channel.get("contract_binding")
            digest = str(channel.get("contract_sha256") or "")
            contract_path_value = str(channel.get("contract_path") or "")
            if (
                not isinstance(binding, Mapping)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not contract_path_value
            ):
                raise _accounting_indeterminate(
                    f"task {task_id!r} has an incomplete signed return-contract snapshot"
                )
            signed_root = str(binding.get("workflow_root") or "")
            continuity_id = str(binding.get("continuity_id") or "")
            if not signed_root or not continuity_id:
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed snapshot lacks workflow or controller identity"
                )
            try:
                authority_secret = _accounting_authority_secret(
                    root, signed_root, continuity_id=continuity_id,
                    authority_key_id=str(binding.get("authority_key_id") or ""),
                )
                _verify_return_contract_binding(
                    binding, Path(contract_path_value), task_id, record,
                    root=root, authority_secret=authority_secret, require_issued=False,
                )
            except (controller_backend.ControllerError, OSError, ValueError, TypeError) as exc:
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed return-contract snapshot cannot be verified: {exc}"
                ) from exc
            if _canonical_json_digest(binding) != digest:
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed return-contract digest does not match its snapshot"
                )
            if str(binding.get("workspace_root") or "") != str(root.resolve()):
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed snapshot belongs to another workspace"
                )
            if str(binding.get("task_id") or "") != task_id:
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed snapshot has conflicting task identity"
                )
            record_launch = str(record.get("launch_id") or "")
            if not record_launch or record_launch != str(binding.get("launch_id") or ""):
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed snapshot has conflicting launch identity"
                )
            record_binding = record.get("binding")
            if record_binding is not None:
                if not isinstance(record_binding, Mapping):
                    raise _accounting_indeterminate(
                        f"task {task_id!r} provider binding is malformed"
                    )
                for field, expected in (
                    ("root", str(root.resolve())), ("task_id", task_id),
                    ("launch_id", str(binding.get("launch_id") or "")),
                ):
                    observed = str(record_binding.get(field) or "")
                    if not observed or observed != expected:
                        raise _accounting_indeterminate(
                            f"task {task_id!r} provider binding conflicts with signed {field} identity"
                        )
            recorded_root = str(record.get("workflow_root") or "")
            if recorded_root and recorded_root != signed_root:
                raise _accounting_indeterminate(
                    f"task {task_id!r} signed snapshot conflicts with its workflow-root field"
                )
            if signed_root == workflow_root:
                selected.append(record)
            continue

        ancestry = _history_task_ancestry(cwd, task_id)
        recorded_root = str(record.get("workflow_root") or "")
        if recorded_root and recorded_root not in ancestry:
            raise _accounting_indeterminate(
                f"legacy task {task_id!r} workflow root is not proven by its Beads ancestry"
            )
        if workflow_root in ancestry:
            selected.append(record)
    return selected

def _native_claim_fence_path(root: Path, workflow_root: str, task: str) -> Path:
    credential_path = _resume_key_path(argparse.Namespace(
        root=str(root), workflow_root=workflow_root, resume_key_file="",
    ))
    key = hashlib.sha256(task.encode("utf-8")).hexdigest()
    path = credential_path.parent / f"{credential_path.stem}-task-claim-fences" / f"{key}.json"
    try:
        _require_external_accounting_storage(path, str(root.resolve()))
    except controller_backend.ControllerError as exc:
        raise ValueError(
            "Native task claim fencing requires accessible controller storage outside "
            "the worker workspace; move AGENTFLOW_STATE_HOME to a protected external directory"
        ) from exc
    return path

def _assert_native_claim_unfenced(root: Path, workflow_root: str, task: str) -> None:
    if _native_claim_fence_path(root, workflow_root, task).exists():
        raise ValueError(f"native Beads claim for {task} is fenced; operator recovery is required")

def _fence_native_claim(root: Path, workflow_root: str, task: str, reason: str) -> None:
    # Controller state lives outside the worker's writable output boundary.
    # Never clear this marker merely because a later heartbeat succeeds.
    _private_atomic_json(_native_claim_fence_path(root, workflow_root, task), {
        "schema": "agentflow.task-claim-fence@1", "workflow_root": workflow_root,
        "task": task, "reason": reason, "fenced_at": _now(),
    })

def _native_claim_generation_path(root: Path, workflow_root: str, task: str) -> Path:
    fence = _native_claim_fence_path(root, workflow_root, task)
    return fence.parent.with_name(fence.parent.name + "-generations") / fence.name

def _claim_generation_binding(identity: Mapping[str, Any], generation: str) -> dict[str, str]:
    return {
        "schema": "agentflow.native-claim-generation@1",
        **{field: str(identity.get(field) or "") for field in ("root", "task", "actor", "claim_id")},
        "claim_token_sha256": hashlib.sha256(str(identity.get("claim_token") or "").encode()).hexdigest(),
        "native_generation": generation,
    }

def _verify_native_claim_generation(
    root: Path, workflow_root: str, task: str, identity: Mapping[str, Any], *, cwd: Path | None = None,
) -> None:
    path = _native_claim_generation_path(root, workflow_root, task)
    try:
        sealed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("native claim generation binding is unavailable; operator recovery is required") from exc
    generation = beads_backend.claim_generation(cwd or root, task)
    if sealed != _claim_generation_binding(identity, generation):
        raise ValueError("native claim generation changed; operator recovery is required")

def _renew_native_task_leases(
    controller: controller_backend.RootController, root: Path, workflow_root: str,
) -> list[str]:
    failures: list[str] = []
    for entry in controller.active_tasks():
        task = str(entry.get("task") or "")
        actor = str(entry.get("actor") or "")
        try:
            _assert_native_claim_unfenced(root, workflow_root, task)
            issue = beads_backend.get_issue(root, task)
            record = _herdr_session_record(root, task) or {}
            channel = record.get("return_channel")
            # A crash after accepted completion/close but before checkpoint
            # advancement must recover through the existing disposition path.
            if str(issue.get("status") or "") in reconciliation_backend.TERMINAL:
                if isinstance(channel, Mapping) and channel.get("state") == "consumed":
                    continue
                raise ValueError("task became terminal before authenticated disposition")
            beads_backend.verify_task_ancestry_and_ownership(
                root, issue, task=task, root=workflow_root, actor=actor,
            )
            metadata = issue.get("metadata")
            agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
            if not isinstance(agentflow, Mapping) or any(
                str(agentflow.get(field) or "") != expected
                for field, expected in (
                    ("root", workflow_root), ("task", task), ("actor", actor),
                    ("claim_id", str(entry.get("claim_id") or "")),
                )
            ):
                raise ValueError("native claim identity changed")
            identity = dict(agentflow)
            _verify_native_claim_generation(root, workflow_root, task, identity)
            beads_backend.heartbeat_issue(root, task, actor=actor)
            _verify_native_claim_generation(root, workflow_root, task, identity)
        except (beads_backend.BeadsError, ValueError, OSError) as exc:
            _fence_native_claim(root, workflow_root, task, str(exc))
            failures.append(task)
    return failures

def _controller_session_phase(issue: Mapping[str, Any]) -> str:
    return next(
        (str(label)[9:] for label in issue.get("labels", []) if str(label).startswith("af:stage:")),
        str(issue.get("phase") or ""),
    )

def _controller_session_task_class(issue: Mapping[str, Any]) -> str:
    phase = _controller_session_phase(issue)
    if phase in {"review", "security"}:
        return "review"
    if phase in {"plan", "spec"}:
        return "research"
    if phase in {"ci", "ci-triage"}:
        return "external-wait"
    return "coding"

def _authorize_controller_command(
    args: argparse.Namespace,
) -> tuple[controller_backend.RootController, Path, controller_backend.Lease]:
    _reject_custom_controller_state_path(args)
    _reject_custom_controller_checkpoint(args)
    if not str(getattr(args, "workflow_root", "") or "").strip():
        raise ValueError("--workflow-root is required for controller progress and rotation")
    controller, root = _controller_instance(args)
    key_path = _resume_key_path(args)
    proof = getattr(args, "resume_token", "") or _read_resume_key(key_path)
    if not proof:
        legacy = _legacy_resume_key_path(args)
        if legacy is not None:
            proof = _read_resume_key(legacy)
    state = _read_json_value(str(controller.state_path)) if controller.state_path.is_file() else {}
    has_lease = isinstance(state, Mapping) and isinstance(state.get("lease"), Mapping)
    if has_lease and not bool(getattr(args, "takeover", False)):
        lease = controller.authorize(proof)
    else:
        lease = controller.acquire(
            takeover=bool(getattr(args, "takeover", False)), resume_proof=proof
        )
        _controller_credentials(args, lease, key_path=key_path)
    return controller, root, lease

def _controller_rotation_packet(
    controller: controller_backend.RootController,
    root: Path,
    workflow_root: str,
    lease: controller_backend.Lease,
) -> tuple[dict[str, Any], Path]:
    checkpoint = controller._load_checkpoint()
    descendants = beads_backend.root_descendants(root, workflow_root)
    descendant_ids = {str(item.get("id") or "") for item in descendants}
    ready_result = beads_backend.run(root, "ready", "--json")
    if ready_result.returncode:
        raise beads_backend.BeadsError(
            (ready_result.stderr or ready_result.stdout).strip() or "bd ready failed"
        )
    ready_value = json.loads(ready_result.stdout or "[]")
    ready = [
        item for item in ready_value
        if isinstance(item, Mapping) and str(item.get("id") or "") in descendant_ids
    ] if isinstance(ready_value, list) else []
    ledger = controller.session_ledger()
    completion = reconciliation_backend.audit_completion(
        beads_backend.audit_root_descendants(root, workflow_root)
    )
    packet = session_control_backend.build_handoff_packet(
        workspace_root=str(root), workflow_root=workflow_root,
        controller=lease.controller, continuity_id=lease.continuity_id,
        checkpoint=checkpoint, ready_tasks=ready, ledger=ledger, completion=completion,
    )
    generation = int(ledger.get("generation", 1))
    packet_path = controller.state_path.with_name(f"handoff-{generation}.json")
    _private_atomic_json(packet_path, packet)
    return packet, packet_path

def _preflight_finding(identifier: str, area: str, message: str, recommendation: str) -> preflight_backend.PreflightFinding:
    return preflight_backend.PreflightFinding(
        identifier, preflight_backend.BLOCKER, area, message, recommendation
    )

def preflight_root(args: argparse.Namespace) -> int:
    root = _root_arg(args)
    authority_root = Path(
        str(getattr(args, "authority_root", "") or root)
    ).expanduser().resolve()
    try:
        tools = tuple(getattr(args, "tool", []) or getattr(args, "tools", []) or [])
        snapshot = preflight_backend.take_snapshot(root, tools=tools)
        model = getattr(args, "model", "") or " "
        provider_transport = getattr(args, "provider_transport", getattr(args, "transport", "herdr"))
        session_id = getattr(args, "session_id", "")
        if provider_transport == "herdr" and not session_id:
            session_id = " "
        workspace_kind = getattr(args, "workspace_kind", "") or (
            "git" if _is_git_repository(authority_root) else "directory"
        )
        workspace_root = getattr(args, "workspace_root", "") or str(
            _repository_root(authority_root).resolve()
            if workspace_kind == "git" else authority_root
        )
        policy_args = argparse.Namespace(root=str(authority_root), policy=getattr(args, "policy", ""))
        policy = model_policy_backend.load_policy(_resolve_model_policy(policy_args, authority_root))
        spec = preflight_backend.LaunchSpec(
            base=getattr(args, "base", ""),
            context=tuple(getattr(args, "context", []) or []),
            boundary=getattr(args, "boundary", "") or str(root),
            matrix=tuple(getattr(args, "matrix", []) or []),
            tools=tools,
            model=model,
            session_id=session_id,
            provider=getattr(args, "provider", ""),
            role=getattr(args, "role", ""),
            effort=getattr(args, "effort", ""),
            policy_version=getattr(args, "policy_version", "") or policy.id,
            lease_id=getattr(args, "lease", ""),
            claim_id=getattr(args, "claim", ""),
            handoff=getattr(args, "handoff", ""),
            duplicate_sessions=tuple(getattr(args, "duplicate_session", []) or []),
            herdr_session=getattr(args, "herdr_session", ""),
            herdr_protocol=getattr(args, "herdr_protocol", ""),
            provider_transport=provider_transport,
            external=bool(getattr(args, "external", False)),
            authenticated_confinement=bool(getattr(args, "authenticated_confinement", False)),
            selective_model=bool(getattr(args, "selective_model", False)),
            strict=True,
            workspace_kind=workspace_kind,
            workspace_root=workspace_root,
        )
        report = preflight_backend.check_launch(spec, snapshot, policy=policy)
        findings = list(report.findings)
        if spec.handoff:
            handoff_manifest, handoff_errors = _handoff_manifest(Path(spec.handoff).expanduser())
            if handoff_errors or not isinstance(handoff_manifest, Mapping):
                findings.append(_preflight_finding(
                    "workspace-contract-unavailable", "workspace",
                    handoff_errors[0] if handoff_errors else "handoff manifest is unavailable",
                    "Read and validate the typed workspace identity from the exact handoff manifest.",
                ))
            else:
                for error in _workspace_contract_errors(
                    handoff_manifest, observed_root=root,
                    allow_sterile=root.resolve() != authority_root.resolve(),
                ):
                    findings.append(_preflight_finding(
                        "workspace-contract-invalid", "workspace", error,
                        "Regenerate the handoff from the exact approved workspace and preflight it again.",
                    ))
                contract = handoff_manifest.get("workspace_contract")
                if isinstance(contract, Mapping) and (
                    contract.get("kind") != spec.workspace_kind
                    or contract.get("root") != spec.workspace_root
                    or handoff_manifest.get("base", "") != spec.base
                ):
                    findings.append(_preflight_finding(
                        "workspace-contract-mismatch", "workspace",
                        "root preflight specification differs from the authenticated handoff workspace contract",
                        "Use the workspace kind, exact root, and base from the handoff manifest.",
                    ))
        for field, value in (
            ("base", spec.base), ("boundary", spec.boundary), ("handoff", spec.handoff),
            ("workspace_root", spec.workspace_root),
            ("workflow_root", getattr(args, "workflow_root", "")),
            ("task", getattr(args, "task", "")), ("actor", getattr(args, "actor", "")),
        ):
            if any(ord(char) < 32 for char in str(value)):
                findings.append(_preflight_finding(
                    f"{field}-control", "input",
                    f"{field} contains control characters",
                    f"Provide a bounded {field} without newline or control characters.",
                ))
        workflow_root = getattr(args, "workflow_root", "")
        task_id = getattr(args, "task", "")
        descendants: list[dict[str, Any]] = []
        if not workflow_root:
            findings.append(_preflight_finding(
                "workflow-root-missing", "beads",
                "whole-root preflight requires an exact Beads workflow root",
                "Provide --workflow-root with the approved Beads root ID.",
            ))
        else:
            try:
                beads_backend.get_issue(authority_root, workflow_root)
                descendants = beads_backend.root_descendants(authority_root, workflow_root)
                if task_id and not any(str(item.get("id") or "") == task_id for item in descendants):
                    findings.append(_preflight_finding(
                        "task-outside-root", "beads",
                        f"task {task_id!r} is not a descendant of workflow root {workflow_root!r}",
                        "Use an exact descendant task and claim.",
                    ))
            except (beads_backend.BeadsError, OSError, ValueError) as exc:
                findings.append(_preflight_finding(
                    "beads-snapshot-unavailable", "beads", str(exc),
                    "Read and validate the complete Beads descendant snapshot before launch.",
                ))
        authority_kind = "git" if _is_git_repository(authority_root) else "directory"
        expected_workspace_root = (
            _repository_root(authority_root).resolve()
            if authority_kind == "git" else authority_root
        )
        if spec.workspace_kind != authority_kind:
            findings.append(_preflight_finding(
                "workspace-kind-mismatch", "workspace",
                f"declared workspace kind {spec.workspace_kind!r} does not match target {authority_kind!r}",
                "Use the exact typed kind of the approved target workspace.",
            ))
        if Path(spec.workspace_root).expanduser().resolve() != expected_workspace_root:
            findings.append(_preflight_finding(
                "workspace-root-mismatch", "workspace",
                f"declared workspace root {spec.workspace_root!r} does not match target {str(expected_workspace_root)!r}",
                "Bind the launch to the exact canonical target workspace root.",
            ))
        if spec.workspace_kind == "git":
            if "@" not in spec.base or not all(spec.base.split("@", 1)):
                findings.append(_preflight_finding(
                    "base-missing", "git", "exact Git branch@revision base is required",
                    "Provide the approved branch@SHA base.",
                ))
            elif not _git_base_matches(authority_root, spec.base):
                findings.append(_preflight_finding(
                    "base-invalid", "git", f"git base {spec.base!r} is not present at the approved revision in the root",
                    "Use the exact approved branch@SHA base.",
                ))
        elif spec.base:
            findings.append(_preflight_finding(
                "directory-base-present", "workspace",
                "directory workspace cannot carry a Git base",
                "Remove the Git base and bind the exact directory workspace root.",
            ))
        if spec.strict and task_id and spec.lease_id and spec.claim_id:
            try:
                _verify_launch_authority(
                    authority_root, task_id, spec.claim_id, spec.lease_id,
                    workflow_root=workflow_root, beads_cwd=authority_root,
                    actor=getattr(args, "actor", ""),
                )
            except (OSError, ValueError, json.JSONDecodeError, beads_backend.BeadsError) as exc:
                findings.append(_preflight_finding("identity-unverified", "identity", str(exc), "Verify the current lease and persisted exact Beads claim."))
        elif spec.strict and not task_id:
            findings.append(_preflight_finding("task-missing", "claims", "an exact task is required for root launch preflight", "Provide --task for the descendant being launched."))
        payload = report.to_dict()
        payload["findings"] = [dataclasses.asdict(finding) for finding in findings]
        payload["launch_blocked"] = any(finding.severity == preflight_backend.BLOCKER for finding in findings)
        payload["policy_version"] = spec.policy_version
        payload["provider"] = spec.provider
        payload["role"] = spec.role
        payload["effort"] = spec.effort
        payload["workflow_root"] = workflow_root
        payload["task"] = task_id
        payload["workspace_kind"] = spec.workspace_kind
        payload["workspace_root"] = spec.workspace_root
        payload["base"] = spec.base
        payload["descendants"] = [str(item.get("id") or "") for item in descendants]
        payload["ok"] = not payload["launch_blocked"]
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print("ROOT PREFLIGHT PASS" if payload["ok"] else "ROOT PREFLIGHT FAIL")
            print(f"root: {payload['root']}")
            print(f"findings: {len(payload['findings'])}")
            for finding in payload["findings"]:
                print(f"{finding['severity']}: {finding['id']} — {finding['message']}")
        return 0 if payload["ok"] else 2
    except (preflight_backend.PreflightError, OSError, ValueError) as exc:
        payload = {"ok": False, "launch_blocked": True, "root": str(root), "error": str(exc), "findings": []}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="ROOT PREFLIGHT FAILED")
        return 2

def _herdr_state_path(args: argparse.Namespace, root: Path) -> Path:
    value = getattr(args, "state_path", "")
    return Path(value).expanduser() if value else root / ".agentflow/herdr/sessions.json"

def _runtime_launch_dir(root: Path, workflow_root: str, launch_id: str) -> Path:
    workflow_hash = hashlib.sha256(workflow_root.encode("utf-8")).hexdigest()[:32]
    path = root / ".agentflow/runtime" / workflow_hash / launch_id
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path

def _private_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise

def _authority_mac(
    secret: str, value: Mapping[str, Any], *, domain: str
) -> str:
    """Authenticate one controller record without trusting workspace copies."""
    if not secret:
        raise controller_backend.ControllerError("controller authority secret is required")
    payload = dict(value)
    payload.pop("authority_hmac", None)
    encoded = (
        f"agentflow:{domain}:".encode("utf-8")
        + json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return hmac.new(secret.encode("utf-8"), encoded, hashlib.sha256).hexdigest()

def _verify_authority_mac(
    secret: str, value: Mapping[str, Any], *, domain: str
) -> bool:
    supplied = str(value.get("authority_hmac") or "")
    return bool(
        re.fullmatch(r"[0-9a-f]{64}", supplied)
        and hmac.compare_digest(supplied, _authority_mac(secret, value, domain=domain))
    )

def _execution_limit_ledger_path(
    root: Path, workflow_root: str, *, require_external: bool = True,
) -> Path:
    credential_path = _resume_key_path(argparse.Namespace(
        root=str(root), workflow_root=workflow_root, resume_key_file="",
    ))
    path = credential_path.with_name("execution-limits.json")
    if require_external:
        _require_external_accounting_storage(path, str(root.resolve()))
    return path

def _execution_ledger_key(root: Path, workflow_root: str, task_id: str) -> str:
    value = json.dumps([str(root.resolve()), workflow_root, task_id], separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

@contextmanager
def _execution_limit_ledger_transaction(path: Path):
    lock_path = path.with_name(f".{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(lock_path.parent, 0o700)
    with lock_path.open("a+", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                value = {"schema": "agentflow.execution-limit-ledger@1", "entries": {}}
            if not isinstance(value, dict) or value.get("schema") != "agentflow.execution-limit-ledger@1":
                raise ValueError("external execution limit ledger is malformed")
            entries = value.setdefault("entries", {})
            if not isinstance(entries, dict):
                raise ValueError("external execution limit ledger entries are malformed")
            yield value
            _private_atomic_json(path, value)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

def _verify_execution_ledger_entry(
    entry: Any, *, authority_secret: str,
) -> Mapping[str, Any]:
    limits = execution_limits_backend.parse_limits(
        entry.get("execution_limits") if isinstance(entry, Mapping) else None
    )
    if (
        not isinstance(entry, Mapping) or limits is None
        or not _verify_authority_mac(authority_secret, entry, domain="execution-limit-ledger-v1")
        or isinstance(entry.get("attempt"), bool) or not isinstance(entry.get("attempt"), int)
        or int(entry.get("attempt") or 0) < 1
        or isinstance(entry.get("max_attempts"), bool) or not isinstance(entry.get("max_attempts"), int)
        or int(entry.get("max_attempts") or 0) < 1
        or not isinstance(entry.get("deadline_epoch"), (int, float))
    ):
        raise ValueError("external execution limit ledger entry is invalid")
    return entry

def _read_any_execution_ledger_entry(
    root: Path, workflow_root: str, task_id: str, *, authority_secret: str,
) -> Mapping[str, Any] | None:
    path = _execution_limit_ledger_path(root, workflow_root, require_external=False)
    if path.exists():
        try:
            path.resolve().relative_to(root.resolve())
        except ValueError:
            pass
        else:
            raise ValueError("existing execution limit ledger is inside the worker workspace")
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(ledger, Mapping) or ledger.get("schema") != "agentflow.execution-limit-ledger@1":
        raise ValueError("external execution limit ledger is malformed")
    entries = ledger.get("entries")
    if not isinstance(entries, Mapping):
        raise ValueError("external execution limit ledger entries are malformed")
    entry = entries.get(_execution_ledger_key(root, workflow_root, task_id))
    return _verify_execution_ledger_entry(entry, authority_secret=authority_secret) if entry is not None else None

def _reserve_execution_attempt(
    root: Path, workflow_root: str, task_id: str, *,
    limits: execution_limits_backend.ExecutionLimits,
    policy_max_attempts: int, authority_secret: str,
    claim_id: str, lease_id: str, launch_id: str,
    controller_id: str, continuity_id: str, lease_epoch: int,
) -> Mapping[str, Any]:
    path = _execution_limit_ledger_path(root, workflow_root)
    key = _execution_ledger_key(root, workflow_root, task_id)
    requested_max = execution_limits_backend.effective_attempt_limit(policy_max_attempts, limits)
    error = ""
    with _execution_limit_ledger_transaction(path) as ledger:
        old = ledger["entries"].get(key)
        allowed_attempts = requested_max
        if old is None:
            deadline_epoch = time.time() + limits.deadline_seconds
            attempt = 0
            max_attempts = requested_max
        else:
            old = _verify_execution_ledger_entry(old, authority_secret=authority_secret)
            if old.get("execution_limits") != limits.to_dict():
                raise ValueError("structured execution limits changed across relaunch")
            deadline_epoch = float(old["deadline_epoch"])
            attempt = int(old["attempt"])
            max_attempts = int(old["max_attempts"])
            allowed_attempts = min(max_attempts, requested_max)
            if old.get("status") == "expired":
                error = "task execution deadline expired; further launches are blocked"
        if time.time() >= deadline_epoch or (isinstance(old, Mapping) and old.get("status") == "expired"):
            error = "task execution deadline expired; further launches are blocked"
            status = "expired"
        else:
            status = "active"
        if not error and attempt >= allowed_attempts:
            error = "maximum structured task launches are exhausted within the execution policy cap"
        if error:
            row = {
                "execution_limits": limits.to_dict(), "deadline_epoch": deadline_epoch,
                "attempt": attempt, "max_attempts": max_attempts, "status": status,
            }
        else:
            attempt += 1
            row = {
                "execution_limits": limits.to_dict(), "deadline_epoch": deadline_epoch,
                "attempt": attempt, "max_attempts": max_attempts, "status": "active",
            }
        if not error:
            row["launch_identity"] = {
                "workspace_root": str(root.resolve()), "workflow_root": workflow_root,
                "task_id": task_id, "claim_id": claim_id, "lease_id": lease_id,
                "launch_id": launch_id, "controller_id": controller_id,
                "continuity_id": continuity_id, "lease_epoch": lease_epoch,
            }
        elif isinstance(old, Mapping) and isinstance(old.get("launch_identity"), Mapping):
            row["launch_identity"] = dict(old["launch_identity"])
        row["authority_hmac"] = _authority_mac(
            authority_secret, row, domain="execution-limit-ledger-v1",
        )
        ledger["entries"][key] = row
    if error:
        raise ValueError(error)
    return row

def _verify_execution_snapshot_against_ledger(
    root: Path, workflow_root: str, task_id: str, snapshot: Mapping[str, Any], *,
    authority_secret: str,
) -> Mapping[str, Any] | None:
    if snapshot.get("execution_limits") is None:
        if _read_any_execution_ledger_entry(
            root, workflow_root, task_id, authority_secret=authority_secret,
        ) is not None:
            raise ValueError("legacy execution snapshot cannot remove limits from the protected ledger")
        return None
    limits = execution_limits_backend.parse_limits(snapshot.get("execution_limits"))
    assert limits is not None
    entry = _read_any_execution_ledger_entry(
        root, workflow_root, task_id, authority_secret=authority_secret,
    )
    if (
        entry is None or entry.get("execution_limits") != limits.to_dict()
        or entry.get("deadline_epoch") != snapshot.get("deadline_epoch")
        or entry.get("attempt") != snapshot.get("attempt")
        or entry.get("max_attempts") != snapshot.get("max_attempts")
    ):
        raise ValueError("signed execution limits do not match the protected monotonic ledger")
    identity = entry.get("launch_identity")
    if isinstance(identity, Mapping):
        expected_identity = {
            "workspace_root": str(root.resolve()),
            "workflow_root": workflow_root, "task_id": task_id,
            "claim_id": str(snapshot.get("claim_id") or ""),
            "lease_id": str(snapshot.get("lease_id") or ""),
            "launch_id": str(snapshot.get("launch_id") or ""),
            "controller_id": str(snapshot.get("controller_id") or ""),
            "continuity_id": str(snapshot.get("continuity_id") or ""),
            "lease_epoch": snapshot.get("lease_epoch"),
        }
        if dict(identity) != expected_identity:
            raise ValueError("protected launch identity does not match the signed execution snapshot")
    return entry

def _require_definitively_absent_herdr_pane(pane_id: str) -> None:
    herdr = _provider_command("herdr")
    if not herdr:
        raise ValueError("Herdr is unavailable; pane absence is unknown")
    try:
        probe = subprocess.run(
            [herdr, "pane", "get", pane_id], capture_output=True,
            text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Herdr pane state is unknown") from exc
    if not launch_recovery_backend.herdr_pane_is_definitively_absent(
        probe.returncode, probe.stdout or "", probe.stderr or "", pane_id=pane_id,
    ):
        raise ValueError("Herdr did not definitively report the exact pane absent")

_REJECTED_LAUNCH_REASON = "Herdr CLI rejected workspace creation before provider submission"

_BOUND_EXECUTION_EXPIRY_REASON = (
    "signed execution deadline expired; Herdr definitively reported the exact bound pane absent"
)

def _mint_return_channel(
    root: Path,
    workflow_root: str,
    *,
    task_id: str,
    actor: str,
    claim_token: str,
    lease_id: str,
    launch_id: str,
    provider: str,
    model: str,
    effort: str,
    handoff: provider_argv_backend.ConfinedHandoff,
    acceptance_ids: tuple[str, ...],
    state_path: Path,
    controller_id: str = "",
    lease_epoch: int = 0,
    continuity_id: str = "",
    authority_secret: str = "",
    execution_limits: execution_limits_backend.ExecutionLimits | None = None,
    deadline_epoch: float | None = None,
    attempt: int = 1,
    max_attempts: int | None = None,
    claim_id: str = "",
) -> dict[str, Any]:
    """Create a signed per-launch contract without persisting its signing key."""
    manifest_contract = handoff.manifest.get("machine_return_contract")
    review_requirement = review_verdict_backend.parse_requirement(
        manifest_contract.get("review") if isinstance(manifest_contract, Mapping) else None
    )
    # Repeat the preflight gate so a manifest altered after preflight cannot
    # mint a review channel that accepts a verdict-less result.
    if handoff.manifest.get("return_type") == "review":
        if review_requirement is None:
            raise ValueError("external review handoff requires an explicit review verdict in its return contract")
        if review_requirement["subject"] != review_verdict_backend.subject_for(handoff.manifest):
            raise ValueError("review verdict subject does not match the exact handoff base")
    elif review_requirement is not None:
        raise ValueError("only external review handoffs may require a review verdict")
    launch_dir = _runtime_launch_dir(root, workflow_root, launch_id)
    capability_path = launch_dir / "return.cap"
    contract_path = launch_dir / "return.contract.json"
    result_path = launch_dir / "result.json"
    submission_path = launch_dir / "submitted.json"
    capability = secrets.token_urlsafe(32)
    _private_text(capability_path, capability)
    contract = {
        "schema": "agentflow.return@1",
        "workspace_root": str(root.resolve()),
        "workflow_root": workflow_root,
        "task_id": task_id,
        **({"claim_id": claim_id} if claim_id else {}),
        "actor": actor,
        "controller_id": controller_id,
        "lease_epoch": lease_epoch,
        # The controller incarnation this result belongs to (Fix #3). Verified
        # against the current lease during consumption so a different-owner
        # takeover of the same reusable controller name cannot consume it.
        "continuity_id": continuity_id,
        "claim_token_sha256": hashlib.sha256(claim_token.encode("utf-8")).hexdigest(),
        "lease_id": lease_id,
        "lease_token_sha256": hashlib.sha256(lease_id.encode("utf-8")).hexdigest(),
        "launch_id": launch_id,
        "provider": provider,
        "model": model,
        "effort": effort,
        "session_id": "bound-by-herdr",
        "acceptance_ids": list(acceptance_ids),
        "approved_waivers": list(
            handoff.manifest.get("machine_return_contract", {}).get("approved_waivers", [])
            if isinstance(handoff.manifest.get("machine_return_contract"), Mapping) else []
        ),
        "required_result_fields": ["outcome", "acceptance_results"],
        "result_schema": "agentflow.result@1",
        "handoff_path": str(handoff.path),
        "handoff_sha256": handoff.content_sha256,
        "manifest_sha256": handoff.manifest_sha256,
        "contract_path": str(contract_path),
        "result_path": str(result_path),
        "submission_file": str(submission_path),
        "submit_command": provider_argv_backend.fixed_submit_command(),
    }
    if execution_limits is not None:
        contract.update({
            "execution_limits": execution_limits.to_dict(),
            "deadline_epoch": deadline_epoch,
            "attempt": attempt,
            "max_attempts": max_attempts,
        })
    if review_requirement is not None:
        contract["review"] = review_requirement
        contract["required_result_fields"] = ["outcome", "acceptance_results", "review"]
    contract["authority_key_id"] = hashlib.sha256(
        authority_secret.encode("utf-8")
    ).hexdigest()[:24]
    contract["authority_hmac"] = _authority_mac(
        authority_secret, contract, domain="return-contract-v1"
    )
    _private_atomic_json(contract_path, contract)
    return {
        "contract": contract,
        "contract_sha256": _canonical_json_digest(contract),
        "contract_path": contract_path,
        "result_path": result_path,
        "submission_path": submission_path,
        "capability_path": capability_path,
        "capability_digest": hashlib.sha256(capability.encode("utf-8")).hexdigest(),
    }

@contextmanager
def _return_controller_fence(
    root: Path, workflow_root: str, controller_id: str, continuity_id: str
):
    """Fence a result against the current controller incarnation.

    Fix #3: the controller name (``controller_id``) is a reusable string, so a
    different owner that takes over the same name would otherwise pass a
    name-only check and consume a result the previous incarnation issued. The
    binding authority is the incarnation ``continuity_id``, which an
    authenticated reattach preserves but a different-owner takeover rotates.
    The result is consumable only while the CURRENT on-disk lease still carries
    the exact continuity_id the return contract was minted against; a replayed
    or stale-incarnation result fails closed here.
    """
    state_path = _controller_state_dir(root, workflow_root) / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        lease_data = state.get("lease") if isinstance(state, dict) else None
        current_controller = str(lease_data.get("controller") or "") if isinstance(lease_data, dict) else ""
        current_token = str(lease_data.get("token") or "") if isinstance(lease_data, dict) else ""
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        raise controller_backend.ControllerError("current controller lease is unavailable") from exc
    if not controller_id or current_controller != controller_id or not current_token:
        raise controller_backend.ControllerError("result owner is no longer the current controller")
    fencer = controller_backend.RootController(str(root), "_result_fence", state_path=state_path)
    with fencer.fence(current_token) as current:
        if not continuity_id or not hmac.compare_digest(current.continuity_id, continuity_id):
            raise controller_backend.ControllerError(
                "result was issued by a superseded controller incarnation"
            )
        yield current

def _acceptance_ids_from_handoff(handoff: provider_argv_backend.ConfinedHandoff) -> tuple[str, ...]:
    value = handoff.manifest.get("acceptance_matrix")
    if not value:
        return ()
    try:
        data, errors = _load_acceptance(Path(str(value)))
    except OSError:
        return ()
    if errors or not data:
        return ()
    return tuple(str(row.get("id")) for row in data.get("rows", []) if isinstance(row, Mapping) and row.get("id"))

def _load_herdr_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema": "agentflow.herdr", "version": 1, "sessions": {}}
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("sessions", {}), dict):
        raise ValueError("Herdr state must contain a sessions object")
    return value

def _herdr_write(path: Path, state: dict[str, Any]) -> None:
    _private_atomic_json(path, state)

@contextmanager
def _herdr_transaction(path: Path):
    """Lock one state read/modify/write transaction and commit atomically."""

    lock_path = path.with_name(f".{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = _load_herdr_state(path)
        try:
            yield state
            _herdr_write(path, state)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

_MAX_EVIDENCE_ITEMS = 32

_MAX_EVIDENCE_BYTES = 16_384

def _safe_evidence(value: Any) -> tuple[Mapping[str, Any], ...]:
    if value in (None, ()):
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_EVIDENCE_ITEMS:
        raise ValueError("Herdr evidence must be at most 32 structured items")
    safe: list[Mapping[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("Herdr evidence items must be objects")
        if any(_rejects_secret(str(key), key=True) for key in item):
            raise ValueError("Herdr evidence contains a secret-like field")
        cleaned: dict[str, Any] = {}
        for key, item_value in item.items():
            if not isinstance(key, str) or len(key) > 80:
                raise ValueError("Herdr evidence keys are bounded strings")
            if isinstance(item_value, (dict, list, tuple)):
                raise ValueError("Herdr evidence values must be scalar")
            if not isinstance(item_value, (str, int, float, bool)) and item_value is not None:
                raise ValueError("Herdr evidence values must be scalar")
            if _rejects_secret(str(item_value)):
                raise ValueError("Herdr evidence contains secret-like content")
            if isinstance(item_value, str) and len(item_value) > 500:
                raise ValueError("Herdr evidence values are too large")
            cleaned[key] = item_value
        safe.append(cleaned)
    encoded = json.dumps(safe, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _MAX_EVIDENCE_BYTES:
        raise ValueError("Herdr evidence exceeds the bounded size")
    return tuple(safe)

_WAIVER_APPROVAL_SCHEMA = "agentflow.waiver-approval@1"

_WAIVER_DECISION_TERMINAL = {"closed", "done", "completed", "approved"}

def _durable_waiver_approval(
    approval_ref: str,
    contract: Mapping[str, Any],
    *,
    beads_cwd: Path | None = None,
    task_id: str = "",
    workflow_root: str = "",
    acceptance_id: str = "",
    approver: str = "",
) -> bool:
    """Authorize a waiver only from Beads plus controller-owned authority.

    A Beads issue is evidence of the decision text, not proof of who authorized
    it. The exact decision must also be recorded by the currently fenced
    controller through ``RootController.approve_waiver``. A worker-created
    typed Bead with a forged ``approved_by`` therefore has no authority.
    """
    approved_refs = contract.get("approved_waivers", [])
    if not isinstance(approved_refs, list) or approval_ref not in {str(item) for item in approved_refs}:
        return False
    if beads_cwd is None or not approval_ref:
        return False
    controller_state_path = _controller_state_dir(beads_cwd, workflow_root) / "state.json"
    try:
        controller_state = json.loads(controller_state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    lease_data = controller_state.get("lease") if isinstance(controller_state, Mapping) else None
    approvals = controller_state.get("waiver_approvals") if isinstance(controller_state, Mapping) else None
    if not isinstance(lease_data, Mapping) or not isinstance(approvals, list):
        return False
    matching_records = [
        item for item in approvals
        if isinstance(item, Mapping)
        and str(item.get("schema") or "") == "agentflow.controller-waiver@1"
        and str(item.get("workflow_root") or "") == workflow_root
        and str(item.get("task") or "") == task_id
        and str(item.get("acceptance_id") or "") == acceptance_id
        and str(item.get("approval_ref") or "") == approval_ref
    ]
    if len(matching_records) != 1:
        return False
    controller_record = matching_records[0]
    controller_id = str(controller_record.get("controller_id") or "")
    continuity_id = str(controller_record.get("continuity_id") or "")
    if not controller_id or not continuity_id:
        return False
    if str(lease_data.get("controller") or "") != controller_id:
        return False
    if str(lease_data.get("continuity_id") or "") != continuity_id:
        return False
    try:
        signing_secret = _authority_secret(
            beads_cwd, workflow_root, continuity_id=continuity_id
        )
    except controller_backend.ControllerError:
        return False
    if not _verify_authority_mac(
        signing_secret, controller_record, domain="waiver-approval-v1"
    ):
        return False
    if contract.get("controller_id") and str(contract.get("controller_id")) != controller_id:
        return False
    if approver and approver != str(controller_record.get("approved_by") or ""):
        return False
    reference = approval_ref.removeprefix("bead:")
    # The approving decision must be a distinct external bead, never the task
    # or the workflow root it authorizes (a worker cannot approve its own work
    # by pointing the reference at its own bead).
    if not reference or reference in {task_id, workflow_root}:
        return False
    try:
        decision = beads_backend.get_issue(beads_cwd, reference)
    except (beads_backend.BeadsError, OSError, ValueError):
        return False
    if not isinstance(decision, Mapping):
        return False
    if str(decision.get("id") or reference) in {task_id, workflow_root}:
        return False
    # The decision must be durably finalized, not an open draft.
    if str(decision.get("status") or "").lower() not in _WAIVER_DECISION_TERMINAL:
        return False
    metadata = decision.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    approval = agentflow.get("waiver_approval") if isinstance(agentflow, Mapping) else None
    if not isinstance(approval, Mapping):
        return False
    if str(approval.get("schema") or "") != _WAIVER_APPROVAL_SCHEMA:
        return False
    if str(approval.get("decision") or "").strip().lower() != "approved":
        return False
    # Bind the typed approval to this exact acceptance row.
    if str(approval.get("approval_ref") or "") != approval_ref:
        return False
    if workflow_root and str(approval.get("workflow_root") or "") != workflow_root:
        return False
    if task_id and str(approval.get("task") or "") != task_id:
        return False
    if acceptance_id and str(approval.get("acceptance_id") or "") != acceptance_id:
        return False
    approved_by = str(approval.get("approved_by") or "")
    approved_at = str(approval.get("approved_at") or "")
    if not approved_by or not approved_at:
        return False
    if approved_by != str(controller_record.get("approved_by") or ""):
        return False
    if approved_at != str(controller_record.get("approved_at") or ""):
        return False
    # The approver must be an authorized external identity, never the worker
    # actor that produced the result.
    worker_actor = str(contract.get("actor") or "")
    if worker_actor and approved_by == worker_actor:
        return False
    # When a result row claims an approver, it must match the durable record
    # exactly -- a worker cannot name an approver the decision never recorded.
    if approver and approver != approved_by:
        return False
    return True

def _validate_review_return(
    raw: Mapping[str, Any], contract: Mapping[str, Any], outcome: str,
) -> dict[str, str] | None:
    """Bind a review return to its signed subject and handoff, or reject it.

    A completed review without a valid verdict is unavailable rather than
    approval. Failed or blocked returns may omit the verdict.
    """
    requirement = review_verdict_backend.parse_requirement(contract.get("review"))
    if requirement is None:
        return None
    value = raw.get("review")
    if outcome != "completed" and value is None:
        return None
    return review_verdict_backend.validate(
        value, requirement, handoff_sha256=str(contract.get("handoff_sha256") or ""),
    )

def _validate_acceptance_results(
    value: Any,
    required_ids: tuple[str, ...],
    contract: Mapping[str, Any],
    *,
    beads_cwd: Path | None = None,
    task_id: str = "",
) -> list[dict[str, Any]]:
    """Validate criterion-linked provider evidence with fail-closed waivers."""
    if not required_ids:
        raise ValueError("return contract has no required acceptance IDs")
    if not isinstance(value, list) or len(value) != len(required_ids):
        raise ValueError("acceptance_results must contain exactly every required acceptance ID")
    expected = set(required_ids)
    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("acceptance result items must be objects")
        allowed_fields = {
            "acceptance_id", "status", "evidence", "source", "reason",
            "approved_by", "approved_at", "approval_ref",
        }
        for field, field_value in item.items():
            if not isinstance(field, str) or field not in allowed_fields:
                raise ValueError("acceptance result contains an unsupported field")
            _safe_acceptance_text(field_value, field)
        acceptance_id = _safe_acceptance_text(item.get("acceptance_id"), "acceptance_id", required=True)
        status = _safe_acceptance_text(item.get("status"), "status", required=True)
        if acceptance_id not in expected or acceptance_id in seen:
            raise ValueError("acceptance results contain an unknown or duplicate acceptance ID")
        seen.add(acceptance_id)
        if status == "passed":
            evidence_text = _safe_acceptance_text(item.get("evidence"), "evidence", required=True)
        elif status == "waived":
            for field in ("reason", "approved_by", "approved_at", "approval_ref", "evidence"):
                _safe_acceptance_text(item.get(field), field, required=True)
            if str(item.get("approved_by")) == str(contract.get("actor") or ""):
                raise ValueError("provider cannot self-approve an acceptance waiver")
            if not _durable_waiver_approval(
                str(item.get("approval_ref")), contract, beads_cwd=beads_cwd, task_id=task_id,
                workflow_root=str(contract.get("workflow_root") or ""),
                acceptance_id=acceptance_id,
                approver=str(item.get("approved_by") or ""),
            ):
                raise ValueError("acceptance waiver approval reference is not durable or approved")
            evidence_text = str(item.get("evidence"))
        else:
            raise ValueError(f"acceptance {acceptance_id} has non-passing status")
        source = _safe_acceptance_text(item.get("source") or "provider", "source", required=True)
        if len(source) > 120:
            raise ValueError("acceptance result source is invalid")
        entry = {
            "acceptance_id": acceptance_id,
            "status": status,
            "evidence": evidence_text,
            "source": source,
        }
        if status == "waived":
            entry.update({
                "reason": _safe_acceptance_text(item["reason"], "reason", required=True),
                "approved_by": _safe_acceptance_text(item["approved_by"], "approved_by", required=True),
                "approved_at": _safe_acceptance_text(item["approved_at"], "approved_at", required=True),
                "approval_ref": _safe_acceptance_text(item["approval_ref"], "approval_ref", required=True),
            })
        cleaned.append(entry)
    if seen != expected:
        raise ValueError("acceptance results are missing a required acceptance ID")
    return cleaned

def _claim_state_path(root: Path, task_id: str) -> Path:
    return root / ".agentflow/claims" / f"{hashlib.sha256(task_id.encode('utf-8')).hexdigest()[:24]}.json"

def _persist_claim_identity(cwd: Path, claim: beads_backend.ExactClaim) -> None:
    path = _claim_state_path(cwd, claim.task)
    identity = dict(claim.to_dict()["identity"])
    _assert_native_claim_unfenced(cwd, claim.root, claim.task)
    generation_path = _native_claim_generation_path(cwd, claim.root, claim.task)
    try:
        if generation_path.exists():
            _verify_native_claim_generation(cwd, claim.root, claim.task, identity)
        else:
            metadata = claim.issue.get("metadata") or {}
            previous = metadata.get("agentflow") or {}
            # Existing capabilities cannot be silently rebound on upgrade or
            # orphan adoption. Only initial issuance may create the seal.
            if path.exists() or previous.get("claim_token") or _herdr_session_record(cwd, claim.task):
                raise ValueError("native claim generation binding is missing for an existing claim")
            generation = beads_backend.claim_generation(cwd, claim.task)
            _private_atomic_json(generation_path, _claim_generation_binding(identity, generation))
    except (beads_backend.BeadsError, ValueError, OSError) as exc:
        _fence_native_claim(cwd, claim.root, claim.task, str(exc))
        raise
    identity["issued_by_agentflow"] = True
    _private_atomic_json(path, identity)

def _load_claim_identity(root: Path, task_id: str) -> dict[str, Any]:
    path = _claim_state_path(root, task_id)
    if not path.is_file():
        raise ValueError("exact claim identity is not persisted")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("persisted claim identity is invalid")
    return value

def _controller_fence(root: Path, workflow_root: str, lease_token: str):
    """Hold the controller's own lock across an external critical section.

    Standalone commands like ``herdr launch`` only have the lease as a
    string token, not a live ``RootController`` Python object -- but the
    lock is a filesystem primitive keyed by ``state_path``, so a throwaway
    ``RootController`` pointed at the same state file gets real mutual
    exclusion against any other process (including the controller's own
    internal dispatch loop) that acquires/heartbeats/releases/checkpoints
    that same root. See ``RootController.fence`` for the invariant this
    upholds (AFREL-027): lock order is always controller-then-Herdr.
    ``workflow_root`` must match the live controller's own namespacing
    (AFREL-036) or this fence would lock the wrong (or a default/shared)
    state file and never actually contend with the real owner.
    """
    state_path = _controller_state_dir(root, workflow_root) / "state.json"
    fencer = controller_backend.RootController(str(root), "_launch_fence", state_path=state_path)
    return fencer.fence(lease_token)

def _verify_launch_authority(
    workspace_root: Path,
    task_id: str,
    claim: str,
    lease: str,
    *,
    workflow_root: str = "",
    beads_cwd: Path | None = None,
    actor: str = "",
) -> dict[str, Any]:
    """Verify the current controller lease and exact Beads claim authorize this launch.

    ``workspace_root`` (a filesystem path) and ``workflow_root`` (the durable
    Beads root id) are distinct identities (AFREL-012): the controller lease
    is scoped to the filesystem workspace, while a Beads claim is scoped to
    the workflow root. Conflating them either rejects a legitimate
    workflow-root claim (workspace_root never equals a Beads id) or lets a
    fabricated local cache pass as if it were real. When ``workflow_root`` is
    supplied, Beads itself is re-read as the authority for claim ownership;
    the local claim cache is consulted only as a non-authoritative hint.

    AFREL-029: matching ``metadata.agentflow`` fields alone is not proof --
    that metadata can be stale or copied onto an unrelated task. Real graph
    ancestry (walking parent links to ``workflow_root``, exactly as
    ``claim_issue_exact`` does) and ``assignee == actor`` are independently
    verified against Beads via ``verify_task_ancestry_and_ownership``.
    """
    # AFREL-036: the controller state file is namespaced per workflow_root;
    # using an un-namespaced default here would check the wrong root's
    # lease (or a shared default) instead of the live controller's own.
    controller_state = _controller_state_dir(workspace_root, workflow_root) / "state.json"
    if not controller_state.is_file():
        raise ValueError("current controller lease is unavailable")
    state = json.loads(controller_state.read_text(encoding="utf-8"))
    lease_data = state.get("lease") if isinstance(state, dict) else None
    if (
        not isinstance(lease_data, dict)
        or lease_data.get("root") != str(workspace_root)
        or lease_data.get("token") != lease
    ):
        raise ValueError("provided lease is not the current root lease")

    try:
        cached_identity = _load_claim_identity(workspace_root, task_id)
    except ValueError:
        cached_identity = {}

    if workflow_root:
        # AFREL-037: a three-way actor check requires an explicit requested
        # actor -- falling back to the (non-authoritative) local claim
        # cache here would let the very identity this check exists to
        # verify quietly stand in for itself. Checked before any Beads
        # call so a missing actor fails closed immediately.
        if not actor:
            raise ValueError("requested actor is required to verify launch authority against a workflow root")
        _assert_native_claim_unfenced(workspace_root, workflow_root, task_id)
        cwd = beads_cwd or workspace_root
        issue = beads_backend.get_issue(cwd, task_id)
        # Real ancestry/status/assignee proof from Beads -- never inferred
        # from copied metadata alone.
        try:
            beads_backend.verify_task_ancestry_and_ownership(
                cwd, issue, task=task_id, root=workflow_root, actor=actor,
            )
        except beads_backend.BeadsError as exc:
            raise ValueError(f"launch authority ancestry/ownership check failed: {exc}") from exc
        metadata = issue.get("metadata")
        agentflow_meta = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
        agentflow_meta = agentflow_meta if isinstance(agentflow_meta, Mapping) else {}
        launch_meta = agentflow_meta.get("launch")
        launch_meta = launch_meta if isinstance(launch_meta, Mapping) else {}
        graph_execution_limits = launch_meta.get(
            "execution_limits", agentflow_meta.get("execution_limits"),
        )
        stored_root = str(agentflow_meta.get("root") or "")
        stored_task = str(agentflow_meta.get("task") or "")
        stored_actor = str(agentflow_meta.get("actor") or "")
        stored_claim_id = str(agentflow_meta.get("claim_id") or "")
        stored_claim_token = str(agentflow_meta.get("claim_token") or "")
        if stored_root != workflow_root or stored_task != task_id:
            raise ValueError(
                "Beads claim metadata does not match the requested workflow root/task"
            )
        # AFREL-037: stored actor == live assignee (already proven by
        # verify_task_ancestry_and_ownership above) == requested actor.
        # Ancestry/status/claim can all look right while the metadata's own
        # recorded actor is stale or forged for a different identity.
        if stored_actor != actor:
            raise ValueError(
                f"stored claim actor {stored_actor!r} does not match the requested actor {actor!r}"
            )
        # The accepted claim must be bound to this exact actor, not merely
        # present -- an actor-neutral claim_id could otherwise be replayed
        # for a different requested actor than the one it was minted for.
        if not stored_claim_token:
            raise ValueError("exact nonempty actor-bound claim token is required")
        # Claim tokens are opaque random capabilities.  The old predictable
        # root/task/actor construction is deliberately not accepted.
        if len(stored_claim_token) < 32 or not hmac.compare_digest(claim, stored_claim_token):
            raise ValueError("provided claim must be the exact actor-bound claim token")
        try:
            _verify_native_claim_generation(workspace_root, workflow_root, task_id, agentflow_meta, cwd=cwd)
            beads_backend.heartbeat_issue(cwd, task_id, actor=actor)
            _verify_native_claim_generation(workspace_root, workflow_root, task_id, agentflow_meta, cwd=cwd)
        except (beads_backend.BeadsError, ValueError, OSError) as exc:
            _fence_native_claim(workspace_root, workflow_root, task_id, str(exc))
            raise ValueError(f"native Beads task generation/renewal failed; claim authority is fenced: {exc}") from exc
        return {
            "root": workflow_root,
            "task": task_id,
            "claim_id": stored_claim_id or claim,
            "claim_token": stored_claim_token,
            "actor": str(issue.get("assignee") or actor or ""),
            # Return the current graph policy from the same exact Beads
            # snapshot that authenticated this task claim. Launch callers
            # compare it with their pinned typed handoff at protected fences.
            "_graph_execution_limits": graph_execution_limits,
        }

    # No durable workflow root: fall back to the local claim cache alone,
    # for gitless/filesystem-only workflows with no Beads root to re-read.
    if not cached_identity:
        raise ValueError("exact claim identity is not persisted")
    expected_claim = str(cached_identity.get("claim_id") or "")
    expected_token = str(cached_identity.get("claim_token") or cached_identity.get("token") or "")
    actor_value = str(cached_identity.get("actor") or "")
    if not expected_token:
        raise ValueError("exact nonempty actor-bound claim token is required")
    if len(expected_token) < 32 or not hmac.compare_digest(claim, expected_token):
        raise ValueError("provided claim is not the current exact Beads claim token")
    if (
        str(cached_identity.get("root") or "") != str(workspace_root)
        or str(cached_identity.get("task") or "") != task_id
    ):
        raise ValueError("persisted claim identity is outside the requested root/task")
    return {**cached_identity, "claim_token": expected_token}

def _json_candidates(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            candidates.append(value)
    return candidates

def _verify_return_contract_binding(
    contract: Mapping[str, Any],
    contract_path: Path,
    task_id: str,
    record: Mapping[str, Any],
    *,
    root: Path,
    authority_secret: str,
    require_issued: bool = True,
) -> Mapping[str, Any]:
    """Verify the immutable launch snapshot before any result disposition."""
    channel = record.get("return_channel")
    if not isinstance(channel, Mapping):
        raise ValueError("return contract snapshot is unavailable")
    if require_issued and channel.get("state") != "issued":
        raise ValueError("return capability is already consumed or unavailable")
    binding = channel.get("contract_binding")
    digest = str(channel.get("contract_sha256") or "")
    if not isinstance(binding, Mapping) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("durable return contract binding is unavailable")
    if _canonical_json_digest(contract) != digest or dict(binding) != dict(contract):
        raise ValueError("return contract integrity check failed")
    if not _verify_authority_mac(
        authority_secret, contract, domain="return-contract-v1"
    ):
        raise ValueError("return contract controller signature is invalid")
    if str(binding.get("contract_path") or "").strip() != str(contract_path.resolve()):
        raise ValueError("return contract path does not match the launch reservation")
    if str(binding.get("workspace_root") or "").strip() != str(root.resolve()):
        raise ValueError("workspace root does not match the launch reservation")
    if str(binding.get("task_id") or "") != task_id:
        raise ValueError("task identity does not match the launch reservation")
    if "execution_limits" in binding:
        if (
            record.get("execution_limits") != binding.get("execution_limits")
            or record.get("deadline_epoch") != binding.get("deadline_epoch")
            or int(record.get("attempt") or 0) != int(binding.get("attempt") or 0)
            or int(record.get("max_attempts") or 0) != int(binding.get("max_attempts") or 0)
        ):
            raise ValueError("durable execution limit snapshot does not match the signed launch contract")
    acceptance_ids = binding.get("acceptance_ids")
    approved_waivers = binding.get("approved_waivers")
    if not isinstance(acceptance_ids, list) or not all(isinstance(value, str) and value for value in acceptance_ids):
        raise ValueError("return contract acceptance binding is malformed")
    if not isinstance(approved_waivers, list) or not all(isinstance(value, str) and value for value in approved_waivers):
        raise ValueError("return contract waiver binding is malformed")
    if list(channel.get("acceptance_ids") or []) != acceptance_ids:
        raise ValueError("durable acceptance binding does not match the launch contract")
    if list(channel.get("approved_waivers") or []) != approved_waivers:
        raise ValueError("durable waiver binding does not match the launch contract")
    review_verdict_backend.parse_requirement(binding.get("review"))
    lease_id = str(binding.get("lease_id") or "")
    lease_digest = str(binding.get("lease_token_sha256") or "")
    if not lease_id or not hmac.compare_digest(
        hashlib.sha256(lease_id.encode("utf-8")).hexdigest(), lease_digest
    ):
        raise ValueError("lease binding is malformed")
    for field in (
        "controller_id", "continuity_id", "claim_token_sha256", "launch_id",
        "provider", "model", "effort", "handoff_path", "handoff_sha256", "manifest_sha256",
        "result_path", "submission_file",
    ):
        if not str(binding.get(field) or ""):
            raise ValueError(f"return contract binding is missing {field}")
    if binding.get("claim_id") and str(binding.get("claim_id")) != str(record.get("claim_id") or ""):
        raise ValueError("return contract claim identity changed")
    return binding

def _read_json_value(path: str) -> Any:
    source = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return json.loads(source)
