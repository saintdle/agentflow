"""Herdr session launch, submission, result ingestion, and root preflight commands."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import dataclasses
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping
import uuid
from agentflow import beads as beads_backend
from agentflow import controller as controller_backend
from agentflow import execution as execution_backend
from agentflow import execution_limits as execution_limits_backend
from agentflow import herdr as herdr_backend
from agentflow import model_policy as model_policy_backend
from agentflow import cli_compat as cli_compat_backend
from agentflow import events as events_backend
from agentflow import provider_argv as provider_argv_backend
from agentflow import launch_recovery as launch_recovery_backend
from agentflow import review_verdict as review_verdict_backend

from agentflow.commands.common import (
    _bound_acceptance_ids,
    _canonical_json_digest,
    _file_sha256,
    _json_or_status,
    _now,
    _private_atomic_json,
    _provider_command,
    _resolve_model_policy,
    _root_arg,
    _state_dir,
)
from agentflow.commands.handoff import (
    _require_claude_model_switch_hooks,
    _require_claude_model_switch_version,
    _required_skill_pin,
    _validate_sterile_package,
)
from agentflow.commands.authority import (
    _REJECTED_LAUNCH_REASON,
    _acceptance_ids_from_handoff,
    _authority_mac,
    _consumed_outcome_disposition,
    _controller_execution_policy,
    _controller_fence,
    _herdr_session_record,
    _herdr_state_path,
    _herdr_transaction,
    _json_candidates,
    _load_herdr_state,
    _mint_return_channel,
    _private_text,
    _read_any_execution_ledger_entry,
    _reserve_execution_attempt,
    _return_controller_fence,
    _run_actual_root_preflight,
    _safe_evidence,
    _validate_acceptance_results,
    _validate_review_return,
    _verify_execution_snapshot_against_ledger,
    _verify_launch_authority,
    _verify_return_contract_binding,
    preflight_root,
)


HERDR_DIAGNOSTIC_LIMIT = 1200

HERDR_AGENT_OBSERVE_TIMEOUT = 30.0

HERDR_AGENT_POLL_INTERVAL = 0.25

def _herdr_agent_name(preferred_name: str, task_id: str) -> str:
    """Return a stable Herdr-compatible name, including a collision-resistant suffix."""
    source = str(preferred_name or task_id).lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", source).strip("-_")
    if not slug or not ("a" <= slug[0] <= "z"):
        slug = f"agent-{slug}" if slug else "agent"
    suffix = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:8]
    prefix = slug[:23].rstrip("-_") or "agent"
    return f"{prefix}-{suffix}"

def _herdr_launch_command(argv: list[str], script: Path) -> str:
    """Keep terminal input short even while a new shell is in canonical mode."""
    content = "#!/bin/sh\nexec " + provider_argv_backend.pane_command(argv) + "\n"
    command = provider_argv_backend.pane_command(["/bin/sh", str(script)])
    if len(command.encode("utf-8")) >= 1024:
        raise ValueError("Herdr launcher path exceeds the terminal canonical input limit")
    _private_text(script, content)
    return command

def _herdr_created_pane_id(output: str) -> str:
    """Read the pane from Herdr's current workspace-create response schema."""
    for candidate in reversed(_json_candidates(output)):
        result = candidate.get("result") if isinstance(candidate.get("result"), dict) else candidate
        root_pane = result.get("root_pane") if isinstance(result, dict) else None
        pane_id = str(root_pane.get("pane_id") or "") if isinstance(root_pane, dict) else ""
        if pane_id and len(pane_id) <= 256 and not any(ch.isspace() or ord(ch) < 32 for ch in pane_id):
            return pane_id
    raise ValueError("Herdr workspace create did not return result.root_pane.pane_id")

def _herdr_agent_info_present(output: str, *, expected_pane_id: str) -> bool:
    """Accept only an agent observation for the pane selected at launch."""
    if not expected_pane_id:
        return False
    for candidate in reversed(_json_candidates(output)):
        result = candidate.get("result") if isinstance(candidate.get("result"), dict) else candidate
        agent = result.get("agent") if isinstance(result, dict) else None
        if (
            isinstance(result, dict)
            and result.get("type") in {"agent_info", "agent_started"}
            and isinstance(agent, dict)
            and str(agent.get("pane_id") or "") == expected_pane_id
        ):
            return True
    return False

def _herdr_diagnostic_text(value: Any, *, redact_values: Iterable[str] = ()) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = str(value or "")
    text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))", "", text)
    for secret in sorted({str(item) for item in redact_values if str(item)}, key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    text = re.sub(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/-]+=*", r"\1<redacted>", text)
    text = re.sub(
        r"""(?i)(["']?\b[A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD)[A-Z0-9_]*["']?)\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)""",
        r"\1=<redacted>", text,
    )
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "<redacted>", text)
    text = "".join(ch if ch in "\n\t" or ord(ch) >= 32 else " " for ch in text).strip()
    if len(text) > HERDR_DIAGNOSTIC_LIMIT:
        marker = "...[truncated]"
        text = text[:HERDR_DIAGNOSTIC_LIMIT - len(marker)] + marker
    return text

def _herdr_launch_diagnostic(
    result: subprocess.CompletedProcess[str], *, redact_values: Iterable[str] = (),
) -> dict[str, str]:
    diagnostic = {}
    for name in ("stdout", "stderr"):
        value = _herdr_diagnostic_text(getattr(result, name, ""), redact_values=redact_values)
        if value:
            diagnostic[name] = value
    return diagnostic

class IdentityPending(ValueError):
    """A Herdr pane exists but has not yet reported a provider session identity.

    AFREL-025: the real Herdr 0.7.4 ``AgentInfo`` schema permits a null
    ``agent_session`` -- Codex in particular ships no Herdr provider
    integration, so its pane never reports one at all. Treating this as an
    ordinary launch failure lets a caller retry and spawn a second, duplicate
    live pane. This is a distinct signal: the launch succeeded, the pane is
    live, and only the identity is still outstanding.
    """

    def __init__(self, pane_id: str) -> None:
        self.pane_id = pane_id
        super().__init__(f"pane {pane_id!r} is live but has not yet reported a provider session identity")

def _actual_herdr_binding(
    output: str,
    *,
    root: Path,
    task_id: str,
    claim_id: str,
    lease_id: str,
    provider: str,
    launch_id: str,
) -> herdr_backend.HerdrBinding:
    """Parse a real Herdr 0.7.4 ``agent_started``/``agent_info`` response.

    Captured from ``herdr api schema --json`` and live ``herdr agent
    list``/``agent get`` output: the identity Herdr actually reports is
    ``pane_id`` plus ``agent_session`` (the coding agent's own reported
    session id) inside an ``AgentInfo`` object, addressed either directly
    or wrapped in a JSON-RPC-style ``{"id": ..., "result": {...}}`` envelope.
    There is no Herdr-side launch identity (no combined ``--json`` start
    contract exists) -- ``launch_id`` is minted by the caller before spawn
    and persisted in the authenticated Herdr binding, not inferred here.

    Raises ``IdentityPending`` (never a bare failure) when a real pane_id is
    present but ``agent_session`` has not resolved yet.
    """
    pending_pane_id = ""
    for candidate in reversed(_json_candidates(output)):
        result = candidate.get("result") if isinstance(candidate.get("result"), dict) else candidate
        if not isinstance(result, dict) or result.get("type") not in ("agent_started", "agent_info"):
            continue
        agent = result.get("agent")
        if not isinstance(agent, dict):
            continue
        pane_id = str(agent.get("pane_id") or "")
        agent_label = str(agent.get("agent") or "")
        session_info = agent.get("agent_session") if isinstance(agent.get("agent_session"), dict) else {}
        session_id = str(session_info.get("value") or "")
        if not pane_id:
            continue
        if agent_label and agent_label != provider:
            raise ValueError("Herdr agent label does not match the requested provider")
        session_provider = str(session_info.get("agent") or "")
        if session_provider and session_provider != provider:
            raise ValueError("Herdr provider session does not match the requested provider")
        if not session_id:
            pending_pane_id = pending_pane_id or pane_id
            continue
        if not agent_label or not session_provider:
            pending_pane_id = pending_pane_id or pane_id
            continue
        return herdr_backend.HerdrBinding(
            root=str(root), task_id=task_id, claim_id=claim_id, lease_id=lease_id,
            launch_id=launch_id, pane_id=pane_id, provider=provider,
            session_id=session_id, created_at=_now(), launched_at=_now(),
        )
    if pending_pane_id:
        raise IdentityPending(pending_pane_id)
    raise ValueError("Herdr did not return a structured agent identity")

