"""Pre-identity recovery, cancellation, and bound-execution expiry verification."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterable, Mapping
import uuid
from agentflow import beads as beads_backend
from agentflow import checkpoint as checkpoint_backend
from agentflow import controller as controller_backend
from agentflow import execution_limits as execution_limits_backend
from agentflow import reconciliation as reconciliation_backend

from agentflow.commands.common import (
    _canonical_json_digest,
    _now,
)
from agentflow.commands.authority import (
    _BOUND_EXECUTION_EXPIRY_REASON,
    _REJECTED_LAUNCH_REASON,
    _authority_mac,
    _credential_key_id,
    _execution_ledger_key,
    _execution_limit_ledger_path,
    _execution_limit_ledger_transaction,
    _has_authenticated_causal_herdr_result,
    _herdr_session_record,
    _herdr_transaction,
    _load_herdr_state,
    _read_any_execution_ledger_entry,
    _read_controller_credentials,
    _read_json_value,
    _require_definitively_absent_herdr_pane,
    _resume_key_path,
    _runtime_launch_dir,
    _verify_authority_mac,
    _verify_execution_ledger_entry,
    _verify_execution_snapshot_against_ledger,
    _verify_return_contract_binding,
)


def _verify_current_ready_continuation_target(
    root: Path,
    workflow_root: str,
    ready_task: str,
    controller: controller_backend.RootController,
) -> str:
    """Re-read root, descendant ownership and the exact ready queue at the final fence."""
    root_issue = beads_backend.get_issue(root, workflow_root)
    if (
        str(root_issue.get("id") or "") != workflow_root
        or str(root_issue.get("status") or "").lower() in reconciliation_backend.TERMINAL
    ):
        raise controller_backend.ControllerError("workflow root is missing, mismatched, or terminal")
    descendants = beads_backend.root_descendants(root, workflow_root)
    rows = [row for row in descendants if str(row.get("id") or "") == ready_task]
    if len(rows) != 1:
        raise controller_backend.ControllerError("continuation target is no longer an exact descendant")
    target = beads_backend.get_issue(root, ready_task)
    row = rows[0]
    for key in ("id", "status", "assignee", "parent"):
        if str(row.get(key) or "") != str(target.get(key) or ""):
            raise controller_backend.ControllerError("continuation target changed during final ancestry verification")
    if str(target.get("workflow_root") or workflow_root) != workflow_root:
        raise controller_backend.ControllerError("continuation target ancestry changed")
    try:
        beads_backend._validate_exact_issue(
            root, target, task=ready_task, root=workflow_root,
            actor=controller.controller, labels=set(),
        )
    except beads_backend.BeadsError as exc:
        raise controller_backend.ControllerError(
            "continuation target is no longer ready under the exact workflow root"
        ) from exc
    common = ["ready", "--parent", workflow_root, "--limit", "1", "--sort", "priority"]
    assigned = beads_backend._json_output(
        beads_backend.run(root, *common, "--assignee", controller.controller, "--json"),
        "bd ready --assignee",
    )
    def ready_rows(value: Any) -> list[Any]:
        if isinstance(value, Mapping):
            if isinstance(value.get("issues"), list):
                return value["issues"]
            return [value] if value.get("id") else []
        if isinstance(value, list):
            return value
        raise beads_backend.BeadsError("bd ready returned an unexpected JSON shape")
    ready = ready_rows(assigned)
    if not ready:
        shared = beads_backend._json_output(
            beads_backend.run(root, *common, "--unassigned", "--json"),
            "bd ready --unassigned",
        )
        ready = ready_rows(shared)
    if len(ready) != 1 or not isinstance(ready[0], Mapping) or str(ready[0].get("id") or "") != ready_task:
        raise controller_backend.ControllerError("continuation target is no longer the unique exact ready task")
    return ready_task

def _verify_no_ready_ack_candidate(
    root: Path, workflow_root: str,
    controller: controller_backend.RootController,
    lease: controller_backend.Lease,
) -> str:
    """Read-only proof that this same root has ready work and nothing live."""
    document = controller._load_checkpoint()
    causes = document.get("drain_causes")
    if not isinstance(causes, list) or not causes or any(
        not isinstance(cause, Mapping)
        or cause.get("kind") != "no_ready_work"
        or cause.get("provenance") != "scheduler_no_ready_work"
        for cause in causes
    ):
        raise controller_backend.ControllerError("checkpoint has no complete typed no-ready cause set")
    if controller.active_tasks():
        raise controller_backend.ControllerError("cannot acknowledge while controller workers remain active")
    state_snapshot = _read_json_value(str(controller.state_path))
    ledger = state_snapshot.get("session_control") if isinstance(state_snapshot, Mapping) else None
    if isinstance(ledger, Mapping) and ledger.get("blocked"):
        raise controller_backend.ControllerError("cannot acknowledge a repeated-approach blocked controller")
    current_root = beads_backend.get_issue(root, workflow_root)
    if (
        str(current_root.get("id") or "") != workflow_root
        or str(current_root.get("status") or "").lower() in reconciliation_backend.TERMINAL
    ):
        raise controller_backend.ControllerError("workflow root is missing, mismatched, or terminal")
    descendants = beads_backend.root_descendants(root, workflow_root)
    for descendant in descendants:
        task_id = str(descendant.get("id") or "")
        descendant_status = str(descendant.get("status") or "").lower()
        if descendant_status == "in_progress":
            raise controller_backend.ControllerError(
                "cannot acknowledge while a descendant remains claimed in progress"
            )
        record = _herdr_session_record(root, task_id) if task_id else None
        if record is None:
            continue
        if not isinstance(record, Mapping):
            raise controller_backend.ControllerError("Herdr session state is malformed")
        status = str(record.get("status") or "").lower()
        channel = record.get("return_channel")
        result = record.get("result")
        binding = record.get("binding")
        safely_completed = (
            status == "completed"
            and isinstance(channel, Mapping) and channel.get("state") == "consumed"
            and isinstance(result, Mapping) and result.get("outcome") == "completed"
            and isinstance(binding, Mapping)
            and str(binding.get("root") or "") == str(root.resolve())
            and str(binding.get("task_id") or "") == task_id
            and str(result.get("workflow_root") or "") == workflow_root
            and str(result.get("workspace_root") or "") == str(root.resolve())
            and str(result.get("task_id") or "") == task_id
            and str(result.get("session_id") or "") == str(binding.get("session_id") or "")
            and str(result.get("launch_id") or "") == str(binding.get("launch_id") or "")
        )
        if not safely_completed:
            raise controller_backend.ControllerError(
                "cannot acknowledge while a descendant has an unconsumed, failed, "
                "ambiguous, or unknown Herdr lifecycle"
            )
    eligible = {
        str(item.get("id") or "")
        for item in descendants
        if str(item.get("status") or "").lower() not in reconciliation_backend.TERMINAL
    }
    if not eligible:
        raise controller_backend.ControllerError(
            "no eligible nonterminal descendant remains under this workflow root"
        )
    common = ["ready", "--parent", workflow_root, "--limit", "1", "--sort", "priority"]

    def ready_rows(value: Any, operation: str) -> list[Any]:
        if isinstance(value, Mapping):
            if isinstance(value.get("issues"), list):
                return value["issues"]
            return [value] if value.get("id") else []
        if isinstance(value, list):
            return value
        raise beads_backend.BeadsError(f"{operation} returned an unexpected JSON shape")

    assigned = beads_backend._json_output(
        beads_backend.run(root, *common, "--assignee", lease.controller, "--json"),
        "bd ready --assignee",
    )
    rows = ready_rows(assigned, "bd ready --assignee")
    if not rows:
        shared = beads_backend._json_output(
            beads_backend.run(root, *common, "--unassigned", "--json"),
            "bd ready --unassigned",
        )
        rows = ready_rows(shared, "bd ready --unassigned")
    if len(rows) != 1 or not isinstance(rows[0], Mapping):
        raise controller_backend.ControllerError("no single ready descendant can be verified for this workflow root")
    task_id = str(rows[0].get("id") or "")
    if not task_id or task_id not in eligible:
        raise controller_backend.ControllerError(
            "the ready candidate is not a current descendant of this workflow root"
        )
    return task_id

def _has_matching_drain_resolution_audit(
    controller: controller_backend.RootController,
    lease: controller_backend.Lease,
    *,
    workflow_root: str,
    cancelled_task: str,
    ready_task: str,
    causes: list[dict[str, str]] | None,
    resolution_authorization: Mapping[str, Any],
    authority_secret: str,
) -> bool:
    """Verify the protected archive for a cause set cleared by continuation.

    The controller writes this archive under its lease fence before replacing
    the checkpoint. A staged checkpoint can therefore have no active causes
    while the signed expiry receipt still names the resolved set. Match every
    part of that receipt to the exact durable archive entry before accepting
    the retry.
    """
    try:
        state = _read_json_value(str(controller.state_path))
        audit = state.get("drain_audit") if isinstance(state, Mapping) else None
        if (
            not isinstance(audit, list)
            or len(audit) > controller_backend.MAX_DRAIN_AUDIT_ENTRIES
        ):
            return False
        cause_ids = (
            [cause["cause_id"] for cause in causes]
            if causes is not None else list(resolution_authorization.get("cause_ids") or [])
        )
        causes_sha256 = (
            controller_backend._drain_causes_digest(causes)
            if causes is not None else str(resolution_authorization.get("causes_sha256") or "")
        )
        expected_context = {
            "workflow_root": workflow_root,
            "cancelled_task": cancelled_task,
            "ready_task": ready_task,
        }
        fields = {
            "schema", "cause_ids", "causes_sha256", "resolution", "context",
            "intent_id", "audit_id", "resolved_epoch", "resolved_at",
            "resolution_authorization", "authority_hmac",
        }
        known_ids: set[str] = set()
        match = False
        for item in audit:
            legacy_fields = fields - {"intent_id", "resolution_authorization", "authority_hmac"}
            if not isinstance(item, Mapping) or frozenset(item) not in {frozenset(fields), frozenset(legacy_fields)}:
                return False
            identity = {key: item[key] for key in (
                "schema", "cause_ids", "causes_sha256", "resolution", "context",
            )}
            if (
                item.get("schema") != controller_backend.DRAIN_AUDIT_SCHEMA
                or not isinstance(item.get("cause_ids"), list)
                or not item["cause_ids"]
                or any(not isinstance(value, str) or not value for value in item["cause_ids"])
                or len(set(item["cause_ids"])) != len(item["cause_ids"])
                or not isinstance(item.get("causes_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["causes_sha256"])
                or not isinstance(item.get("resolution"), str)
                or not item["resolution"]
                or not isinstance(item.get("context"), Mapping)
                or any(not isinstance(key, str) or not isinstance(value, str)
                       for key, value in item["context"].items())
                or isinstance(item.get("resolved_epoch"), bool)
                or not isinstance(item.get("resolved_epoch"), int)
                or item["resolved_epoch"] < 0
                or isinstance(item.get("resolved_at"), bool)
                or not isinstance(item.get("resolved_at"), (int, float))
                or not math.isfinite(float(item["resolved_at"]))
                or item["resolved_at"] < 0
            ):
                return False
            if "intent_id" in item:
                identity["intent_id"] = item["intent_id"]
            audit_id = hashlib.sha256(
                json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if item.get("audit_id") != audit_id or audit_id in known_ids:
                return False
            known_ids.add(audit_id)
            if (
                "intent_id" in item
                and item.get("resolution_authorization") == dict(resolution_authorization)
                and item.get("intent_id") == resolution_authorization.get("intent_id")
                and hmac.compare_digest(
                    str(item.get("authority_hmac") or ""),
                    _authority_mac(
                        authority_secret,
                        {key: value for key, value in item.items() if key != "authority_hmac"},
                        domain="controller-drain-audit-v2",
                    ),
                )
                and
                item["resolved_epoch"] == lease.epoch
                and item["cause_ids"] == cause_ids
                and item["causes_sha256"] == causes_sha256
                and item["resolution"] == "authenticated_continuation"
                and dict(item["context"]) == expected_context
            ):
                match = True
        return match
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return False

def _new_drain_resolution_authorization(
    *,
    controller: controller_backend.RootController,
    lease: controller_backend.Lease,
    workflow_root: str,
    cancelled_task: str,
    ready_task: str,
    record: Mapping[str, Any],
    contract: Mapping[str, Any],
    causes: list[dict[str, str]],
    authority_secret: str,
) -> dict[str, Any]:
    disposition = (
        record.get("execution_disposition")
        if record.get("status") == "expired_execution"
        else record.get("recovery_disposition")
    )
    if not isinstance(disposition, Mapping):
        raise controller_backend.ControllerError("retired launch has no signed negative receipt")
    retired_raw = controller.checkpoint_path.read_bytes()
    retired_checkpoint = controller._load_checkpoint()
    payload: dict[str, Any] = {
        "schema": controller_backend.DRAIN_RESOLUTION_AUTH_SCHEMA,
        "root": controller.root,
        "controller": controller.controller,
        "workflow_root": workflow_root,
        "continuity_id": lease.continuity_id,
        "lease_epoch": lease.epoch,
        "lease_token": lease.token,
        "cause_ids": [cause["cause_id"] for cause in causes],
        "causes_sha256": controller_backend._drain_causes_digest(causes),
        "cancelled_task": cancelled_task,
        "launch_id": str(record.get("launch_id") or ""),
        "receipt_sha256": _canonical_json_digest(disposition),
        "contract_sha256": _canonical_json_digest(contract),
        "ready_task": ready_task,
        "intent_id": uuid.uuid4().hex,
        "retired_checkpoint_sha256": hashlib.sha256(retired_raw).hexdigest(),
        "retired_checkpoint_epoch": retired_checkpoint.get("epoch"),
        "retired_checkpoint_token": retired_checkpoint.get("lease_token"),
        "retired_checkpoint_last_check": retired_checkpoint.get("last_check"),
    }
    payload["authority_hmac"] = _authority_mac(
        authority_secret, payload, domain="drain-resolution-authorization-v1",
    )
    return payload

def _verify_drain_resolution_authorization(
    authorization: Mapping[str, Any],
    *,
    controller: controller_backend.RootController,
    lease: controller_backend.Lease,
    workflow_root: str,
    cancelled_task: str,
    ready_task: str,
    record: Mapping[str, Any],
    contract: Mapping[str, Any],
    causes: list[dict[str, str]],
    authority_secret: str,
    staged_selection: bool,
) -> bool:
    try:
        payload = dict(authorization)
        supplied = str(payload.pop("authority_hmac", ""))
        state = _read_json_value(str(controller.state_path))
        pending = state.get("continuation_reattach") if isinstance(state, Mapping) else None
        disposition = (
            record.get("execution_disposition")
            if record.get("status") == "expired_execution"
            else record.get("recovery_disposition")
        )
        if not isinstance(disposition, Mapping):
            return False
        if isinstance(pending, Mapping):
            retired_fields = {
                "retired_checkpoint_sha256": pending.get("retired_checkpoint_sha256"),
                "retired_checkpoint_epoch": pending.get("retired_checkpoint_epoch"),
                "retired_checkpoint_token": pending.get("retired_checkpoint_token"),
                "retired_checkpoint_last_check": pending.get("retired_checkpoint_last_check"),
            }
        else:
            retired_raw = controller.checkpoint_path.read_bytes()
            retired_checkpoint = controller._load_checkpoint()
            retired_fields = {
                "retired_checkpoint_sha256": hashlib.sha256(retired_raw).hexdigest(),
                "retired_checkpoint_epoch": retired_checkpoint.get("epoch"),
                "retired_checkpoint_token": retired_checkpoint.get("lease_token"),
                "retired_checkpoint_last_check": retired_checkpoint.get("last_check"),
            }
        expected = {
            "schema": controller_backend.DRAIN_RESOLUTION_AUTH_SCHEMA,
            "root": controller.root,
            "controller": controller.controller,
            "workflow_root": workflow_root,
            "continuity_id": lease.continuity_id,
            "cancelled_task": cancelled_task,
            "launch_id": str(record.get("launch_id") or ""),
            "receipt_sha256": _canonical_json_digest(disposition),
            "contract_sha256": _canonical_json_digest(contract),
            "ready_task": ready_task,
            **retired_fields,
        }
        rotated = bool(
            staged_selection and isinstance(pending, Mapping)
            and pending.get("drain_resolution_authorization") == dict(authorization)
            and pending.get("previous_epoch") == payload.get("lease_epoch")
            and pending.get("epoch") == lease.epoch
            and pending.get("continuity_id") == lease.continuity_id
            and pending.get("token") == lease.token
        )
        epoch_ok = (
            payload.get("lease_epoch") == lease.epoch
            and payload.get("lease_token") == lease.token
        ) or (
            isinstance(pending, Mapping)
            and pending.get("drain_resolution_authorization") == dict(authorization)
            and pending.get("previous_epoch") == payload.get("lease_epoch")
            and pending.get("epoch") == lease.epoch
            and pending.get("continuity_id") == lease.continuity_id
            and pending.get("token") == lease.token
        )
        return bool(
            set(payload) == {
                "schema", "root", "controller", "workflow_root", "continuity_id",
                "lease_epoch", "lease_token", "cause_ids", "causes_sha256",
                "cancelled_task", "launch_id", "receipt_sha256", "contract_sha256",
                "ready_task", "intent_id", "retired_checkpoint_sha256",
                "retired_checkpoint_epoch", "retired_checkpoint_token",
                "retired_checkpoint_last_check",
            }
            and all(payload.get(key) == value for key, value in expected.items())
            and isinstance(payload.get("lease_epoch"), int)
            and not isinstance(payload.get("lease_epoch"), bool)
            and isinstance(payload.get("lease_token"), str)
            and re.fullmatch(r"[0-9a-f]{32}", str(payload.get("intent_id") or ""))
            and re.fullmatch(r"[0-9a-f]{64}", str(payload.get("receipt_sha256") or ""))
            and re.fullmatch(r"[0-9a-f]{64}", str(payload.get("contract_sha256") or ""))
            and (
                staged_selection
                or (
                    payload.get("cause_ids") == [cause["cause_id"] for cause in causes]
                    and payload.get("causes_sha256") == controller_backend._drain_causes_digest(causes)
                    and not any(cause["kind"] == "unknown" for cause in causes)
                )
            )
            and epoch_ok
            and hmac.compare_digest(
                supplied,
                _authority_mac(authority_secret, payload, domain="drain-resolution-authorization-v1"),
            )
        )
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return False

def _verify_cancelled_preidentity_continuation(
    root: Path,
    workflow_root: str,
    cancelled_task: str,
    ready_task: str,
    controller: controller_backend.RootController,
    lease: controller_backend.Lease,
    *,
    authority_secret: str,
    allow_staged_selection: bool = False,
    expected_retirement_kind: str = "cancelled_preidentity",
    resolution_authorization: Mapping[str, Any] | None = None,
    pending_continuation: Mapping[str, Any] | None = None,
    resolution_authorization_out: dict[str, Any] | None = None,
) -> str:
    """Prove a signed retired launch and one distinct, currently ready child."""
    if not cancelled_task or not ready_task or ready_task == cancelled_task:
        raise controller_backend.ControllerError(
            "cancelled-preidentity continuation requires a distinct ready task"
        )
    current_lease = controller._current_lease()
    if not controller._lease_matches(current_lease, lease):
        raise controller_backend.ControllerError("continuation lease is no longer current")
    document = controller._load_checkpoint()
    record = _herdr_session_record(root, cancelled_task)
    bound_expired = bool(
        isinstance(record, Mapping) and record.get("status") == "expired_execution"
    )
    rejected_launch = bool(isinstance(record, Mapping) and record.get("status") == "rejected_launch")
    actual_retirement_kind = (
        "rejected_launch" if rejected_launch else "expired_execution" if bound_expired else "cancelled_preidentity"
    )
    if expected_retirement_kind not in {"cancelled_preidentity", "expired_execution", "rejected_launch"}:
        raise controller_backend.ControllerError("continuation retirement kind is invalid")
    if actual_retirement_kind != expected_retirement_kind:
        raise controller_backend.ControllerError("continuation flag does not match the retired task kind")
    disposition = (
        record.get("execution_disposition") if bound_expired
        else record.get("recovery_disposition") if isinstance(record, Mapping) else None
    )
    retirement_reason = (
        _BOUND_EXECUTION_EXPIRY_REASON if bound_expired
        else
        str(disposition.get("reason") or "") if isinstance(disposition, Mapping) else ""
    )
    if retirement_reason not in {
        "expired launch deadline; Herdr definitively reports pane absent before provider identity",
        "superseded_legacy_scope",
        "owner_abandoned_epoch",
        _BOUND_EXECUTION_EXPIRY_REASON,
        _REJECTED_LAUNCH_REASON,
    }:
        raise controller_backend.ControllerError("cancelled task has no recognized retirement disposition")
    marker_reason = "expired" if retirement_reason.startswith("expired ") else retirement_reason
    retired_check = (
        f"expired bound execution launch {record.get('launch_id')} for {cancelled_task}"
        if bound_expired else
        f"cancelled {marker_reason} preidentity launch "
        f"{record.get('launch_id') if isinstance(record, Mapping) else ''} for {cancelled_task}"
    )
    selected_check = (
        f"authenticated cancelled-preidentity continuation for {workflow_root}; "
        f"ready descendant {ready_task} after {cancelled_task}"
    )
    staged_selection = bool(
        allow_staged_selection
        and checkpoint_backend.resume_state(document) == "advancing"
        and checkpoint_backend.admission_phase(document) == "open"
        and document.get("terminal") is False
        and document.get("pending_continuation_task") == ready_task
        and document.get("last_check") == selected_check
        and document.get("epoch") == lease.epoch
        and document.get("lease_token") == lease.token
    )
    pending_authorization = (
        pending_continuation.get("drain_resolution_authorization")
        if isinstance(pending_continuation, Mapping) else None
    )
    pending_old_checkpoint = bool(
        isinstance(pending_continuation, Mapping)
        and isinstance(pending_authorization, Mapping)
        and pending_continuation.get("epoch") == lease.epoch
        and pending_continuation.get("token") == lease.token
        and pending_continuation.get("previous_epoch") == document.get("epoch")
        and pending_continuation.get("previous_token") == document.get("lease_token")
        and pending_continuation.get("retired_checkpoint_epoch") == document.get("epoch")
        and pending_continuation.get("retired_checkpoint_token") == document.get("lease_token")
        and pending_continuation.get("retired_checkpoint_last_check") == document.get("last_check")
        and pending_continuation.get("retired_checkpoint_sha256")
        == hashlib.sha256(controller.checkpoint_path.read_bytes()).hexdigest()
        and pending_authorization.get("retired_checkpoint_sha256")
        == pending_continuation.get("retired_checkpoint_sha256")
        and pending_authorization.get("retired_checkpoint_epoch") == document.get("epoch")
        and pending_authorization.get("retired_checkpoint_token") == document.get("lease_token")
        and pending_authorization.get("retired_checkpoint_last_check") == document.get("last_check")
    )
    if (
        not staged_selection and (
        checkpoint_backend.admission_phase(document) != "terminal"
        or checkpoint_backend.resume_state(document) != "blocked"
        or document.get("terminal") is not True
        or (not pending_old_checkpoint and document.get("epoch") != lease.epoch)
        or (not pending_old_checkpoint and document.get("lease_token") != lease.token)
        or (not rejected_launch and document.get("last_check") != retired_check)
        or str(document.get("root") or "") != str(root)
        or str(document.get("controller") or "") != controller.controller
        or str(document.get("task") or "") != controller.root
        or document.get("active_tasks")
        or document.get("actor") or document.get("claim_id") or document.get("session_id")
        )
    ) or (
        staged_selection and (
            str(document.get("root") or "") != str(root)
            or str(document.get("controller") or "") != controller.controller
            or str(document.get("task") or "") != controller.root
            or document.get("active_tasks")
            or document.get("actor") or document.get("claim_id") or document.get("session_id")
        )
    ):
        raise controller_backend.ControllerError(
            "checkpoint is not the exact safely retired preidentity halt"
        )
    if controller.session_ledger().get("blocked"):
        raise controller_backend.ControllerError("cannot continue a blocked controller budget")
    prior_causes: list[dict[str, str]] = []
    if bound_expired:
        if not _authenticated_expired_bound_execution(
            root, workflow_root, cancelled_task, authority_secret=authority_secret,
        ):
            raise controller_backend.ControllerError("expired task has no authenticated bound execution retirement")
        execution_disposition = record.get("execution_disposition")
        prior_controller_state = (
            execution_disposition.get("prior_controller_state")
            if isinstance(execution_disposition, Mapping) else None
        )
        if not isinstance(prior_controller_state, Mapping):
            raise controller_backend.ControllerError(
                "expired task has no authenticated prior controller state"
            )
        prior_phase = str(prior_controller_state.get("admission_phase") or "")
        prior_causes_raw = prior_controller_state.get("drain_causes")
        try:
            prior_causes = checkpoint_backend._check_drain_causes(prior_causes_raw)
        except checkpoint_backend.CheckpointError as exc:
            raise controller_backend.ControllerError(
                "expired task has malformed authenticated prior drain causes"
            ) from exc
        try:
            current_causes = checkpoint_backend._check_drain_causes(
                document.get("drain_causes")
            )
        except checkpoint_backend.CheckpointError as exc:
            raise controller_backend.ControllerError(
                "current checkpoint has malformed drain causes"
            ) from exc
        cleared_by_authenticated_ack = bool(
            staged_selection and prior_causes and not current_causes
            and isinstance(resolution_authorization, Mapping)
            and _has_matching_drain_resolution_audit(
                controller, lease, workflow_root=workflow_root,
                cancelled_task=cancelled_task, ready_task=ready_task,
                causes=prior_causes,
                resolution_authorization=resolution_authorization,
                authority_secret=authority_secret,
            )
        )
        if current_causes != prior_causes and not cleared_by_authenticated_ack:
            raise controller_backend.ControllerError(
                "current checkpoint drain causes differ from the signed expiry receipt"
            )
        if prior_phase == "draining":
            if not prior_causes:
                raise controller_backend.ControllerError(
                    "expired task cannot continue from a draining checkpoint without typed causes"
                )
        elif prior_phase != "open":
            raise controller_backend.ControllerError(
                "expired task has an unknown prior controller cause"
            )
        if any(cause["kind"] == "unknown" for cause in prior_causes):
            raise controller_backend.ControllerError(
                "expired task cannot continue while an unknown prior drain cause remains"
            )
    elif rejected_launch:
        if not _authenticated_rejected_launch(
            root, workflow_root, cancelled_task, authority_secret=authority_secret,
        ):
            raise controller_backend.ControllerError("launch rejection lacks its signed before-spawn proof")
        prior_causes = checkpoint_backend._check_drain_causes(document.get("drain_causes"))
        if not staged_selection and not any(
            cause["kind"] == "managed_task_failure"
            and cause["provenance"] == "signed_negative_retirement"
            and cause["task_id"] == cancelled_task
            and cause["launch_id"] == record["launch_id"]
            for cause in prior_causes
        ):
            raise controller_backend.ControllerError("checkpoint does not retain the exact rejected launch cause")
        if any(cause["kind"] == "unknown" for cause in prior_causes):
            raise controller_backend.ControllerError("rejected-launch continuation has an unknown drain cause")
    elif not _authenticated_cancelled_preidentity(
        root, workflow_root, cancelled_task, authority_secret=authority_secret,
    ):
        raise controller_backend.ControllerError("cancelled task has no authenticated retirement record")
    else:
        try:
            prior_causes = checkpoint_backend._check_drain_causes(document.get("drain_causes"))
        except checkpoint_backend.CheckpointError as exc:
            raise controller_backend.ControllerError("current checkpoint has malformed drain causes") from exc
        if any(cause["kind"] == "unknown" for cause in prior_causes):
            raise controller_backend.ControllerError("preidentity continuation has an unknown drain cause")
    assert isinstance(record, Mapping)
    legacy_scope = not bound_expired and retirement_reason in {"superseded_legacy_scope", "owner_abandoned_epoch"}
    channel = record.get("return_channel")
    contract = channel.get("contract_binding") if isinstance(channel, Mapping) else None
    if (
        not isinstance(contract, Mapping)
        or contract.get("continuity_id") != lease.continuity_id
        or contract.get("controller_id") != lease.controller
        or int(contract.get("lease_epoch", 0)) > lease.epoch
    ):
        raise controller_backend.ControllerError("cancelled launch belongs to another controller incarnation")
    cancelled_issue = beads_backend.get_issue(root, cancelled_task)
    metadata = cancelled_issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    agentflow = agentflow if isinstance(agentflow, Mapping) else {}
    claim_token = str(agentflow.get("claim_token") or "")
    if (
        str(cancelled_issue.get("status") or "").lower() != ("in_progress" if bound_expired or rejected_launch else "blocked")
        or str(cancelled_issue.get("assignee") or "") != lease.controller
        or str(agentflow.get("root") or "") != workflow_root
        or str(agentflow.get("task") or "") != cancelled_task
        or str(agentflow.get("actor") or "") != lease.controller
        or str(agentflow.get("claim_id") or "") != str(contract.get("claim_id") or "")
        or not hmac.compare_digest(
            hashlib.sha256(claim_token.encode("utf-8")).hexdigest(),
            str(contract.get("claim_token_sha256") or ""),
        )
    ):
        raise controller_backend.ControllerError("cancelled task no longer has its exact signed Beads claim")
    if bound_expired or rejected_launch:
        beads_backend.verify_task_ancestry_and_ownership(
            root, cancelled_issue, task=cancelled_task, root=workflow_root, actor=lease.controller,
        )
    elif str(cancelled_issue.get("parent") or "") != workflow_root:
        raise controller_backend.ControllerError("blocked preidentity task is no longer under the exact workflow root")

    root_issue = beads_backend.get_issue(root, workflow_root)
    if (
        str(root_issue.get("id") or "") != workflow_root
        or str(root_issue.get("status") or "").lower() in reconciliation_backend.TERMINAL
    ):
        raise controller_backend.ControllerError("workflow root is missing, mismatched, or terminal")
    descendants = beads_backend.root_descendants(root, workflow_root)
    by_id = {str(row.get("id") or ""): row for row in descendants}
    if cancelled_task not in by_id or ready_task not in by_id:
        raise controller_backend.ControllerError("cancelled and ready tasks must be descendants of this root")
    resolved_failure_tasks: set[str] = set()
    if prior_causes:
        for cause in prior_causes:
            kind = cause["kind"]
            if kind == "no_ready_work":
                if cause["provenance"] != "scheduler_no_ready_work":
                    raise controller_backend.ControllerError("prior no-ready cause provenance is unsupported")
                continue
            if kind != "managed_task_failure":
                raise controller_backend.ControllerError(
                    "expired task cannot continue while an unknown prior drain cause remains"
                )
            causal_task = cause["task_id"]
            causal_launch = cause["launch_id"]
            causal_row = by_id.get(causal_task)
            causal_status = str(causal_row.get("status") or "").lower() if causal_row else ""
            blocked_signed_retirement = (
                causal_status in {"blocked", "in_progress"}
                and cause["provenance"] == "signed_negative_retirement"
            )
            if (
                not causal_row
                or (
                    causal_status not in reconciliation_backend.TERMINAL
                    and not blocked_signed_retirement
                )
            ):
                raise controller_backend.ControllerError(
                    f"causal failure task remains unresolved: {causal_task}"
                )
            causal_issue = beads_backend.get_issue(root, causal_task)
            causal_metadata = causal_issue.get("metadata")
            causal_agentflow = (
                causal_metadata.get("agentflow")
                if isinstance(causal_metadata, Mapping) else None
            )
            causal_agentflow = causal_agentflow if isinstance(causal_agentflow, Mapping) else {}
            if (
                str(causal_issue.get("id") or "") != causal_task
                or str(causal_issue.get("status") or "").lower()
                != str(causal_row.get("status") or "").lower()
                or str(causal_issue.get("assignee") or "") != lease.controller
                or str(causal_agentflow.get("root") or "") != workflow_root
                or str(causal_agentflow.get("task") or "") != causal_task
                or str(causal_agentflow.get("actor") or "") != lease.controller
                or not str(causal_agentflow.get("claim_id") or "")
            ):
                raise controller_backend.ControllerError(
                    f"causal failure task lost its exact owned-root claim: {causal_task}"
                )
            causal_record = _herdr_session_record(root, causal_task)
            if not isinstance(causal_record, Mapping):
                raise controller_backend.ControllerError(
                    f"causal failure task has no authenticated launch record: {causal_task}"
                )
            causal_binding = causal_record.get("binding")
            causal_result = causal_record.get("result")
            causal_channel = causal_record.get("return_channel")
            causal_contract = (
                causal_channel.get("contract_binding")
                if isinstance(causal_channel, Mapping) else None
            )
            causal_claim_token = str(causal_agentflow.get("claim_token") or "")
            exact_record = (
                causal_record.get("task_id") == causal_task
                and causal_record.get("root") == str(root)
                and causal_record.get("workflow_root") == workflow_root
                and causal_record.get("launch_id") == causal_launch
                and causal_record.get("claim_id") == causal_agentflow.get("claim_id")
            )
            exact_bound_launch = (
                exact_record
                and isinstance(causal_binding, Mapping)
                and causal_binding.get("launch_id") == causal_launch
                and isinstance(causal_contract, Mapping)
                and causal_contract.get("launch_id") == causal_launch
                and causal_contract.get("claim_id") == causal_agentflow.get("claim_id")
                and bool(causal_claim_token)
                and hmac.compare_digest(
                    hashlib.sha256(causal_claim_token.encode("utf-8")).hexdigest(),
                    str(causal_contract.get("claim_token_sha256") or ""),
                )
            )
            authenticated_outcome = bool(
                exact_bound_launch and cause["provenance"] == "authenticated_task_outcome"
                and _has_authenticated_causal_herdr_result(
                    causal_record, root=root, workflow_root=workflow_root,
                    authority_secret=authority_secret,
                )
                and isinstance(causal_result, Mapping)
                and str(causal_result.get("outcome") or "") not in {"", "completed"}
            )
            authenticated_retirement = bool(
                cause["provenance"] == "signed_negative_retirement"
                and (
                    exact_record and causal_record.get("status") == "cancelled_preidentity"
                    and _authenticated_causal_preidentity_retirement(
                        root, workflow_root, causal_task, causal_launch,
                        causal_issue, lease, authority_secret=authority_secret,
                    )
                    or exact_bound_launch and causal_record.get("status") == "expired_execution"
                    and _authenticated_expired_bound_execution(
                        root, workflow_root, causal_task, authority_secret=authority_secret,
                    )
                    or exact_record and causal_record.get("status") == "rejected_launch"
                    and _authenticated_rejected_launch(
                        root, workflow_root, causal_task, authority_secret=authority_secret,
                    )
                )
            )
            if not (authenticated_outcome or authenticated_retirement):
                raise controller_backend.ControllerError(
                    f"causal failure task lacks its exact authenticated outcome: {causal_task}"
                )
            resolved_failure_tasks.add(causal_task)
    expected_cancelled_status = "in_progress" if bound_expired or rejected_launch else "blocked"
    if str(by_id[cancelled_task].get("status") or "").lower() != expected_cancelled_status:
        raise controller_backend.ControllerError("cancelled Beads claim no longer matches the halted task")
    if not bound_expired and str(by_id[cancelled_task].get("assignee") or "") != lease.controller:
        raise controller_backend.ControllerError("blocked preidentity task owner changed before continuation")
    for row in descendants:
        task_id = str(row.get("id") or "")
        status = str(row.get("status") or "").lower()
        retired_bound = task_id != cancelled_task and _authenticated_expired_bound_execution(
            root, workflow_root, task_id, authority_secret=authority_secret,
        )
        retired_bound = retired_bound or (
            task_id != cancelled_task and _authenticated_rejected_launch(
                root, workflow_root, task_id, authority_secret=authority_secret,
            )
        )
        if task_id != cancelled_task and status == "in_progress" and not retired_bound:
            raise controller_backend.ControllerError("another workflow task is still claimed in progress")
        if task_id in resolved_failure_tasks:
            continue
        other = _herdr_session_record(root, task_id) if task_id else None
        if not isinstance(other, Mapping):
            continue
        if task_id == cancelled_task:
            continue
        if str(other.get("status") or "").lower() in {"expired_execution", "rejected_launch"} and retired_bound:
            if str(row.get("status") or "").lower() != "in_progress":
                raise controller_backend.ControllerError("expired bound task claim changed before continuation")
            continue
        if str(other.get("status") or "").lower() in {"launching", "identity_pending", "launched", "running"}:
            raise controller_backend.ControllerError("another descendant has an active Herdr lifecycle")
        if str(other.get("status") or "").lower() not in {"completed"}:
            if str(other.get("status") or "").lower() == "cancelled_preidentity":
                _verify_retired_preidentity_descendant(
                    root, workflow_root, task_id, row, controller, lease,
                    authority_secret=authority_secret,
                )
                continue
            raise controller_backend.ControllerError("another descendant has an unresolved Herdr lifecycle")
        other_channel = other.get("return_channel")
        other_result = other.get("result")
        other_binding = other.get("binding")
        if not (
            isinstance(other_channel, Mapping) and other_channel.get("state") == "consumed"
            and isinstance(other_result, Mapping) and other_result.get("outcome") == "completed"
            and isinstance(other_binding, Mapping)
            and str(other_binding.get("root") or "") == str(root)
            and str(other_binding.get("task_id") or "") == task_id
        ):
            raise controller_backend.ControllerError("another descendant has an unauthenticated result")

    if str(by_id[ready_task].get("status") or "").lower() in reconciliation_backend.TERMINAL:
        raise controller_backend.ControllerError("continuation task is terminal")
    common = ["ready", "--parent", workflow_root, "--limit", "1", "--sort", "priority"]
    assigned = beads_backend._json_output(
        beads_backend.run(root, *common, "--assignee", lease.controller, "--json"),
        "bd ready --assignee",
    )
    def rows_for(value: Any) -> list[Any]:
        if isinstance(value, Mapping):
            return value.get("issues", []) if isinstance(value.get("issues"), list) else ([value] if value.get("id") else [])
        if isinstance(value, list):
            return value
        raise beads_backend.BeadsError("bd ready returned an unexpected JSON shape")
    rows = rows_for(assigned)
    if not rows:
        shared = beads_backend._json_output(
            beads_backend.run(root, *common, "--unassigned", "--json"),
            "bd ready --unassigned",
        )
        rows = rows_for(shared)
    if len(rows) != 1 or not isinstance(rows[0], Mapping) or str(rows[0].get("id") or "") != ready_task:
        raise controller_backend.ControllerError("requested continuation is not the exact current ready task")
    try:
        active_causes = checkpoint_backend._check_drain_causes(document.get("drain_causes"))
    except checkpoint_backend.CheckpointError as exc:
        raise controller_backend.ControllerError("current checkpoint has malformed drain causes") from exc
    authorization_causes = prior_causes if bound_expired else active_causes
    if resolution_authorization is None:
        if staged_selection:
            raise controller_backend.ControllerError("staged continuation has no signed drain-resolution authorization")
        resolution_authorization = _new_drain_resolution_authorization(
            controller=controller, lease=lease, workflow_root=workflow_root,
            cancelled_task=cancelled_task, ready_task=ready_task,
            record=record, contract=contract, causes=authorization_causes,
            authority_secret=authority_secret,
        )
    if staged_selection and resolution_authorization.get("cause_ids"):
        if not _has_matching_drain_resolution_audit(
            controller, lease, workflow_root=workflow_root,
            cancelled_task=cancelled_task, ready_task=ready_task,
            causes=None, resolution_authorization=resolution_authorization,
            authority_secret=authority_secret,
        ):
            raise controller_backend.ControllerError("staged continuation has no authenticated drain-resolution archive")
    if not _verify_drain_resolution_authorization(
        resolution_authorization, controller=controller, lease=lease,
        workflow_root=workflow_root, cancelled_task=cancelled_task,
        ready_task=ready_task, record=record, contract=contract,
        causes=authorization_causes, authority_secret=authority_secret,
        staged_selection=staged_selection,
    ):
        raise controller_backend.ControllerError("continuation has no authenticated exact cause snapshot")
    if resolution_authorization_out is not None:
        resolution_authorization_out["authorization"] = dict(resolution_authorization)
    return ready_task

def _verify_retired_preidentity_descendant(
    root: Path,
    workflow_root: str,
    task_id: str,
    descendant: Mapping[str, Any],
    controller: controller_backend.RootController,
    lease: controller_backend.Lease,
    *,
    authority_secret: str,
) -> None:
    """Accept only another independently authenticated, blocked legacy retirement."""
    record = _herdr_session_record(root, task_id)
    if not isinstance(record, Mapping) or not _authenticated_cancelled_preidentity(
        root, workflow_root, task_id, authority_secret=authority_secret,
    ):
        raise controller_backend.ControllerError(
            "another descendant has an unauthenticated preidentity retirement"
        )
    disposition = record.get("recovery_disposition")
    reason = str(disposition.get("reason") or "") if isinstance(disposition, Mapping) else ""
    if reason not in {"superseded_legacy_scope", "owner_abandoned_epoch"}:
        raise controller_backend.ControllerError(
            "another descendant has an unsupported preidentity retirement"
        )
    channel = record.get("return_channel")
    contract = channel.get("contract_binding") if isinstance(channel, Mapping) else None
    epoch = contract.get("lease_epoch") if isinstance(contract, Mapping) else None
    if (
        not isinstance(contract, Mapping)
        or record.get("task_id") != task_id
        or record.get("root") != str(root)
        or record.get("workflow_root") != workflow_root
        or record.get("launch_id") != contract.get("launch_id")
        or record.get("binding") not in (None, {})
        or record.get("result") not in (None, {})
        or contract.get("controller_id") != lease.controller
        or contract.get("actor") != lease.controller
        or contract.get("continuity_id") != lease.continuity_id
        or not isinstance(epoch, int) or isinstance(epoch, bool)
        or epoch < 0 or epoch > lease.epoch
    ):
        raise controller_backend.ControllerError(
            "another preidentity retirement belongs to a different controller incarnation"
        )

    issue = beads_backend.get_issue(root, task_id)
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    agentflow = agentflow if isinstance(agentflow, Mapping) else {}
    claim_token = str(agentflow.get("claim_token") or "")
    if (
        str(issue.get("id") or "") != task_id
        or str(issue.get("parent") or "") != workflow_root
        or str(issue.get("status") or "").lower() != "blocked"
        or str(issue.get("assignee") or "") != lease.controller
        or str(descendant.get("status") or "").lower() != "blocked"
        or str(descendant.get("assignee") or "") != lease.controller
        or str(agentflow.get("root") or "") != workflow_root
        or str(agentflow.get("task") or "") != task_id
        or str(agentflow.get("actor") or "") != lease.controller
        or not str(contract.get("claim_id") or "")
        or not claim_token
        or str(agentflow.get("claim_id") or "") != str(contract.get("claim_id") or "")
        or not hmac.compare_digest(
            hashlib.sha256(claim_token.encode("utf-8")).hexdigest(),
            str(contract.get("claim_token_sha256") or ""),
        )
    ):
        raise controller_backend.ControllerError(
            "another retired task no longer has its exact blocked Beads claim"
        )

def _expired_preidentity_ledger_disposition(
    root: Path,
    workflow_root: str,
    task_id: str,
    contract: Mapping[str, Any],
    *,
    authority_secret: str,
) -> Mapping[str, Any]:
    """Bind an old signed attempt to its launch and durably expire it."""
    path = _execution_limit_ledger_path(root, workflow_root)
    key = _execution_ledger_key(root, workflow_root, task_id)
    identity = {
        "workspace_root": str(root.resolve()), "workflow_root": workflow_root,
        "task_id": task_id, "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "controller_id": str(contract.get("controller_id") or ""),
        "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
    }
    with _execution_limit_ledger_transaction(path) as ledger:
        entry = ledger["entries"].get(key)
        entry = dict(_verify_execution_ledger_entry(entry, authority_secret=authority_secret))
        if (
            entry.get("attempt") != contract.get("attempt")
            or entry.get("max_attempts") != contract.get("max_attempts")
            or entry.get("execution_limits") != contract.get("execution_limits")
            or entry.get("deadline_epoch") != contract.get("deadline_epoch")
        ):
            raise ValueError("protected launch ledger does not match the exact signed attempt")
        existing_identity = entry.get("launch_identity")
        if existing_identity is not None and (
            not isinstance(existing_identity, Mapping)
            or dict(existing_identity) != identity
        ):
            raise ValueError("protected launch ledger identity does not match the signed launch")
        if time.time() < float(entry["deadline_epoch"]):
            raise ValueError("task execution deadline has not durably expired")
        if entry.get("status") not in {"active", "expired"}:
            raise ValueError("protected launch ledger is not active or expired")
        entry["launch_identity"] = identity
        entry["status"] = "expired"
        entry["authority_hmac"] = _authority_mac(
            authority_secret, entry, domain="execution-limit-ledger-v1",
        )
        ledger["entries"][key] = entry
    return entry

def _verify_unbudgeted_legacy_preidentity(
    root: Path, workflow_root: str, task_id: str,
    contract: Mapping[str, Any], record: Mapping[str, Any], *, authority_secret: str,
) -> None:
    """Require genuinely legacy signed evidence with no protected budget row."""
    budget_fields = {
        "execution_limits", "deadline_epoch", "deadline_seconds", "expires_at", "issued_at",
        "max_attempts", "max_retries", "execution_limit_capabilities", "budget",
    }
    if any(field in contract for field in budget_fields | {"attempt"}):
        raise ValueError("legacy-scope retirement requires a signed launch without structured budget metadata")
    if any(field in record for field in budget_fields):
        raise ValueError("legacy-scope retirement found budget metadata in the Herdr launch record")
    ledger_path = _execution_limit_ledger_path(root, workflow_root)
    if ledger_path.is_symlink() or ledger_path.parent.is_symlink():
        raise ValueError("legacy-scope retirement found an unsafe execution ledger path")
    entry = _verify_execution_snapshot_against_ledger(
        root, workflow_root, task_id, contract, authority_secret=authority_secret,
    )
    if entry is not None:
        raise ValueError("legacy-scope retirement found a protected execution ledger row")

def _preidentity_recovery_snapshot(
    controller: controller_backend.RootController,
    root: Path,
    workflow_root: str,
    task_id: str,
    launch_id: str,
    pane_id: str,
    *,
    authority_secret: str,
    expected_current_epoch: int | None = None,
    superseded_legacy_scope: bool = False,
    owner_abandoned_epoch: bool = False,
) -> dict[str, Any]:
    """Prove the exact halted launch before any lease or state transition."""
    document = controller._load_checkpoint()
    expected_reason = f"USER_ACTION_REQUIRED: task {task_id} provider identity never resolved within "
    retirement_reason = (
        "owner_abandoned_epoch" if owner_abandoned_epoch
        else "superseded_legacy_scope" if superseded_legacy_scope else "expired"
    )
    retired_check = f"cancelled {retirement_reason} preidentity launch {launch_id} for {task_id}"
    rows = controller.active_tasks()
    already_retired = (
        not rows and document.get("task") == controller.root
        and not document.get("active_tasks")
        and document.get("last_check") == retired_check
    )
    retained_draining = (
        checkpoint_backend.admission_phase(document) == "draining"
        and checkpoint_backend.resume_state(document) == "draining"
        and document.get("terminal") is False
        and str(document.get("task") or "") == controller.root
        and not document.get("actor") and not document.get("claim_id")
        and not document.get("session_id")
        and len(rows) == 1 and rows[0].get("task") == task_id
        and rows[0].get("state") == "identity_pending"
        and not rows[0].get("session_id")
    )
    terminal_halt = (
        checkpoint_backend.admission_phase(document) == "terminal"
        and checkpoint_backend.resume_state(document) == "blocked"
        and document.get("terminal") is True
        and str(document.get("terminal_reason") or "").startswith(expected_reason)
    )
    if (
        not ((terminal_halt and not superseded_legacy_scope and not owner_abandoned_epoch)
             or retained_draining or already_retired)
        or str(document.get("root") or "") != str(root)
        or str(document.get("controller") or "") != controller.controller
        or not (
            already_retired
            or (len(rows) == 1 and rows[0].get("task") == task_id
                and rows[0].get("state") == "identity_pending" and not rows[0].get("session_id"))
        )
    ):
        raise ValueError("checkpoint is not the exact expired identity-pending halt")

    raw_state = _read_json_value(str(controller.state_path))
    raw_lease = raw_state.get("lease") if isinstance(raw_state, Mapping) else None
    if raw_lease is not None and not isinstance(raw_lease, Mapping):
        raise ValueError("controller lease state is malformed")
    stored_epoch = int(raw_state.get("epoch", -1))
    if stored_epoch != int(document.get("epoch", -2)) and stored_epoch != expected_current_epoch:
        raise ValueError("checkpoint epoch does not match protected controller state")

    descendants = beads_backend.root_descendants(root, workflow_root)
    descendant_ids = {str(item.get("id") or "") for item in descendants}
    if task_id not in descendant_ids:
        raise ValueError("identity-pending task is not a descendant of the exact workflow root")
    if any(
        str(item.get("id") or "") != task_id
        and str(item.get("status") or "").lower() == "in_progress"
        for item in descendants
    ):
        raise ValueError("another workflow descendant is still claimed in progress")
    task_issue = beads_backend.get_issue(root, task_id)
    legacy_scope = superseded_legacy_scope or owner_abandoned_epoch
    expected_task_status = "blocked" if legacy_scope else "in_progress"
    if str(task_issue.get("status") or "").lower() != expected_task_status:
        raise ValueError("exact task no longer has the expected retained claim status")
    metadata = task_issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    agentflow = agentflow if isinstance(agentflow, Mapping) else {}
    claim_token = str(agentflow.get("claim_token") or "")
    actor = str(agentflow.get("actor") or "")
    if not claim_token or not actor:
        raise ValueError("exact live Beads claim is unavailable")
    if legacy_scope:
        if (
            str(task_issue.get("assignee") or "") != controller.controller
            or actor != controller.controller
            or str(agentflow.get("root") or "") != workflow_root
            or str(agentflow.get("task") or "") != task_id
            or str(task_issue.get("parent") or "") != workflow_root
        ):
            raise ValueError("blocked legacy claim no longer matches its exact owner and workflow root")
    else:
        beads_backend.verify_task_ancestry_and_ownership(
            root, task_issue, task=task_id, root=workflow_root, actor=actor,
        )

    herdr_path = root / ".agentflow/herdr/sessions.json"
    herdr_state = _load_herdr_state(herdr_path)
    sessions = herdr_state.get("sessions")
    record = sessions.get(task_id) if isinstance(sessions, Mapping) else None
    if not isinstance(record, Mapping):
        raise ValueError("exact Herdr launch record is unavailable")
    was_cancelled = record.get("status") == "cancelled_preidentity"
    if (
        record.get("status") not in {"identity_pending", "cancelled_preidentity"}
        or record.get("root") != str(root)
        or record.get("workflow_root") != workflow_root
        or record.get("task_id") != task_id
        or record.get("claim_id") != str(agentflow.get("claim_id") or "")
        or record.get("pane_id") != pane_id
        or record.get("launch_id") != launch_id
        or record.get("attempt") is None
        or record.get("binding") not in (None, {})
        or record.get("result") not in (None, {})
    ):
        raise ValueError("Herdr record does not match the exact unbound launch")
    channel = record.get("return_channel")
    if not isinstance(channel, Mapping) or channel.get("state") != ("revoked" if was_cancelled else "issued"):
        raise ValueError("identity-pending launch has no issued return channel")
    raw_contract_path = Path(str(channel.get("contract_path") or "")).expanduser()
    expected_contract_path = _runtime_launch_dir(root, workflow_root, launch_id) / "return.contract.json"
    if raw_contract_path.is_symlink() or raw_contract_path.resolve() != expected_contract_path.resolve():
        raise ValueError("signed launch contract is outside the exact task launch runtime")
    if not raw_contract_path.is_file() or raw_contract_path.stat().st_size > 32 * 1024:
        raise ValueError("signed launch contract is unavailable")
    contract = json.loads(raw_contract_path.read_text(encoding="utf-8"))
    if not isinstance(contract, Mapping):
        raise ValueError("signed launch contract is malformed")
    binding = _verify_return_contract_binding(
        contract, expected_contract_path, task_id, record,
        root=root, authority_secret=authority_secret, require_issued=not was_cancelled,
    )
    if was_cancelled:
        disposition = _verify_preidentity_disposition(
            record.get("recovery_disposition"), contract, pane_id=pane_id,
            authority_secret=authority_secret,
        )
        expected_disposition_reason = (
            "expired launch deadline; Herdr definitively reports pane absent before provider identity"
            if retirement_reason == "expired" else retirement_reason
        )
        if disposition.get("reason") != expected_disposition_reason:
            raise ValueError("cancelled preidentity launch requires its matching retirement command")
        if channel.get("revocation") != dict(disposition):
            raise ValueError("return channel revocation does not match the signed cancellation")
    expected = {
        "workspace_root": str(root.resolve()), "workflow_root": workflow_root,
        "task_id": task_id, "claim_id": str(agentflow.get("claim_id") or ""),
        "lease_id": str(record.get("lease_id") or ""), "launch_id": launch_id,
        "controller_id": controller.controller, "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
    }
    actual = {
        "workspace_root": str(contract.get("workspace_root") or ""),
        "workflow_root": str(contract.get("workflow_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "controller_id": str(contract.get("controller_id") or ""),
        "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
    }
    if actual != expected or (
        not already_retired and document.get("epoch") != contract.get("lease_epoch")
    ) or (
        already_retired and int(document.get("epoch", 0)) < int(contract.get("lease_epoch", 0))
    ):
        raise ValueError("checkpoint and signed launch identities do not match exactly")
    if not already_retired and (
        rows[0].get("claim_id") != expected["claim_id"] or rows[0].get("actor") != actor
    ):
        raise ValueError("checkpoint claim does not match the exact Beads task claim")
    if hashlib.sha256(claim_token.encode("utf-8")).hexdigest() != contract.get("claim_token_sha256"):
        raise ValueError("live Beads claim does not match the signed launch")
    if (
        str(record.get("provider") or "") != str(contract.get("provider") or "")
        or (
            not legacy_scope
            and int(record.get("attempt") or 0) != int(contract.get("attempt") or 0)
        )
        or str(agentflow.get("claim_id") or "") != str(binding.get("claim_id") or "")
    ):
        raise ValueError("Herdr identity does not match the signed launch contract")
    attempts = record.get("attempts")
    matching_attempts = [
        item for item in attempts if isinstance(item, Mapping)
        and (
            legacy_scope
            or int(item.get("attempt") or 0) == int(contract.get("attempt") or 0)
        )
        and str(item.get("launch_id") or "") == launch_id
    ] if isinstance(attempts, list) else []
    if len(matching_attempts) != 1 or matching_attempts[0].get("pane_id") != pane_id or matching_attempts[0].get("status") != "identity_pending":
        raise ValueError("launch attempt history does not match the exact pending pane")
    if legacy_scope:
        _verify_unbudgeted_legacy_preidentity(
            root, workflow_root, task_id, contract, record,
            authority_secret=authority_secret,
        )
        if (
            not isinstance(record.get("attempt"), int)
            or isinstance(record.get("attempt"), bool)
            or record.get("attempt") < 1
            or matching_attempts[0].get("attempt") != record.get("attempt")
        ):
            raise ValueError("legacy launch attempt history does not match the durable session count")
    else:
        execution_entry = _verify_execution_snapshot_against_ledger(
            root, workflow_root, task_id, contract, authority_secret=authority_secret,
        )
        if execution_entry is None:
            raise ValueError("expired preidentity recovery requires an existing protected execution ledger row")
        if (
            time.time() < float(execution_entry.get("deadline_epoch", 0))
            or execution_entry.get("status") not in {"active", "expired"}
        ):
            raise ValueError("protected launch deadline is not durably expired")
    if was_cancelled and not _authenticated_cancelled_preidentity(
        root, workflow_root, task_id, authority_secret=authority_secret,
    ):
        raise ValueError("cancelled preidentity launch is not backed by its authenticated retirement record")
    for descendant in descendants:
        descendant_id = str(descendant.get("id") or "")
        other = sessions.get(descendant_id) if isinstance(sessions, Mapping) else None
        if descendant_id != task_id and isinstance(other, Mapping) and str(other.get("status") or "") in {
            "launching", "identity_pending", "launched", "running",
        }:
            raise ValueError("another workflow descendant has an active Herdr lifecycle")
    root_issue = beads_backend.get_issue(root, workflow_root)
    if (
        str(root_issue.get("id") or "") != workflow_root
        or str(root_issue.get("status") or "").lower() in reconciliation_backend.TERMINAL
    ):
        raise ValueError("workflow root is missing, mismatched, or terminal")
    return {
        "contract": dict(contract), "binding": dict(binding),
        "contract_path": expected_contract_path, "record": dict(record),
        "claim_token": claim_token, "actor": actor,
    }

def _preidentity_disposition(
    contract: Mapping[str, Any], *, pane_id: str, authority_secret: str,
    superseded_legacy_scope: bool = False, owner_abandoned_epoch: bool = False,
) -> dict[str, Any]:
    value = {
        "schema": "agentflow.preidentity-cancellation@1",
        "status": "cancelled_preidentity",
        "workspace_root": str(contract.get("workspace_root") or ""),
        "workflow_root": str(contract.get("workflow_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "pane_id": pane_id,
        "controller_id": str(contract.get("controller_id") or ""),
        "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
        "recorded_at": _now(),
        "reason": (
            "owner_abandoned_epoch" if owner_abandoned_epoch
            else "superseded_legacy_scope" if superseded_legacy_scope
            else "expired launch deadline; Herdr definitively reports pane absent before provider identity"
        ),
    }
    if superseded_legacy_scope or owner_abandoned_epoch:
        value["budget_availability"] = "unknown"
    else:
        value["attempt"] = contract.get("attempt")
        value["deadline_epoch"] = contract.get("deadline_epoch")
    value["authority_key_id"] = _credential_key_id(authority_secret)
    value["authority_hmac"] = _authority_mac(
        authority_secret, value, domain="preidentity-cancellation-v1",
    )
    return value

def _verify_preidentity_disposition(
    value: Any,
    contract: Mapping[str, Any],
    *,
    pane_id: str,
    authority_secret: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or (
        value.get("schema") != "agentflow.preidentity-cancellation@1"
        or value.get("status") != "cancelled_preidentity"
        or value.get("pane_id") != pane_id
        or value.get("authority_key_id") != _credential_key_id(authority_secret)
        or not _verify_authority_mac(
            authority_secret, value, domain="preidentity-cancellation-v1",
        )
    ):
        raise ValueError("preidentity cancellation audit disposition is not authenticated")
    fields = (
        "workspace_root", "workflow_root", "task_id", "claim_id", "lease_id",
        "launch_id", "controller_id", "continuity_id", "lease_epoch",
    )
    if any(value.get(field) != contract.get(field) for field in fields):
        raise ValueError("preidentity cancellation does not match the exact signed launch")
    if value.get("reason") in {"superseded_legacy_scope", "owner_abandoned_epoch"}:
        if (
            value.get("budget_availability") != "unknown"
            or any(field in value for field in (
                "attempt", "max_attempts", "max_retries", "execution_limits",
                "deadline_epoch", "deadline_seconds", "expires_at", "issued_at",
            ))
            or any(field in contract for field in (
                "attempt", "max_attempts", "max_retries", "execution_limits", "deadline_epoch",
                "deadline_seconds", "expires_at", "issued_at", "execution_limit_capabilities", "budget",
            ))
        ):
            raise ValueError("legacy-scope disposition contains structured budget metadata")
    else:
        if value.get("reason") != "expired launch deadline; Herdr definitively reports pane absent before provider identity":
            raise ValueError("preidentity cancellation reason is not recognized")
        if any(value.get(field) != contract.get(field) for field in ("attempt", "deadline_epoch")):
            raise ValueError("preidentity cancellation does not preserve its signed deadline")
    return value

def _commit_preidentity_cancellation(
    root: Path,
    workflow_root: str,
    task_id: str,
    launch_id: str,
    pane_id: str,
    contract: Mapping[str, Any],
    *,
    authority_secret: str,
    superseded_legacy_scope: bool = False,
    owner_abandoned_epoch: bool = False,
) -> None:
    """Atomically revoke the late-result channel and retain an audit record."""
    state_path = root / ".agentflow/herdr/sessions.json"
    with _herdr_transaction(state_path) as state:
        record = state.get("sessions", {}).get(task_id)
        if not isinstance(record, dict):
            raise ValueError("exact Herdr launch record disappeared during recovery")
        channel = record.get("return_channel")
        if not isinstance(channel, dict):
            raise ValueError("exact Herdr return channel disappeared during recovery")
        current_contract = channel.get("contract_binding")
        if not isinstance(current_contract, Mapping) or dict(current_contract) != dict(contract):
            raise ValueError("signed Herdr launch changed during recovery")
        if record.get("status") == "cancelled_preidentity":
            disposition = _verify_preidentity_disposition(
                record.get("recovery_disposition"), contract,
                pane_id=pane_id, authority_secret=authority_secret,
            )
            expected_reason = (
                "owner_abandoned_epoch" if owner_abandoned_epoch
                else "superseded_legacy_scope" if superseded_legacy_scope
                else "expired launch deadline; Herdr definitively reports pane absent before provider identity"
            )
            if disposition.get("reason") != expected_reason:
                raise ValueError("preidentity retirement mode does not match the durable disposition")
            if channel.get("state") != "revoked" or channel.get("revocation") != dict(disposition):
                raise ValueError("cancelled Herdr channel is not durably fenced")
            if superseded_legacy_scope or owner_abandoned_epoch:
                _verify_unbudgeted_legacy_preidentity(
                    root, workflow_root, task_id, contract, record,
                    authority_secret=authority_secret,
                )
            else:
                _expired_preidentity_ledger_disposition(
                    root, workflow_root, task_id, contract,
                    authority_secret=authority_secret,
                )
            return
        if (
            record.get("status") != "identity_pending"
            or record.get("root") != str(root)
            or record.get("workflow_root") != workflow_root
            or record.get("task_id") != task_id
            or record.get("launch_id") != launch_id
            or record.get("pane_id") != pane_id
            or record.get("binding") not in (None, {})
            or record.get("result") not in (None, {})
            or channel.get("state") != "issued"
        ):
            raise ValueError("Herdr launch is no longer an unbound identity-pending attempt")
        _require_definitively_absent_herdr_pane(pane_id)
        if superseded_legacy_scope or owner_abandoned_epoch:
            _verify_unbudgeted_legacy_preidentity(
                root, workflow_root, task_id, contract, record,
                authority_secret=authority_secret,
            )
        else:
            _expired_preidentity_ledger_disposition(
                root, workflow_root, task_id, contract,
                authority_secret=authority_secret,
            )
        disposition = _preidentity_disposition(
            contract, pane_id=pane_id, authority_secret=authority_secret,
            superseded_legacy_scope=superseded_legacy_scope,
            owner_abandoned_epoch=owner_abandoned_epoch,
        )
        # Preserve the attempt list and count. This is a separate lifecycle
        # disposition; it never fabricates provider output or task failure.
        record["status"] = "cancelled_preidentity"
        record["recovery_disposition"] = disposition
        channel["state"] = "revoked"
        channel["revoked_at"] = disposition["recorded_at"]
        channel["revocation"] = disposition

def _authenticated_rejected_launch(
    root: Path, workflow_root: str, task_id: str, *, authority_secret: str,
) -> bool:
    record = _herdr_session_record(root, task_id)
    if not isinstance(record, Mapping) or record.get("status") != "rejected_launch":
        return False
    channel = record.get("return_channel")
    receipt = record.get("recovery_disposition")
    if (
        not isinstance(channel, Mapping) or channel.get("state") != "revoked"
        or not isinstance(receipt, Mapping) or channel.get("revocation") != receipt
        or record.get("pane_id") or record.get("binding") or record.get("result")
        or record.get("launch_observation") or record.get("launch_outcome") == "ambiguous"
    ):
        return False
    contract = channel.get("contract_binding")
    if not isinstance(contract, Mapping):
        return False
    expected = {
        "schema": "agentflow.launch-rejection@1", "reason": _REJECTED_LAUNCH_REASON,
        "root": str(root), "workflow_root": workflow_root, "task_id": task_id,
        "launch_id": record.get("launch_id"), "contract_sha256": _canonical_json_digest(contract),
        "error_sha256": _canonical_json_digest(record.get("error")),
    }
    if (
        set(receipt) != set(expected) | {"authority_hmac"}
        or any(receipt.get(key) != value for key, value in expected.items())
        or not _verify_authority_mac(authority_secret, receipt, domain="launch-rejection-v1")
    ):
        return False
    try:
        _verify_return_contract_binding(
            contract, Path(str(channel.get("contract_path") or "")), task_id, record,
            root=root, authority_secret=authority_secret, require_issued=False,
        )
        if contract.get("execution_limits") is not None:
            _verify_execution_snapshot_against_ledger(
                root, workflow_root, task_id, contract, authority_secret=authority_secret,
            )
    except (OSError, ValueError, controller_backend.ControllerError):
        return False
    return True

def _authenticated_cancelled_preidentity(
    root: Path,
    workflow_root: str,
    task_id: str,
    *,
    authority_secret: str,
) -> bool:
    """Return true only for a signed, ledger-backed retired launch."""
    try:
        state = _load_herdr_state(root / ".agentflow/herdr/sessions.json")
        sessions = state.get("sessions")
        record = sessions.get(task_id) if isinstance(sessions, Mapping) else None
        if not isinstance(record, Mapping) or record.get("status") != "cancelled_preidentity":
            return False
        channel = record.get("return_channel")
        if not isinstance(channel, Mapping) or channel.get("state") != "revoked":
            return False
        contract = channel.get("contract_binding")
        if not isinstance(contract, Mapping):
            return False
        contract_path = Path(str(channel.get("contract_path") or "")).expanduser()
        if contract_path.is_symlink() or not contract_path.is_file():
            return False
        binding = _verify_return_contract_binding(
            contract, contract_path, task_id, record,
            root=root, authority_secret=authority_secret, require_issued=False,
        )
        if (
            str(binding.get("workflow_root") or "") != workflow_root
            or str(binding.get("launch_id") or "") != str(record.get("launch_id") or "")
        ):
            return False
        disposition = _verify_preidentity_disposition(
            record.get("recovery_disposition"), contract,
            pane_id=str(record.get("pane_id") or ""), authority_secret=authority_secret,
        )
        if channel.get("revocation") != dict(disposition) or record.get("result") not in (None, {}):
            return False
        if disposition.get("reason") in {"superseded_legacy_scope", "owner_abandoned_epoch"}:
            _verify_unbudgeted_legacy_preidentity(
                root, workflow_root, task_id, contract, record,
                authority_secret=authority_secret,
            )
            return True
        _verify_execution_snapshot_against_ledger(
            root, workflow_root, task_id, contract, authority_secret=authority_secret,
        )
        entry = _read_any_execution_ledger_entry(
            root, workflow_root, task_id, authority_secret=authority_secret,
        )
        return bool(
            entry and entry.get("status") == "expired"
            and dict(entry.get("launch_identity") or {}) == {
                "workspace_root": str(root.resolve()), "workflow_root": workflow_root,
                "task_id": task_id, "claim_id": str(contract.get("claim_id") or ""),
                "lease_id": str(contract.get("lease_id") or ""),
                "launch_id": str(contract.get("launch_id") or ""),
                "controller_id": str(contract.get("controller_id") or ""),
                "continuity_id": str(contract.get("continuity_id") or ""),
                "lease_epoch": contract.get("lease_epoch"),
            }
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False

def _authenticated_causal_preidentity_retirement(
    root: Path,
    workflow_root: str,
    task_id: str,
    launch_id: str,
    issue: Mapping[str, Any],
    lease: controller_backend.Lease,
    *,
    authority_secret: str,
) -> bool:
    """Accept a signed negative preidentity retirement only for its blocked, unbound claim."""
    try:
        record = _herdr_session_record(root, task_id)
        if not isinstance(record, Mapping) or (
            record.get("status") != "cancelled_preidentity"
            or record.get("root") != str(root.resolve())
            or record.get("workflow_root") != workflow_root
            or record.get("task_id") != task_id
            or record.get("launch_id") != launch_id
            or record.get("binding") not in (None, {})
            or record.get("result") not in (None, {})
            or str(issue.get("id") or "") != task_id
            or str(issue.get("parent") or "") != workflow_root
            or str(issue.get("status") or "").lower() != "blocked"
            or str(issue.get("assignee") or "") != lease.controller
        ):
            return False
        channel = record.get("return_channel")
        contract = channel.get("contract_binding") if isinstance(channel, Mapping) else None
        disposition = record.get("recovery_disposition")
        if (
            not isinstance(contract, Mapping)
            or not isinstance(disposition, Mapping)
            or disposition.get("reason") not in {
                "expired launch deadline; Herdr definitively reports pane absent before provider identity",
                "superseded_legacy_scope", "owner_abandoned_epoch",
            }
            or str(contract.get("controller_id") or "") != lease.controller
            or str(contract.get("continuity_id") or "") != lease.continuity_id
            or not isinstance(contract.get("lease_epoch"), int)
            or isinstance(contract.get("lease_epoch"), bool)
            or int(contract.get("lease_epoch")) < 0
            or int(contract.get("lease_epoch")) > lease.epoch
        ):
            return False
        metadata = issue.get("metadata")
        agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
        agentflow = agentflow if isinstance(agentflow, Mapping) else {}
        claim_token = str(agentflow.get("claim_token") or "")
        if (
            str(agentflow.get("root") or "") != workflow_root
            or str(agentflow.get("task") or "") != task_id
            or str(agentflow.get("actor") or "") != lease.controller
            or str(agentflow.get("claim_id") or "") != str(contract.get("claim_id") or "")
            or str(record.get("claim_id") or "") != str(contract.get("claim_id") or "")
            or not claim_token
            or not hmac.compare_digest(
                hashlib.sha256(claim_token.encode("utf-8")).hexdigest(),
                str(contract.get("claim_token_sha256") or ""),
            )
        ):
            return False
        return _authenticated_cancelled_preidentity(
            root, workflow_root, task_id, authority_secret=authority_secret,
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False

def _bound_execution_expiry_disposition(
    contract: Mapping[str, Any], binding: Mapping[str, Any], *,
    prior_controller_state: Mapping[str, Any],
    authority_secret: str,
) -> dict[str, Any]:
    value = {
        "schema": "agentflow.bound-execution-expiry@1",
        "status": "expired_execution",
        "workspace_root": str(contract.get("workspace_root") or ""),
        "workflow_root": str(contract.get("workflow_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "pane_id": str(binding.get("pane_id") or ""),
        "controller_id": str(contract.get("controller_id") or ""),
        "continuity_id": str(contract.get("continuity_id") or ""),
        "lease_epoch": contract.get("lease_epoch"),
        "provider": str(contract.get("provider") or ""),
        "model": str(contract.get("model") or ""),
        "session_id": str(binding.get("session_id") or ""),
        "binding_sha256": _canonical_json_digest(dict(binding)),
        "execution_limits": contract.get("execution_limits"),
        "attempt": contract.get("attempt"),
        "max_attempts": contract.get("max_attempts"),
        "deadline_epoch": contract.get("deadline_epoch"),
        "prior_controller_state": dict(prior_controller_state),
        "recorded_at": _now(),
        "reason": _BOUND_EXECUTION_EXPIRY_REASON,
        "authority_key_id": _credential_key_id(authority_secret),
    }
    value["authority_hmac"] = _authority_mac(
        authority_secret, value, domain="bound-execution-expiry-v1",
    )
    return value

def _verify_bound_execution_expiry_disposition(
    value: Any, contract: Mapping[str, Any], binding: Mapping[str, Any], *,
    authority_secret: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or (
        value.get("schema") != "agentflow.bound-execution-expiry@1"
        or value.get("status") != "expired_execution"
        or value.get("reason") != _BOUND_EXECUTION_EXPIRY_REASON
        or value.get("authority_key_id") != _credential_key_id(authority_secret)
        or not _verify_authority_mac(
            authority_secret, value, domain="bound-execution-expiry-v1",
        )
    ):
        raise ValueError("bound execution expiry disposition is not authenticated")
    expected = {
        "workspace_root": contract.get("workspace_root"),
        "workflow_root": contract.get("workflow_root"),
        "task_id": contract.get("task_id"),
        "claim_id": contract.get("claim_id"),
        "lease_id": contract.get("lease_id"),
        "launch_id": contract.get("launch_id"),
        "controller_id": contract.get("controller_id"),
        "continuity_id": contract.get("continuity_id"),
        "lease_epoch": contract.get("lease_epoch"),
        "provider": contract.get("provider"),
        "model": contract.get("model"),
        "pane_id": binding.get("pane_id"),
        "session_id": binding.get("session_id"),
        "binding_sha256": _canonical_json_digest(dict(binding)),
        "execution_limits": contract.get("execution_limits"),
        "attempt": contract.get("attempt"),
        "max_attempts": contract.get("max_attempts"),
        "deadline_epoch": contract.get("deadline_epoch"),
    }
    if any(value.get(key) != expected_value for key, expected_value in expected.items()):
        raise ValueError("bound execution expiry does not preserve the exact signed identity and budget")
    prior = value.get("prior_controller_state")
    if prior is not None:
        if not isinstance(prior, Mapping) or set(prior) != {
            "schema", "admission_phase", "phase", "state", "status", "terminal", "task",
            "terminal_reason", "last_check", "drain_causes", "checkpoint_sha256",
        } or prior.get("schema") != "agentflow.bound-expiry-prior-controller-state@2":
            raise ValueError("bound execution expiry prior controller state is malformed")
        prior_phase = str(prior.get("admission_phase") or "")
        prior_reason = str(prior.get("terminal_reason") or "")
        causes = prior.get("drain_causes")
        try:
            validated_causes = checkpoint_backend._check_drain_causes(causes)
        except checkpoint_backend.CheckpointError as exc:
            raise ValueError("bound execution expiry prior drain causes are malformed") from exc
        checkpoint_sha256 = str(prior.get("checkpoint_sha256") or "")
        if (
            prior_phase not in {"open", "draining"}
            or (prior_phase == "open" and validated_causes)
            or not isinstance(prior.get("phase"), str)
            or not isinstance(prior.get("state"), str)
            or not isinstance(prior.get("status"), str)
            or not isinstance(prior.get("terminal"), bool)
            or not isinstance(prior.get("task"), str)
            or not isinstance(prior.get("last_check"), str)
            or len(str(prior.get("last_check"))) > checkpoint_backend.FIELD_MAX
            or len(prior_reason) > checkpoint_backend.FIELD_MAX
            or list(validated_causes) != causes
            or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha256)
        ):
            raise ValueError("bound execution expiry prior controller state is inconsistent")
    return value

def _verify_expired_bound_execution_record(
    root: Path, workflow_root: str, task_id: str, record: Mapping[str, Any], *,
    authority_secret: str,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    channel = record.get("return_channel")
    binding = record.get("binding")
    contract_binding = channel.get("contract_binding") if isinstance(channel, Mapping) else None
    if (
        record.get("status") != "expired_execution"
        or not isinstance(channel, Mapping) or channel.get("state") != "revoked"
        or not isinstance(binding, Mapping) or not binding.get("session_id")
        or not isinstance(contract_binding, Mapping)
        or record.get("result") not in (None, {})
    ):
        raise ValueError("Herdr record is not an exact expired bound execution")
    launch_id = str(record.get("launch_id") or "")
    path = Path(str(channel.get("contract_path") or "")).expanduser()
    expected_path = _runtime_launch_dir(root, workflow_root, launch_id) / "return.contract.json"
    if path.is_symlink() or path.resolve() != expected_path.resolve() or not path.is_file():
        raise ValueError("expired execution has no canonical signed return contract")
    contract = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(contract, Mapping):
        raise ValueError("expired execution return contract is malformed")
    verified_contract = _verify_return_contract_binding(
        contract, expected_path, task_id, record,
        root=root, authority_secret=authority_secret, require_issued=False,
    )
    if dict(verified_contract) != dict(contract) or dict(contract_binding) != dict(contract):
        raise ValueError("expired execution identity changed after launch")
    expected_binding = {
        "root": str(contract.get("workspace_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "provider": str(contract.get("provider") or ""),
    }
    if any(not expected or str(binding.get(field) or "") != expected
           for field, expected in expected_binding.items()):
        raise ValueError("expired execution provider binding differs from its signed contract")
    record_pane_id = record.get("pane_id")
    if record_pane_id not in (None, "") and str(record_pane_id) != str(binding.get("pane_id") or ""):
        raise ValueError("expired execution pane identity differs from its durable binding")
    disposition = _verify_bound_execution_expiry_disposition(
        record.get("execution_disposition"), contract, binding,
        authority_secret=authority_secret,
    )
    if channel.get("revocation") != dict(disposition):
        raise ValueError("expired execution return channel lacks its exact signed revocation")
    entry = _verify_execution_snapshot_against_ledger(
        root, workflow_root, task_id, contract, authority_secret=authority_secret,
    )
    if (
        entry is None or entry.get("status") != "expired"
        or float(entry.get("deadline_epoch", 0)) != float(contract.get("deadline_epoch", 0))
    ):
        raise ValueError("expired execution has no matching protected budget tombstone")
    return contract, binding

def _bound_execution_expiry_snapshot(
    args: argparse.Namespace,
    controller: controller_backend.RootController,
    root: Path,
    workflow_root: str,
    lease: controller_backend.Lease,
    task_id: str,
    *,
    authority_secret: str,
    require_budget: bool = True,
    require_pristine: bool = True,
) -> dict[str, Any]:
    document = controller._load_checkpoint()
    rows = controller.active_tasks()
    admission_phase = checkpoint_backend.admission_phase(document)
    checkpoint_epoch = document.get("epoch")
    if (
        len(rows) != 1 or rows[0].get("task") != task_id
        or rows[0].get("state") not in {"launched", "running"}
        or not rows[0].get("session_id")
        or not isinstance(checkpoint_epoch, int) or isinstance(checkpoint_epoch, bool)
        or not 0 < checkpoint_epoch <= lease.epoch
        or document.get("lease_token") != f"{lease.root}/{lease.controller}/{checkpoint_epoch}"
        or str(document.get("root") or "") != str(root)
        or str(document.get("controller") or "") != lease.controller
        or admission_phase not in {"open", "draining"}
        or document.get("terminal") is not False
    ):
        raise ValueError("checkpoint is not the exact single current bound execution")
    prior_reason = str(document.get("terminal_reason") or "")
    prior_controller_state = {
        "schema": "agentflow.bound-expiry-prior-controller-state@2",
        "admission_phase": admission_phase,
        "phase": str(document.get("phase") or ""),
        "state": str(document.get("state") or ""),
        "status": str(document.get("status") or ""),
        "terminal": document.get("terminal"),
        "task": str(document.get("task") or ""),
        "terminal_reason": prior_reason,
        "last_check": str(document.get("last_check") or ""),
        "drain_causes": [dict(cause) for cause in document.get("drain_causes", [])],
        "checkpoint_sha256": controller_backend.checkpoint_digest(document),
    }
    state = _read_json_value(str(controller.state_path))
    stored_lease = controller._read_lease(state) if isinstance(state, Mapping) else None
    if (
        stored_lease is None or stored_lease.to_dict() != lease.to_dict()
        or int(state.get("epoch", -1)) != lease.epoch
    ):
        raise ValueError("protected controller state no longer carries the current lease")
    key_path = _resume_key_path(argparse.Namespace(
        root=str(root), workflow_root=workflow_root, resume_key_file="",
    ))
    if key_path.is_symlink() or not key_path.is_file() or key_path.parent.is_symlink():
        raise ValueError("canonical controller credential is unavailable")
    credentials = _read_controller_credentials(key_path)
    if (
        credentials.get("workspace_root") != str(root.resolve())
        or credentials.get("workflow_root") != workflow_root
        or credentials.get("continuity_id") != lease.continuity_id
        or not credentials.get("resume_secret")
        or not lease.verify_resume_proof(credentials["resume_secret"])
        or not hmac.compare_digest(credentials.get("authority_secret", ""), authority_secret)
    ):
        raise ValueError("canonical controller credential does not authenticate the current lease")

    issue = beads_backend.get_issue(root, task_id)
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    agentflow = agentflow if isinstance(agentflow, Mapping) else {}
    claim_token = str(agentflow.get("claim_token") or "")
    claim_id = str(agentflow.get("claim_id") or "")
    if (
        str(issue.get("status") or "").lower() != "in_progress"
        or str(issue.get("assignee") or "") != lease.controller
        or str(agentflow.get("root") or "") != workflow_root
        or str(agentflow.get("task") or "") != task_id
        or str(agentflow.get("actor") or "") != lease.controller
        or not claim_id or not claim_token
    ):
        raise ValueError("bound execution no longer has its exact live Beads claim")
    beads_backend.verify_task_ancestry_and_ownership(
        root, issue, task=task_id, root=workflow_root, actor=lease.controller,
    )
    descendants = beads_backend.root_descendants(root, workflow_root)
    if not any(str(row.get("id") or "") == task_id for row in descendants):
        raise ValueError("bound execution is not under the exact workflow root")
    if any(
        str(row.get("id") or "") != task_id
        and str(row.get("status") or "").lower() == "in_progress"
        for row in descendants
    ):
        raise ValueError("another workflow task is still claimed in progress")

    record = _herdr_session_record(root, task_id)
    if not isinstance(record, Mapping):
        raise ValueError("exact bound Herdr launch record is unavailable")
    status = str(record.get("status") or "")
    binding = record.get("binding")
    channel = record.get("return_channel")
    if not isinstance(binding, Mapping) or not isinstance(channel, Mapping):
        raise ValueError("bound execution identity or return channel is unavailable")
    session_id = str(binding.get("session_id") or "")
    if (
        record.get("root") != str(root) or record.get("workflow_root") != workflow_root
        or record.get("task_id") != task_id or record.get("claim_id") != claim_id
        or not str(binding.get("pane_id") or "") or not session_id
        or rows[0].get("claim_id") != claim_id or rows[0].get("session_id") != session_id
        or status not in {"launched", "running", "expired_execution"}
        or (status != "expired_execution" and channel.get("state") != "issued")
        or (status == "expired_execution" and channel.get("state") != "revoked")
        or (require_pristine and record.get("result") not in (None, {}))
    ):
        raise ValueError("Herdr record no longer matches the exact bound active task")
    if not hmac.compare_digest(
        hashlib.sha256(claim_token.encode("utf-8")).hexdigest(),
        str(channel.get("contract_binding", {}).get("claim_token_sha256") or "")
        if isinstance(channel.get("contract_binding"), Mapping) else "",
    ):
        raise ValueError("Herdr launch is not bound to the current exact claim token")
    launch_id = str(record.get("launch_id") or "")
    if not launch_id or not str(binding.get("pane_id") or ""):
        raise ValueError("bound launch is missing its exact pane or launch ID")
    contract_path = Path(str(channel.get("contract_path") or "")).expanduser()
    expected_path = _runtime_launch_dir(root, workflow_root, launch_id) / "return.contract.json"
    if contract_path.is_symlink() or contract_path.resolve() != expected_path.resolve() or not contract_path.is_file():
        raise ValueError("bound launch contract path is not canonical")
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    if not isinstance(contract, Mapping):
        raise ValueError("bound launch contract is malformed")
    verified_contract = _verify_return_contract_binding(
        contract, expected_path, task_id, record,
        root=root, authority_secret=authority_secret,
        require_issued=(status != "expired_execution"),
    )
    if dict(verified_contract) != dict(contract):
        raise ValueError("return contract changed during bound execution verification")
    expected_binding = {
        "root": str(contract.get("workspace_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "provider": str(contract.get("provider") or ""),
    }
    if any(not expected or str(binding.get(field) or "") != expected
           for field, expected in expected_binding.items()):
        raise ValueError("provider session binding differs from the signed return contract")
    record_pane_id = record.get("pane_id")
    if record_pane_id not in (None, "") and str(record_pane_id) != str(binding.get("pane_id") or ""):
        raise ValueError("provider session pane identity differs from its durable binding")
    if (
        contract.get("workflow_root") != workflow_root
        or contract.get("claim_id") != claim_id
        or contract.get("controller_id") != lease.controller
        or contract.get("continuity_id") != lease.continuity_id
        # Resume rotates the current fence before another checkpoint write.
        # The canonical credential above proves the current owner; the signed
        # launch and its unchanged ledger retain their original epoch.
        or not isinstance(contract.get("lease_epoch"), int)
        or isinstance(contract.get("lease_epoch"), bool)
        or not 0 < contract["lease_epoch"] <= checkpoint_epoch
        or contract.get("provider") != record.get("provider")
        or contract.get("model") != record.get("model")
    ):
        raise ValueError("bound launch does not match the current controller incarnation")
    launch = agentflow.get("launch")
    launch = launch if isinstance(launch, Mapping) else {}
    limits = execution_limits_backend.parse_limits(contract.get("execution_limits"))
    if limits is None:
        if require_budget:
            raise ValueError("bound execution has no signed structured execution limits")
        return {
            "contract": dict(contract), "binding": dict(binding), "record": dict(record),
            "deadline_epoch": None, "ledger": None, "status": status,
        }
    if dict(launch.get("execution_limits") or {}) != limits.to_dict():
        raise ValueError("current task graph no longer matches the signed structured execution limits")
    ledger = _verify_execution_snapshot_against_ledger(
        root, workflow_root, task_id, contract, authority_secret=authority_secret,
    )
    if ledger is None or ledger.get("status") not in {"active", "expired"}:
        raise ValueError("bound execution has no active protected execution budget")
    deadline = float(contract.get("deadline_epoch") or 0)
    if not deadline:
        raise ValueError("signed bound execution has no absolute deadline")
    if status == "expired_execution":
        _contract, _binding = _verify_expired_bound_execution_record(
            root, workflow_root, task_id, record, authority_secret=authority_secret,
        )
        disposition = record.get("execution_disposition")
        signed_prior = (
            disposition.get("prior_controller_state")
            if isinstance(disposition, Mapping) else None
        )
        if not isinstance(signed_prior, Mapping) or dict(signed_prior) != prior_controller_state:
            raise ValueError("checkpoint changed since the signed bound-expiry receipt")
    else:
        if channel.get("state") != "issued":
            raise ValueError("bound execution return capability is not issued")
        if require_pristine and _bound_execution_has_pending_result(root, contract):
            raise ValueError("bound execution already has a result and cannot be expired safely")
    return {
        "contract": dict(contract), "binding": dict(binding), "record": dict(record),
        "deadline_epoch": deadline, "ledger": dict(ledger), "status": status,
        "prior_controller_state": prior_controller_state,
    }

def _bound_execution_has_pending_result(root: Path, contract: Mapping[str, Any]) -> bool:
    """Return true for a signed launch whose result inbox has been touched."""
    for field in ("result_path", "submission_file"):
        path = Path(str(contract.get(field) or "")).expanduser()
        try:
            path.resolve().relative_to((root / ".agentflow/runtime").resolve())
        except ValueError as exc:
            raise ValueError(f"bound execution {field} is outside managed runtime") from exc
        if path.is_symlink():
            raise ValueError(f"bound execution {field} is not a regular managed path")
        if path.exists():
            return True
    return False

def _commit_expired_bound_execution(
    root: Path, workflow_root: str, task_id: str,
    snapshot: Mapping[str, Any], *, authority_secret: str,
) -> None:
    contract = snapshot["contract"]
    binding = snapshot["binding"]
    if snapshot.get("status") == "expired_execution":
        record = _herdr_session_record(root, task_id)
        if not isinstance(record, Mapping):
            raise ValueError("expired bound execution record disappeared")
        _verify_expired_bound_execution_record(
            root, workflow_root, task_id, record, authority_secret=authority_secret,
        )
        return
    disposition = snapshot.get("proposed_expiry_disposition")
    if not isinstance(disposition, Mapping):
        disposition = _bound_execution_expiry_disposition(
            contract, binding,
            prior_controller_state=snapshot["prior_controller_state"],
            authority_secret=authority_secret,
        )
    verified_disposition = _verify_bound_execution_expiry_disposition(
        disposition, contract, binding, authority_secret=authority_secret,
    )
    if dict(verified_disposition) != dict(disposition):
        raise ValueError("proposed bound execution expiry receipt changed during verification")
    _require_definitively_absent_herdr_pane(str(binding.get("pane_id") or ""))
    state_path = root / ".agentflow/herdr/sessions.json"
    with _herdr_transaction(state_path) as state:
        record = state.get("sessions", {}).get(task_id)
        if not isinstance(record, dict):
            raise ValueError("exact bound Herdr launch record disappeared during expiry")
        channel = record.get("return_channel")
        if not isinstance(channel, dict):
            raise ValueError("exact bound return channel disappeared during expiry")
        if record.get("status") == "expired_execution":
            _verify_expired_bound_execution_record(
                root, workflow_root, task_id, record,
                authority_secret=authority_secret,
            )
            return
        current_contract = channel.get("contract_binding")
        if (
            not isinstance(current_contract, Mapping)
            or dict(current_contract) != dict(contract)
            or record.get("binding") != dict(binding)
            or record.get("result") not in (None, {})
            or record.get("status") not in {"launched", "running"}
            or channel.get("state") != "issued"
        ):
            raise ValueError("bound launch changed or received a result before expiry committed")
        submission = Path(str(contract.get("submission_file") or "")).expanduser()
        if submission.is_symlink() or submission.exists():
            raise ValueError("a worker submission appeared before expiry could revoke its capability")
        result = Path(str(contract.get("result_path") or "")).expanduser()
        if result.is_symlink() or result.exists():
            raise ValueError("a worker result appeared before expiry could revoke its capability")
        ledger = _expired_preidentity_ledger_disposition(
            root, workflow_root, task_id, contract,
            authority_secret=authority_secret,
        )
        if ledger.get("status") != "expired":
            raise ValueError("protected execution budget did not durably expire")
        record["status"] = "expired_execution"
        record["execution_disposition"] = dict(disposition)
        channel["state"] = "revoked"
        channel["revoked_at"] = disposition["recorded_at"]
        channel["revocation"] = dict(disposition)

def _authenticated_expired_bound_execution(
    root: Path, workflow_root: str, task_id: str, *, authority_secret: str,
) -> bool:
    try:
        record = _herdr_session_record(root, task_id)
        if not isinstance(record, Mapping):
            return False
        contract, _binding = _verify_expired_bound_execution_record(
            root, workflow_root, task_id, record,
            authority_secret=authority_secret,
        )
        return (
            contract.get("workspace_root") == str(root.resolve())
            and contract.get("workflow_root") == workflow_root
            and contract.get("task_id") == task_id
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False

def _reconcile_pending_bound_execution_identity(
    args: argparse.Namespace,
    controller: controller_backend.RootController,
    root: Path,
    workflow_root: str,
    lease: controller_backend.Lease,
    row: Mapping[str, Any],
    *,
    authority_secret: str,
) -> bool:
    """Fence one resolved native binding onto its exact pending checkpoint row."""
    task_id = str(row.get("task") or "")
    claim_id = str(row.get("claim_id") or "")
    if not task_id or not claim_id or row.get("session_id"):
        raise ValueError("identity-pending checkpoint row is malformed")
    record = _herdr_session_record(root, task_id)
    if not isinstance(record, Mapping) or record.get("status") == "identity_pending":
        return False
    if str(record.get("status") or "") not in {"launched", "running"}:
        raise ValueError("identity-pending task has no reconcilable bound Herdr record")
    binding = record.get("binding")
    channel = record.get("return_channel")
    if not isinstance(binding, Mapping) or not isinstance(channel, Mapping):
        raise ValueError("resolved bound execution lacks its durable identity")
    session_id = str(binding.get("session_id") or "")
    launch_id = str(record.get("launch_id") or "")
    contract_path = Path(str(channel.get("contract_path") or "")).expanduser()
    expected_path = _runtime_launch_dir(root, workflow_root, launch_id) / "return.contract.json"
    if (
        not launch_id or contract_path.is_symlink()
        or contract_path.resolve() != expected_path.resolve() or not contract_path.is_file()
    ):
        raise ValueError("resolved bound execution contract path is not canonical")
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    if not isinstance(contract, Mapping):
        raise ValueError("resolved bound execution contract is malformed")
    _verify_return_contract_binding(
        contract, expected_path, task_id, record,
        root=root, authority_secret=authority_secret,
    )
    expected_binding = {
        "root": str(contract.get("workspace_root") or ""),
        "task_id": task_id,
        "claim_id": claim_id,
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": launch_id,
        "provider": str(contract.get("provider") or ""),
    }
    if (
        not session_id
        or not str(binding.get("pane_id") or "")
        or any(not expected or str(binding.get(field) or "") != expected
               for field, expected in expected_binding.items())
        or str(record.get("root") or "") != str(root)
        or str(record.get("workflow_root") or "") != workflow_root
        or str(record.get("task_id") or "") != task_id
        or str(record.get("claim_id") or "") != claim_id
        or str(record.get("launch_id") or "") != launch_id
        or str(record.get("provider") or "") != str(contract.get("provider") or "")
        or str(record.get("model") or "") != str(contract.get("model") or "")
        or contract.get("controller_id") != lease.controller
        or contract.get("continuity_id") != lease.continuity_id
        # Authenticated reattach preserves continuity while rotating its fence.
        or not isinstance(contract.get("lease_epoch"), int)
        or isinstance(contract.get("lease_epoch"), bool)
        or not 0 < contract["lease_epoch"] <= lease.epoch
        or (
            str(record.get("pane_id") or "")
            and str(record.get("pane_id") or "") != str(binding.get("pane_id") or "")
        )
    ):
        raise ValueError("resolved bound execution does not match its exact pending reservation")
    limits = execution_limits_backend.parse_limits(contract.get("execution_limits"))
    if limits is None:
        return False
    _verify_execution_snapshot_against_ledger(
        root, workflow_root, task_id, contract, authority_secret=authority_secret,
    )
    issue = beads_backend.get_issue(root, task_id)
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    agentflow = agentflow if isinstance(agentflow, Mapping) else {}
    claim_token = str(agentflow.get("claim_token") or "")
    if (
        str(issue.get("status") or "").lower() != "in_progress"
        or str(issue.get("assignee") or "") != lease.controller
        or str(agentflow.get("root") or "") != workflow_root
        or str(agentflow.get("task") or "") != task_id
        or str(agentflow.get("actor") or "") != lease.controller
        or str(agentflow.get("claim_id") or "") != claim_id
        or not claim_token
        or not hmac.compare_digest(
            hashlib.sha256(claim_token.encode("utf-8")).hexdigest(),
            str(contract.get("claim_token_sha256") or ""),
        )
    ):
        raise ValueError("resolved bound execution no longer has its exact live claim")
    beads_backend.verify_task_ancestry_and_ownership(
        root, issue, task=task_id, root=workflow_root, actor=lease.controller,
    )
    controller.reconcile_pending_active_task_binding(
        task_id, claim_id, session_id, lease=lease,
    )
    return True

def _expire_bound_execution_if_due(
    args: argparse.Namespace,
    controller: controller_backend.RootController,
    root: Path,
    lease: controller_backend.Lease,
) -> controller_backend.ResumeResult | None:
    document = controller._load_checkpoint()
    rows = controller.active_tasks()
    if not rows:
        return None
    if len(rows) != 1:
        return None
    task_id = str(rows[0].get("task") or "")
    workflow_root = str(getattr(args, "workflow_root", "") or "")
    authority_secret = str(getattr(args, "_authority_secret", "") or "")
    if not task_id or not workflow_root or not authority_secret:
        raise ValueError("bound expiry requires the authenticated controller execution context")
    if rows[0].get("state") == "identity_pending" and not rows[0].get("session_id"):
        _reconcile_pending_bound_execution_identity(
            args, controller, root, workflow_root, lease, rows[0],
            authority_secret=authority_secret,
        )
        rows = controller.active_tasks()
    if len(rows) != 1 or rows[0].get("state") not in {"launched", "running"}:
        return None
    record = _herdr_session_record(root, task_id)
    if not isinstance(record, Mapping) or not isinstance(record.get("binding"), Mapping):
        # Identity-pending recovery has its own stricter signed path.
        return None
    if record.get("status") == "expired_execution":
        # A crash may happen after the authenticated Herdr/ledger tombstone
        # commits and before the controller clears its active checkpoint row.
        # Only the full signed receipt verifier may admit that replay.
        snapshot = _bound_execution_expiry_snapshot(
            args, controller, root, workflow_root, lease, task_id,
            authority_secret=authority_secret,
        )

        def commit_revoked_replay() -> None:
            latest = _bound_execution_expiry_snapshot(
                args, controller, root, workflow_root, lease, task_id,
                authority_secret=authority_secret,
            )
            if (
                latest.get("contract") != snapshot.get("contract")
                or latest.get("binding") != snapshot.get("binding")
                or latest.get("deadline_epoch") != snapshot.get("deadline_epoch")
                or latest.get("prior_controller_state") != snapshot.get("prior_controller_state")
            ):
                raise ValueError("bound execution changed during expiry disposition")
            _commit_expired_bound_execution(
                root, workflow_root, task_id, latest,
                authority_secret=authority_secret,
            )

        return controller.expire_bound_execution_task(
            task_id, str(snapshot["contract"].get("claim_id") or ""),
            str(snapshot["contract"].get("launch_id") or ""),
            str(snapshot["binding"].get("session_id") or ""),
            commit_expiration=commit_revoked_replay, lease=lease,
            expected_checkpoint_sha256=str(
                snapshot["prior_controller_state"].get("checkpoint_sha256") or ""
            ),
        )
    if (
        str(record.get("status") or "") not in {"launched", "running"}
        or record.get("result") not in (None, {})
    ):
        return None
    channel = record.get("return_channel")
    binding = record.get("binding")
    if not isinstance(channel, Mapping) or not isinstance(binding, Mapping):
        raise ValueError("bound execution identity or return channel is unavailable")
    launch_id = str(record.get("launch_id") or "")
    contract_path = Path(str(channel.get("contract_path") or "")).expanduser()
    expected_path = _runtime_launch_dir(root, workflow_root, launch_id) / "return.contract.json"
    if (
        not launch_id or contract_path.is_symlink()
        or contract_path.resolve() != expected_path.resolve() or not contract_path.is_file()
    ):
        raise ValueError("bound launch contract path is not canonical")
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    if not isinstance(contract, Mapping):
        raise ValueError("bound launch contract is malformed")
    _verify_return_contract_binding(
        contract, expected_path, task_id, record,
        root=root, authority_secret=authority_secret,
    )
    expected_binding = {
        "root": str(contract.get("workspace_root") or ""),
        "task_id": str(contract.get("task_id") or ""),
        "claim_id": str(contract.get("claim_id") or ""),
        "lease_id": str(contract.get("lease_id") or ""),
        "launch_id": str(contract.get("launch_id") or ""),
        "provider": str(contract.get("provider") or ""),
    }
    if any(not expected or str(binding.get(field) or "") != expected
           for field, expected in expected_binding.items()):
        raise ValueError("provider session binding differs from the signed return contract")
    record_pane_id = record.get("pane_id")
    if not str(binding.get("pane_id") or "") or (
        record_pane_id not in (None, "")
        and str(record_pane_id) != str(binding.get("pane_id") or "")
    ):
        raise ValueError("provider session pane identity differs from its durable binding")
    limits = execution_limits_backend.parse_limits(contract.get("execution_limits"))
    if limits is None:
        return None
    snapshot = _bound_execution_expiry_snapshot(
        args, controller, root, workflow_root, lease, task_id,
        authority_secret=authority_secret,
        require_budget=False,
        require_pristine=False,
    )
    deadline = snapshot.get("deadline_epoch")
    # A canonical, signed unbudgeted launch has no expiry disposition.
    if deadline is None:
        return None
    if time.time() < float(deadline):
        return None
    if (
        snapshot.get("status") != "expired_execution"
        and (
            snapshot["record"].get("result") not in (None, {})
            or _bound_execution_has_pending_result(root, snapshot["contract"])
        )
    ):
        # Leave an inbox submission or result to the ordinary ingestion path;
        # it is never expiry evidence, including after the deadline.
        return None
    snapshot = _bound_execution_expiry_snapshot(
        args, controller, root, workflow_root, lease, task_id,
        authority_secret=authority_secret,
    )
    if snapshot.get("status") != "expired_execution":
        _require_definitively_absent_herdr_pane(str(snapshot["binding"].get("pane_id") or ""))

    def commit() -> None:
        latest = _bound_execution_expiry_snapshot(
            args, controller, root, workflow_root, lease, task_id,
            authority_secret=authority_secret,
        )
        if (
            latest.get("contract") != snapshot.get("contract")
            or latest.get("binding") != snapshot.get("binding")
            or latest.get("deadline_epoch") != snapshot.get("deadline_epoch")
            or latest.get("prior_controller_state") != snapshot.get("prior_controller_state")
        ):
            raise ValueError("bound execution changed during expiry disposition")
        proposed_disposition = _bound_execution_expiry_disposition(
            latest["contract"], latest["binding"],
            prior_controller_state=latest["prior_controller_state"],
            authority_secret=authority_secret,
        )
        verified_disposition = _verify_bound_execution_expiry_disposition(
            proposed_disposition, latest["contract"], latest["binding"],
            authority_secret=authority_secret,
        )
        if dict(verified_disposition) != proposed_disposition:
            raise ValueError("proposed bound execution expiry receipt changed during verification")
        latest = {**latest, "proposed_expiry_disposition": proposed_disposition}
        _commit_expired_bound_execution(
            root, workflow_root, task_id, latest,
            authority_secret=authority_secret,
        )

    return controller.expire_bound_execution_task(
        task_id, str(snapshot["contract"].get("claim_id") or ""),
        str(snapshot["contract"].get("launch_id") or ""),
        str(snapshot["binding"].get("session_id") or ""),
        commit_expiration=commit, lease=lease,
        expected_checkpoint_sha256=str(
            snapshot["prior_controller_state"].get("checkpoint_sha256") or ""
        ),
    )
