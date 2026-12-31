"""Controller lifecycle (start, resume, supervise, status, rotate, stop) and stepping."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import dataclasses
import datetime as dt
import hashlib
import hmac
import io
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping
import uuid
from agentflow import beads as beads_backend
from agentflow import checkpoint as checkpoint_backend
from agentflow import controller as controller_backend
from agentflow import execution as execution_backend
from agentflow import execution_limits as execution_limits_backend
from agentflow import guidance as guidance_backend
from agentflow import herdr as herdr_backend
from agentflow import model_policy as model_policy_backend
from agentflow import provider_argv as provider_argv_backend
from agentflow import launch_budget as launch_budget_backend
from agentflow import launch_recovery as launch_recovery_backend
from agentflow import reconciliation as reconciliation_backend
from agentflow import session_control as session_control_backend
from agentflow import project_config as project_config_backend
from agentflow import workspace_binding as workspace_binding_backend

from agentflow.commands.common import (
    _agentflow_metadata,
    _json_or_status,
    _now,
    _resolve_model_policy,
    _root_arg,
    _slug,
    _state_dir,
    _task_cwd,
)
from agentflow.commands.native import _native_visibility
from agentflow.commands.handoff import _package_handoff_sterile
from agentflow.commands.authority import (
    _accounting_indeterminate,
    _authorize_controller_command,
    _bind_current_controller_sessions,
    _controller_credentials,
    _controller_execution_policy,
    _controller_instance,
    _controller_rotation_packet,
    _controller_session_phase,
    _controller_session_task_class,
    _has_authenticated_causal_herdr_result,
    _herdr_session_record,
    _herdr_state_path,
    _herdr_task_result,
    _launch_task_metadata,
    _legacy_resume_key_path,
    _load_herdr_state,
    _materialize_launch_handoff,
    _persist_claim_identity,
    _read_controller_credentials,
    _read_json_value,
    _read_resume_key,
    _reject_custom_controller_checkpoint,
    _reject_custom_controller_state_path,
    _renew_native_task_leases,
    _require_definitively_absent_herdr_pane,
    _require_external_accounting_storage,
    _resume_key_path,
    _root_acceptance_passed,
    _run_actual_root_preflight,
    _validate_acceptance_results,
    _validate_review_return,
    _workflow_session_records,
    _workspace_binding_path,
)
from agentflow.commands.preidentity import (
    _authenticated_cancelled_preidentity,
    _authenticated_expired_bound_execution,
    _authenticated_rejected_launch,
    _commit_preidentity_cancellation,
    _expire_bound_execution_if_due,
    _preidentity_recovery_snapshot,
    _verify_cancelled_preidentity_continuation,
    _verify_current_ready_continuation_target,
    _verify_no_ready_ack_candidate,
)
from agentflow.commands.herdr import (
    _codex_trust_attention,
    _herdr_diagnostic_text,
    _ingest_submitted_result,
    _launch_action_required,
    _pending_startup_attention,
    _resolve_pending_identity,
    herdr_launch,
)


def _dispatch_via_herdr(
    args: argparse.Namespace, root: Path, cwd: Path, workflow_root: str, lease: controller_backend.Lease,
) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """Build the claim -> preflight -> handoff -> real Herdr launch dispatch callback.

    Returned outcomes are always one of ``running`` (an actual Herdr binding
    was recorded) or ``blocked`` (a terminal controller halt: no exact
    launch route, an unapproved configured-policy route, a failing root preflight,
    or the real Herdr launch failed) -- never a fabricated session or a
    silent skip.
    """

    def dispatch(selected: Mapping[str, Any]) -> Mapping[str, Any]:
        task_id = str(selected.get("task") or selected.get("id") or "")
        claim_id = str(selected.get("claim_id") or "")
        claim_token = str(selected.get("claim_token") or "")
        issue = beads_backend.get_issue(cwd, task_id)
        launch_meta = _launch_task_metadata(issue)
        if not all(launch_meta.get(field) for field in ("provider", "model", "effort", "role")):
            return {"state": "blocked", "session_id": ""}
        requested_transport = str(launch_meta.get("transport") or "")
        if requested_transport and requested_transport != "herdr":
            return {"state": "blocked", "session_id": ""}
        try:
            execution_limits = execution_limits_backend.parse_limits(launch_meta.get("execution_limits"))
            # Projects created before execution policy was introduced may not
            # have an Agentflow config at all (the lifecycle also supports
            # ephemeral test and gitless roots).  Absence gets the safe
            # packaged defaults; an existing malformed config still fails
            # closed instead of being silently ignored.
            root_issue = beads_backend.get_issue(cwd, workflow_root)
            project_config = project_config_backend.load_for_dispatch(cwd)
            configured_transport = project_config_backend.codex_transport(project_config)
            transport = requested_transport or (
                configured_transport if launch_meta["provider"] == "codex" else "herdr"
            )
            codex_worker_timeout_seconds = project_config_backend.codex_worker_timeout_seconds(project_config)
            launch_policy = _controller_execution_policy(
                cwd, root, workflow_root, root_issue=root_issue
            )
            if execution_limits is not None:
                launch_policy = dataclasses.replace(
                    launch_policy,
                    max_attempts_per_task=execution_limits_backend.effective_attempt_limit(
                        launch_policy.max_attempts_per_task, execution_limits,
                    ),
                )
            try:
                current_state = _load_herdr_state(root / ".agentflow/herdr/sessions.json")
            except (OSError, ValueError) as exc:
                raise _accounting_indeterminate(
                    f"Herdr session history is corrupt; root launch accounting is unavailable: {exc}"
                ) from exc
            session_values = _workflow_session_records(
                cwd, root, workflow_root, current_state.get("sessions", {})
            )
            total_attempts, active_workers, expensive_children = execution_backend.summarize_attempts(session_values)
            existing = current_state.get("sessions", {}).get(task_id)
            task_attempt = (
                execution_backend.attempt_count(existing) + 1
                if isinstance(existing, Mapping) else 1
            )
            descendants = beads_backend.root_descendants(cwd, workflow_root)
            planned_tasks = sum(bool(_launch_task_metadata(item)) for item in descendants)
            root_agentflow = _agentflow_metadata(root_issue)
            try:
                baseline = launch_budget_backend.parse(
                    root_agentflow.get(launch_budget_backend.METADATA_KEY)
                )
            except launch_budget_backend.LaunchBaselineError as exc:
                raise _accounting_indeterminate(
                    f"root launch baseline is malformed: {exc}"
                ) from exc
            admission = execution_backend.evaluate_launch(
                policy=launch_policy, model=launch_meta["model"], role=launch_meta["role"],
                task_attempt=task_attempt, total_attempts=total_attempts,
                planned_tasks=max(1, planned_tasks), active_workers=active_workers,
                delegation_depth=int(launch_meta.get("delegation_depth") or 0),
                selective_model=bool(launch_meta.get("selective_model")),
                expensive_execution_children=expensive_children,
                launch_cap=baseline.current_cap if baseline else None,
                controller_selected_model=model_policy_backend.load_policy(
                    _resolve_model_policy(args, root)
                ).controller_selected,
            )
            admission_findings = list(admission.findings)
            if baseline is not None:
                admission_findings.extend(launch_budget_backend.admission_findings(
                    baseline, approach=str(launch_meta.get("approach") or ""),
                ))
            if admission_findings:
                beads_backend.add_comment(
                    cwd, task_id,
                    "agentflow execution admission blocked: "
                    + "; ".join(finding.message for finding in admission_findings),
                )
                return {"state": "blocked", "session_id": ""}
        except execution_backend.AccountingIndeterminate as exc:
            beads_backend.add_comment(
                cwd, task_id,
                "agentflow launch accounting indeterminate: " + exc.finding.message
                + " " + exc.finding.recommendation,
            )
            return {
                "state": "blocked", "session_id": "",
                "accounting_indeterminate": True,
                "reason": exc.finding.message,
            }
        except (project_config_backend.ConfigError, execution_backend.ExecutionPolicyError, ValueError):
            return {"state": "blocked", "session_id": ""}

        # AFREL-030: every spawn is gated by the SAME mandatory root
        # preflight contract the CLI's own `preflight root` command uses,
        # against the REAL full from-bead handoff contract -- title,
        # goal/description, acceptance, boundary, context, checks, and
        # return contract -- not a route-only stub.
        try:
            handoff_path = _materialize_launch_handoff(
                cwd, task_id, launch_meta["provider"], role=launch_meta["role"],
                execution_limits=(execution_limits.to_dict() if execution_limits else None),
                transport=transport,
            )
            execution_root = root
            if launch_meta.get("sterile"):
                sterile_root = _state_dir() / "sterile" / f"{_slug(task_id)}-{uuid.uuid4()}"
                handoff_path = _package_handoff_sterile(handoff_path, sterile_root)
                execution_root = sterile_root.resolve()
        except ValueError:
            return {"state": "blocked", "session_id": ""}
        try:
            handoff = provider_argv_backend.validate_confined_handoff(
                handoff_path, root=execution_root, provider=launch_meta["provider"], task_id=task_id,
            )
            manifest = handoff.manifest
        except provider_argv_backend.ProviderArgvError:
            return {"state": "blocked", "session_id": ""}
        # The graph is the authority for requested limits. Packaging and
        # provider launch consume the typed handoff, so verify that the
        # materialized contract carried the exact graph policy before root
        # preflight or any protected attempt reservation can occur.
        expected_limits = execution_limits.to_dict() if execution_limits else None
        try:
            materialized_limits = execution_limits_backend.parse_limits(
                manifest.get("execution_limits")
            )
        except execution_limits_backend.ExecutionLimitError:
            return {"state": "blocked", "session_id": ""}
        actual_limits = materialized_limits.to_dict() if materialized_limits else None
        if actual_limits != expected_limits:
            return {"state": "blocked", "session_id": ""}
        session_name = f"agentflow-{_slug(task_id)}"
        context_values = tuple(
            str(value) for value in manifest.get("context", [])
            if isinstance(value, str) and not value.startswith(("http://", "https://"))
        )
        required_tools = tuple(str(value) for value in manifest.get("required_tools", []) if isinstance(value, str))
        machine_contract = manifest.get("machine_return_contract")
        acceptance_ids = tuple(
            str(value) for value in (machine_contract.get("acceptance_ids", []) if isinstance(machine_contract, Mapping) else [])
            if str(value)
        )
        if not acceptance_ids:
            return {"state": "blocked", "session_id": ""}
        boundary = str(manifest.get("output_boundary") or "")
        if not boundary:
            return {"state": "blocked", "session_id": ""}
        if not handoff.preflight_sha256:
            return {"state": "blocked", "session_id": ""}
        try:
            _, root_preflight_sha256 = _run_actual_root_preflight(
                root=root, workflow_root=workflow_root, task_id=task_id,
                actor=lease.controller, claim=claim_token or claim_id, lease=lease.token,
                session_name=session_name, provider=launch_meta["provider"],
                role=launch_meta["role"], model=launch_meta["model"], effort=launch_meta["effort"],
                selective_model=bool(launch_meta.get("selective_model")),
                handoff=handoff, execution_root=execution_root,
                provider_transport=transport,
            )
        except ValueError:
            return {"state": "blocked", "session_id": ""}

        # AFREL-030: deliver the persisted handoff to the provider via a
        # bounded prompt -- the actual argv the session receives, not a
        # route-only invocation with no reference to the task at all.
        herdr_ns = argparse.Namespace(
            root=str(root), session_name=session_name, agent_name="",
            task=task_id, claim=claim_token or claim_id, lease=lease.token,
            provider=launch_meta["provider"], role=launch_meta["role"],
            model=launch_meta["model"], effort=launch_meta["effort"],
            session_id="", policy="", state_path="",
            handoff=str(handoff_path), prompt=handoff.instruction,
            handoff_content_sha256=handoff.content_sha256,
            handoff_manifest_sha256=handoff.manifest_sha256,
            handoff_preflight_sha256=handoff.preflight_sha256,
            root_preflight_sha256=root_preflight_sha256,
            acceptance_ids=acceptance_ids,
            dry_run=False, json=True, workflow_root=workflow_root,
            actor=lease.controller,
            execution_root=str(execution_root) if execution_root != root else "",
            selective_model=bool(launch_meta.get("selective_model")),
            execution_limits=execution_limits.to_dict() if execution_limits else None,
            transport=transport,
            _authority_secret=str(getattr(args, "_authority_secret", "") or ""),
            codex_worker_timeout_seconds=codex_worker_timeout_seconds,
        )
        # herdr_launch prints its own diagnostics; the controller's JSON
        # output must be the only thing on stdout (same reasoning as
        # _materialize_launch_handoff above) -- dispatch reads the Herdr
        # state file directly afterward, never herdr_launch's own printout.
        launch_diagnostic = io.StringIO()
        try:
            with redirect_stdout(launch_diagnostic), redirect_stderr(launch_diagnostic):
                launch_exit_code = herdr_launch(herdr_ns)
        except ValueError as exc:
            beads_backend.add_comment(cwd, task_id, f"agentflow provider startup blocked: {exc}")
            return {"state": "blocked", "session_id": ""}
        if launch_exit_code != 0:
            beads_backend.add_comment(
                cwd, task_id,
                "agentflow provider startup failed: " + _herdr_diagnostic_text(
                    launch_diagnostic.getvalue(), redact_values=(str(root),),
                ),
            )
            rejected_record = _herdr_session_record(root, task_id)
            if isinstance(rejected_record, Mapping) and _authenticated_rejected_launch(
                root, workflow_root, task_id,
                authority_secret=str(getattr(args, "_authority_secret", "") or ""),
            ):
                return {
                    "state": "blocked", "session_id": "",
                    "rejected_launch_id": rejected_record["launch_id"],
                }
            return {"state": "blocked", "session_id": ""}
        herdr_state = _load_herdr_state(_herdr_state_path(herdr_ns, root))
        record = herdr_state.get("sessions", {}).get(task_id) or {}
        binding = record.get("binding") if isinstance(record, dict) else None
        session_id = str(binding.get("session_id")) if isinstance(binding, dict) else ""
        state = "identity_pending" if record.get("status") == "identity_pending" else "running"
        return {"state": state, "session_id": session_id}

    return dispatch

def _controller_step_serial(
    args: argparse.Namespace,
    controller: controller_backend.RootController,
    root: Path,
    lease: controller_backend.Lease,
    *,
    operation: str,
) -> tuple[dict[str, Any], bool]:
    """Run exactly one claim/preflight/dispatch/detect/disposition step.

    Returns ``(payload, stop)``. ``stop`` is True once the checkpoint has
    reached a terminal state (GOAL_COMPLETE, USER_ACTION_REQUIRED, a
    per-task block, or an error) -- anything an operator or the calling
    loop should not silently paper over by just trying again immediately.
    It is False only for "still waiting on a live Herdr session, nothing
    new yet" -- the one case AFREL-020's autonomous loop exists to keep
    polling through without a separate manual ``herdr result``/``resume``.
    """
    workflow_root = getattr(args, "workflow_root", "")
    if not workflow_root:
        raise ValueError("--workflow-root is required; controller traversal cannot use task metadata")
    stop_reason = ""
    # AFREL-024: the controller's own --root is authoritative for the
    # Beads workspace. _task_cwd(args) falls back to the process's
    # working directory when no --cwd is given (controller args never
    # carry one) -- using it here let controller state and Beads
    # mutations silently target two different workspaces.
    cwd = root
    root_issue = beads_backend.get_issue(cwd, workflow_root)

    def _payload(result: controller_backend.ResumeResult, reason: str) -> dict[str, Any]:
        return {
            "operation": operation, "ok": True, "root": str(root),
            "controller": lease.controller, "lease": lease.to_dict(),
            "result": result.to_dict(), "stop_reason": reason,
            "workflow_root": workflow_root,
            "session_control": controller.session_ledger(),
        }

    # A durable terminal checkpoint is authoritative. Never inspect or mutate
    # Beads after a repeated-approach/user-action halt merely because another
    # descendant is ready.
    initial_document = controller._load_checkpoint()
    initial_phase = checkpoint_backend.admission_phase(initial_document)
    initial_state = checkpoint_backend.resume_state(initial_document)
    if initial_phase == "terminal":
        result = controller.resume([], lease=lease)
        reason = "GOAL_COMPLETE" if initial_state == "completed" else "USER_ACTION_REQUIRED"
        return _payload(result, reason), True
    if initial_phase == "draining":
        drain_reason = str(initial_document.get("terminal_reason") or "")
        if controller.active_tasks():
            # The router normally sends durable drains through the parallel
            # reconciliation path. Keep direct serial callers closed too.
            return _payload(
                controller.resume([], lease=lease), "DRAINING_AFTER_TASK_FAILURE"
            ), False
        result = controller.halt(
            "blocked",
            drain_reason or "USER_ACTION_REQUIRED: a worker failed while draining",
            lease=lease,
        )
        stop_reason = "USER_ACTION_REQUIRED" if "USER_ACTION_REQUIRED:" in drain_reason else "TASK_BLOCKED"
        return _payload(result, stop_reason), True

    # Step 1: if a task is already in flight, check its REAL Herdr
    # result instead of blindly trusting the stale checkpoint
    # (AFREL-010). Only a matching structured result advances state; a
    # still-running task returns unchanged so a caller can poll safely.
    document = controller._load_checkpoint()
    in_flight_task = str(document.get("task") or "")
    in_flight_state = checkpoint_backend.resume_state(document)
    if in_flight_task and in_flight_task != controller.root and in_flight_state in {
        "claimed_no_session", "running", "launched", "identity_pending",
    }:
        in_flight_issue = beads_backend.get_issue(cwd, in_flight_task)
        in_flight_terminal = str(in_flight_issue.get("status") or "").lower() in reconciliation_backend.TERMINAL
        in_flight_record = _herdr_session_record(root, in_flight_task) or {}
        if in_flight_terminal and not in_flight_record:
            result = controller.halt(
                "blocked",
                f"USER_ACTION_REQUIRED: task {in_flight_task} is terminal in Beads but "
                "has no Herdr lifecycle record; reconcile the lifecycle before continuing",
                lease=lease,
            )
            return _payload(result, "USER_ACTION_REQUIRED"), True
        recovery = launch_recovery_backend.reduce_incomplete_launch(
            in_flight_state, in_flight_record, task_id=in_flight_task,
        )
        if recovery.action == "require_operator":
            result = controller.halt("blocked", recovery.reason, lease=lease)
            response = _payload(result, "USER_ACTION_REQUIRED")
            response["action_required"] = _launch_action_required(
                in_flight_task, in_flight_record, recovery,
            )
            return response, True
        if in_flight_state == "identity_pending" or recovery.action in {
            "poll_identity", "reattach_identity_pending",
        }:
            # AFREL-025: poll the live pane for its now-available
            # provider session identity instead of relaunching.
            _resolve_pending_identity(root, in_flight_task)
            record = _herdr_session_record(root, in_flight_task)
            if isinstance(record, dict) and record.get("status") == "identity_pending":
                attention = _codex_trust_attention(root, in_flight_task)
                if attention:
                    payload = _payload(controller.resume([], lease=lease), "USER_ACTION_REQUIRED")
                    payload["action_required"] = attention
                    return payload, True
                since_raw = str(record.get("identity_pending_since") or "")
                deadline_seconds = float(getattr(args, "identity_deadline", 300.0) or 300.0)
                expired = False
                if since_raw:
                    try:
                        since = dt.datetime.fromisoformat(since_raw)
                        expired = (dt.datetime.now(dt.timezone.utc) - since).total_seconds() >= deadline_seconds
                    except ValueError:
                        expired = False
                if expired:
                    # AFREL-035: an explicit identity deadline reaches a
                    # DURABLE terminal halt -- never a bare
                    # LOOP_DEADLINE_EXCEEDED loop-exit that leaves the
                    # checkpoint non-terminal with the pane/lease
                    # stranded, and never a relaunch while the pane may
                    # still be live (the reservation's own collision
                    # check keeps blocking that regardless).
                    active = controller.active_tasks()
                    if (
                        len(active) != 1
                        or active[0].get("task") != in_flight_task
                        or active[0].get("state") != "identity_pending"
                        or active[0].get("session_id")
                    ):
                        raise controller_backend.ControllerError(
                            "identity deadline requires the exact single pending task reservation"
                        )
                    result = controller.begin_identity_pending_drain(
                        in_flight_task, active[0].get("claim_id", ""),
                        f"USER_ACTION_REQUIRED: task {in_flight_task} provider identity never "
                        f"resolved within {deadline_seconds:.0f}s; the Herdr pane may still be "
                        "live -- inspect it directly before any further action, do not relaunch",
                        lease=lease,
                    )
                    return _payload(result, "USER_ACTION_REQUIRED"), True
        # Provider submission is an untrusted inbox. Only this controller
        # path may validate it against the external authority credential and
        # consume the Herdr capability/state transaction.
        ingestion = _ingest_submitted_result(
            root,
            in_flight_task,
            authority_secret=str(getattr(args, "_authority_secret", "") or ""),
        )
        if ingestion.status == "rejected":
            result = controller.halt(
                "blocked",
                f"task {in_flight_task} submitted result rejected: {ingestion.error}",
                lease=lease,
            )
            return _payload(result, "TASK_BLOCKED"), True
        task_result = _herdr_task_result(root, in_flight_task)
        if task_result is None:
            # AFREL-020: still waiting on a live Herdr session -- the
            # autonomous loop keeps polling; a single --once step reports
            # this unchanged so a caller can inspect it safely.
            return _payload(controller.resume([], lease=lease), ""), False
        outcome = str(task_result.get("outcome") or "")
        if outcome == "completed":
            session_record = _herdr_session_record(root, in_flight_task) or {}
            return_channel = session_record.get("return_channel") if isinstance(session_record, Mapping) else None
            if not (
                isinstance(return_channel, Mapping)
                and return_channel.get("acceptance_ids")
                and return_channel.get("state") == "consumed"
            ):
                result = controller.halt(
                    "blocked", f"task {in_flight_task} has no authenticated acceptance disposition", lease=lease,
                )
                return _payload(result, "TASK_BLOCKED"), True
            try:
                acceptance_results = _validate_acceptance_results(
                    task_result.get("acceptance_results"),
                    tuple(str(value) for value in return_channel.get("acceptance_ids", []) if str(value)),
                    {"actor": lease.controller, "approved_waivers": return_channel.get("approved_waivers", [])},
                    beads_cwd=cwd, task_id=in_flight_task,
                )
                review_binding = return_channel.get("contract_binding")
                review = _validate_review_return(
                    task_result,
                    review_binding if isinstance(review_binding, Mapping) else {},
                    outcome,
                )
            except ValueError as exc:
                result = controller.halt(
                    "blocked", f"task {in_flight_task} acceptance disposition rejected: {exc}", lease=lease,
                )
                return _payload(result, "TASK_BLOCKED"), True
            task_issue = beads_backend.get_issue(cwd, in_flight_task)
            already_disposed = str(task_issue.get("status") or "").lower() in {
                "closed", "done", "completed", "cancelled", "canceled",
            }
            if not already_disposed:
                # Idempotent across crash-resume: a retry after a crash
                # between recording disposition and advance() must not
                # re-close an already-closed bead or duplicate the record.
                beads_backend.update_agentflow_metadata(
                    cwd, in_flight_task,
                    {"disposition": {
                        "outcome": outcome, "acceptance_results": acceptance_results,
                        **({"review_verdict": review} if review is not None else {}),
                        "session_id": str(task_result.get("session_id") or ""),
                        "recorded_at": _now(),
                    }},
                )
                beads_backend.close_issue(
                    cwd, in_flight_task, "agentflow: Herdr result completed with recorded evidence",
                    actor=str(document.get("actor") or lease.controller),
                )
            task_class = _controller_session_task_class(task_issue)
            phase = _controller_session_phase(task_issue)
            controller.record_session_event(
                event="completed", task_class=task_class, task=in_flight_task,
                phase=phase, evidence="authenticated Herdr result and acceptance disposition",
                lease=lease,
            )
        else:
            beads_backend.add_comment(
                cwd, in_flight_task, f"agentflow: Herdr result outcome={outcome or 'unknown'}"
            )
            result = controller.halt(
                "blocked", f"task {in_flight_task} Herdr result outcome={outcome or 'unknown'}", lease=lease,
            )
            return _payload(result, "TASK_BLOCKED"), True
        controller.advance(lease=lease)

    # A controller context that crossed its durable task/phase threshold
    # stops only at this safe boundary: no worker is in flight and the result
    # has already been dispositioned.  The next authenticated resume starts a
    # new generation automatically; no transcript or copied message is needed.
    rotation = controller.session_ledger().get("rotation")
    if isinstance(rotation, Mapping) and rotation.get("required"):
        packet, packet_path = _controller_rotation_packet(
            controller, root, workflow_root, lease
        )
        result = controller.resume([], lease=lease)
        payload = _payload(result, "ROTATION_REQUIRED")
        payload["rotation_packet"] = str(packet_path)
        payload["resume_prompt"] = session_control_backend.render_resume_prompt(packet)
        return payload, True

    # Step 2: reconcile any exact-root in-progress work already assigned
    # to this controller that our own checkpoint lost track of
    # (AFREL-021). A crash between the Beads claim and the checkpoint
    # write leaves such work "in_progress" -- no longer ready, so
    # claim_ready() would never surface it again and it would sit
    # undiscoverable. Adopt it instead of claiming something new.
    descendants = beads_backend.root_descendants(cwd, workflow_root)
    selection_checkpoint = controller._load_checkpoint()
    pending_target = str(selection_checkpoint.get("pending_continuation_task") or "")
    requested_target = str(getattr(args, "_continuation_task", "") or "")
    if pending_target and requested_target and pending_target != requested_target:
        raise controller_backend.ControllerError(
            "continuation target differs from the durable pending task"
        )
    continuation_task = pending_target or requested_target
    orphaned = [
        item for item in descendants
        if str(item.get("status") or "").lower() == "in_progress"
        and str(item.get("assignee") or "") == lease.controller
        and not _authenticated_cancelled_preidentity(
            root, workflow_root, str(item.get("id") or ""),
            authority_secret=str(getattr(args, "_authority_secret", "") or ""),
        )
        and not _authenticated_expired_bound_execution(
            root, workflow_root, str(item.get("id") or ""),
            authority_secret=str(getattr(args, "_authority_secret", "") or ""),
        )
        and not _authenticated_rejected_launch(
            root, workflow_root, str(item.get("id") or ""),
            authority_secret=str(getattr(args, "_authority_secret", "") or ""),
        )
    ]
    if orphaned:
        if continuation_task and (
            len(orphaned) != 1 or str(orphaned[0].get("id") or "") != continuation_task
        ):
            raise controller_backend.ControllerError(
                "workflow has in-progress work other than the durable continuation target"
            )
        if continuation_task:
            beads_backend.verify_task_ancestry_and_ownership(
                cwd, orphaned[0], task=continuation_task,
                root=workflow_root, actor=lease.controller,
            )
        claimed = orphaned[0]
    elif continuation_task:
        exact = beads_backend.claim_issue_exact(
            cwd, task=continuation_task, root=workflow_root,
            actor=lease.controller, persist=False,
        )
        claimed = exact.issue
    else:
        claimed = beads_backend.claim_ready(cwd, parent=workflow_root, labels=[], actor=lease.controller)
    stop_reason = ""
    if claimed is not None:
        task_id = str(claimed.get("id") or "")
        existing_meta = claimed.get("metadata")
        existing_agentflow = existing_meta.get("agentflow") if isinstance(existing_meta, Mapping) else None
        existing_claim_id = (
            str(existing_agentflow.get("claim_id") or "")
            if isinstance(existing_agentflow, Mapping) else ""
        )
        existing_claim_token = str(existing_agentflow.get("claim_token") or "") if isinstance(existing_agentflow, Mapping) else ""
        if existing_claim_token == f"{workflow_root}/{task_id}/{lease.controller}" or len(existing_claim_token) < 32:
            existing_claim_token = ""
        identity = beads_backend.ClaimIdentity(
            workflow_root, task_id, lease.controller,
            existing_claim_id or f"{workflow_root}/{task_id}/{lease.controller}",
            existing_claim_token,
        )
        beads_backend.update_agentflow_metadata(
            cwd, task_id,
            {
                "root": workflow_root, "task": task_id, "actor": lease.controller,
                "claim_id": identity.claim_id, "claim_token": identity.token,
            },
        )
        _persist_claim_identity(cwd, beads_backend.ExactClaim(identity, claimed))
        selected = dict(claimed)
        selected.update({
            "root": str(root), "claim_id": identity.claim_id,
            "claim_token": identity.token, "actor": lease.controller,
        })
        if orphaned:
            existing_record = _herdr_session_record(root, task_id)
            if isinstance(existing_record, Mapping):
                recovery = launch_recovery_backend.reduce_incomplete_launch(
                    "claimed_no_session", existing_record, task_id=task_id,
                )
                if recovery.action == "require_operator":
                    # Reconstruct the exact durable claim pointer, then halt
                    # with the shared recovery decision. Never run preflight
                    # or dispatch over an existing incomplete Herdr record.
                    controller.resume([selected], lease=lease)
                    result = controller.halt("blocked", recovery.reason, lease=lease)
                    response = _payload(result, "USER_ACTION_REQUIRED")
                    response["action_required"] = _launch_action_required(
                        task_id, existing_record, recovery,
                    )
                    return response, True
                if recovery.action in {"reattach_identity_pending", "reattach_running"}:
                    dispatch_state = (
                        "identity_pending"
                        if recovery.action == "reattach_identity_pending" else "running"
                    )
                    result = controller.resume(
                        [selected],
                        dispatch=lambda _selected: {
                            "state": dispatch_state,
                            "session_id": recovery.session_id,
                        },
                        lease=lease,
                    )
                    if result.dispatched:
                        controller.record_session_event(
                            event="dispatch", task_class=_controller_session_task_class(claimed),
                            task=task_id, phase=_controller_session_phase(claimed), lease=lease,
                        )
                    return _payload(result, ""), False
        result = controller.resume(
            [selected], dispatch=_dispatch_via_herdr(args, root, cwd, workflow_root, lease), lease=lease,
        )
        if continuation_task:
            args._continuation_task = ""
        action_required: dict[str, str] | None = None
        if result.dispatched:
            controller.record_session_event(
                event="dispatch", task_class=_controller_session_task_class(claimed),
                task=task_id, phase=_controller_session_phase(claimed), lease=lease,
            )
        if result.state == "blocked":
            launch_record = _herdr_session_record(root, task_id)
            if isinstance(launch_record, Mapping) and launch_record.get("status") == "launching":
                recovery = launch_recovery_backend.reduce_incomplete_launch(
                    "claimed_no_session", launch_record, task_id=task_id,
                )
            else:
                recovery = launch_recovery_backend.LaunchRecoveryDecision(action="continue")
            if recovery.action == "require_operator":
                result = controller.halt("blocked", recovery.reason, lease=lease)
                stop_reason = "USER_ACTION_REQUIRED"
                action_required = _launch_action_required(task_id, launch_record, recovery)
            else:
                stop_reason = "TASK_BLOCKED"
        # AFREL-020: a fresh dispatch that is now running/identity_pending
        # is progress, not a stop condition -- the loop keeps polling it.
        stop = bool(stop_reason)
    else:
        # AFREL-022: a passed canonical matrix is necessary but never
        # sufficient -- every root descendant must also be
        # terminal/reconciled. A blocked, deferred, still-claimed, or
        # cyclic descendant means real work remains even with an empty
        # ready queue; that is USER_ACTION_REQUIRED, not GOAL_COMPLETE.
        nonterminal = [
            item for item in descendants
            if str(item.get("status") or "").lower()
            not in {"closed", "done", "completed", "cancelled", "canceled"}
        ]
        if nonterminal:
            titles = "; ".join(
                f"{item.get('title') or item.get('id')} ({item.get('id')})"
                for item in nonterminal[:5]
            )
            result = controller.halt(
                "blocked",
                f"USER_ACTION_REQUIRED: NO_READY_WORK: nonterminal descendant(s) remain with no ready work: {titles}",
                drain_cause_kind="no_ready_work",
                drain_cause_provenance="scheduler_no_ready_work",
                lease=lease,
            )
            stop_reason = "USER_ACTION_REQUIRED"
            stop = True
        elif _root_acceptance_passed(root_issue, beads_cwd=cwd):
            result = controller.complete(reason="GOAL_COMPLETE", lease=lease)
            stop_reason = "GOAL_COMPLETE"
            stop = True
        else:
            # Nothing ready, root not yet accepted, nothing nonterminal
            # outstanding either -- idle. The loop keeps polling (a ready
            # task may appear, or acceptance may be recorded) rather than
            # treating "nothing to do this instant" as done.
            result = controller.resume([], lease=lease)
            stop = False

    response = _payload(result, stop_reason)
    if claimed is not None and action_required:
        response["action_required"] = action_required
    return response, stop

def _controller_step_parallel(
    args: argparse.Namespace,
    controller: controller_backend.RootController,
    root: Path,
    lease: controller_backend.Lease,
    *,
    operation: str,
    policy: execution_backend.ExecutionPolicy,
) -> tuple[dict[str, Any], bool]:
    """Reconcile each live worker, then fill only the remaining policy slots."""
    workflow_root = getattr(args, "workflow_root", "")
    if not workflow_root:
        raise ValueError("--workflow-root is required; controller traversal cannot use task metadata")
    cwd = root
    root_issue = beads_backend.get_issue(cwd, workflow_root)

    def payload(result: controller_backend.ResumeResult, reason: str = "") -> dict[str, Any]:
        return {
            "operation": operation, "ok": True, "root": str(root),
            "controller": lease.controller, "lease": lease.to_dict(),
            "result": result.to_dict(), "stop_reason": reason,
            "workflow_root": workflow_root,
            "session_control": controller.session_ledger(),
        }

    initial = controller._load_checkpoint()
    phase = checkpoint_backend.admission_phase(initial)
    state = checkpoint_backend.resume_state(initial)
    if phase == "terminal":
        legacy_active = controller.active_tasks()
        if not legacy_active:
            result = controller.resume([], lease=lease)
            reason = "GOAL_COMPLETE" if state == "completed" else "USER_ACTION_REQUIRED"
            return payload(result, reason), True
        # A prior parallel-controller release could terminalize the root on
        # one worker's failure while sibling sessions were still running.
        # Reopen only that inconsistent terminal-with-active state as a
        # durable drain; it will never admit another claim.
        controller.begin_draining(
            str(initial.get("terminal_reason") or
                f"previously terminal root state {state} had active workers to reconcile"),
            lease=lease,
        )
        initial = controller._load_checkpoint()
        state = "draining"
        phase = checkpoint_backend.admission_phase(initial)
    draining = phase == "draining"
    drain_reason = str(initial.get("terminal_reason") or "") if draining else ""

    def note_failure(
        task_id: str,
        reason: str,
        *,
        provider_terminal: bool = False,
        authenticated_failure: bool = False,
        failure_launch_id: str = "",
    ) -> controller_backend.ResumeResult:
        nonlocal draining, drain_reason
        cause_kind = "unknown"
        cause_provenance = "controller_unclassified"
        cause_launch = ""
        last_check = ""
        if task_id and authenticated_failure and failure_launch_id:
            cause_kind = "managed_task_failure"
            cause_provenance = "authenticated_task_outcome"
            cause_launch = failure_launch_id
        elif task_id and provider_terminal:
            record = _herdr_session_record(root, task_id)
            launch_id = str(record.get("launch_id") or "") if isinstance(record, Mapping) else ""
            authority_secret = str(getattr(args, "_authority_secret", "") or "")
            signed_retirement = bool(
                launch_id and authority_secret and (
                    _authenticated_rejected_launch(
                        root, workflow_root, task_id, authority_secret=authority_secret,
                    ) or
                    _authenticated_cancelled_preidentity(
                        root, workflow_root, task_id, authority_secret=authority_secret,
                    ) or _authenticated_expired_bound_execution(
                        root, workflow_root, task_id, authority_secret=authority_secret,
                    )
                )
            )
            if signed_retirement:
                cause_kind = "managed_task_failure"
                cause_provenance = "signed_negative_retirement"
                cause_launch = launch_id
                if record.get("status") == "rejected_launch":
                    last_check = f"rejected prelaunch {launch_id} for {task_id}"
        result = controller.begin_draining(
            reason,
            failed_task=task_id if provider_terminal else "",
            cause_kind=cause_kind,
            cause_provenance=cause_provenance,
            cause_task=task_id,
            cause_launch=cause_launch,
            last_check=last_check,
            lease=lease,
        )
        draining = True
        drain_reason = str((result.checkpoint or {}).get("terminal_reason") or reason)
        return result

    # Migrate a v1/v2 single slot before examining or scheduling anything.
    controller.migrate_active_tasks(lease=lease)
    active = controller.active_tasks()
    attention_required: dict[str, str] | None = None
    launch_attention_required: dict[str, str] | None = None
    for entry in list(active):
        task_id = entry["task"]
        session_record = _herdr_session_record(root, task_id) or {}
        recovery = launch_recovery_backend.reduce_incomplete_launch(
            entry["state"], session_record, task_id=task_id,
        )
        if recovery.action == "require_operator":
            note_failure(
                task_id, recovery.reason,
                provider_terminal=recovery.provider_terminal,
            )
            launch_attention_required = _launch_action_required(
                task_id, session_record, recovery,
            )
            continue
        if entry["state"] == "claimed_no_session":
            if recovery.action == "reattach_identity_pending":
                controller.bind_active_task(
                    task_id, session_id="", state="identity_pending", lease=lease,
                )
                entry = next(item for item in controller.active_tasks() if item["task"] == task_id)
            elif recovery.action == "reattach_running":
                controller.bind_active_task(
                    task_id, session_id=recovery.session_id, state="running", lease=lease,
                )
                entry = next(item for item in controller.active_tasks() if item["task"] == task_id)
            else:
                note_failure(task_id, f"USER_ACTION_REQUIRED: task {task_id} has no safe launch recovery action")
                continue

        issue = beads_backend.get_issue(cwd, task_id)
        terminal = str(issue.get("status") or "").lower() in reconciliation_backend.TERMINAL
        if terminal and not session_record:
            note_failure(
                task_id,
                f"USER_ACTION_REQUIRED: task {task_id} is terminal in Beads but has no Herdr lifecycle record",
            )
            continue
        if entry["state"] == "identity_pending":
            _resolve_pending_identity(root, task_id)
            session_record = _herdr_session_record(root, task_id) or {}
            if isinstance(session_record, dict) and session_record.get("status") == "identity_pending":
                attention = _codex_trust_attention(root, task_id)
                if attention:
                    attention_required = attention
                    continue
                since_raw = str(session_record.get("identity_pending_since") or "")
                deadline_seconds = float(getattr(args, "identity_deadline", 300.0) or 300.0)
                expired = False
                if since_raw:
                    try:
                        since = dt.datetime.fromisoformat(since_raw)
                        expired = (dt.datetime.now(dt.timezone.utc) - since).total_seconds() >= deadline_seconds
                    except ValueError:
                        pass
                if expired:
                    reason = (
                        f"USER_ACTION_REQUIRED: task {task_id} provider identity never resolved within "
                        f"{deadline_seconds:.0f}s; inspect the live pane before further action"
                    )
                    active_rows = controller.active_tasks()
                    pending_rows = [row for row in active_rows if row.get("task") == task_id]
                    if (
                        len(pending_rows) == 1
                        and pending_rows[0].get("state") == "identity_pending"
                        and not pending_rows[0].get("session_id")
                    ):
                        result = controller.begin_identity_pending_drain(
                            task_id, pending_rows[0].get("claim_id", ""), reason, lease=lease,
                        )
                        draining = True
                        drain_reason = str((result.checkpoint or {}).get("terminal_reason") or reason)
                    else:
                        note_failure(task_id, reason)
                    continue

        ingestion = _ingest_submitted_result(
            root, task_id, authority_secret=str(getattr(args, "_authority_secret", "") or "")
        )
        if ingestion.status == "rejected":
            reason = f"task {task_id} submitted result rejected: {ingestion.error}"
            beads_backend.add_comment(cwd, task_id, f"agentflow: {reason}")
            note_failure(
                task_id, reason,
                provider_terminal=str(session_record.get("status") or "") in {
                    "completed", "failed", "blocked", "cancelled", "canceled",
                },
            )
            continue
        task_result = _herdr_task_result(root, task_id)
        if task_result is None:
            if str(session_record.get("status") or "") in {
                "completed", "failed", "blocked", "cancelled", "canceled",
            }:
                note_failure(
                    task_id,
                    f"USER_ACTION_REQUIRED: task {task_id} has terminal Herdr state "
                    f"{session_record.get('status')} but no authenticated result",
                    provider_terminal=True,
                )
            continue
        outcome = str(task_result.get("outcome") or "")
        if outcome != "completed":
            beads_backend.add_comment(
                cwd, task_id, f"agentflow: Herdr result outcome={outcome or 'unknown'}"
            )
            terminal_record = _herdr_session_record(root, task_id) or {}
            terminal_channel = terminal_record.get("return_channel") if isinstance(terminal_record, Mapping) else None
            provider_terminal = (
                isinstance(terminal_channel, Mapping)
                and terminal_channel.get("state") == "consumed"
                and str(terminal_record.get("status") or "") in {
                    "completed", "failed", "blocked", "cancelled", "canceled",
                }
            )
            note_failure(
                task_id, f"task {task_id} Herdr result outcome={outcome or 'unknown'}",
                provider_terminal=provider_terminal,
                authenticated_failure=(
                    _has_authenticated_causal_herdr_result(
                        terminal_record, root=root, workflow_root=workflow_root,
                        authority_secret=str(getattr(args, "_authority_secret", "") or ""),
                    )
                    and isinstance(terminal_record.get("result"), Mapping)
                    and str(terminal_record["result"].get("outcome") or "") == outcome
                    and str(terminal_record.get("task_id") or "") == task_id
                    and str(terminal_record.get("root") or "") == str(root)
                    and str(terminal_record.get("workflow_root") or "") == workflow_root
                    and isinstance(terminal_record.get("binding"), Mapping)
                    and str(terminal_record["binding"].get("task_id") or "") == task_id
                    and str(terminal_record["binding"].get("root") or "") == str(root)
                    and str(terminal_record["binding"].get("launch_id") or "")
                    == str(terminal_record.get("launch_id") or "")
                ),
                failure_launch_id=str(terminal_record.get("launch_id") or ""),
            )
            continue
        # Ingestion atomically changes the channel from issued to consumed;
        # re-read the durable record rather than validating a stale snapshot.
        session_record = _herdr_session_record(root, task_id) or {}
        channel = session_record.get("return_channel") if isinstance(session_record, Mapping) else None
        if not (
            isinstance(channel, Mapping)
            and channel.get("acceptance_ids")
            and channel.get("state") == "consumed"
        ):
            reason = f"task {task_id} has no authenticated acceptance disposition"
            beads_backend.add_comment(cwd, task_id, f"agentflow: {reason}")
            note_failure(
                task_id, reason,
                provider_terminal=(
                    isinstance(channel, Mapping)
                    and channel.get("state") == "consumed"
                    and str(session_record.get("status") or "") in {
                        "completed", "failed", "blocked", "cancelled", "canceled",
                    }
                ),
            )
            continue
        try:
            acceptance_results = _validate_acceptance_results(
                task_result.get("acceptance_results"),
                tuple(str(value) for value in channel.get("acceptance_ids", []) if str(value)),
                {"actor": lease.controller, "approved_waivers": channel.get("approved_waivers", [])},
                beads_cwd=cwd, task_id=task_id,
            )
            review_binding = channel.get("contract_binding")
            review = _validate_review_return(
                task_result,
                review_binding if isinstance(review_binding, Mapping) else {},
                outcome,
            )
        except ValueError as exc:
            reason = f"task {task_id} acceptance disposition rejected: {exc}"
            beads_backend.add_comment(cwd, task_id, f"agentflow: {reason}")
            note_failure(
                task_id, reason,
                provider_terminal=str(session_record.get("status") or "") in {
                    "completed", "failed", "blocked", "cancelled", "canceled",
                },
            )
            continue
        already_disposed = str(issue.get("status") or "").lower() in {
            "closed", "done", "completed", "cancelled", "canceled",
        }
        if not already_disposed:
            beads_backend.update_agentflow_metadata(
                cwd, task_id,
                {"disposition": {
                    "outcome": outcome, "acceptance_results": acceptance_results,
                    **({"review_verdict": review} if review is not None else {}),
                    "session_id": str(task_result.get("session_id") or ""), "recorded_at": _now(),
                }},
            )
            beads_backend.close_issue(
                cwd, task_id, "agentflow: Herdr result completed with recorded evidence",
                actor=entry["actor"],
            )
        controller.record_session_event(
            event="completed", task_class=_controller_session_task_class(issue), task=task_id,
            phase=_controller_session_phase(issue),
            evidence="authenticated Herdr result and acceptance disposition", lease=lease,
        )
        controller.complete_active_task(task_id, lease=lease)

    active = controller.active_tasks()
    if draining and not active:
        result = controller.finalize_draining(
            drain_reason or "USER_ACTION_REQUIRED: a worker failed during parallel execution",
            lease=lease,
        )
        stop_reason = "USER_ACTION_REQUIRED" if "USER_ACTION_REQUIRED:" in drain_reason else "TASK_BLOCKED"
        return payload(result, stop_reason), True
    rotation = controller.session_ledger().get("rotation")
    rotation_required = isinstance(rotation, Mapping) and bool(rotation.get("required"))
    if rotation_required:
        if active:
            # Let already-launched workers finish, but do not expand the wave
            # beyond the safe rotation boundary.
            return payload(controller.resume([], lease=lease)), False
        packet, packet_path = _controller_rotation_packet(controller, root, workflow_root, lease)
        result = controller.resume([], lease=lease)
        response = payload(result, "ROTATION_REQUIRED")
        response["rotation_packet"] = str(packet_path)
        response["resume_prompt"] = session_control_backend.render_resume_prompt(packet)
        return response, True

    # Tasks returned as in_progress after a crash can be adopted only from a
    # durable Herdr binding; a claimed_no_session marker above is never retried.
    continuation_dispatched = False
    while (
        not draining and not attention_required and len(active) < policy.max_parallel_workers
        and not continuation_dispatched
    ):
        selection_checkpoint = controller._load_checkpoint()
        pending_target = str(selection_checkpoint.get("pending_continuation_task") or "")
        requested_target = str(getattr(args, "_continuation_task", "") or "")
        if pending_target and requested_target and pending_target != requested_target:
            raise controller_backend.ControllerError(
                "continuation target differs from the durable pending task"
            )
        continuation_task = pending_target or requested_target
        descendants = beads_backend.root_descendants(cwd, workflow_root)
        active_ids = {item["task"] for item in active}
        orphaned = [
            item for item in descendants
            if str(item.get("status") or "").lower() == "in_progress"
            and str(item.get("assignee") or "") == lease.controller
            and str(item.get("id") or "") not in active_ids
            and not _authenticated_cancelled_preidentity(
                root, workflow_root, str(item.get("id") or ""),
                authority_secret=str(getattr(args, "_authority_secret", "") or ""),
            )
            and not _authenticated_expired_bound_execution(
                root, workflow_root, str(item.get("id") or ""),
                authority_secret=str(getattr(args, "_authority_secret", "") or ""),
            )
            and not _authenticated_rejected_launch(
                root, workflow_root, str(item.get("id") or ""),
                authority_secret=str(getattr(args, "_authority_secret", "") or ""),
            )
        ]
        if orphaned:
            if continuation_task and (
                len(orphaned) != 1 or str(orphaned[0].get("id") or "") != continuation_task
            ):
                raise controller_backend.ControllerError(
                    "workflow has in-progress work other than the durable continuation target"
                )
            if continuation_task:
                beads_backend.verify_task_ancestry_and_ownership(
                    cwd, orphaned[0], task=continuation_task,
                    root=workflow_root, actor=lease.controller,
                )
            claimed = orphaned[0]
            if continuation_task:
                continuation_dispatched = True
        elif continuation_task:
            exact = beads_backend.claim_issue_exact(
                cwd, task=continuation_task, root=workflow_root,
                actor=lease.controller, persist=False,
            )
            claimed = exact.issue
            continuation_dispatched = True
        else:
            claimed = beads_backend.claim_ready(
                cwd, parent=workflow_root, labels=[], actor=lease.controller
            )
        if claimed is None:
            break
        task_id = str(claimed.get("id") or "")
        if not task_id:
            note_failure("", "Beads returned a claimed task without an ID")
            break
        if orphaned:
            existing_record = _herdr_session_record(root, task_id)
            if isinstance(existing_record, Mapping):
                recovery = launch_recovery_backend.reduce_incomplete_launch(
                    "claimed_no_session", existing_record, task_id=task_id,
                )
                adopted = dict(claimed)
                adopted.update({"root": str(root), "actor": lease.controller})
                controller.reserve_active_task(adopted, lease=lease)
                if recovery.action == "require_operator":
                    note_failure(
                        task_id, recovery.reason,
                        provider_terminal=recovery.provider_terminal,
                    )
                    launch_attention_required = _launch_action_required(
                        task_id, existing_record, recovery,
                    )
                    break
                if recovery.action in {"reattach_identity_pending", "reattach_running"}:
                    session_id = recovery.session_id
                    adopted_state = (
                        "identity_pending"
                        if recovery.action == "reattach_identity_pending" else "running"
                    )
                    controller.bind_active_task(
                        task_id, session_id=session_id, state=adopted_state, lease=lease,
                    )
                    active = controller.active_tasks()
                    continue
                # A lifecycle record exists but has no recognized committed
                # recovery transition. Preserve the reservation and fail closed.
                note_failure(
                    task_id,
                    f"USER_ACTION_REQUIRED: orphaned task {task_id} has an unrecognized Herdr "
                    "recovery state; inspect lifecycle before retrying",
                )
                launch_attention_required = _launch_action_required(
                    task_id, existing_record,
                    launch_recovery_backend.LaunchRecoveryDecision(
                        action="require_operator",
                        reason=f"USER_ACTION_REQUIRED: orphaned task {task_id} has an unrecognized Herdr recovery state",
                    ),
                )
                break

        metadata = claimed.get("metadata")
        agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
        agentflow = agentflow if isinstance(agentflow, Mapping) else {}
        existing_claim_id = str(agentflow.get("claim_id") or "")
        existing_claim_token = str(agentflow.get("claim_token") or "")
        if existing_claim_token == f"{workflow_root}/{task_id}/{lease.controller}" or len(existing_claim_token) < 32:
            existing_claim_token = ""
        identity = beads_backend.ClaimIdentity(
            workflow_root, task_id, lease.controller,
            existing_claim_id or f"{workflow_root}/{task_id}/{lease.controller}",
            existing_claim_token,
        )
        beads_backend.update_agentflow_metadata(
            cwd, task_id,
            {"root": workflow_root, "task": task_id, "actor": lease.controller,
             "claim_id": identity.claim_id, "claim_token": identity.token},
        )
        _persist_claim_identity(cwd, beads_backend.ExactClaim(identity, claimed))
        selected = dict(claimed)
        selected.update({
            "root": str(root), "claim_id": identity.claim_id,
            "claim_token": identity.token, "actor": lease.controller,
        })
        # This atomic reservation precedes all handoff/preflight/provider work.
        controller.reserve_active_task(selected, lease=lease)
        if continuation_task:
            args._continuation_task = ""
        dispatched = _dispatch_via_herdr(args, root, cwd, workflow_root, lease)(selected)
        session_id = str(dispatched.get("session_id") or "")
        dispatch_state = str(dispatched.get("state") or "")
        if dispatch_state == "blocked" or (not session_id and dispatch_state != "identity_pending"):
            launch_record = _herdr_session_record(root, task_id) or {}
            launch_status = str(launch_record.get("status") or "") if isinstance(launch_record, Mapping) else ""
            if launch_status == "launching":
                recovery = launch_recovery_backend.reduce_incomplete_launch(
                    "claimed_no_session", launch_record, task_id=task_id,
                )
            else:
                recovery = launch_recovery_backend.LaunchRecoveryDecision(action="continue")
            if recovery.action == "require_operator":
                note_failure(
                    task_id, recovery.reason,
                    provider_terminal=recovery.provider_terminal,
                )
                launch_attention_required = _launch_action_required(
                    task_id, launch_record, recovery,
                )
            else:
                note_failure(
                    task_id, f"task {task_id} failed preflight or provider launch",
                    provider_terminal=(
                        not launch_record
                        or launch_status in {"failed", "blocked", "cancelled", "canceled", "rejected_launch"}
                    ),
                )
            break
        dispatch_state = dispatch_state if dispatch_state in {"running", "launched", "identity_pending"} else "running"
        result = controller.bind_active_task(
            task_id, session_id=session_id, state=dispatch_state, lease=lease,
        )
        controller.record_session_event(
            event="dispatch", task_class=_controller_session_task_class(claimed), task=task_id,
            phase=_controller_session_phase(claimed), lease=lease,
        )
        active = controller.active_tasks()

    active = controller.active_tasks()
    if active:
        result = controller.resume([], lease=lease)
        if attention_required and all(item["state"] == "identity_pending" for item in active):
            response = payload(result, "USER_ACTION_REQUIRED")
            response["action_required"] = attention_required
            return response, True
        if draining and "USER_ACTION_REQUIRED:" in drain_reason and all(
            item["state"] in {"claimed_no_session", "identity_pending"} for item in active
        ):
            # No provider result can be polled for these unresolved identities.
            # Keep them durable and fail closed, but stop the autonomous loop
            # once all trackable sibling sessions have drained.
            response = payload(result, "USER_ACTION_REQUIRED")
            if launch_attention_required:
                response["action_required"] = launch_attention_required
            return response, True
        response = payload(
            result,
            "DRAINING_AFTER_TASK_FAILURE" if draining else "",
        )
        if launch_attention_required:
            response["action_required"] = launch_attention_required
        return response, False
    if draining:
        result = controller.finalize_draining(
            drain_reason or "USER_ACTION_REQUIRED: a worker failed during parallel execution",
            lease=lease,
        )
        stop_reason = "USER_ACTION_REQUIRED" if "USER_ACTION_REQUIRED:" in drain_reason else "TASK_BLOCKED"
        return payload(result, stop_reason), True

    descendants = beads_backend.root_descendants(cwd, workflow_root)
    nonterminal = [
        item for item in descendants
        if str(item.get("status") or "").lower()
        not in {"closed", "done", "completed", "cancelled", "canceled"}
    ]
    if nonterminal:
        titles = "; ".join(
            f"{item.get('title') or item.get('id')} ({item.get('id')})" for item in nonterminal[:5]
        )
        result = controller.halt(
            "blocked", f"USER_ACTION_REQUIRED: NO_READY_WORK: nonterminal descendant(s) remain with no ready work: {titles}",
            drain_cause_kind="no_ready_work",
            drain_cause_provenance="scheduler_no_ready_work",
            lease=lease,
        )
        return payload(result, "USER_ACTION_REQUIRED"), True
    if _root_acceptance_passed(root_issue, beads_cwd=cwd):
        result = controller.complete(reason="GOAL_COMPLETE", lease=lease)
        return payload(result, "GOAL_COMPLETE"), True
    return payload(controller.resume([], lease=lease)), False

def _controller_step(
    args: argparse.Namespace,
    controller: controller_backend.RootController,
    root: Path,
    lease: controller_backend.Lease,
    *,
    operation: str,
) -> tuple[dict[str, Any], bool]:
    workflow_root = getattr(args, "workflow_root", "")
    cwd = root
    with controller.fence(lease):
        failed = _renew_native_task_leases(controller, root, workflow_root)
    if failed:
        result = controller.halt(
            "blocked", "USER_ACTION_REQUIRED: native Beads task claim renewal failed for "
            + ", ".join(failed) + "; launch and result authority are fenced. Inspect live workers before recovery.",
            lease=lease,
        )
        return ({
            "operation": operation, "ok": True, "root": str(root),
            "controller": lease.controller, "lease": lease.to_dict(),
            "result": result.to_dict(), "stop_reason": "USER_ACTION_REQUIRED",
            "workflow_root": workflow_root, "session_control": controller.session_ledger(),
        }, True)
    root_issue = beads_backend.get_issue(cwd, workflow_root) if workflow_root else None
    policy = _controller_execution_policy(cwd, root, workflow_root, root_issue=root_issue)
    document = controller._load_checkpoint()
    expired = _expire_bound_execution_if_due(args, controller, root, lease)
    if expired is not None:
        return ({
            "operation": operation, "ok": True, "root": str(root),
            "controller": lease.controller, "lease": lease.to_dict(),
            "result": expired.to_dict(), "stop_reason": "TASK_BLOCKED",
            "workflow_root": workflow_root,
            "session_control": controller.session_ledger(),
        }, True)
    document = controller._load_checkpoint()
    has_active_collection = bool(document.get("active_tasks"))
    phase = checkpoint_backend.admission_phase(document)
    if phase == "draining" or policy.max_parallel_workers > 1 or has_active_collection:
        return _controller_step_parallel(
            args, controller, root, lease, operation=operation, policy=policy,
        )
    return _controller_step_serial(args, controller, root, lease, operation=operation)

def controller_recover_preidentity(args: argparse.Namespace) -> int:
    return _controller_preidentity_retirement(args, superseded_legacy_scope=False)

def controller_retire_superseded_legacy_preidentity(args: argparse.Namespace) -> int:
    """Retire an authenticated unbudgeted legacy launch after its scope ends."""
    return _controller_preidentity_retirement(args, superseded_legacy_scope=True)

def controller_repair_abandoned_epoch(args: argparse.Namespace) -> int:
    """Repair one explicitly acknowledged abandoned controller epoch gap."""
    return _controller_preidentity_retirement(args, owner_abandoned_epoch=True)

def _controller_preidentity_retirement(
    args: argparse.Namespace, *, superseded_legacy_scope: bool = False,
    owner_abandoned_epoch: bool = False,
) -> int:
    """Retire one exact absent-pane identity-pending launch under its root lease."""
    operation_name = (
        "repair-abandoned-epoch" if owner_abandoned_epoch
        else "retire-superseded-legacy-preidentity" if superseded_legacy_scope
        else "recover-preidentity"
    )
    try:
        _reject_custom_controller_state_path(args)
        _reject_custom_controller_checkpoint(args)
        raw_workflow_root = str(getattr(args, "workflow_root", "") or "")
        workflow_root = raw_workflow_root.strip()
        task_id = str(getattr(args, "task", "") or "")
        launch_id = str(getattr(args, "launch_id", "") or "")
        pane_id = str(getattr(args, "pane_id", "") or "")
        if not workflow_root or workflow_root != raw_workflow_root:
            raise ValueError("--workflow-root is required as an exact Beads root ID")
        if not task_id or not launch_id or not pane_id:
            raise ValueError("--task, --launch-id, and --pane-id are required")
        controller, root = _controller_instance(args)
        with controller.supervisor_lock():
            beads_backend.get_issue(root, workflow_root)
            key_path = _resume_key_path(argparse.Namespace(
                root=str(root), workflow_root=workflow_root, resume_key_file="",
            ))
            _require_external_accounting_storage(key_path, str(root.resolve()))
            if (
                key_path.is_symlink() or key_path.parent.is_symlink()
                or key_path.resolve() != key_path.absolute()
                or not key_path.is_file()
            ):
                raise controller_backend.LeaseConflict(
                    "canonical protected controller credential is unavailable"
                )
            if os.name == "posix" and (
                key_path.stat().st_mode & 0o077 or key_path.parent.stat().st_mode & 0o077
            ):
                raise controller_backend.LeaseConflict(
                    "canonical controller credential permissions are too broad"
                )
            credentials = _read_controller_credentials(key_path)
            raw_credentials = json.loads(key_path.read_text(encoding="utf-8"))
            if (
                not isinstance(raw_credentials, Mapping)
                or raw_credentials.get("schema") != "agentflow.controller_credentials"
                or raw_credentials.get("version") != 2
                or credentials.get("workspace_root") != str(root.resolve())
                or credentials.get("workflow_root") != workflow_root
                or not credentials.get("continuity_id")
                or not credentials.get("authority_secret")
                or not credentials.get("resume_secret")
            ):
                raise controller_backend.LeaseConflict(
                    "canonical controller credential does not authenticate this workflow incarnation"
                )
            state = _read_json_value(str(controller.state_path))
            if not isinstance(state, Mapping):
                raise controller_backend.LeaseConflict("controller state is malformed")
            active = controller._read_lease(state)
            dormant_value = state.get("dormant_lease")
            dormant = controller._read_lease({"lease": dormant_value}) if isinstance(dormant_value, Mapping) else None
            if dormant_value is not None and dormant is None:
                raise controller_backend.LeaseConflict("released controller incarnation record is malformed")
            proof = credentials["resume_secret"]
            preauthenticated_epoch: int | None = None
            for candidate in (active, dormant):
                if (
                    candidate is not None
                    and candidate.root == str(root)
                    and candidate.controller == controller.controller
                    and candidate.continuity_id == credentials["continuity_id"]
                    and candidate.epoch == int(state.get("epoch", -1))
                    and candidate.verify_resume_proof(proof)
                ):
                    preauthenticated_epoch = candidate.epoch
                    break

            abandoned_epoch = getattr(args, "abandoned_epoch", None)
            expected_state_sha256 = str(getattr(args, "expected_state_sha256", "") or "")
            expected_checkpoint_sha256 = str(getattr(args, "expected_checkpoint_sha256", "") or "")
            expected_contract_sha256 = str(getattr(args, "expected_contract_sha256", "") or "")
            repair_pending = (
                isinstance(state.get("abandoned_epoch_repair"), Mapping)
                or isinstance(state.get("abandoned_epoch_repair_receipt"), Mapping)
            )
            if owner_abandoned_epoch:
                if not bool(getattr(args, "acknowledge_abandoned_epoch", False)):
                    raise ValueError("--acknowledge-abandoned-epoch is required for this one scoped repair")
                if (
                    isinstance(abandoned_epoch, bool) or not isinstance(abandoned_epoch, int)
                    or abandoned_epoch < 1
                    or any(len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
                           for value in (expected_state_sha256, expected_checkpoint_sha256,
                                         expected_contract_sha256))
                ):
                    raise ValueError("exact abandoned epoch and three lowercase SHA-256 anchors are required")
                if not repair_pending and (
                    active is not None or dormant is not None
                    or state.get("epoch") != abandoned_epoch
                    or state.get("lease") is not None
                    or state.get("dormant_lease") is not None
                ):
                    raise controller_backend.LeaseConflict(
                        "owner repair requires the exact unowned abandoned epoch with no active or dormant lease"
                    )
                if preauthenticated_epoch is None:
                    preauthenticated_epoch = abandoned_epoch

            # Validate all immutable protected evidence before changing a
            # released/legacy lease epoch or writing a cancellation record.
            snapshot = _preidentity_recovery_snapshot(
                controller, root, workflow_root, task_id, launch_id, pane_id,
                authority_secret=credentials["authority_secret"],
                expected_current_epoch=preauthenticated_epoch,
                superseded_legacy_scope=superseded_legacy_scope,
                owner_abandoned_epoch=owner_abandoned_epoch,
            )
            contract = snapshot["contract"]
            if credentials["continuity_id"] != contract.get("continuity_id"):
                raise controller_backend.LeaseConflict(
                    "canonical credential and signed launch continuity do not match"
                )
            if snapshot["record"].get("status") != "cancelled_preidentity":
                _require_definitively_absent_herdr_pane(pane_id)
            if owner_abandoned_epoch:
                raw_contract_sha256 = hashlib.sha256(
                    Path(snapshot["contract_path"]).read_bytes()
                ).hexdigest()
                if raw_contract_sha256 != expected_contract_sha256:
                    raise controller_backend.LeaseConflict(
                        "signed launch contract changed from the explicitly acknowledged snapshot"
                    )
                if not repair_pending and (
                    hashlib.sha256(controller.state_path.read_bytes()).hexdigest()
                    != expected_state_sha256
                    or hashlib.sha256(controller.checkpoint_path.read_bytes()).hexdigest()
                    != expected_checkpoint_sha256
                ):
                    raise controller_backend.LeaseConflict(
                        "controller state or checkpoint changed from the explicitly acknowledged snapshot"
                    )
                if owner_abandoned_epoch and repair_pending:
                    repair_record = state.get("abandoned_epoch_repair")
                    if repair_record is None:
                        repair_record = state.get("abandoned_epoch_repair_receipt")
                    if not isinstance(repair_record, Mapping):
                        raise controller_backend.LeaseConflict("owner-repair retry record is malformed")
                    actual_checkpoint_sha256 = hashlib.sha256(
                        controller.checkpoint_path.read_bytes()
                    ).hexdigest()
                    allowed_checkpoint_sha256 = set()
                    if "abandoned_epoch_repair" in state:
                        allowed_checkpoint_sha256.add(str(repair_record.get("checkpoint_sha256") or ""))
                    retired_checkpoint_sha256 = str(repair_record.get("retired_checkpoint_sha256") or "")
                    if retired_checkpoint_sha256:
                        allowed_checkpoint_sha256.add(retired_checkpoint_sha256)
                    if actual_checkpoint_sha256 not in allowed_checkpoint_sha256:
                        raise controller_backend.LeaseConflict(
                            "checkpoint changed from the exact staged owner-repair transaction"
                        )
                lease = controller.repair_abandoned_epoch(
                    workflow_root=workflow_root, contract=contract,
                    authority_secret=credentials["authority_secret"], resume_proof=proof,
                    abandoned_epoch=abandoned_epoch, acknowledge_abandoned_epoch=True,
                    state_sha256=expected_state_sha256,
                    checkpoint_sha256=expected_checkpoint_sha256,
                    contract_sha256=expected_contract_sha256,
                    persist_credentials=lambda candidate: _controller_credentials(
                        args, candidate, key_path=key_path,
                    ),
                )
                credentials = _read_controller_credentials(key_path)
            elif active is not None:
                if (
                    active.root != str(root) or active.controller != controller.controller
                    or active.epoch != int(state.get("epoch", -1))
                    or active.continuity_id != contract.get("continuity_id")
                    or not active.verify_resume_proof(proof)
                ):
                    raise controller_backend.LeaseConflict("active lease does not match the protected launch")
                lease = controller.authorize(proof)
            elif dormant is not None:
                if (
                    dormant.root != str(root) or dormant.controller != controller.controller
                    or dormant.continuity_id != contract.get("continuity_id")
                    or dormant.epoch != int(state.get("epoch", -1))
                    or dormant.epoch < int(contract.get("lease_epoch", -1))
                ):
                    raise controller_backend.LeaseConflict("released lease does not match the protected launch")
                lease = controller.recover_released_incarnation(
                    workflow_root=workflow_root, contract=contract,
                    authority_secret=credentials["authority_secret"], resume_proof=proof,
                    superseded_legacy_scope=superseded_legacy_scope,
                    persist_credentials=lambda candidate: _controller_credentials(
                        args, candidate, key_path=key_path,
                    ),
                )
                credentials = _read_controller_credentials(key_path)
            else:
                lease = controller.recover_released_incarnation(
                    workflow_root=workflow_root, contract=contract,
                    authority_secret=credentials["authority_secret"], resume_proof=proof,
                    superseded_legacy_scope=superseded_legacy_scope,
                    persist_credentials=lambda candidate: _controller_credentials(
                        args, candidate, key_path=key_path,
                    ),
                )
                credentials = _read_controller_credentials(key_path)

            snapshot = _preidentity_recovery_snapshot(
                controller, root, workflow_root, task_id, launch_id, pane_id,
                authority_secret=credentials["authority_secret"],
                expected_current_epoch=lease.epoch,
                superseded_legacy_scope=superseded_legacy_scope,
                owner_abandoned_epoch=owner_abandoned_epoch,
            )
            def commit_cancellation() -> None:
                current = _preidentity_recovery_snapshot(
                    controller, root, workflow_root, task_id, launch_id, pane_id,
                    authority_secret=credentials["authority_secret"],
                    expected_current_epoch=lease.epoch,
                    superseded_legacy_scope=superseded_legacy_scope,
                    owner_abandoned_epoch=owner_abandoned_epoch,
                )
                if current["contract"] != snapshot["contract"]:
                    raise ValueError("signed launch changed during recovery")
                _commit_preidentity_cancellation(
                    root, workflow_root, task_id, launch_id, pane_id,
                    current["contract"], authority_secret=credentials["authority_secret"],
                    superseded_legacy_scope=superseded_legacy_scope,
                    owner_abandoned_epoch=owner_abandoned_epoch,
                )
            if superseded_legacy_scope:
                result = controller.cancel_superseded_legacy_preidentity_task(
                    task_id, str(snapshot["contract"].get("claim_id") or ""), launch_id,
                    commit_cancellation=commit_cancellation, lease=lease,
                )
            else:
                result = controller.cancel_expired_preidentity_task(
                    task_id, str(snapshot["contract"].get("claim_id") or ""), launch_id,
                    commit_cancellation=commit_cancellation, lease=lease,
                    retirement_reason=("owner_abandoned_epoch" if owner_abandoned_epoch else "expired"),
                    _abandoned_epoch_repair_authority=(
                        {
                            "workflow_root": workflow_root,
                            "task_id": task_id,
                            "claim_id": str(snapshot["contract"].get("claim_id") or ""),
                            "launch_id": launch_id,
                            "contract_sha256": expected_contract_sha256,
                            "authority_secret": credentials["authority_secret"],
                        } if owner_abandoned_epoch else None
                    ),
                )
            payload = {
                "operation": operation_name, "ok": True,
                "root": str(root), "workflow_root": workflow_root,
                "task_id": task_id, "launch_id": launch_id,
                "result": result.to_dict(),
            }
            _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="PREIDENTITY RECOVERY")
            return 0
    except (
        controller_backend.ControllerError, controller_backend.FencedLease,
        beads_backend.BeadsError, herdr_backend.HerdrError,
        OSError, ValueError, KeyError, TypeError, json.JSONDecodeError,
    ) as exc:
        _json_or_status(
            {"operation": operation_name, "ok": False, "error": str(exc)},
            as_json=bool(getattr(args, "json", False)), title="PREIDENTITY RECOVERY FAILED",
        )
        return 2

def _controller_run(args: argparse.Namespace, *, operation: str) -> int:
    try:
        _reject_custom_controller_state_path(args)
        _reject_custom_controller_checkpoint(args)
        raw_workflow_root = str(getattr(args, "workflow_root", "") or "")
        workflow_root = raw_workflow_root.strip()
        if not workflow_root:
            raise ValueError("--workflow-root is required before acquiring a controller lease")
        if workflow_root != raw_workflow_root:
            raise ValueError("--workflow-root must be the exact Beads root ID without surrounding whitespace")
        beads_backend.require_supported_version()
        if operation == "supervise" and bool(getattr(args, "takeover", False)):
            raise ValueError("controller supervise never performs lease takeover")
        if operation == "supervise" and str(getattr(args, "resume_token", "") or ""):
            raise ValueError("controller supervise requires its protected credential file, not --resume-token")
        controller, root = _controller_instance(args)
        acknowledge_no_ready = operation == "resume" and bool(
            getattr(args, "acknowledge_no_ready_halt", False)
        )
        continue_after_preidentity = str(
            getattr(args, "continue_after_cancelled_preidentity", "") or ""
        ) if operation == "resume" else ""
        continue_after_expired = str(
            getattr(args, "continue_after_expired_task", "") or ""
        ) if operation == "resume" else ""
        continue_after_rejected = str(
            getattr(args, "continue_after_rejected_launch", "") or ""
        ) if operation == "resume" else ""
        if sum(bool(value) for value in (continue_after_preidentity, continue_after_expired, continue_after_rejected)) > 1:
            raise ValueError("choose exactly one explicit continuation kind")
        continuation_kind = (
            "rejected_launch" if continue_after_rejected
            else "expired_execution" if continue_after_expired else "cancelled_preidentity"
        )
        continue_cancelled_task = continue_after_rejected or continue_after_expired or continue_after_preidentity
        continue_ready_task = str(getattr(args, "continue_task", "") or "") if operation == "resume" else ""
        if bool(continue_cancelled_task) != bool(continue_ready_task):
            raise ValueError(
                "an explicit continuation task and --continue-task must be supplied together"
            )
        if acknowledge_no_ready and continue_cancelled_task:
            raise ValueError("choose one explicit controller continuation acknowledgement")
        if (acknowledge_no_ready or continue_cancelled_task) and bool(getattr(args, "takeover", False)):
            raise ValueError("--acknowledge-no-ready-halt requires authenticated reattach, not takeover")
        if continue_cancelled_task and getattr(args, "resume_token", ""):
            raise ValueError(
                "explicit continuation requires the canonical protected credential, not --resume-token"
            )

        # Validate the exact Beads root before acquiring a lease or writing
        # protected credentials.  The lock covers every long-running root
        # owner (start/resume/supervise), so an authenticated resume cannot
        # rotate the fencing token out from underneath a live supervisor.
        with controller.supervisor_lock():
            key_path = _resume_key_path(args)
            if continue_cancelled_task:
                canonical_path = _resume_key_path(argparse.Namespace(
                    root=str(_root_arg(args)), workflow_root=workflow_root, resume_key_file="",
                ))
                if key_path != canonical_path:
                    raise ValueError(
                        "cancelled-preidentity continuation requires the canonical controller credential"
                    )
                _require_external_accounting_storage(key_path, str(root.resolve()))
                if (
                    key_path.is_symlink() or key_path.parent.is_symlink()
                    or key_path.resolve() != key_path.absolute() or not key_path.is_file()
                ):
                    raise controller_backend.LeaseConflict("canonical controller credential is unavailable")
                raw_credential = json.loads(key_path.read_text(encoding="utf-8"))
                if not isinstance(raw_credential, Mapping) or (
                    raw_credential.get("schema") != "agentflow.controller_credentials"
                    or raw_credential.get("version") != 2
                ):
                    raise controller_backend.LeaseConflict("canonical controller credential is malformed")
                if os.name == "posix" and (
                    key_path.stat().st_mode & 0o077 or key_path.parent.stat().st_mode & 0o077
                ):
                    raise controller_backend.LeaseConflict("canonical controller credential permissions are too broad")
            beads_backend.get_issue(root, workflow_root)
            if operation == "supervise":
                credentials = _read_controller_credentials(key_path)
                state = (
                    json.loads(controller.state_path.read_text(encoding="utf-8"))
                    if controller.state_path.exists() else {}
                )
                previous = controller._read_lease(state) if isinstance(state, Mapping) else None
                if previous is None:
                    lease = controller.acquire()
                else:
                    if not credentials.get("resume_secret"):
                        raise controller_backend.LeaseConflict(
                            "protected supervisor credential is missing; refusing to take over the existing lease"
                        )
                    if (
                        credentials.get("workspace_root") != str(root.resolve())
                        or credentials.get("workflow_root") != workflow_root
                        or credentials.get("continuity_id") != previous.continuity_id
                        or not credentials.get("authority_secret")
                    ):
                        raise controller_backend.LeaseConflict(
                            "protected supervisor credential is incomplete or belongs to another workflow"
                        )
                    lease = controller.authorize(credentials["resume_secret"])
            else:
                resume_proof = getattr(args, "resume_token", "") or ""
                if not resume_proof:
                    # AFREL-023: protected automatic reattach -- the state
                    # file only stores a hash, never the plaintext proof.
                    resume_proof = _read_resume_key(key_path)
                    legacy = _legacy_resume_key_path(args)
                    if not resume_proof and legacy is not None:
                        resume_proof = _read_resume_key(legacy)
                if acknowledge_no_ready or continue_cancelled_task:
                    state = (
                        json.loads(controller.state_path.read_text(encoding="utf-8"))
                        if controller.state_path.exists() else {}
                    )
                    credentials = _read_controller_credentials(key_path)
                    previous = controller._read_lease(state) if isinstance(state, Mapping) else None
                    if previous is None and continue_cancelled_task and isinstance(state, Mapping):
                        dormant_raw = state.get("dormant_lease")
                        previous = controller._read_lease({"lease": dormant_raw}) if isinstance(dormant_raw, Mapping) else None
                    checkpoint_epoch = controller._load_checkpoint().get("epoch")
                    if (
                        previous is None or previous.root != str(root)
                        or previous.controller != controller.controller
                        or credentials.get("workspace_root") != str(root.resolve())
                        or credentials.get("workflow_root") != workflow_root
                        or credentials.get("continuity_id") != previous.continuity_id
                        or not credentials.get("authority_secret")
                    ):
                        raise controller_backend.LeaseConflict(
                            "explicit controller continuation requires the protected credential "
                            "and exact resumable workflow incarnation"
                        )
                    if continue_cancelled_task:
                        stored_proof = str(credentials.get("resume_secret") or "")
                        if not stored_proof or not hmac.compare_digest(
                            resume_proof.encode("utf-8"), stored_proof.encode("utf-8"),
                        ):
                            raise controller_backend.LeaseConflict(
                                "explicit controller continuation requires its exact canonical protected credential"
                            )
                        continuation_intent = controller.pending_explicit_continuation(
                            workflow_root=workflow_root,
                            cancelled_task=continue_cancelled_task,
                            ready_task=continue_ready_task,
                            authority_secret=credentials["authority_secret"],
                            resume_proof=resume_proof,
                        )
                        state_epoch = int(state.get("epoch", -1))
                        checkpoint_epoch_value = int(checkpoint_epoch or -1)
                        continuation_already_selected = False
                        if continuation_intent is not None:
                            previous_epoch = int(continuation_intent.get("previous_epoch", -1))
                            candidate_epoch = int(continuation_intent.get("epoch", -1))
                            if (
                                state_epoch not in {previous_epoch, candidate_epoch}
                                or checkpoint_epoch_value not in {previous_epoch, candidate_epoch}
                                or (state_epoch == previous_epoch and checkpoint_epoch_value != previous_epoch)
                            ):
                                raise controller_backend.LeaseConflict(
                                    "staged continuation state and checkpoint epochs do not match"
                                )
                            continuation_already_selected = checkpoint_epoch_value == candidate_epoch
                        elif (
                            state_epoch != checkpoint_epoch_value
                            or not previous.verify_resume_proof(resume_proof)
                        ):
                            raise controller_backend.LeaseConflict(
                                "explicit controller continuation requires its exact current protected credential"
                            )
                        # Verify the chosen task before rotating credentials.
                        # A retry after the signed target checkpoint is already
                        # durable may finish the staged transaction without
                        # selecting or dispatching a different task.
                        resolution_authorization_out: dict[str, Any] = {}
                        staged_resolution_authorization = (
                            continuation_intent.get("drain_resolution_authorization")
                            if isinstance(continuation_intent, Mapping) else None
                        )
                        _verify_cancelled_preidentity_continuation(
                            root, workflow_root, continue_cancelled_task,
                            continue_ready_task, controller, previous,
                            authority_secret=credentials["authority_secret"],
                            allow_staged_selection=continuation_already_selected,
                            expected_retirement_kind=continuation_kind,
                            resolution_authorization=staged_resolution_authorization,
                            pending_continuation=continuation_intent,
                            resolution_authorization_out=resolution_authorization_out,
                        )
                        drain_resolution_authorization = resolution_authorization_out.get("authorization")
                        if not isinstance(drain_resolution_authorization, Mapping):
                            raise controller_backend.ControllerError(
                                "continuation verification did not produce its signed cause snapshot"
                            )
                        if continuation_already_selected:
                            lease = controller.authorize_explicit_continuation(
                                workflow_root=workflow_root,
                                cancelled_task=continue_cancelled_task,
                                ready_task=continue_ready_task,
                                authority_secret=credentials["authority_secret"],
                                resume_proof=resume_proof,
                            )
                        else:
                            lease = controller.reattach_for_explicit_continuation(
                                workflow_root=workflow_root,
                                cancelled_task=continue_cancelled_task,
                                ready_task=continue_ready_task,
                                checkpoint_epoch=checkpoint_epoch_value,
                                authority_secret=credentials["authority_secret"],
                                resume_proof=resume_proof,
                                drain_resolution_authorization=drain_resolution_authorization,
                                readiness_verifier=lambda current: _verify_current_ready_continuation_target(
                                    root, workflow_root, continue_ready_task, controller,
                                ),
                                persist_credentials=lambda candidate: _controller_credentials(
                                    args, candidate, key_path=key_path,
                                    expected_resume_secret=resume_proof,
                                    expected_authority_secret=credentials["authority_secret"],
                                ),
                            )
                    else:
                        if not previous.verify_resume_proof(resume_proof):
                            raise controller_backend.LeaseConflict(
                                "explicit no-ready acknowledgement requires its current protected credential"
                            )
                        lease = controller.acquire(
                            takeover=bool(getattr(args, "takeover", False)),
                            resume_proof=resume_proof,
                        )
                else:
                    lease = controller.acquire(
                        takeover=bool(getattr(args, "takeover", False)),
                        resume_proof=resume_proof,
                    )
            _, credentials = _controller_credentials(args, lease, key_path=key_path)
            # Internal-only: never serialized into a handoff, command argv,
            # Herdr state, environment variable, checkpoint, or payload.
            args._authority_secret = credentials["authority_secret"]
            if acknowledge_no_ready:
                ready_task = _verify_no_ready_ack_candidate(root, workflow_root, controller, lease)
                controller.acknowledge_no_ready_halt(
                    workflow_root, ready_task, lease=lease,
                    readiness_verifier=lambda current: _verify_no_ready_ack_candidate(
                        root, workflow_root, controller, current,
                    ),
                )
            if continue_cancelled_task:
                ready_task = continue_ready_task
                if not continuation_already_selected:
                    controller.acknowledge_cancelled_preidentity_halt(
                        workflow_root, continue_cancelled_task, ready_task,
                        authority_secret=credentials["authority_secret"],
                        resolution_authorization=drain_resolution_authorization,
                        lease=lease,
                        readiness_verifier=lambda current: _verify_current_ready_continuation_target(
                            root, workflow_root, ready_task, controller,
                        ),
                    )
                controller.clear_explicit_continuation(
                    workflow_root=workflow_root,
                    cancelled_task=continue_cancelled_task,
                    ready_task=ready_task,
                    authority_secret=credentials["authority_secret"],
                    lease=lease,
                    readiness_verifier=lambda current: _verify_current_ready_continuation_target(
                        root, workflow_root, ready_task, controller,
                    ),
                )
                args._continuation_task = ready_task
            _bind_current_controller_sessions(root, workflow_root, lease)

            # An authenticated resume acknowledges a required safe-boundary
            # rotation.  A supervisor does not silently advance generations.
            rotation = controller.session_ledger().get("rotation")
            if operation == "resume" and isinstance(rotation, Mapping) and rotation.get("required"):
                controller.rotate_session_budget(lease=lease)

            once = bool(getattr(args, "once", False))
            poll_interval = float(getattr(args, "poll_interval", 5.0))
            deadline_seconds = float(getattr(args, "deadline", 3600.0))
            if not math.isfinite(poll_interval) or not 0 < poll_interval <= 60:
                raise ValueError("--poll-interval must be positive and at most 60 seconds for native task renewal")
            if not math.isfinite(deadline_seconds) or deadline_seconds < 0:
                raise ValueError("--deadline must be a non-negative finite number")
            monotonic = getattr(args, "_monotonic", time.monotonic)
            sleep = getattr(args, "_sleep", time.sleep)
            started_at = monotonic()

            def deadline_result() -> int:
                result = controller.mark_incomplete("DEADLINE_EXCEEDED", lease=lease)
                if result.terminal:
                    state = result.state
                    terminal_payload = {
                        "operation": operation,
                        "ok": True,
                        "root": str(root),
                        "controller": lease.controller,
                        "lease": lease.to_dict(),
                        "result": result.to_dict(),
                        "stop_reason": "GOAL_COMPLETE" if state == "completed" else "USER_ACTION_REQUIRED",
                        "workflow_root": workflow_root,
                        "session_control": controller.session_ledger(),
                    }
                    _json_or_status(
                        terminal_payload, as_json=bool(getattr(args, "json", False)),
                        title=f"CONTROLLER {operation.upper()}",
                    )
                    return 0
                payload = {
                    "operation": operation,
                    "ok": False,
                    "status": "INCOMPLETE",
                    "root": str(root),
                    "controller": lease.controller,
                    "lease": lease.to_dict(),
                    "result": result.to_dict(),
                    "stop_reason": "DEADLINE_EXCEEDED",
                    "workflow_root": workflow_root,
                    "session_control": controller.session_ledger(),
                }
                _json_or_status(
                    payload, as_json=bool(getattr(args, "json", False)),
                    title=f"CONTROLLER {operation.upper()} INCOMPLETE",
                )
                return 3

            while True:
                # --deadline 0 is an immediate durable incomplete result, not
                # the default. Check before every step so an expired budget
                # never launches another task after a poll/sleep boundary.
                if monotonic() - started_at >= deadline_seconds:
                    return deadline_result()
                payload, stop = _controller_step(args, controller, root, lease, operation=operation)
                if stop or once:
                    break
                if monotonic() - started_at >= deadline_seconds:
                    return deadline_result()
                sleep(poll_interval)
                lease = controller.heartbeat(lease)
            _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title=f"CONTROLLER {operation.upper()}")
            return 0
    except (
        controller_backend.ControllerError, beads_backend.BeadsError,
        herdr_backend.HerdrError, session_control_backend.SessionControlError,
        OSError, ValueError, json.JSONDecodeError,
    ) as exc:
        payload = {"operation": operation, "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title=f"CONTROLLER {operation.upper()} FAILED")
        return 2

def controller_start(args: argparse.Namespace) -> int:
    return _controller_run(args, operation="start")

def controller_resume(args: argparse.Namespace) -> int:
    return _controller_run(args, operation="resume")

def controller_supervise(args: argparse.Namespace) -> int:
    """Run or explicitly restart one protected, separate-terminal supervisor."""
    return _controller_run(args, operation="supervise")

def controller_status(args: argparse.Namespace) -> int:
    try:
        _reject_custom_controller_state_path(args)
        controller, root = _controller_instance(args)
        state = json.loads(controller.state_path.read_text(encoding="utf-8")) if controller.state_path.exists() else {}
        checkpoint = None
        if controller.checkpoint_path.exists():
            checkpoint = checkpoint_backend.load_checkpoint(controller.checkpoint_path)
        raw_lease = state.get("lease") if isinstance(state.get("lease"), dict) else None
        # AFREL-023: project through Lease.to_dict() -- never the raw
        # on-disk record -- so status can never leak resume_secret_hash (or
        # any other future private field) even by accident.
        lease = controller_backend.Lease.from_dict(raw_lease).to_dict() if raw_lease else None
        payload = {
            "operation": "status",
            "ok": True,
            "root": str(root),
            "controller": controller.controller,
            "lease": lease,
            "checkpoint": checkpoint,
            "state": checkpoint_backend.resume_state(checkpoint) if checkpoint else "idle",
            "session_control": controller.session_ledger(),
        }
        try:
            if project_config_backend.config_path(root).exists():
                config = project_config_backend.load(root)
            else:
                config = project_config_backend.default_data()
            guidance_settings = project_config_backend.guidance_settings(config)
            payload["guidance"] = {
                "strategic_compaction": bool(guidance_settings["strategic_compaction"]),
                "verification": bool(guidance_settings["verification"]),
            }
            if guidance_settings["verification"]:
                payload["verification_guidance"] = guidance_backend.verification_plan(root)
        except project_config_backend.ConfigError as exc:
            payload["guidance"] = {"available": False, "error": str(exc)}
        workflow_root = getattr(args, "workflow_root", "")
        if workflow_root:
            try:
                descendants = beads_backend.root_descendants(root, workflow_root)
                herdr_state = _load_herdr_state(root / ".agentflow/herdr/sessions.json")
                sessions = herdr_state.get("sessions")
                if isinstance(sessions, Mapping) and isinstance(checkpoint, Mapping):
                    attention = _pending_startup_attention(checkpoint, sessions)
                    if attention:
                        payload["action_required"] = attention
                payload["lifecycle_reconciliation"] = reconciliation_backend.reconcile(
                    descendants, sessions if isinstance(sessions, Mapping) else {}
                )
            except (beads_backend.BeadsError, OSError, ValueError, json.JSONDecodeError) as exc:
                payload["lifecycle_reconciliation"] = {
                    "schema": "agentflow.lifecycle-reconciliation@1",
                    "ok": False,
                    "available": False,
                    "error": str(exc),
                    "findings": [],
                }
            enumeration = beads_backend.audit_root_descendants(root, workflow_root)
            payload["completion_audit"] = reconciliation_backend.audit_completion(enumeration)
            payload["native_visibility"] = _native_visibility(root, enumeration)
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="CONTROLLER STATUS")
        return 0
    except (
        OSError, ValueError, controller_backend.ControllerError,
        checkpoint_backend.CheckpointError, beads_backend.BeadsError,
    ) as exc:
        payload = {"operation": "status", "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="CONTROLLER STATUS FAILED")
        return 2

def controller_progress(args: argparse.Namespace) -> int:
    """Record task-aware controller progress; halt after a repeated approach."""

    try:
        controller, root, lease = _authorize_controller_command(args)
        current_budget = controller.session_ledger().get("budget")
        current_budget = current_budget if isinstance(current_budget, Mapping) else {}
        budget = session_control_backend.SessionBudget(
            rotate_after_completed_tasks=(
                args.rotate_after_tasks if args.rotate_after_tasks is not None
                else int(current_budget.get("rotate_after_completed_tasks", 4))
            ),
            rotate_after_phases=(
                args.rotate_after_phases if args.rotate_after_phases is not None
                else int(current_budget.get("rotate_after_phases", 2))
            ),
            same_approach_failure_limit=(
                args.same_approach_limit if args.same_approach_limit is not None
                else int(current_budget.get("same_approach_failure_limit", 2))
            ),
        )
        ledger = controller.record_session_event(
            event=args.event, task_class=args.task_class, task=args.task,
            phase=args.phase, approach=args.approach, evidence=args.evidence,
            budget=budget, lease=lease,
        )
        result = None
        if ledger.get("blocked"):
            result = controller.halt(
                "blocked", f"USER_ACTION_REQUIRED: {ledger.get('block_reason')}", lease=lease
            ).to_dict()
        payload = {
            "operation": "progress", "ok": True, "root": str(root),
            "workflow_root": args.workflow_root, "session_control": ledger,
            "result": result,
        }
        _json_or_status(payload, as_json=args.json, title="CONTROLLER PROGRESS")
        return 0
    except (
        controller_backend.ControllerError, session_control_backend.SessionControlError,
        OSError, ValueError, json.JSONDecodeError,
    ) as exc:
        _json_or_status(
            {"operation": "progress", "ok": False, "error": str(exc)},
            as_json=bool(getattr(args, "json", False)), title="CONTROLLER PROGRESS FAILED",
        )
        return 2

def controller_rotate(args: argparse.Namespace) -> int:
    """Create a minimal fresh-chat packet and reset only the context budget."""

    try:
        controller, root, lease = _authorize_controller_command(args)
        packet, packet_path = _controller_rotation_packet(
            controller, root, args.workflow_root, lease
        )
        next_ledger = controller.rotate_session_budget(lease=lease)
        payload = {
            "operation": "rotate", "ok": True, "root": str(root),
            "workflow_root": args.workflow_root, "packet": str(packet_path),
            "resume_prompt": session_control_backend.render_resume_prompt(packet),
            "session_control": next_ledger,
        }
        _json_or_status(payload, as_json=args.json, title="CONTROLLER ROTATION READY")
        return 0
    except (
        controller_backend.ControllerError, beads_backend.BeadsError,
        session_control_backend.SessionControlError, OSError, ValueError,
        json.JSONDecodeError,
    ) as exc:
        _json_or_status(
            {"operation": "rotate", "ok": False, "error": str(exc)},
            as_json=bool(getattr(args, "json", False)), title="CONTROLLER ROTATION FAILED",
        )
        return 2

def controller_stop(args: argparse.Namespace) -> int:
    try:
        _reject_custom_controller_state_path(args)
        _reject_custom_controller_checkpoint(args)
        controller, root = _controller_instance(args)
        with controller.supervisor_lock():
            state = json.loads(controller.state_path.read_text(encoding="utf-8")) if controller.state_path.exists() else {}
            controller_backend.RootController._reject_pending_continuation(state)
            lease_data = state.get("lease") if isinstance(state.get("lease"), dict) else None
            if lease_data is None:
                payload = {"operation": "stop", "ok": True, "root": str(root), "released": False, "status": "idle"}
            else:
                lease = controller_backend.Lease.from_dict(lease_data)
                if lease.owner_id != controller.owner_id:
                    key_path = _resume_key_path(args)
                    proof = getattr(args, "resume_token", "") or ""
                    if not proof and key_path is not None:
                        proof = _read_resume_key(key_path)
                        legacy = _legacy_resume_key_path(args)
                        if not proof and legacy is not None:
                            proof = _read_resume_key(legacy)
                    if not proof:
                        raise controller_backend.DuplicateController(
                            "stopping a live controller requires --resume-token or --resume-key-file"
                        )
                    lease = controller.acquire(resume_proof=proof)
                controller.release(lease)
                payload = {"operation": "stop", "ok": True, "root": str(root), "released": True, "status": "stopped"}
            workspace_binding_backend.remove_controller(
                _workspace_binding_path(), workspace_root=root,
                workflow_root=str(getattr(args, "workflow_root", "") or ""),
            )
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="CONTROLLER STOP")
        return 0
    except (controller_backend.ControllerError, OSError, ValueError, json.JSONDecodeError) as exc:
        payload = {"operation": "stop", "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="CONTROLLER STOP FAILED")
        return 2

def worker_claim(args: argparse.Namespace) -> int:
    try:
        beads_backend.require_supported_version()
        cwd = _task_cwd(args)
        claim = beads_backend.claim_issue_exact(
            cwd,
            task=getattr(args, "task", "") or getattr(args, "task_id", ""),
            root=getattr(args, "root", ""),
            actor=getattr(args, "actor", ""),
            labels=getattr(args, "label", []) or getattr(args, "labels", []),
            claim_id=getattr(args, "claim_id", ""),
            persist=True,
        )
        _persist_claim_identity(cwd, claim)
        payload = {"operation": "claim", "ok": True, **claim.to_dict()}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="EXACT CLAIM")
        return 0
    except (beads_backend.BeadsError, OSError, ValueError) as exc:
        payload = {"operation": "claim", "ok": False, "error": str(exc)}
        if isinstance(exc, beads_backend.ClaimConflict):
            payload.update({"reason": exc.reason, "root": exc.root, "task": exc.task, "actor": exc.actor})
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="EXACT CLAIM FAILED")
        return 2

exact_claim = worker_claim

def controller_approve_waiver(args: argparse.Namespace) -> int:
    """Record an exact waiver authorization through the controller lease."""
    try:
        _reject_custom_controller_state_path(args)
        _reject_custom_controller_checkpoint(args)
        controller, root = _controller_instance(args)
        key_path = _resume_key_path(args)
        proof = str(getattr(args, "resume_token", "") or "") or _read_resume_key(key_path)
        legacy = _legacy_resume_key_path(args)
        if not proof and legacy is not None:
            proof = _read_resume_key(legacy)
        lease = controller.acquire(
            takeover=bool(getattr(args, "takeover", False)), resume_proof=proof,
        )
        _, credentials = _controller_credentials(args, lease, key_path=key_path)
        record = controller.approve_waiver(
            workflow_root=str(args.workflow_root), task=str(args.task),
            acceptance_id=str(args.acceptance_id), approval_ref=str(args.approval_ref),
            approved_by=str(args.approved_by), approved_at=str(args.approved_at or _now()),
            reason=str(args.reason or ""),
            authority_secret=credentials["authority_secret"],
            lease=lease,
        )
        _json_or_status(
            {"operation": "approve-waiver", "ok": True, "root": str(root), "approval": record},
            as_json=bool(getattr(args, "json", False)), title="CONTROLLER WAIVER APPROVED",
        )
        return 0
    except (controller_backend.ControllerError, OSError, ValueError, json.JSONDecodeError) as exc:
        _json_or_status(
            {"operation": "approve-waiver", "ok": False, "error": str(exc)},
            as_json=bool(getattr(args, "json", False)), title="CONTROLLER WAIVER FAILED",
        )
        return 2