def _resolve_pending_identity(root: Path, task_id: str) -> bool:
    """Poll a live ``identity_pending`` pane for its now-available session id.

    AFREL-025: real re-query via ``herdr agent get <pane_id>`` -- the same
    structured ``agent_info`` schema ``_actual_herdr_binding`` already
    parses -- never a synthetic identity. Returns True once resolved to
    ``launched``; False if still pending (caller retries later; never
    relaunches while the pane is live).
    """
    state_path = root / ".agentflow/herdr/sessions.json"
    if not state_path.exists():
        return False
    herdr = _provider_command("herdr")
    if not herdr:
        return False
    with _herdr_transaction(state_path) as state:
        record = state.get("sessions", {}).get(task_id)
        if not isinstance(record, dict) or record.get("status") != "identity_pending":
            return False
        pane_id = str(record.get("pane_id") or "")
        if not pane_id:
            return False
        try:
            probe = subprocess.run(
                [herdr, "agent", "get", pane_id], capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if probe.returncode:
            return False
        try:
            binding = _actual_herdr_binding(
                probe.stdout or "", root=root, task_id=task_id,
                claim_id=str(record.get("claim_id") or ""),
                lease_id=str(record.get("lease_id") or ""),
                provider=str(record.get("provider") or ""),
                launch_id=str(record.get("launch_id") or ""),
            )
        except (IdentityPending, herdr_backend.HerdrError, ValueError):
            return False
        if binding.pane_id != pane_id:
            return False
        record["binding"] = binding.to_dict()
        record["status"] = "launched"
        record.pop("startup_attention", None)
        record.setdefault("attempts", []).append({
            "attempt": int(record.get("attempt") or 1),
            "launch_id": str(record.get("launch_id") or ""),
            "workflow_root": str(record.get("workflow_root") or ""),
            "status": "launched", "resolved_from": "identity_pending",
        })
        return True

def _codex_trust_attention(root: Path, task_id: str) -> dict[str, str] | None:
    """Detect Codex's project-trust prompt without granting trust or relaunching."""
    record = _herdr_session_record(root, task_id)
    if not isinstance(record, dict) or record.get("status") != "identity_pending" or record.get("provider") != "codex":
        return None
    pane_id = str(record.get("pane_id") or "")
    herdr = _provider_command("herdr")
    if not pane_id or not herdr:
        return None
    try:
        probe = subprocess.run(
            [herdr, "pane", "read", pane_id, "--source", "recent-unwrapped", "--lines", "40", "--format", "text"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    visible = re.sub(r"\s+", " ", probe.stdout or "").casefold()
    if probe.returncode or "do you trust the contents of this directory?" not in visible:
        return None
    attention = {
        "code": "codex_project_trust_required", "pane_id": pane_id,
        "path": str(Path(str(record.get("execution_root") or root)).resolve()),
        "message": "Verify and approve Codex project trust for this exact directory in the live Herdr pane, then resume this controller. Agentflow will not approve trust or relaunch the worker.",
    }
    with _herdr_transaction(root / ".agentflow/herdr/sessions.json") as state:
        current = state.get("sessions", {}).get(task_id)
        if isinstance(current, dict) and current.get("status") == "identity_pending" and current.get("pane_id") == pane_id:
            current["startup_attention"] = attention
    return attention

def _pending_startup_attention(
    checkpoint: Mapping[str, Any], sessions: Mapping[str, Any],
) -> dict[str, str] | None:
    active_rows = checkpoint.get("active_tasks")
    task_ids = [str(item.get("task") or "") for item in active_rows
                if isinstance(item, Mapping)] if isinstance(active_rows, list) else []
    for field in ("in_flight_task", "task"):
        task_id = str(checkpoint.get(field) or "")
        if task_id and task_id != str(checkpoint.get("root") or ""):
            task_ids.append(task_id)
    for task_id in task_ids:
        record = sessions.get(task_id)
        if isinstance(record, Mapping):
            attention = record.get("startup_attention")
            if isinstance(attention, Mapping):
                return {str(key): str(value) for key, value in attention.items()}
            if record.get("status") == "launching":
                decision = launch_recovery_backend.reduce_incomplete_launch(
                    "claimed_no_session", record, task_id=task_id,
                )
                return _launch_action_required(task_id, record, decision)
    return None

def _launch_action_required(
    task_id: str,
    record: Mapping[str, Any] | None,
    decision: launch_recovery_backend.LaunchRecoveryDecision,
) -> dict[str, str]:
    """Project a pure recovery decision into concise operator guidance."""
    if isinstance(record, Mapping):
        attention = record.get("startup_attention")
        if isinstance(attention, Mapping):
            return {str(key): str(value) for key, value in attention.items()}
    observed = record.get("launch_observation") if isinstance(record, Mapping) else None
    pane_id = str(observed.get("pane_id") or "") if isinstance(observed, Mapping) else ""
    ambiguous = (
        isinstance(record, Mapping)
        and str(record.get("launch_outcome") or "").lower() == "ambiguous"
    )
    return {
        "code": "herdr_start_ambiguous" if ambiguous else "incomplete_herdr_launch",
        "task_id": task_id,
        "pane_id": pane_id,
        "message": decision.reason.removeprefix("USER_ACTION_REQUIRED: "),
    }

def _herdr_server_running(herdr: str) -> bool:
    try:
        status = subprocess.run([herdr, "status", "server"], capture_output=True, text=True,
                                timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot inspect Herdr server readiness: {exc}") from exc
    lines = {line.strip() for line in (status.stdout or "").splitlines()}
    if status.returncode or lines & {
        "compatible: no", "endpoint_compatible: no", "private_protocol_compatible: no",
    }:
        raise ValueError("Herdr server status is unavailable or incompatible; inspect `herdr status server`")
    if "status: running" in lines:
        return True
    if "status: not running" in lines:
        return False
    raise ValueError("Herdr server status was not recognized; inspect `herdr status server`")

def _ensure_herdr_server(herdr: str) -> bool:
    """Start a stopped server once; ambiguous status fails closed."""
    if _herdr_server_running(herdr):
        return False
    try:
        subprocess.Popen([herdr, "server"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, start_new_session=(os.name == "posix"))
    except OSError as exc:
        raise ValueError(f"cannot start Herdr server: {exc}") from exc
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if _herdr_server_running(herdr):
            return True
    raise ValueError("Herdr server did not become ready within 8 seconds; inspect `herdr status server`")

def _require_herdr_provider_integration(herdr: str, provider: str) -> None:
    """Fail before Codex launch when Herdr cannot report session identity."""
    if provider != "codex":
        return
    try:
        status = subprocess.run([herdr, "integration", "status"], capture_output=True,
                                text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot inspect Herdr Codex integration: {exc}") from exc
    if status.returncode:
        raise ValueError("cannot inspect Herdr Codex integration; run `herdr integration status`")
    line = next((item.strip() for item in (status.stdout or "").splitlines()
                 if item.strip().startswith("codex:")), "")
    if not (line.startswith("codex: current ") or line == "codex: current"):
        raise ValueError("Herdr Codex integration is not current; inspect `herdr integration status` "
                         "and install it with `herdr integration install codex` before launching")

def _codex_result_schema(
    acceptance_ids: tuple[str, ...],
    review: Mapping[str, Any] | None = None,
    *,
    handoff_sha256: str = "",
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object", "additionalProperties": False,
        "required": ["outcome", "acceptance_results"],
        "properties": {
            "outcome": {"type": "string", "enum": ["completed"]},
            "acceptance_results": {
                "type": "array", "minItems": len(acceptance_ids),
                "maxItems": len(acceptance_ids),
                "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["acceptance_id", "status", "evidence"],
                    "properties": {
                        "acceptance_id": {"type": "string", "enum": list(acceptance_ids)},
                        "status": {"type": "string", "enum": ["passed"]},
                        "evidence": {"type": "string", "minLength": 1},
                        "source": {"type": "string"},
                    },
                },
            },
            "evidence": {"type": "array", "items": {"type": "object"}},
        },
    }
    if review is not None:
        schema["required"] = ["outcome", "acceptance_results", "review"]
        schema["properties"]["review"] = review_verdict_backend.json_schema(
            review, handoff_sha256=handoff_sha256,
        )
    return schema

def _codex_result_candidate(output: str) -> dict[str, Any] | None:
    try:
        candidate = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return None
    if (
        isinstance(candidate, dict)
        and set(candidate).issubset({"outcome", "acceptance_results", "evidence", "review"})
        and candidate.get("outcome") == "completed"
        and isinstance(candidate.get("acceptance_results"), list)
        and isinstance(candidate.get("evidence", []), list)
    ):
        return candidate
    return None

def _codex_skill_inputs(root: Path, manifest: Mapping[str, Any]) -> list[tuple[str, str]]:
    required = tuple(str(value) for value in manifest.get("required_skills", []) if isinstance(value, str))
    resolved = manifest.get("resolved_skills")
    if not isinstance(resolved, list) or len(resolved) != len(required):
        raise ValueError("Codex App Server requires the exact preflight-pinned skill set")
    inputs: list[tuple[str, str]] = []
    for item in resolved:
        if not isinstance(item, Mapping):
            raise ValueError("Codex skill preflight pin is malformed")
        name = str(item.get("name") or "")
        if name not in required or item.get("provider") != "codex":
            raise ValueError("Codex skill preflight pin does not match the requested skill")
        path = Path(str(item.get("entrypoint") or "")).expanduser()
        if path.is_symlink() or not path.is_file():
            raise ValueError("pinned Codex skill entrypoint is unavailable")
        try:
            pin, _ = _required_skill_pin("codex", root, name, path)
        except (OSError, ValueError) as exc:
            raise ValueError("pinned Codex skill package could not be revalidated") from exc
        for field in ("sha256", "entrypoint_sha256", "package_count"):
            if pin.get(field) != item.get(field):
                raise ValueError("pinned Codex skill package changed after preflight")
        inputs.append((name, str(path.resolve())))
    return inputs

def herdr_launch(args: argparse.Namespace) -> int:
    root = _root_arg(args)
    execution_root = root
    workflow_root = getattr(args, "workflow_root", "")
    state_path = _herdr_state_path(args, root)
    try:
        policy = model_policy_backend.load_policy(_resolve_model_policy(args, root))
        provider = getattr(args, "provider", "")
        transport = str(getattr(args, "transport", "herdr") or "herdr")
        if transport != "herdr":
            raise ValueError("transport must be herdr")
        role = getattr(args, "role", "")
        model = getattr(args, "model", "")
        effort = getattr(args, "effort", "")
        selective_model = bool(getattr(args, "selective_model", False))
        route = policy.validate_route(
            provider=provider, role=role, model=model, effort=effort,
            selective=selective_model,
        )
        if not route.ok:
            raise ValueError(route.reason)
        if provider == "copilot":
            raise ValueError(
                "persistent Herdr Copilot actual-model attestation is unsupported: Copilot's "
                "native sessionStart omits the resolved "
                "model, and its local OTel JSONL exporter is writable by the same-UID worker. "
                "Refusing before provider spawn or cost; use a provider runtime with a "
                "controller-verifiable model source or an OS-isolated telemetry collector."
            )
        session_name = getattr(args, "session_name", "") or getattr(args, "name", "")
        task_id = getattr(args, "task", "") or getattr(args, "task_id", "")
        claim_id = getattr(args, "claim", "") or getattr(args, "claim_id", "")
        lease_id = getattr(args, "lease", "") or getattr(args, "lease_id", "")
        if not all((session_name, task_id, claim_id, lease_id, workflow_root, actor := getattr(args, "actor", ""))):
            raise ValueError("session name, task, exact claim, lease, workflow root, and actor are required")

        handoff_path = str(getattr(args, "handoff", "") or "")
        if not handoff_path:
            raise ValueError("authenticated provider launch requires a confined typed handoff")
        execution_root_value = str(getattr(args, "execution_root", "") or "")
        if execution_root_value:
            execution_root = Path(execution_root_value).expanduser().resolve(strict=True)
            packaged_handoff = _validate_sterile_package(execution_root)
            if packaged_handoff.resolve() != Path(handoff_path).expanduser().resolve():
                raise ValueError("sterile execution root does not contain the requested handoff")
        for name in ("handoff_content_sha256", "handoff_manifest_sha256", "handoff_preflight_sha256", "root_preflight_sha256"):
            value = str(getattr(args, name, "") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"authenticated launch requires a pinned {name}")
        typed_handoff: provider_argv_backend.ConfinedHandoff = provider_argv_backend.validate_confined_handoff(
            handoff_path,
            root=execution_root,
            provider=provider,
            task_id=task_id,
            expected_content_sha256=str(getattr(args, "handoff_content_sha256", "") or ""),
            expected_manifest_sha256=str(getattr(args, "handoff_manifest_sha256", "") or ""),
            expected_preflight_sha256=str(getattr(args, "handoff_preflight_sha256", "") or ""),
        )
        if typed_handoff.manifest.get("provider") != provider:
            raise ValueError("handoff provider does not match launch route")
        try:
            execution_limits = execution_limits_backend.parse_limits(
                typed_handoff.manifest.get("execution_limits")
            )
        except execution_limits_backend.ExecutionLimitError as exc:
            raise ValueError(f"invalid structured execution limits: {exc}") from exc
        requested_limits_present = hasattr(args, "execution_limits")
        try:
            requested_execution_limits = (
                execution_limits_backend.parse_limits(getattr(args, "execution_limits"))
                if requested_limits_present else None
            )
        except execution_limits_backend.ExecutionLimitError as exc:
            raise ValueError(f"invalid requested graph execution limits: {exc}") from exc

        def _require_requested_limits_match(handoff: provider_argv_backend.ConfinedHandoff) -> None:
            if not requested_limits_present:
                return
            try:
                current_limits = execution_limits_backend.parse_limits(
                    handoff.manifest.get("execution_limits")
                )
            except execution_limits_backend.ExecutionLimitError as exc:
                raise ValueError(f"invalid structured execution limits: {exc}") from exc
            expected = (
                requested_execution_limits.to_dict()
                if requested_execution_limits is not None else None
            )
            actual = current_limits.to_dict() if current_limits is not None else None
            if actual != expected:
                raise ValueError(
                    "typed handoff execution limits do not match the requested graph policy"
                )

        _require_requested_limits_match(typed_handoff)
        policy_attempt_cap = (
            _controller_execution_policy(root, root, workflow_root).max_attempts_per_task
            if execution_limits is not None else None
        )

        root_preflight_report: dict[str, Any] = {}
        claude_model_switch_version_verified = False

        def _revalidate_contract() -> None:
            nonlocal typed_handoff, root_preflight_report, claude_model_switch_version_verified
            if typed_handoff is None:
                raise ValueError("authenticated provider launch requires a confined typed handoff")
            # Re-read both files while the controller fence is held. The
            # object validated before reservation is only an input hint; argv
            # construction must use a fresh validation immediately before
            # spawn so tampering cannot land in the validation-to-spawn gap.
            typed_handoff = provider_argv_backend.validate_confined_handoff(
                typed_handoff.path,
                root=execution_root,
                provider=provider,
                task_id=task_id,
                expected_content_sha256=typed_handoff.content_sha256,
                expected_manifest_sha256=typed_handoff.manifest_sha256,
                expected_preflight_sha256=typed_handoff.preflight_sha256,
            )
            _require_requested_limits_match(typed_handoff)
            if provider == "claude":
                # Model matching for a persistent Claude session depends on
                # local observations of both native lifecycle events. Recheck
                # known settings at every contract fence so edits between validation and spawn
                # cannot silently remove either controlled hook.
                _require_claude_model_switch_hooks(execution_root, project_root=root)
                if not claude_model_switch_version_verified:
                    _require_claude_model_switch_version()
                    claude_model_switch_version_verified = True
            manifest = typed_handoff.manifest
            machine_contract = manifest.get("machine_return_contract")
            acceptance_ids = tuple(
                str(value) for value in (
                    machine_contract.get("acceptance_ids", [])
                    if isinstance(machine_contract, Mapping) else []
                ) if str(value)
            )
            if not acceptance_ids:
                raise ValueError("authenticated handoff has no acceptance criteria")
            root_preflight_report, current_digest = _run_actual_root_preflight(
                root=root, workflow_root=workflow_root, task_id=task_id, actor=actor,
                claim=claim_id, lease=lease_id, session_name=session_name,
                provider=provider, role=role, model=model, effort=effort,
                selective_model=selective_model,
                handoff=typed_handoff, execution_root=execution_root,
                provider_transport=transport,
            )
            expected_digest = str(getattr(args, "root_preflight_sha256", "") or "")
            if current_digest != expected_digest:
                raise ValueError("authenticated root preflight digest changed before launch")

        def _authorize() -> dict[str, Any]:
            identity = _verify_launch_authority(
                root, task_id, claim_id, lease_id,
                workflow_root=workflow_root, beads_cwd=root, actor=actor,
            )
            if workflow_root:
                try:
                    current_graph_limits = execution_limits_backend.parse_limits(
                        identity.get("_graph_execution_limits")
                    )
                    current_handoff_limits = execution_limits_backend.parse_limits(
                        typed_handoff.manifest.get("execution_limits")
                    )
                except execution_limits_backend.ExecutionLimitError as exc:
                    raise ValueError(f"invalid current graph execution limits: {exc}") from exc
                graph_value = (
                    current_graph_limits.to_dict()
                    if current_graph_limits is not None else None
                )
                handoff_value = (
                    current_handoff_limits.to_dict()
                    if current_handoff_limits is not None else None
                )
                requested_value = (
                    requested_execution_limits.to_dict()
                    if requested_execution_limits is not None else None
                )
                if (
                    requested_limits_present
                    and (graph_value != handoff_value or graph_value != requested_value)
                ) or (
                    not requested_limits_present
                    and graph_value is not None
                    and graph_value != handoff_value
                ):
                    raise ValueError(
                        "current Beads execution limits do not match the requested pinned launch policy"
                    )
            return identity

        identity = _authorize()
        _revalidate_contract()
        if getattr(args, "dry_run", False):
            payload = {
                "operation": "launch", "ok": True, "dry_run": True,
                "launched": False, "root": str(root), "task_id": task_id,
                "claim_id": identity["claim_id"], "lease_id": lease_id,
                "provider": provider, "model": model, "effort": effort,
                "policy": policy.id, "policy_version": f"{policy.id}@{policy.version}",
            }
            _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR LAUNCH PLAN")
            return 0

        authority_secret = str(getattr(args, "_authority_secret", "") or "")
        if not authority_secret:
            raise ValueError(
                "live Herdr launch is controller-owned; start or resume the "
                "workflow root controller instead"
            )
        herdr = _provider_command("herdr")
        resolved_provider = _provider_command(provider)
        if not resolved_provider:
            raise ValueError(f"{provider} executable is unavailable; no attempt was reserved")
        cli_compat_backend.probe_provider(provider, resolved_provider)
        if not herdr:
            raise ValueError("Herdr executable is unavailable; no attempt was reserved")
        cli_compat_backend.probe_herdr(herdr)
        _require_herdr_provider_integration(herdr, provider)
        _ensure_herdr_server(herdr)
        agent_name = _herdr_agent_name(getattr(args, "agent_name", "") or task_id, task_id)
        launch_id = str(uuid.uuid4())
        attempt = 1
        launch_timeout: subprocess.TimeoutExpired | None = None
        launch_timeout_code = "herdr_start_ambiguous"
        launch_timeout_pane_id = ""
        launch_timeout_phase = "agent_start"
        herdr_pane_id = ""
        herdr_submission_started = False
        diagnostic_redactions: list[str] = []
        return_channel: dict[str, Any] | None = None

        def _mark_failed(code: str) -> None:
            with _herdr_transaction(state_path) as state:
                record = state.get("sessions", {}).get(task_id)
                if isinstance(record, dict) and record.get("launch_id") == launch_id:
                    record["status"] = "launching" if herdr_submission_started else "failed"
                    record["error"] = {"code": code}
                    if herdr_submission_started:
                        record["launch_outcome"] = "ambiguous"
                        record["launch_observation"] = {"state": "uncommitted", "pane_id": herdr_pane_id}
                    record.setdefault("attempts", []).append(
                        {"attempt": attempt, "launch_id": launch_id,
                         "workflow_root": workflow_root,
                         "status": "ambiguous" if herdr_submission_started else "failed",
                         "error": record["error"]}
                    )

        def _mark_ambiguous_start(
            exc: subprocess.TimeoutExpired, *, phase: str, pane_id_hint: str = "",
        ) -> tuple[str, str]:
            """Keep a timed-out Herdr operation live and record only observed identity."""
            output = getattr(exc, "stdout", None)
            if output is None:
                output = getattr(exc, "output", None)
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            observation: dict[str, str] = {}
            if isinstance(output, str) and output:
                if phase == "workspace_create":
                    try:
                        observation["pane_id"] = _herdr_created_pane_id(output)
                    except ValueError:
                        pass
                else:
                    try:
                        binding = _actual_herdr_binding(
                            output, root=root, task_id=task_id,
                            claim_id=str(identity["claim_id"]), lease_id=lease_id,
                            provider=provider, launch_id=launch_id,
                        )
                    except IdentityPending as pending:
                        if not pane_id_hint or pending.pane_id == pane_id_hint:
                            observation["pane_id"] = pending.pane_id
                    except (herdr_backend.HerdrError, ValueError):
                        pass
                    else:
                        if not pane_id_hint or binding.pane_id == pane_id_hint:
                            observation.update({
                                "pane_id": binding.pane_id,
                                "session_id": binding.session_id,
                            })
            pane_id = observation.get("pane_id", "") or pane_id_hint
            if pane_id and "pane_id" not in observation:
                observation["pane_id"] = pane_id
            ambiguous_code = (
                "herdr_workspace_create_ambiguous"
                if phase == "workspace_create" else "herdr_start_ambiguous"
            )
            if phase == "workspace_create":
                message = (
                    "Herdr workspace creation timed out; inspect Herdr for a new workspace before "
                    "retrying. Do not relaunch while the creation outcome is uncertain."
                )
            else:
                message = (
                    "Herdr agent start timed out; inspect the Herdr pane/session and verify whether "
                    "provider work started before any retry. Do not relaunch while the outcome is uncertain."
                )
            attention = {
                "code": ambiguous_code,
                "task_id": task_id,
                "launch_id": launch_id,
                "pane_id": pane_id,
                "message": message,
            }
            with _herdr_transaction(state_path) as state:
                record = state.get("sessions", {}).get(task_id)
                if not isinstance(record, dict) or record.get("status") != "launching":
                    raise ValueError("Herdr launch reservation was replaced after start timeout")
                record["launch_outcome"] = "ambiguous"
                record["launch_timeout"] = {
                    "timeout_seconds": exc.timeout,
                    "observed_at": _now(),
                    "phase": phase,
                }
                diagnostic = _herdr_launch_diagnostic(
                    subprocess.CompletedProcess([], 1, stdout=output, stderr=exc.stderr),
                    redact_values=diagnostic_redactions,
                )
                if diagnostic:
                    record["launch_timeout"]["diagnostic"] = diagnostic
                if observation:
                    # This is diagnostic evidence only, not a committed
                    # binding and never authority to ingest a provider result.
                    record["launch_observation"] = {
                        "state": "uncommitted", **observation,
                    }
                record["startup_attention"] = attention
                record.setdefault("attempts", []).append({
                    "attempt": attempt,
                    "launch_id": launch_id,
                    "workflow_root": workflow_root,
                    "status": "ambiguous",
                    "reason": f"{ambiguous_code}_timeout",
                })
            return ambiguous_code, pane_id

        def _mark_ambiguous_identity() -> tuple[str, str]:
            """Keep an accepted pane non-retryable when its identity is untrusted."""
            code = "herdr_identity_ambiguous"
            pane_id = herdr_pane_id
            attention = {
                "code": code,
                "task_id": task_id,
                "launch_id": launch_id,
                "pane_id": pane_id,
                "message": (
                    "Herdr accepted the pane command but its provider identity could not be verified. "
                    "Inspect the pane and session before any retry."
                ),
            }
            with _herdr_transaction(state_path) as state:
                record = state.get("sessions", {}).get(task_id)
                if not isinstance(record, dict) or record.get("status") != "launching":
                    raise ValueError("Herdr launch reservation was replaced after identity mismatch")
                record["launch_outcome"] = "ambiguous"
                if pane_id:
                    record["launch_observation"] = {
                        "state": "uncommitted", "pane_id": pane_id,
                    }
                record["startup_attention"] = attention
                record.setdefault("attempts", []).append({
                    "attempt": attempt,
                    "launch_id": launch_id,
                    "workflow_root": workflow_root,
                    "status": "ambiguous",
                    "reason": "herdr_identity_unverified",
                })
            return code, pane_id

        def _identity_ambiguous_result(
            observed: subprocess.CompletedProcess[str] | None = None,
        ) -> int:
            code, pane_id = _mark_ambiguous_identity()
            if observed is not None:
                with _herdr_transaction(state_path) as state:
                    state["sessions"][task_id]["error"] = {
                        "code": code, "phase": launch_timeout_phase,
                        "exit_code": observed.returncode,
                        "diagnostic": _herdr_launch_diagnostic(
                            observed, redact_values=diagnostic_redactions,
                        ),
                    }
            payload = {
                "operation": "launch", "ok": False, "retryable": False,
                "state_path": str(state_path), "root": str(root),
                "task_id": task_id, "status": "ambiguous",
                "error": {"code": code},
            }
            if pane_id:
                payload["pane_id"] = pane_id
            _json_or_status(
                payload, as_json=bool(getattr(args, "json", False)),
                title="HERDR LAUNCH IDENTITY AMBIGUOUS",
            )
            return 2

        # AFREL-027/AFREL-016: lock order is always controller-then-Herdr.
        # Holding the controller's own lock (fence()) across each
        # check-then-mutate critical section closes the gap where authority
        # was proven, the lock released, and only then the actual
        # reservation/spawn/commit happened -- a concurrent
        # acquire(takeover=True) shares the same lock file and blocks for
        # the duration instead of racing it.
        try:
            # Fix #1: obtain and validate the CURRENT controller lease as a
            # real Lease object under its own fence. _controller_fence yields
            # the on-disk lease it re-verified while holding the controller
            # lock, so ``lease`` is a validated authority -- not the bare
            # ``lease_id`` token string -- and carries the controller name,
            # epoch, and (Fix #3) the incarnation continuity_id the return
            # contract binds to. Invalid or stale authority raises FencedLease
            # here and is turned into a clean CLI failure below, instead of a
            # NameError from referencing an undefined ``lease``.
            with _controller_fence(root, workflow_root, lease_id) as lease:
                # Reservation fencing: re-verify authority immediately
                # before committing the reservation. Authority proven at
                # entry may already have been superseded by a takeover.
                identity = _authorize()
                _revalidate_contract()
                claim_token = str(identity.get("claim_token") or "")
                if not claim_token:
                    raise ValueError("exact claim token is required for an authenticated return channel")
                acceptance_ids = tuple(
                    str(value) for value in getattr(args, "acceptance_ids", ()) if str(value)
                ) or _acceptance_ids_from_handoff(typed_handoff)
                if not acceptance_ids:
                    raise ValueError("authenticated handoff has no acceptance criteria")
                # Do not consume protected retry allowance for a launch that
                # cannot reserve its Herdr task slot. The controller fence is
                # already held, and the Herdr transaction is rechecked below
                # before the reservation is committed.
                with _herdr_transaction(state_path) as state:
                    existing = state.get("sessions", {}).get(task_id)
                    if isinstance(existing, dict) and existing.get("status") != "failed":
                        raise herdr_backend.HerdrError(
                            f"collision: task {task_id!r} has an active or completed Herdr binding"
                        )
                prior_limit_entry = _read_any_execution_ledger_entry(
                    root, workflow_root, task_id, authority_secret=authority_secret,
                )
                limit_entry: Mapping[str, Any] | None = None
                if execution_limits is not None:
                    # Beads is external to the controller lock and may change
                    # after the earlier authorization/preflight. Re-read the
                    # exact claim and its current graph budget immediately
                    # before consuming the protected attempt.
                    identity = _authorize()
                    assert policy_attempt_cap is not None
                    limit_entry = _reserve_execution_attempt(
                        root, workflow_root, task_id,
                        limits=execution_limits,
                        policy_max_attempts=policy_attempt_cap,
                        authority_secret=authority_secret,
                        claim_id=str(identity["claim_id"]), lease_id=lease_id,
                        launch_id=launch_id, controller_id=lease.controller,
                        continuity_id=lease.continuity_id, lease_epoch=lease.epoch,
                    )
                    attempt = int(limit_entry["attempt"])
                elif prior_limit_entry is not None:
                    raise ValueError(
                        "structured execution limits cannot be removed from a task with protected launch history"
                    )
                return_channel = _mint_return_channel(
                    root, workflow_root, task_id=task_id,
                    actor=str(identity.get("actor") or actor),
                    claim_token=claim_token, lease_id=lease_id,
                    launch_id=launch_id, provider=provider,
                    model=model, effort=effort,
                    handoff=typed_handoff, acceptance_ids=acceptance_ids,
                    state_path=state_path, controller_id=lease.controller,
                    lease_epoch=lease.epoch, continuity_id=lease.continuity_id,
                    authority_secret=authority_secret,
                    execution_limits=execution_limits,
                    deadline_epoch=float(limit_entry["deadline_epoch"]) if limit_entry else None,
                    attempt=attempt,
                    max_attempts=int(limit_entry["max_attempts"]) if limit_entry else None,
                    claim_id=str(identity["claim_id"]),
                )
                with _herdr_transaction(state_path) as state:
                    sessions = state.setdefault("sessions", {})
                    existing = sessions.get(task_id)
                    if isinstance(existing, dict):
                        if existing.get("status") != "failed":
                            raise herdr_backend.HerdrError(
                                f"collision: task {task_id!r} has an active or completed Herdr binding"
                            )
                        if limit_entry is None:
                            # Legacy handoffs have no protected retry ledger;
                            # preserve their historical session-derived count.
                            attempt = execution_backend.attempt_count(existing) + 1
                        attempts = list(existing.get("attempts") or [])
                    else:
                        attempts = []
                    if limit_entry is not None and isinstance(existing, dict):
                        # The external ledger is the retry highwater. Session
                        # files may be rolled back independently by the worker.
                        attempts = list(existing.get("attempts") or [])
                    reservation = {
                        "root": str(root), "workflow_root": workflow_root,
                        "task_id": task_id,
                        "claim_id": str(identity["claim_id"]), "lease_id": lease_id,
                        "claim_token_sha256": hashlib.sha256(
                            str(identity.get("claim_token") or "").encode("utf-8")
                        ).hexdigest() if identity.get("claim_token") else "",
                        "provider": provider, "model": model, "effort": effort, "role": role,
                        "selective_model": selective_model,
                        "policy": policy.id, "policy_version": f"{policy.id}@{policy.version}",
                        "herdr_session": session_name, "agent_name": agent_name,
                        "execution_root": str(execution_root),
                        "launch_id": launch_id,
                        "handoff": {
                            "path": str(typed_handoff.path),
                            "content_sha256": typed_handoff.content_sha256,
                            "manifest_sha256": typed_handoff.manifest_sha256,
                            "preflight_sha256": str(getattr(args, "handoff_preflight_sha256", "") or ""),
                            "root_preflight_sha256": str(getattr(args, "root_preflight_sha256", "") or ""),
                        },
                        "root_preflight_report": root_preflight_report,
                        "return_channel": {
                            "contract_path": str(return_channel["contract_path"]),
                            "result_path": str(return_channel["result_path"]),
                            "submission_file": str(return_channel["submission_path"]),
                            "capability_file": str(return_channel["capability_path"]),
                            "capability_sha256": return_channel["capability_digest"],
                            # The provider-visible contract is not authority.
                            # Keep both its canonical digest and the exact
                            # launch snapshot so result ingestion can verify
                            # the file before reading any security-sensitive
                            # field from it.
                            "contract_sha256": return_channel["contract_sha256"],
                            "contract_binding": return_channel["contract"],
                            "state": "issued",
                            "acceptance_ids": list(return_channel["contract"].get("acceptance_ids", [])),
                            "approved_waivers": list(return_channel["contract"].get("approved_waivers", [])),
                        } if return_channel is not None else None,
                        "status": "launching", "result": None, "binding": None,
                        "attempt": attempt, "attempts": attempts,
                    }
                    if limit_entry is not None:
                        reservation.update({
                            "execution_limits": execution_limits.to_dict(),
                            "deadline_epoch": float(limit_entry["deadline_epoch"]),
                            "max_attempts": int(limit_entry["max_attempts"]),
                            "consumed_attempts": attempt,
                            "execution_limit_capabilities": execution_limits_backend.capability_status(
                                execution_limits, enforced=True,
                            ),
                        })
                    sessions[task_id] = reservation
        except controller_backend.FencedLease as exc:
            raise ValueError(f"launch authority revalidation failed before reservation: {exc}") from exc

        if not herdr:
            error_code = "herdr_unavailable"
            launched = None
        elif not resolved_provider:
            error_code = "provider_unavailable"
            launched = None
        else:
            try:
                with _controller_fence(root, workflow_root, lease_id):
                    # Revalidate again immediately before spawn, and hold
                    # the controller lock across the spawn call itself:
                    # committing the reservation and spawning are not the
                    # same instant, and a takeover could otherwise land in
                    # the gap.
                    _authorize()
                    _revalidate_contract()
                    provider_tail = provider_argv_backend.build_confined_argv(
                        provider, model, effort, typed_handoff, command=resolved_provider,
                    )
                    if provider == "claude":
                        # PostModelSwitch does not fire when Claude serves a
                        # single turn through its fallback chain. Override any
                        # configured chain with the exact primary model as the
                        # only fallback. Claude may collapse this duplicate;
                        # either outcome retries/fails on the same model, never
                        # silently serving an unreported different model.
                        try:
                            primary_model = provider_tail[
                                provider_tail.index("--model") + 1
                            ]
                        except (ValueError, IndexError) as exc:
                            raise ValueError(
                                "Claude Herdr argv is missing its exact primary model"
                            ) from exc
                        if primary_model != model:
                            raise ValueError(
                                "Claude Herdr argv primary model does not match the approved route"
                            )
                        provider_tail.extend(["--fallback-model", primary_model])
                    if limit_entry is not None:
                        # The provider argv remains byte-for-byte after the
                        # supervisor separator, preserving model selection and
                        # native attestation hooks. Herdr owns the wrapper PTY;
                        # the supervisor transfers foreground control to the
                        # provider process group and bounds it by the original
                        # absolute task deadline.
                        provider_tail = [
                            sys.executable,
                            str(Path(execution_limits_backend.__file__).resolve()),
                            "--deadline-epoch", str(limit_entry["deadline_epoch"]),
                            "--", *provider_tail,
                        ]
                    safe_env = [
                        # Herdr's daemon can outlive this controller and keep
                        # Python bootstrap paths from an older Agentflow
                        # installation. Let each managed interpreter resolve
                        # the package from its own approved installation.
                        "PYTHONPATH=",
                        "PYTHONHOME=",
                        f"AGENTFLOW_HANDOFF_PATH={typed_handoff.path}",
                        f"AGENTFLOW_RESULT_CONTRACT={return_channel['contract_path']}",
                        f"AGENTFLOW_RESULT_FILE={return_channel['result_path']}",
                        f"AGENTFLOW_SUBMISSION_FILE={return_channel['submission_path']}",
                        f"AGENTFLOW_HERDR_AGENT_NAME={agent_name}",
                        f"AGENTFLOW_TASK_ID={task_id}",
                        # Herdr's daemon can outlive this controller and keep
                        # an older AGENTFLOW_STATE_HOME in its environment.
                        # Pin the managed provider and its lifecycle hooks to
                        # the state root this controller actually uses so
                        # model evidence lands in the spool we verify.
                        f"AGENTFLOW_STATE_HOME={_state_dir().expanduser().resolve()}",
                    ]
                    env_args = sum((["--env", value] for value in safe_env), [])
                    workspace_argv = [
                        herdr, "workspace", "create", "--cwd", str(execution_root),
                        "--label", f"agentflow-{agent_name}", "--no-focus", *env_args,
                    ]
                    diagnostic_redactions = [
                        str(execution_root),
                        *(value.partition("=")[2] for value in safe_env),
                    ]
                    pane_command = _herdr_launch_command(
                        ["env", *safe_env, *provider_tail],
                        Path(return_channel["contract_path"]).with_name("provider-launch.sh"),
                    )
                    try:
                        # Create a dedicated workspace without focusing it.
                        # The returned root pane ID is then passed explicitly;
                        # this avoids targeting whichever pane happens to be
                        # focused in another Herdr client.
                        _authorize()
                        launch_timeout_phase = "workspace_create"
                        workspace_result = subprocess.run(
                            workspace_argv, capture_output=True, text=True, timeout=30, check=False,
                        )
                        if workspace_result.returncode:
                            launched = workspace_result
                            error_code = "herdr_workspace_create"
                        else:
                            try:
                                pane_id = _herdr_created_pane_id(workspace_result.stdout or "")
                            except ValueError as exc:
                                launched = subprocess.CompletedProcess(
                                    workspace_argv, 2, stdout=workspace_result.stdout,
                                    stderr=workspace_result.stderr or str(exc),
                                )
                                error_code = "herdr_workspace_create_invalid_response"
                            else:
                                herdr_pane_id = pane_id
                                with _herdr_transaction(state_path) as state:
                                    state["sessions"][task_id]["pane_id"] = pane_id
                                # `agent start` accepts native arguments and
                                # always prepends the kind's canonical binary.
                                # Run the already-pinned command in the new
                                # pane instead so structured-limit launches
                                # keep their Python supervisor executable.
                                run_argv = [
                                    herdr, "pane", "run", pane_id,
                                    pane_command,
                                ]
                                _authorize()
                                launch_timeout_phase = "pane_run"
                                herdr_submission_started = True
                                pane_run = subprocess.run(
                                    run_argv, capture_output=True, text=True, timeout=30, check=False,
                                )
                                if pane_run.returncode:
                                    return _identity_ambiguous_result(pane_run)
                                else:
                                    launch_timeout_phase = "agent_observation"
                                    observe_until = time.monotonic() + HERDR_AGENT_OBSERVE_TIMEOUT
                                    launched = None
                                    last_probe: subprocess.CompletedProcess[str] | None = None
                                    while time.monotonic() < observe_until:
                                        probe = subprocess.run(
                                            [herdr, "agent", "get", pane_id],
                                            capture_output=True, text=True, timeout=5, check=False,
                                        )
                                        last_probe = probe
                                        if probe.returncode == 0 and _herdr_agent_info_present(
                                            probe.stdout or "", expected_pane_id=pane_id,
                                        ):
                                            launched = probe
                                            break
                                        time.sleep(HERDR_AGENT_POLL_INTERVAL)
                                    if launched is None:
                                        raise subprocess.TimeoutExpired(
                                            [herdr, "agent", "get", pane_id],
                                            HERDR_AGENT_OBSERVE_TIMEOUT,
                                            output=(last_probe.stdout if last_probe else pane_run.stdout),
                                            stderr=(last_probe.stderr if last_probe else pane_run.stderr),
                                        )
                                    error_code = ""
                    except subprocess.TimeoutExpired as exc:
                        # A timeout cannot prove that Herdr failed to create the
                        # workspace or start the provider. Preserve ambiguity;
                        # neither phase authorizes an automatic retry.
                        launch_timeout_code, launch_timeout_pane_id = _mark_ambiguous_start(
                            exc, phase=launch_timeout_phase, pane_id_hint=herdr_pane_id,
                        )
                        launch_timeout = exc
                        launched = None
            except (ValueError, controller_backend.FencedLease) as exc:
                _mark_failed("authority_superseded")
                raise ValueError(f"launch authority revalidation failed before spawn: {exc}") from exc
            if launch_timeout is not None:
                payload = {
                    "operation": "launch", "ok": False, "retryable": False,
                    "state_path": str(state_path), "root": str(root),
                    "task_id": task_id, "status": "ambiguous",
                    "error": {"code": launch_timeout_code},
                }
                if launch_timeout_pane_id:
                    payload["pane_id"] = launch_timeout_pane_id
                _json_or_status(
                    payload, as_json=bool(getattr(args, "json", False)),
                    title="HERDR LAUNCH OUTCOME AMBIGUOUS",
                )
                return 2

        if launched is None or launched.returncode:
            with _herdr_transaction(state_path) as state:
                record = state["sessions"].get(task_id)
                if not isinstance(record, dict) or record.get("status") != "launching":
                    raise ValueError("Herdr launch reservation was replaced")
                record["status"] = "failed"
                error = {
                    "code": error_code, "phase": launch_timeout_phase,
                    "exit_code": launched.returncode if launched else None,
                }
                if launched is not None:
                    diagnostic = _herdr_launch_diagnostic(
                        launched, redact_values=diagnostic_redactions if herdr else (),
                    )
                    if diagnostic:
                        error["diagnostic"] = diagnostic
                record["error"] = error
                rejected = bool(
                    launched is not None and launched.returncode == 2
                    and launch_timeout_phase == "workspace_create"
                    and not herdr_pane_id and not launched.stdout
                    and re.match(r"\Aunknown option: --[A-Za-z0-9-]+(?:\n|\Z)", launched.stderr or "")
                )
                if rejected:
                    receipt = {
                        "schema": "agentflow.launch-rejection@1",
                        "reason": _REJECTED_LAUNCH_REASON,
                        "root": str(root), "workflow_root": workflow_root,
                        "task_id": task_id, "launch_id": launch_id,
                        "contract_sha256": _canonical_json_digest(record["return_channel"]["contract_binding"]),
                        "error_sha256": _canonical_json_digest(error),
                    }
                    receipt["authority_hmac"] = _authority_mac(
                        authority_secret, receipt, domain="launch-rejection-v1",
                    )
                    record["status"] = "rejected_launch"
                    record["recovery_disposition"] = receipt
                    record["return_channel"]["state"] = "revoked"
                    record["return_channel"]["revocation"] = receipt
                record.setdefault("attempts", []).append({
                    "attempt": attempt, "launch_id": launch_id,
                    "workflow_root": workflow_root, "status": "failed",
                    "error": record["error"],
                })
            payload = {"operation": "launch", "ok": False, "retryable": not rejected,
                       "state_path": str(state_path), "task_id": task_id,
                       "status": "rejected_launch" if rejected else "failed", "error": error}
            _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR LAUNCH FAILED")
            return 2

        try:
            binding = _actual_herdr_binding(
                launched.stdout or "", root=root, task_id=task_id,
                claim_id=str(identity["claim_id"]), lease_id=lease_id, provider=provider,
                launch_id=launch_id,
            )
            if binding.pane_id != herdr_pane_id:
                raise ValueError("Herdr started the agent in a different pane than requested")
        except IdentityPending as exc:
            if exc.pane_id != herdr_pane_id:
                return _identity_ambiguous_result()
            # AFREL-025: the pane is live; only the provider session id is
            # outstanding (e.g. Codex, which has no Herdr integration).
            # Persist identity_pending -- not failed -- so the reservation's
            # own collision check keeps blocking a duplicate relaunch while
            # a caller polls agent get to a deadline.
            with _herdr_transaction(state_path) as state:
                record = state["sessions"].get(task_id)
                if isinstance(record, dict):
                    record["status"] = "identity_pending"
                    record["pane_id"] = exc.pane_id
                    # AFREL-035: an explicit deadline anchor, distinct from
                    # the autonomous loop's own generic deadline, so a
                    # never-resolving provider identity can be recognized
                    # and durably halted instead of silently polled forever
                    # (or worse, exiting non-terminal on an unrelated
                    # LOOP_DEADLINE_EXCEEDED with the pane/lease stranded).
                    record.setdefault("identity_pending_since", _now())
                    record.setdefault("attempts", []).append(
                        {"attempt": attempt, "launch_id": launch_id,
                         "workflow_root": workflow_root, "status": "identity_pending",
                         "pane_id": exc.pane_id}
                    )
            payload = {
                "operation": "launch", "ok": True, "state_path": str(state_path),
                "root": str(root), "task_id": task_id, "status": "identity_pending",
                "pane_id": exc.pane_id, "attempt": attempt,
            }
            _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR LAUNCH PENDING")
            return 0
        except (herdr_backend.HerdrError, OSError, ValueError):
            # The pane command was accepted. A missing, mismatched, or
            # malformed identity cannot safely authorize a retry because the
            # provider process may already be live in that pane.
            return _identity_ambiguous_result()

        # Binding-commit fencing (AFREL-016/AFREL-027): revalidate once more
        # -- under the controller lock, held across the check AND the
        # commit -- before the durable "launched" commit. A takeover during
        # the (already-started) spawn must not let a stale owner's binding
        # become the record of truth. Keep the submitted launch ambiguous so
        # another owner cannot mistake loss of authority for no live provider.
        authority_failure = ""
        try:
            with _controller_fence(root, workflow_root, lease_id):
                with _herdr_transaction(state_path) as state:
                    record = state["sessions"].get(task_id)
                    try:
                        _authorize()
                    except ValueError as exc:
                        authority_failure = str(exc)
                    else:
                        if not isinstance(record, dict) or record.get("status") != "launching":
                            raise ValueError("Herdr launch reservation was replaced")
                        record["binding"] = binding.to_dict()
                        record["status"] = "launched"
                        record.setdefault("attempts", []).append({
                            "attempt": attempt, "launch_id": binding.launch_id,
                            "workflow_root": workflow_root, "status": "launched",
                        })
        except controller_backend.FencedLease as exc:
            authority_failure = str(exc)
        if authority_failure:
            _mark_failed("authority_superseded")
            raise ValueError(f"launch authority revalidation failed before commit: {authority_failure}")
        payload = {"operation": "launch", "ok": True, "state_path": str(state_path),
                   "root": str(root), "task_id": task_id, "binding": binding.to_dict(),
                   "provider": provider, "model": model, "effort": effort,
                   "policy": policy.id, "policy_version": f"{policy.id}@{policy.version}",
                   "status": "launched", "attempt": attempt}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR LAUNCH")
        return 0
    except (herdr_backend.HerdrError, model_policy_backend.ModelPolicyError, beads_backend.BeadsError,
            controller_backend.ControllerError, OSError, ValueError, json.JSONDecodeError) as exc:
        payload = {"operation": "launch", "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR LAUNCH FAILED")
        return 2

def herdr_session(args: argparse.Namespace) -> int:
    root = _root_arg(args)
    try:
        state_path = _herdr_state_path(args, root)
        state = _load_herdr_state(state_path)
        sessions = state.get("sessions", {})
        task_id = getattr(args, "task", "") or getattr(args, "task_id", "")
        value: Any = sessions.get(task_id) if task_id else [sessions[key] for key in sorted(sessions)]
        payload = {"operation": "session", "ok": value is not None, "root": str(root), "sessions": value}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR SESSION")
        return 0 if value is not None else 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        payload = {"operation": "session", "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR SESSION FAILED")
        return 2

def _contract_workspace_root(contract_path: Path) -> Path:
    """Derive the workspace from the trusted runtime artifact location."""
    resolved = contract_path.resolve()
    if (
        resolved.name != "return.contract.json"
        or resolved.parent.name == ""
        or resolved.parent.parent.name == ""
        or resolved.parent.parent.parent.name != "runtime"
        or resolved.parent.parent.parent.parent.name != ".agentflow"
    ):
        raise ValueError("return contract is outside the managed launch runtime")
    return resolved.parents[4]

def _result_state_path(args: argparse.Namespace, root: Path) -> Path:
    """Resolve Herdr state from an operator/provider input, never the contract."""
    value = str(getattr(args, "state_path", "") or os.environ.get("AGENTFLOW_HERDR_STATE_PATH", ""))
    path = Path(value).expanduser() if value else root / ".agentflow/herdr/sessions.json"
    if path.is_symlink():
        raise ValueError("Herdr state path must not be a symlink")
    return path.resolve()

def _find_bound_return_record(state: Mapping[str, Any], contract_path: Path) -> tuple[str, dict[str, Any]]:
    """Find the durable reservation by its trusted artifact path."""
    sessions = state.get("sessions", {})
    if not isinstance(sessions, Mapping):
        raise ValueError("Herdr state must contain a sessions object")
    matches: list[tuple[str, dict[str, Any]]] = []
    expected_path = str(contract_path.resolve())
    for task_id, value in sessions.items():
        if not isinstance(value, dict):
            continue
        channel = value.get("return_channel")
        if isinstance(channel, Mapping) and str(channel.get("contract_path") or "") == expected_path:
            matches.append((str(task_id), value))
    if len(matches) != 1:
        raise ValueError("return contract has no unique durable launch reservation")
    return matches[0]

def _require_attested_model(provider: str, session_id: str, expected_model: str) -> None:
    """Require matching local lifecycle evidence, not provider-authenticated proof."""

    if provider == "copilot":
        raise ValueError(
            "Copilot resolved-model evidence is unsupported for persistent Herdr results: "
            "native sessionStart has no resolved model, and same-UID OTel files are worker-writable"
        )
    spool = events_backend.EventSpool(_state_dir() / "events.jsonl")
    if provider == "claude":
        target_session = events_backend.session_scope(session_id)
        session_events = [
            row for row in spool.read()
            if row.provider == "claude"
            and row.session_id == target_session
            and row.event in {"session.start", "session.model_change"}
        ]
        # A later SessionStart without its optional model (e.g. after resume)
        # invalidates an earlier value until a native PostModelSwitch reports
        # the model that is now active.
        actual_model = (
            str(session_events[-1].metadata.get("model") or "").strip()
            if session_events else ""
        )
    else:
        actual_model = events_backend.attested_model(spool, provider, session_id)
    if not actual_model:
        raise ValueError(
            "provider session has no usable local lifecycle model evidence; refusing to accept "
            "a result for an unverified route"
        )
    if not hmac.compare_digest(actual_model, expected_model):
        raise ValueError(
            f"provider model mismatch: requested {expected_model!r}, actual {actual_model!r}"
        )

def herdr_submit(args: argparse.Namespace) -> int:
    """Finalize an untrusted provider result without mutating authority state."""
    try:
        raw_contract_path = Path(str(getattr(args, "contract", "") or "")).expanduser()
        if raw_contract_path.is_symlink() or not raw_contract_path.is_file():
            raise ValueError("return contract is not a regular protected file")
        contract_path = raw_contract_path.resolve()
        root = _contract_workspace_root(contract_path)
        if contract_path.stat().st_size > 32 * 1024:
            raise ValueError("return contract is too large")
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        if not isinstance(contract, dict) or contract.get("schema") != "agentflow.return@1":
            raise ValueError("unsupported return contract")
        result_path = Path(str(getattr(args, "file", "") or "")).expanduser()
        expected_result = Path(str(contract.get("result_path") or "")).expanduser()
        submission_path = Path(str(contract.get("submission_file") or "")).expanduser()
        if (
            result_path.is_symlink()
            or submission_path.is_symlink()
            or result_path.resolve() != expected_result.resolve()
            or result_path.resolve().parent != contract_path.parent
            or submission_path.resolve().parent != contract_path.parent
            or result_path.resolve().name != "result.json"
            or submission_path.resolve().name != "submitted.json"
        ):
            raise ValueError("provider submission paths are outside the launch inbox")
        if not result_path.is_file() or result_path.stat().st_size > 64 * 1024:
            raise ValueError("result file is missing or too large")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            raise ValueError("provider result must be an object")
        _private_atomic_json(submission_path, {
            "schema": "agentflow.result-submission@1",
            "contract_sha256": _file_sha256(contract_path),
            "result_sha256": _file_sha256(result_path),
            "submitted_at": _now(),
        })
        _json_or_status(
            {
                "operation": "submit",
                "ok": True,
                "root": str(root),
                "task_id": str(contract.get("task_id") or ""),
                "status": "submitted",
            },
            as_json=bool(getattr(args, "json", False)),
            title="HERDR RESULT SUBMITTED",
        )
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        _json_or_status(
            {"operation": "submit", "ok": False, "error": str(exc)},
            as_json=bool(getattr(args, "json", False)),
            title="HERDR RESULT SUBMISSION FAILED",
        )
        return 2

def herdr_result(args: argparse.Namespace) -> int:
    root = _root_arg(args)
    try:
        if not bool(getattr(args, "_controller_ingest", False)):
            raise ValueError(
                "direct result ingestion is controller-owned; providers must use the fixed submit command in the handoff"
            )
        contract_arg = str(getattr(args, "contract", "") or "")
        if contract_arg:
            raw_contract_path = Path(contract_arg).expanduser()
            if raw_contract_path.is_symlink() or not raw_contract_path.is_file():
                raise ValueError("return contract is not a regular protected file")
            contract_path = raw_contract_path.resolve()
            if contract_path.stat().st_size > 32 * 1024:
                raise ValueError("return contract is too large")
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            if not isinstance(contract, dict) or contract.get("schema") != "agentflow.return@1":
                raise ValueError("unsupported return contract")
            # The contract is provider-visible and therefore untrusted. Do
            # not use its root, task, state path, acceptance IDs, waiver refs,
            # or identities to locate or authorize anything. The workspace is
            # derived from the artifact's managed runtime location, and the
            # reservation is found by the exact contract path in durable
            # Herdr state. Only the reservation's immutable contract snapshot
            # can authorize use of the parsed contract below.
            root = _contract_workspace_root(contract_path)
            state_path = _result_state_path(args, root)
            initial_state = _load_herdr_state(state_path)
            task_id, initial_record = _find_bound_return_record(initial_state, contract_path)
            initial_channel = initial_record.get("return_channel")
            initial_binding = (
                initial_channel.get("contract_binding")
                if isinstance(initial_channel, Mapping) else None
            )
            if not isinstance(initial_binding, Mapping):
                raise ValueError("durable return contract binding is unavailable")
            signing_secret = str(getattr(args, "_authority_secret", "") or "")
            if not signing_secret:
                raise ValueError("controller result-ingestion authority is unavailable")
            expected_key_id = hashlib.sha256(
                signing_secret.encode("utf-8")
            ).hexdigest()[:24]
            if not hmac.compare_digest(
                str(initial_binding.get("authority_key_id") or ""),
                expected_key_id,
            ):
                raise ValueError("controller result-ingestion authority is invalid")
            binding = _verify_return_contract_binding(
                contract, contract_path, task_id, initial_record,
                root=root, authority_secret=signing_secret,
            )
            _verify_execution_snapshot_against_ledger(
                root, str(binding.get("workflow_root") or ""), task_id, binding,
                authority_secret=signing_secret,
            )
            deadline_epoch = binding.get("deadline_epoch")
            if deadline_epoch is not None and time.time() >= float(deadline_epoch):
                raise ValueError("task execution deadline expired; late results cannot be ingested")
            raw_result_path = Path(str(binding.get("result_path") or "")).expanduser()
            raw_capability_path = Path(
                str(getattr(args, "_capability_file", "") or "")
            ).expanduser()
            result_path = raw_result_path.resolve()
            capability_path = raw_capability_path.resolve()
            expected_capability_path = Path(
                str(initial_channel.get("capability_file") or "")
            ).expanduser().resolve()
            if capability_path != expected_capability_path:
                raise ValueError("return contract capability binding is invalid")
            runtime_root = root / ".agentflow/runtime"
            private_roots = {
                "return contract": runtime_root,
                "result": runtime_root,
                "return capability": runtime_root,
                "Herdr state": root / ".agentflow/herdr",
                "submission": runtime_root,
            }
            submission_path = Path(
                str(binding.get("submission_file") or "")
            ).expanduser().resolve()
            for private_path, label in (
                (contract_path, "return contract"), (state_path, "Herdr state"),
                (result_path, "result"), (capability_path, "return capability"),
                (submission_path, "submission"),
            ):
                try:
                    private_path.relative_to(private_roots[label])
                except ValueError as exc:
                    raise ValueError(f"{label} path is outside managed runtime") from exc
            if raw_result_path.is_symlink() or raw_capability_path.is_symlink():
                raise ValueError("return channel paths must not be symlinks")
            if Path(str(getattr(args, "file", "") or "")).expanduser().resolve() != result_path:
                raise ValueError("result file does not match the return contract")
            capability = capability_path.read_text(encoding="utf-8")
            if not capability or len(capability) > 256 or any(ch.isspace() for ch in capability):
                raise ValueError("return capability is invalid")
            if not result_path.is_file() or result_path.stat().st_size > 64 * 1024:
                raise ValueError("result file is missing or too large")
            raw = json.loads(result_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("provider result must be an object")
            evidence = _safe_evidence(raw.get("evidence", ()))
            acceptance_results = _validate_acceptance_results(
                raw.get("acceptance_results"),
                tuple(str(value) for value in contract.get("acceptance_ids", []) if str(value)),
                contract,
                beads_cwd=root,
                task_id=task_id,
            )
            outcome = str(raw.get("outcome") or "")
            if outcome not in herdr_backend.HERDR_OUTCOMES:
                raise ValueError("provider result outcome is invalid")
            review = _validate_review_return(raw, contract, outcome)
            workflow_root = str(contract.get("workflow_root") or "")
            provider = str(contract.get("provider") or "")
            lease_id = str(contract.get("lease_id") or "")
            launch_id = str(contract.get("launch_id") or "")
            actor = str(contract.get("actor") or "")
            controller_id = str(contract.get("controller_id") or "")
            if not controller_id:
                raise ValueError("return contract has no durable controller owner")
            continuity_id = str(contract.get("continuity_id") or "")
            if not continuity_id:
                raise ValueError("return contract has no controller incarnation identity")
            with _return_controller_fence(root, workflow_root, controller_id, continuity_id) as current_lease:
                with _herdr_transaction(state_path) as state:
                    record = state.get("sessions", {}).get(task_id)
                    if not isinstance(record, dict):
                        raise ValueError(f"unknown Herdr task {task_id!r}")
                    channel = record.get("return_channel")
                    if not isinstance(channel, dict) or channel.get("state") != "issued":
                        raise ValueError("return capability is already consumed or unavailable")
                    if "consumed_outcome_disposition" in record:
                        raise ValueError("return capability already has a consumed outcome disposition")
                    current_contract = json.loads(contract_path.read_text(encoding="utf-8"))
                    if not isinstance(current_contract, dict):
                        raise ValueError("return contract is malformed")
                    _verify_return_contract_binding(
                        current_contract, contract_path, task_id, record,
                        root=root, authority_secret=signing_secret,
                    )
                    if current_contract != contract:
                        raise ValueError("return contract changed during result ingestion")
                    _verify_execution_snapshot_against_ledger(
                        root, workflow_root, task_id, binding,
                        authority_secret=signing_secret,
                    )
                    if binding.get("deadline_epoch") is not None and time.time() >= float(binding["deadline_epoch"]):
                        raise ValueError("task execution deadline expired; late results cannot be ingested")
                    if str(channel.get("capability_sha256") or "") != hashlib.sha256(capability.encode("utf-8")).hexdigest():
                        raise ValueError("return capability is invalid")
                    for field, expected in (
                        ("workspace_root", str(root)), ("workflow_root", workflow_root),
                        ("task_id", task_id), ("lease_id", lease_id),
                        ("launch_id", launch_id), ("provider", provider), ("actor", actor),
                    ):
                        if str(contract.get(field) or "") != expected:
                            raise ValueError(f"return contract identity mismatch: {field}")
                    binding_data = record.get("binding")
                    if not isinstance(binding_data, dict):
                        raise ValueError("provider session identity is not bound")
                    for field, expected in (
                        ("root", str(root)), ("task_id", task_id),
                        ("lease_id", lease_id), ("launch_id", launch_id),
                        ("provider", provider),
                    ):
                        if str(record.get(field) or binding_data.get(field) or "") != expected:
                            raise ValueError(f"Herdr binding identity mismatch: {field}")
                    session_id = str(binding_data.get("session_id") or "")
                    if not session_id:
                        raise ValueError("provider session identity is unavailable")
                    _require_attested_model(
                        provider, session_id, str(contract.get("model") or "")
                    )
                    supplied_session = str(raw.get("session_id") or session_id)
                    if not hmac.compare_digest(supplied_session, session_id):
                        raise ValueError("provider session identity mismatch")
                    if str(binding_data.get("launch_id") or "") != launch_id:
                        raise ValueError("launch identity mismatch")
                    issue = beads_backend.get_issue(root, task_id)
                    task_acceptance_ids = _bound_acceptance_ids(issue, task_id)
                    if not task_acceptance_ids or tuple(
                        str(value) for value in contract.get("acceptance_ids", [])
                    ) != task_acceptance_ids:
                        raise ValueError(
                            "return contract acceptance IDs do not match the exact task matrix"
                        )
                    metadata = issue.get("metadata") if isinstance(issue, Mapping) else None
                    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
                    claim_token = str(agentflow.get("claim_token") or "") if isinstance(agentflow, Mapping) else ""
                    if not claim_token or hashlib.sha256(claim_token.encode("utf-8")).hexdigest() != str(contract.get("claim_token_sha256") or ""):
                        raise ValueError("claim token does not match the return contract")
                    _verify_launch_authority(
                        root, task_id, claim_token, current_lease.token,
                        workflow_root=workflow_root, beads_cwd=root, actor=actor,
                    )
                    canonical = {
                        "workspace_root": str(root), "workflow_root": workflow_root,
                        "task_id": task_id, "actor": actor, "claim_token_sha256": contract.get("claim_token_sha256"),
                        "lease_id": lease_id, "launch_id": launch_id, "provider": provider,
                        "session_id": session_id, "outcome": outcome,
                        "acceptance_results": acceptance_results,
                        "evidence": [dict(item) for item in evidence],
                    }
                    if review is not None:
                        canonical["review"] = review
                    result_sha256 = _canonical_json_digest(canonical)
                    outcome_disposition = _consumed_outcome_disposition(
                        current_contract, binding_data, canonical,
                        authority_secret=signing_secret,
                    )
                    record["result"] = canonical
                    record["status"] = outcome
                    record["consumed_outcome_disposition"] = outcome_disposition
                    channel["state"] = "consumed"
                    channel["consumed_at"] = _now()
                    channel["consumed_at_epoch"] = time.time()
                    channel["result_sha256"] = result_sha256
            # Cleanup is deliberately after the atomic Herdr replacement.
            for private_path in (
                capability_path, contract_path, result_path, submission_path,
            ):
                try:
                    private_path.unlink()
                except FileNotFoundError:
                    pass
            payload = {
                "operation": "result", "ok": True, "task_id": task_id,
                "status": outcome, "acceptance_results": acceptance_results,
                **({"review": review} if review is not None else {}),
            }
            _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR RESULT")
            return 0
        raise ValueError("authenticated return contract is required")
    except (herdr_backend.HerdrError, controller_backend.ControllerError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        payload = {"operation": "result", "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR RESULT FAILED")
        return 2

@dataclasses.dataclass(frozen=True)
class _SubmissionIngestion:
    status: str
    error: str = ""

def _ingest_submitted_result(
    root: Path,
    task_id: str,
    *,
    authority_secret: str,
) -> _SubmissionIngestion:
    """Let the controller consume one finalized provider inbox.

    Providers can write ``result.json`` and ``submitted.json`` only.  They do
    not execute the state-mutating result consumer.  This function is called
    from the fenced controller loop and supplies both the private capability
    path and its in-memory signing authority internally, rather than letting
    the consumer load controller credentials on behalf of an arbitrary caller.
    """
    state_path = root / ".agentflow/herdr/sessions.json"
    try:
        state = _load_herdr_state(state_path)
        record = state.get("sessions", {}).get(task_id)
        channel = record.get("return_channel") if isinstance(record, Mapping) else None
        if not isinstance(channel, Mapping) or channel.get("state") != "issued":
            return _SubmissionIngestion("pending")
        runtime_root = (root / ".agentflow/runtime").resolve()
        paths = {
            "contract": Path(str(channel.get("contract_path") or "")).expanduser().resolve(),
            "result": Path(str(channel.get("result_path") or "")).expanduser().resolve(),
            "submission": Path(str(channel.get("submission_file") or "")).expanduser().resolve(),
            "capability": Path(str(channel.get("capability_file") or "")).expanduser().resolve(),
        }
        for path in paths.values():
            path.relative_to(runtime_root)
        if not paths["submission"].is_file():
            return _SubmissionIngestion("pending")
        marker = json.loads(paths["submission"].read_text(encoding="utf-8"))
        if (
            not isinstance(marker, Mapping)
            or marker.get("schema") != "agentflow.result-submission@1"
            or str(marker.get("contract_sha256") or "") != _file_sha256(paths["contract"])
            or str(marker.get("result_sha256") or "") != _file_sha256(paths["result"])
        ):
            return _SubmissionIngestion(
                "rejected", "submission marker does not match the finalized inbox"
            )
        ingest_args = argparse.Namespace(
            root=str(root),
            contract=str(paths["contract"]),
            file=str(paths["result"]),
            state_path=str(state_path),
            json=True,
            _controller_ingest=True,
            _capability_file=str(paths["capability"]),
            _authority_secret=authority_secret,
        )
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            exit_code = herdr_result(ingest_args)
        if exit_code == 0:
            return _SubmissionIngestion("consumed")
        error = "authenticated result validation failed"
        try:
            payload = json.loads(output.getvalue())
            if isinstance(payload, Mapping) and str(payload.get("error") or ""):
                error = str(payload["error"])
        except json.JSONDecodeError:
            pass
        return _SubmissionIngestion("rejected", error)
    except (
        OSError, ValueError, KeyError, json.JSONDecodeError,
        controller_backend.ControllerError,
    ) as exc:
        return _SubmissionIngestion("rejected", str(exc))

def herdr_attention(args: argparse.Namespace) -> int:
    root = _root_arg(args)
    try:
        state_path = _herdr_state_path(args, root)
        state = _load_herdr_state(state_path)
        task_id = getattr(args, "task", "") or getattr(args, "task_id", "")
        record = state.get("sessions", {}).get(task_id)
        if not isinstance(record, dict):
            raise ValueError(f"unknown Herdr task {task_id!r}")
        binding = herdr_backend.HerdrBinding(**record["binding"])
        session = herdr_backend.HerdrSession()
        session._bindings[task_id] = binding
        session._pane_status[task_id] = "running"
        if getattr(args, "vanished", False):
            session.mark_pane_vanished(task_id)
        attention = session.pane_attention(task_id)
        payload = {"operation": "attention", "ok": True, "attention": attention.to_dict()}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR ATTENTION")
        return 0
    except (herdr_backend.HerdrError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        payload = {"operation": "attention", "ok": False, "error": str(exc)}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="HERDR ATTENTION FAILED")
        return 2

# Descriptive aliases keep embedding callers independent of the parser's
# command spelling while retaining one implementation and one JSON contract.
root_preflight = preflight_root
