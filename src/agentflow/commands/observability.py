"""Acceptance, feedback, usage, memory, hooks, and context commands."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable, Iterable, Mapping
from agentflow import attention as attention_backend
from agentflow import audit as audit_backend
from agentflow import beads as beads_backend
from agentflow import config_commands as config_commands_backend
from agentflow import context_budget as context_budget_backend
from agentflow import context_delivery as context_delivery_backend
from agentflow import execution as execution_backend
from agentflow import feedback as feedback_backend
from agentflow import guidance as guidance_backend
from agentflow import memory_runtime as memory_runtime_backend
from agentflow import events as events_backend
from agentflow import history as history_backend
from agentflow import installation as installation_backend
from agentflow import reconciliation as reconciliation_backend
from agentflow import search as search_backend
from agentflow import usage as usage_backend
from agentflow import privacy as privacy_backend
from agentflow import project_config as project_config_backend

from agentflow.commands.common import (
    ACCEPTANCE_LANES,
    EVIDENCE_BOUNDARY,
    LIVE_EVIDENCE_LANES,
    LIVE_USAGE,
    PROVIDERS,
    _append_jsonl,
    _load_acceptance,
    _now,
    _read_jsonl,
    _rejects_secret,
    _repository_root,
    _root_arg,
    _slug,
    _state_dir,
    _task_cwd,
    _validate_acceptance_data,
    _write_json,
)
from agentflow.commands.authority import (
    _has_authenticated_herdr_result,
    _herdr_state_path,
    _load_herdr_state,
    _read_json_value,
    _validated_bound_workspace,
)


def _parse_acceptance_row(value: str) -> dict[str, str]:
    parts = [part.strip() for part in value.split("::", 4)]
    if len(parts) != 5 or not all(parts):
        raise ValueError("rows must be ID::outcome::owner::lane::planned-evidence")
    row_id, outcome, owner, lane, evidence = parts
    if lane not in ACCEPTANCE_LANES:
        raise ValueError(f"unsupported lane {lane!r}; choose from {', '.join(ACCEPTANCE_LANES)}")
    return {
        "id": row_id,
        "outcome": outcome,
        "owner": owner,
        "lane": lane,
        "planned_evidence": evidence,
        "status": "planned",
    }

def _bead_id(value: str) -> str:
    return value.removeprefix("bead:") if value.startswith("bead:") else ""

def _load_acceptance_target(
    value: str, cwd: Path
) -> tuple[dict[str, Any] | None, list[str], str]:
    bead = _bead_id(value)
    if not bead:
        path = Path(value).expanduser().resolve()
        data, errors = _load_acceptance(path)
        return data, errors, str(path)
    try:
        issue = beads_backend.get_issue(cwd, bead)
    except beads_backend.BeadsError as exc:
        return None, [str(exc)], f"bead:{bead}"
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, dict) else None
    data = agentflow.get("acceptance") if isinstance(agentflow, dict) else None
    if not isinstance(data, dict):
        return None, [f"acceptance matrix not found on bead: {bead}"], f"bead:{bead}"
    return data, _validate_acceptance_data(data), f"bead:{bead}"

def _save_acceptance_target(value: str, cwd: Path, data: dict[str, Any]) -> None:
    bead = _bead_id(value)
    if bead:
        beads_backend.update_agentflow_metadata(cwd, bead, {"acceptance": data})
    else:
        _write_json(Path(value).expanduser().resolve(), data)

def acceptance_create(args: argparse.Namespace) -> int:
    try:
        rows = [_parse_acceptance_row(value) for value in args.row]
    except ValueError as exc:
        print(f"Invalid acceptance row: {exc}", file=sys.stderr)
        return 2
    row_ids = {row["id"] for row in rows}
    for whole_chain_id in getattr(args, "whole_chain", None) or []:
        if whole_chain_id not in row_ids:
            print(f"--whole-chain names an unknown row: {whole_chain_id}", file=sys.stderr)
            return 2
        for row in rows:
            if row["id"] == whole_chain_id:
                row["scope"] = "whole-chain"
    bead = getattr(args, "bead", "")
    if bead and args.out:
        print("Use either --bead or --out, not both.", file=sys.stderr)
        return 2
    output = (
        f"bead:{bead}"
        if bead
        else str(
            Path(args.out).expanduser()
            if args.out
            else _task_cwd(args)
            / ".agentflow/handoffs"
            / f"{_slug(args.task)}-acceptance.json"
        )
    )
    data = {
        "version": 1,
        "task_id": args.task,
        "created_at": _now(),
        "evidence_boundary": EVIDENCE_BOUNDARY,
        "rows": rows,
    }
    errors = _validate_acceptance_data(data)
    if errors:
        for error in errors:
            print(f"ERROR {error}", file=sys.stderr)
        return 2
    try:
        _save_acceptance_target(output, _task_cwd(args), data)
    except (beads_backend.BeadsError, OSError) as exc:
        print(f"Cannot save acceptance matrix: {exc}", file=sys.stderr)
        return 2
    print(output if bead else Path(output).resolve())
    return 0

def acceptance_validate(args: argparse.Namespace) -> int:
    data, errors, label = _load_acceptance_target(args.file, _task_cwd(args))
    if errors:
        for error in errors:
            print(f"ERROR {error}", file=sys.stderr)
        return 2
    assert data is not None
    print(f"VALID {label} ({len(data['rows'])} rows)")
    return 0

def acceptance_set(args: argparse.Namespace) -> int:
    data, errors, label = _load_acceptance_target(args.file, _task_cwd(args))
    if errors:
        for error in errors:
            print(f"ERROR {error}", file=sys.stderr)
        return 2
    assert data is not None
    matching = [row for row in data["rows"] if row.get("id") == args.id]
    if len(matching) != 1:
        print(f"Acceptance row not found: {args.id}", file=sys.stderr)
        return 2
    if args.status in {"passed", "failed"} and not args.evidence:
        print("Passed or failed rows require --evidence.", file=sys.stderr)
        return 2
    if args.status == "waived" and not args.note:
        print("Waived rows require --note with the approved exception.", file=sys.stderr)
        return 2
    row = matching[0]
    evidence_lane = str(getattr(args, "evidence_lane", "") or "")
    evidence_scope = str(getattr(args, "evidence_scope", "") or "")
    if args.status == "passed":
        lane = row.get("lane")
        if evidence_lane and evidence_lane != lane:
            print(
                f"Row {args.id} has authoritative lane {lane}; evidence from {evidence_lane} "
                "cannot pass it. Leave it planned or record failed until that lane runs.",
                file=sys.stderr,
            )
            return 2
        if lane in LIVE_EVIDENCE_LANES and not evidence_lane:
            print(
                f"Row {args.id} uses the {lane} lane; pass it only with "
                f"--evidence-lane {lane} after that environment ran. Settings, receipts, "
                "and other lanes do not count; leave it planned while the environment is missing.",
                file=sys.stderr,
            )
            return 2
        if row.get("scope") == "whole-chain" and evidence_scope != "whole-chain":
            print(
                f"Row {args.id} covers the whole chain; pass it only with "
                "--evidence-scope whole-chain from an end-to-end run. Component evidence does not count.",
                file=sys.stderr,
            )
            return 2
    row["status"] = args.status
    row["actual_evidence"] = args.evidence
    row["note"] = args.note
    for field, value in (("evidence_lane", evidence_lane), ("evidence_scope", evidence_scope)):
        if value and args.status == "passed":
            row[field] = value
        else:
            row.pop(field, None)
    row["updated_at"] = _now()
    try:
        _save_acceptance_target(args.file, _task_cwd(args), data)
    except (beads_backend.BeadsError, OSError) as exc:
        print(f"Cannot update acceptance matrix: {exc}", file=sys.stderr)
        return 2
    print(f"UPDATED {label} {args.id}={args.status}")
    return 0

def _safe_feedback_text(value: Any, field: str, *, required: bool = True) -> str:
    text = str(value or "")
    if required and not text.strip():
        raise ValueError(f"feedback {field} is required")
    if len(text.encode("utf-8")) > 8_000 or any(
        ord(char) < 32 and char not in "\n\r\t" for char in text
    ):
        raise ValueError(f"feedback {field} is malformed or too large")
    if _rejects_secret(text):
        raise ValueError(f"feedback {field} contains secret-like content")
    return text

def _load_feedback_target(args: argparse.Namespace):
    cwd = _task_cwd(args)
    bead_id = str(getattr(args, "bead", "") or "")
    if not bead_id:
        raise feedback_backend.FeedbackError("--bead is required")
    issue = beads_backend.get_issue(cwd, bead_id)
    task_id = str(issue.get("id") or "")
    if not task_id or task_id != bead_id:
        raise feedback_backend.FeedbackError("feedback target did not resolve to the requested task Bead")
    metadata = issue.get("metadata")
    agentflow = metadata.get("agentflow") if isinstance(metadata, Mapping) else None
    stored = agentflow.get("feedback") if isinstance(agentflow, Mapping) else None
    if stored is None:
        ledger = feedback_backend.empty_ledger(task_id)
    else:
        errors = feedback_backend.validate_ledger(stored, task_id=task_id)
        if errors:
            raise feedback_backend.FeedbackError("; ".join(errors))
        ledger = dict(stored)
    acceptance = agentflow.get("acceptance") if isinstance(agentflow, Mapping) else None
    return cwd, bead_id, task_id, ledger, acceptance

def feedback_intake(args: argparse.Namespace) -> int:
    try:
        cwd, bead_id, task_id, ledger, _ = _load_feedback_target(args)
        source = _safe_feedback_text(args.source, "source")
        source_ref = _safe_feedback_text(getattr(args, "source_ref", ""), "source reference", required=False)
        artifacts = list(getattr(args, "artifact", []) or [])
        if getattr(args, "input", ""):
            if getattr(args, "key", ""):
                raise feedback_backend.FeedbackError("--key applies to a single --text item; put keys on JSON input items")
            input_path = Path(args.input).expanduser().resolve(strict=True)
            if not input_path.is_file():
                raise feedback_backend.FeedbackError("feedback input must be a regular JSON file")
            input_text = input_path.read_text(encoding="utf-8")
            if len(input_text.encode("utf-8")) > 1_000_000:
                raise feedback_backend.FeedbackError("feedback input exceeds 1 MB")
            try:
                payload = json.loads(input_text)
            except json.JSONDecodeError as exc:
                raise feedback_backend.FeedbackError(f"feedback input is not valid JSON: {exc}") from exc
            rows = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                raise feedback_backend.FeedbackError("feedback input must contain an items list")
            for index, row in enumerate(rows, 1):
                if not isinstance(row, Mapping):
                    raise feedback_backend.FeedbackError(f"feedback input item {index} must be an object")
                _safe_feedback_text(row.get("text"), f"item {index} text")
                if "source_ref" in row:
                    _safe_feedback_text(row.get("source_ref"), f"item {index} source reference", required=False)
        else:
            text_value = _safe_feedback_text(getattr(args, "text", ""), "text")
            payload = [{
                "text": text_value,
                "key": str(getattr(args, "key", "") or ""),
                "source_ref": source_ref,
                "artifacts": artifacts,
            }]
        updated, item_ids, added = feedback_backend.import_items(
            payload,
            ledger,
            task_id=task_id,
            root=cwd,
            source=source,
            source_ref=source_ref,
            artifacts=artifacts,
            timestamp=_now(),
        )
        beads_backend.update_agentflow_metadata(cwd, bead_id, {"feedback": updated})
    except (feedback_backend.FeedbackError, beads_backend.BeadsError, OSError, ValueError) as exc:
        print(f"Cannot record feedback: {exc}", file=sys.stderr)
        return 2
    print(f"RECORDED {added} new feedback item(s) on bead:{bead_id}: {', '.join(item_ids)}")
    print("All imported items remain pending controller disposition.")
    return 0

def feedback_disposition(args: argparse.Namespace) -> int:
    try:
        cwd, bead_id, task_id, ledger, acceptance = _load_feedback_target(args)
        note = _safe_feedback_text(getattr(args, "note", ""), "disposition reason", required=False)
        by = _safe_feedback_text(args.by, "disposition author")
        acceptance_id = str(getattr(args, "acceptance_id", "") or "")
        if args.status == "accepted" and isinstance(acceptance, Mapping):
            errors = _validate_acceptance_data(dict(acceptance))
            if errors:
                raise feedback_backend.FeedbackError("acceptance matrix is invalid: " + "; ".join(errors))
        updated, updated_acceptance = feedback_backend.disposition_item(
            ledger,
            task_id=task_id,
            item_id=args.id,
            status=args.status,
            by=by,
            note=note,
            acceptance=acceptance if isinstance(acceptance, Mapping) else None,
            acceptance_id=acceptance_id,
            related_id=str(getattr(args, "related", "") or ""),
            root=cwd,
            timestamp=_now(),
        )
        updates: dict[str, Any] = {"feedback": updated}
        if updated_acceptance is not None:
            updates["acceptance"] = updated_acceptance
        beads_backend.update_agentflow_metadata(cwd, bead_id, updates)
    except (feedback_backend.FeedbackError, beads_backend.BeadsError, OSError, ValueError) as exc:
        print(f"Cannot disposition feedback: {exc}", file=sys.stderr)
        return 2
    print(f"DISPOSITIONED bead:{bead_id} {args.id}={args.status}")
    return 0

def feedback_report(args: argparse.Namespace) -> int:
    try:
        cwd = _task_cwd(args)
        root_id = str(getattr(args, "root", "") or "")
        if root_id:
            result = _feedback_root_report(cwd, root_id)
            label = f"root:{root_id}"
        else:
            cwd, bead_id, task_id, ledger, acceptance = _load_feedback_target(args)
            result = _feedback_issue_report(
                {"id": task_id, "metadata": {"agentflow": {"feedback": ledger, "acceptance": acceptance}}},
                cwd=cwd,
                expected_task_id=task_id,
            )
            label = f"bead:{bead_id}"
    except (feedback_backend.FeedbackError, beads_backend.BeadsError, OSError, ValueError) as exc:
        print(f"Cannot report feedback: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        state = "CLEAR" if result["ok"] else "UNRESOLVED"
        print(f"{state} {label}: {result['unresolved_count']} unresolved feedback item(s)")
        task_reports = result.get("tasks")
        if isinstance(task_reports, list):
            for task in task_reports:
                task_state = "CLEAR" if task["ok"] else "UNRESOLVED"
                print(f"Task {task['task_id']}: {task_state}")
                _print_feedback_items(task["items"])
                for error in task["errors"]:
                    print(f"  ERROR {error}")
            for error in result.get("errors", []):
                print(f"ERROR {error}")
        else:
            _print_feedback_items(result["items"])
            for error in result["errors"]:
                print(f"ERROR {error}")
    return 0 if result["ok"] else 1

def _print_feedback_items(items: list[Mapping[str, Any]]) -> None:
    for item in items:
        text_value = json.dumps(item.get("text", ""), ensure_ascii=False)
        print(f"{item['id']} [{item['status']}] {item['state']}: {text_value}")
        for reason in item["reasons"]:
            print(f"  - {reason}")

def _feedback_issue_report(
    issue: Mapping[str, Any], *, cwd: Path, expected_task_id: str
) -> dict[str, Any]:
    task_id = str(issue.get("id") or "")
    if not task_id or task_id != expected_task_id:
        return {
            "task_id": expected_task_id,
            "ok": False,
            "unresolved_count": 1,
            "items": [],
            "errors": ["Bead ID is missing or does not match the selected task"],
        }
    metadata = issue.get("metadata")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, Mapping):
        return {
            "task_id": task_id, "ok": False, "unresolved_count": 1,
            "items": [], "errors": ["Bead metadata is malformed"],
        }
    agentflow = metadata.get("agentflow", {})
    if not isinstance(agentflow, Mapping):
        return {
            "task_id": task_id, "ok": False, "unresolved_count": 1,
            "items": [], "errors": ["Bead Agentflow metadata is malformed"],
        }
    if "feedback" in agentflow:
        ledger = agentflow["feedback"]
        if not isinstance(ledger, Mapping):
            return {
                "task_id": task_id, "ok": False, "unresolved_count": 1,
                "items": [], "errors": ["feedback ledger is unreadable or malformed"],
            }
        ledger = dict(ledger)
    else:
        ledger = feedback_backend.empty_ledger(task_id)
    acceptance = agentflow.get("acceptance")
    result = feedback_backend.report(
        ledger, task_id=task_id, root=cwd, acceptance=acceptance
    )
    if isinstance(acceptance, Mapping):
        matrix_errors = _validate_acceptance_data(dict(acceptance))
        if matrix_errors:
            result["errors"] = [
                *result["errors"],
                *[f"acceptance matrix: {error}" for error in matrix_errors],
            ]
            result["ok"] = False
            result["unresolved_count"] = max(1, int(result["unresolved_count"]))
    return result

def _feedback_root_report(cwd: Path, root_id: str) -> dict[str, Any]:
    errors: list[str] = []
    try:
        root_issue = beads_backend.get_issue(cwd, root_id)
        if str(root_issue.get("id") or "") != root_id:
            raise beads_backend.BeadsError("root Bead ID did not match the requested workflow root")
        descendants = beads_backend.root_descendants(cwd, root_id)
    except beads_backend.BeadsError as exc:
        return {
            "root_id": root_id,
            "ok": False,
            "unresolved_count": 1,
            "task_count": 0,
            "tasks": [],
            "errors": [f"cannot enumerate feedback workflow: {exc}"],
        }

    issues: list[Mapping[str, Any]] = [root_issue]
    seen = {root_id}
    for descendant in descendants:
        if not isinstance(descendant, Mapping):
            errors.append("workflow descendant record is unreadable or malformed")
            continue
        descendant_id = str(descendant.get("id") or "")
        if not descendant_id or descendant_id in seen:
            errors.append(f"workflow descendant has a missing or duplicate Bead ID: {descendant_id or '(empty)'}")
            continue
        seen.add(descendant_id)
        issues.append(descendant)

    tasks: list[dict[str, Any]] = []
    unresolved_count = len(errors)
    for issue in issues:
        task_id = str(issue.get("id") or "")
        task_result = _feedback_issue_report(
            issue, cwd=cwd, expected_task_id=task_id
        )
        tasks.append(task_result)
        unresolved_count += int(task_result.get("unresolved_count") or 0)
        errors.extend(
            f"{task_id}: {error}" for error in task_result.get("errors", [])
        )
    return {
        "root_id": root_id,
        "ok": not errors and all(task["ok"] for task in tasks),
        "unresolved_count": unresolved_count,
        "task_count": len(tasks),
        "tasks": tasks,
        "errors": errors,
    }

def usage_record(args: argparse.Namespace) -> int:
    remaining_after = getattr(args, "remaining_after", None)
    legacy_remaining = getattr(args, "remaining", None)
    remaining = legacy_remaining if legacy_remaining is not None else remaining_after
    findings = getattr(args, "findings", None)
    accepted_findings = getattr(args, "accepted_findings", None)
    elapsed_seconds = getattr(args, "elapsed_seconds", None)
    for field in ("remaining", "remaining_before", "remaining_after", "credits_used", "elapsed_seconds"):
        value = getattr(args, field, None)
        if value is not None:
            try:
                finite = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                print(f"--{field.replace('_', '-')} must be a finite number.", file=sys.stderr)
                return 2
    if elapsed_seconds is not None and elapsed_seconds < 0:
        print("--elapsed-seconds must be a finite non-negative number.", file=sys.stderr)
        return 2
    retries = getattr(args, "retries", None)
    evaluation_identity = any(getattr(args, field, "") for field in ("evaluation_id", "variant", "case_id"))
    if retries is None and not evaluation_identity:
        retries = 0  # Preserve the legacy record default; evaluation omissions stay unknown.
    for field in ("retries", "rework_rounds", "unrequested_changes", "human_interventions"):
        value = getattr(args, field, None)
        if value is not None and value < 0:
            print(f"--{field.replace('_', '-')} cannot be negative.", file=sys.stderr)
            return 2
    accepted_result = getattr(args, "accepted_result", "")
    if accepted_result not in {"", "accepted", "rejected"}:
        print("--accepted-result must be accepted or rejected.", file=sys.stderr)
        return 2
    if findings is not None and accepted_findings is not None and accepted_findings > findings:
        print("--accepted-findings cannot exceed --findings.", file=sys.stderr)
        return 2
    try:
        for field in ("auth_mode", "plan", "model", "effort", "project", "task", "role", "task_class", "evaluation_id", "variant", "case_id", "window", "reset_at", "outcome", "source", "note"):
            value = getattr(args, field, "")
            if value:
                privacy_backend.require_safe_text(value, field, limit=1_000)
        for index, check in enumerate(getattr(args, "check", [])):
            privacy_backend.require_safe_text(check, f"check[{index}]", limit=500)
    except privacy_backend.PrivacyError as exc:
        print(f"usage record: {exc}", file=sys.stderr)
        return 2
    try:
        allowance = usage_backend.allowance_reconciliation(
            allowance=getattr(args, "allowance_credits", None),
            actual=getattr(args, "actual_credits", None),
            estimate=getattr(args, "estimated_credits", None),
            source=str(args.source or ""),
        )
    except ValueError as exc:
        print(f"usage record: {exc}", file=sys.stderr)
        return 2
    record = {
        "timestamp": _now(),
        "provider": args.provider,
        "auth_mode": getattr(args, "auth_mode", ""),
        "plan_or_regime": args.plan,
        "model": getattr(args, "model", ""),
        "effort": getattr(args, "effort", ""),
        "fast_mode": getattr(args, "fast_mode", "unknown"),
        "project": getattr(args, "project", ""),
        "task": getattr(args, "task", ""),
        "role": getattr(args, "role", ""),
        "task_class": getattr(args, "task_class", ""),
        "evaluation_id": getattr(args, "evaluation_id", ""),
        "variant": getattr(args, "variant", ""),
        "case_id": getattr(args, "case_id", ""),
        "remaining_percent": remaining,
        "remaining_before_percent": getattr(args, "remaining_before", None),
        "remaining_after_percent": remaining_after,
        "credits_used": getattr(args, "credits_used", None),
        **allowance,
        "window": args.window,
        "reset_at": args.reset_at,
        "elapsed_seconds": elapsed_seconds,
        "retries": retries,
        "checks": getattr(args, "check", []),
        "files": getattr(args, "files", None),
        "bytes": getattr(args, "bytes", None),
        "findings": findings,
        "accepted_findings": accepted_findings,
        "accepted_result": accepted_result,
        "rework_rounds": getattr(args, "rework_rounds", None),
        "unrequested_changes": getattr(args, "unrequested_changes", None),
        "human_interventions": getattr(args, "human_interventions", None),
        "outcome": getattr(args, "outcome", ""),
        "source": args.source,
        "measurement_authority": usage_backend.measurement_authority(args.source),
        "note": args.note,
    }
    _append_jsonl(_state_dir() / "usage.jsonl", record)
    print(f"Recorded {args.provider} snapshot at {record['timestamp']}")
    return 0

def _event_counts(rows: Iterable[dict[str, Any]], days: int) -> dict[str, int]:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    counts = {provider: 0 for provider in PROVIDERS}
    for row in rows:
        try:
            timestamp = dt.datetime.fromisoformat(str(row.get("timestamp", "")))
        except ValueError:
            continue
        if timestamp >= cutoff and row.get("event") in {"SessionStart", "sessionStart"}:
            provider = row.get("provider")
            if provider in counts:
                counts[provider] += 1
    return counts

def usage_report(args: argparse.Namespace) -> int:
    print("Live provider checks (authoritative)")
    for provider, instruction in LIVE_USAGE.items():
        print(f"  {provider:<8} {instruction}")
    rows = _read_jsonl(_state_dir() / "usage.jsonl")
    print("\nLatest saved snapshots")
    for provider in PROVIDERS:
        matching = [row for row in rows if row.get("provider") == provider]
        if not matching:
            print(f"  {provider:<8} none")
            continue
        row = matching[-1]
        remaining = row.get("remaining_percent")
        remaining_text = "unknown" if remaining is None else f"{remaining:g}%"
        print(
            f"  {provider:<8} remaining={remaining_text} window={row.get('window') or '-'} "
            f"reset={row.get('reset_at') or '-'} plan={row.get('plan_or_regime') or '-'} "
            f"model={row.get('model') or '-'} task={row.get('task') or '-'} "
            f"outcome={row.get('outcome') or '-'}"
        )

    events = _read_jsonl(_state_dir() / "events.jsonl")
    counts = _event_counts(events, args.days)
    print(f"\nLocally observed session starts ({args.days} days; not billing data)")
    for provider, count in counts.items():
        print(f"  {provider:<8} {count}")
    yield_value = usage_backend.report(rows)
    print("\nComparable task-class yield (local estimates)")
    for bucket in yield_value["task_classes"]:
        evidence = "n/a" if bucket["evidence_yield"] is None else f"{bucket['evidence_yield']:.1%}"
        print(f"  {bucket['task_class']:<20} success={bucket['success_yield']:.1%} evidence={evidence}")
    return 0

def attention_evaluate(args: argparse.Namespace) -> int:
    try:
        beads = _read_json_value(args.beads)
        bindings = _read_json_value(args.bindings)
        if not isinstance(beads, list) or not isinstance(bindings, list):
            raise ValueError("beads and bindings files must contain JSON lists")
        registry = attention_backend.AttentionRegistry(
            stale_after_seconds=args.stale_after,
            notifications_enabled=args.notify,
            herdr_pilot=args.herdr_pilot,
        )
        records = registry.evaluate(beads, bindings)
        value: Any = {"records": [record.to_dict() for record in records], "notifications": registry.notifications(records), "notification_gate": registry.notification_gate_open}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"attention evaluate: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(value, indent=2, sort_keys=True) if args.json else "\n".join(f"{item.bead_id}: {item.state}" for item in records))
    return 0

def audit_record(args: argparse.Namespace) -> int:
    try:
        evidence = _read_json_value(args.evidence) if args.evidence else []
        if not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
            raise ValueError("--evidence must contain a JSON list of metadata objects")
        event = audit_backend.AuditEvent.create(
            args.event, actor=args.actor, provider=args.provider, model=args.model,
            role=args.role, session=args.session, evidence=evidence,
        )
        audit_backend.AuditLog(Path(args.out).expanduser()).append(event)
    except (OSError, json.JSONDecodeError, ValueError, audit_backend.PrivacyError) as exc:
        print(f"audit record: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(event.to_dict(), indent=2, sort_keys=True) if args.json else f"Recorded {event.event} ({event.attribution})")
    return 0

def search_index(args: argparse.Namespace) -> int:
    try:
        document = search_backend.KnowledgeDocument(
            document_id=args.id, title=args.title, summary=args.summary, source=args.source,
            source_kind=args.source_kind, freshness=args.freshness, authority=args.authority,
            provenance=_read_json_value(args.provenance) if args.provenance else {},
        )
        with search_backend.KnowledgeIndex(args.database) as index:
            index.add(document)
    except (OSError, json.JSONDecodeError, ValueError, search_backend.SearchError) as exc:
        print(f"search index: {exc}", file=sys.stderr)
        return 2
    print(document.document_id)
    return 0

def search_query(args: argparse.Namespace) -> int:
    try:
        with search_backend.KnowledgeIndex(args.database) as index:
            results = index.search(args.query, limit=args.limit, min_authority=args.min_authority, max_age_days=args.max_age_days, source_kind=args.source_kind)
    except (OSError, ValueError, search_backend.SearchError) as exc:
        print(f"search query: {exc}", file=sys.stderr)
        return 2
    value = [result.to_dict() for result in results]
    print(json.dumps(value, indent=2, sort_keys=True) if args.json else "\n".join(f"{item.title} [{item.authority}] {item.source}" for item in results))
    return 0

def memory_status(args: argparse.Namespace) -> int:
    return config_commands_backend.memory_status(
        args,
        project_config=project_config_backend,
        memory_runtime=memory_runtime_backend,
    )

def memory_maintain(args: argparse.Namespace) -> int:
    return config_commands_backend.memory_maintain(
        args,
        project_config=project_config_backend,
        memory_runtime=memory_runtime_backend,
    )

def memory_toggle(args: argparse.Namespace) -> int:
    return config_commands_backend.memory_toggle(
        args,
        project_config=project_config_backend,
        memory_runtime=memory_runtime_backend,
    )

def config_hooks_merge(args: argparse.Namespace) -> int:
    return config_commands_backend.hooks_merge(
        args,
        project_config=project_config_backend,
        installation=installation_backend,
        memory_runtime=memory_runtime_backend,
    )

def usage_yield(args: argparse.Namespace) -> int:
    try:
        value = _read_json_value(args.file) if args.file else _read_jsonl(_state_dir() / "usage.jsonl")
    except (OSError, json.JSONDecodeError) as exc:
        print(f"usage yield: {exc}", file=sys.stderr)
        return 2
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        print("usage yield: input must be a JSON list of usage records", file=sys.stderr)
        return 2
    if getattr(args, "evaluation", False):
        result = {"evaluation": usage_backend.evaluation_report(value)}
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else _format_usage_evaluation(result["evaluation"]))
        return 0
    result = usage_backend.report(value)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else "\n".join(f"{item['task_class']}: success={item['success_yield']:.1%} evidence={item['evidence_yield'] if item['evidence_yield'] is not None else 'n/a'} ({item['measurement']})" for item in result["task_classes"]) or "No comparable task-class records.")
    return 0

def _format_usage_evaluation(value: Mapping[str, Any]) -> str:
    lines = [f"Evaluation records: {value['records']}"]
    for cohort in value["cohorts"]:
        lines.append("/".join((cohort["evaluation_id"], cohort["task_class"], cohort["provider"], cohort["model"], cohort["effort"])))
        for variant, summary in cohort["variants"].items():
            lines.append(f"  {variant}: attempts={summary['attempts']} completed={summary['completed']} usage={summary['usage_measurement_authority']}; outcomes/metrics=local observations")
        for comparison in cohort["comparisons"]:
            lines.append(f"  baseline vs treatment: matched={comparison['matched_cases']} unmatched={comparison['unmatched_cases']} ambiguous-cases={comparison['ambiguous_duplicate_cases']} ambiguous-records={comparison['ambiguous_duplicate_records']}")
            accepted = comparison["accepted_results"]
            lines.append(f"    accepted results: baseline={accepted['counts']['baseline']} treatment={accepted['counts']['treatment']} complete={accepted['complete_pairs']} missing={accepted['missing_pairs']} accepted-count-delta={accepted['accepted_count_delta']} acceptance-rate-delta={accepted['acceptance_rate_delta'] if accepted['acceptance_rate_delta'] is not None else 'n/a'}")
            for metric, delta in comparison["metric_deltas"].items():
                metric_value = delta["mean_treatment_minus_baseline"]
                shown = "n/a" if metric_value is None else f"{metric_value:g}"
                lines.append(f"    {metric} (local): treatment-baseline={shown} n={delta['n']} missing={delta['missing']} invalid={delta['invalid']}")
    if value["excluded"]:
        lines.append(f"Excluded records: {json.dumps(value['excluded'], sort_keys=True)}")
    if not value["cohorts"]:
        lines.append("No comparable evaluation cohorts.")
    lines.append(value["note"])
    return "\n".join(lines)

def usage_optimize(args: argparse.Namespace) -> int:
    """Reconcile a local CodeBurn optimize report without trusting its cost estimate."""

    try:
        value = _read_json_value(args.codeburn)
        if not isinstance(value, dict):
            raise ValueError("CodeBurn report must be a JSON object")
        records = _read_jsonl(_state_dir() / "usage.jsonl")
        workflow_evidence: dict[str, Any] = {}
        if args.workflow_root:
            root = Path(args.root).expanduser().resolve()
            descendants = beads_backend.root_descendants(root, args.workflow_root)
            descendant_ids = {str(item.get("id") or "") for item in descendants}
            terminal = {
                "closed", "done", "completed", "cancelled", "canceled"
            }
            workflow_evidence = {
                "root": args.workflow_root,
                "descendants": len(descendants),
                "terminal_descendants": sum(
                    str(item.get("status") or "").lower() in terminal
                    for item in descendants
                ),
                "dispositions": sum(
                    isinstance(item.get("metadata"), Mapping)
                    and isinstance(item["metadata"].get("agentflow"), Mapping)
                    and bool(item["metadata"]["agentflow"].get("disposition"))
                    for item in descendants
                ),
                "herdr_sessions": 0,
                "authenticated_results": 0,
            }
            state_path = root / ".agentflow/herdr/sessions.json"
            if state_path.is_file():
                state = _load_herdr_state(state_path)
                sessions = state.get("sessions")
                if isinstance(sessions, Mapping):
                    relevant = [
                        item for task_id, item in sessions.items()
                        if str(task_id) in descendant_ids and isinstance(item, Mapping)
                    ]
                    workflow_evidence["herdr_sessions"] = len(relevant)
                    workflow_evidence["authenticated_results"] = sum(
                        _has_authenticated_herdr_result(item) for item in relevant
                    )
        result = usage_backend.reconcile_codeburn(
            value, records, project=args.project, workflow_evidence=workflow_evidence
        )
    except (beads_backend.BeadsError, OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"usage optimize: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        evidence = result["agentflow_evidence"]
        print("CodeBurn reconciliation (advisory; savings are not verified)")
        print(
            f"  Agentflow evidence: {evidence['completed_records']} completed records, "
            f"{evidence['records_with_checks']} with checks, "
            f"{evidence['accepted_findings']} accepted findings"
        )
        for finding in result["findings"]:
            print(f"  {finding['id']}: {finding['disposition']} — {finding['recommendation']}")
    return 0

def context_audit(args: argparse.Namespace) -> int:
    """Audit sanitized provider metadata; never open raw session content."""

    try:
        archive = history_backend.archive_path(getattr(args, "archive", "") or None)
        manifest = history_backend.load_manifest(archive)
        root = Path(getattr(args, "root", ".")).expanduser().resolve()
        try:
            config = project_config_backend.load(root)
        except project_config_backend.ConfigError:
            config = project_config_backend.default_data()
        settings = project_config_backend.guidance_settings(config)
        thresholds = context_budget_backend.ContextThresholds(
            max_children_per_parent=(
                args.max_children if args.max_children is not None
                else int(settings["max_children_per_parent"])
            ),
            max_delegation_depth=(
                args.max_depth if args.max_depth is not None
                else int(project_config_backend.DEFAULT_EXECUTION["max_delegation_depth"])
            ),
            context_pressure_percent=(
                args.context_pressure if args.context_pressure is not None
                else int(settings["context_pressure_percent"])
            ),
        )
        sessions = [
            value for value in manifest.get("sessions", {}).values()
            if isinstance(value, Mapping)
        ]
        report = context_budget_backend.audit(
            sessions, days=args.days, thresholds=thresholds
        )
        herdr_state = _load_herdr_state(root / ".agentflow/herdr/sessions.json")
        herdr_sessions = herdr_state.get("sessions")
        report = context_budget_backend.add_execution_attempts(
            report,
            herdr_sessions if isinstance(herdr_sessions, Mapping) else {},
            policy=execution_backend.ExecutionPolicy.from_mapping(
                project_config_backend.execution_settings(config)
            ),
        )
        if settings["strategic_compaction"]:
            report["strategic_compaction"] = context_budget_backend.compaction_guidance(report)
    except (history_backend.HistoryError, OSError, ValueError) as exc:
        print(f"context audit: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Context audit: {report['sessions']} sessions / {args.days} days")
        print(
            f"  lineage={report['lineage']['child_links']} child links; "
            f"recorded-tokens={report['recorded_total_tokens']}; "
            f"launch-attempts={report['execution']['recorded_attempts']}"
        )
        for finding in report["findings"]:
            print(f"  {finding['severity']:<6} {finding['id']}: {finding['message']} [{finding['session']}]")
        if not report["findings"]:
            print("  no context or model-routing anomalies found")
        print(f"  {report['measurement_note']}")
    return 0

def context_compact(args: argparse.Namespace) -> int:
    try:
        archive = history_backend.archive_path(getattr(args, "archive", "") or None)
        manifest = history_backend.load_manifest(archive)
        sessions = [
            value for value in manifest.get("sessions", {}).values()
            if isinstance(value, Mapping)
        ]
        root = Path(getattr(args, "root", ".")).expanduser().resolve()
        try:
            config = project_config_backend.load(root)
        except project_config_backend.ConfigError:
            config = project_config_backend.default_data()
        settings = project_config_backend.guidance_settings(config)
        thresholds = context_budget_backend.ContextThresholds(
            max_children_per_parent=int(settings["max_children_per_parent"]),
            context_pressure_percent=int(settings["context_pressure_percent"]),
        )
        report = context_budget_backend.audit(sessions, days=args.days, thresholds=thresholds)
        herdr_state = _load_herdr_state(root / ".agentflow/herdr/sessions.json")
        herdr_sessions = herdr_state.get("sessions")
        report = context_budget_backend.add_execution_attempts(
            report,
            herdr_sessions if isinstance(herdr_sessions, Mapping) else {},
            policy=execution_backend.ExecutionPolicy.from_mapping(
                project_config_backend.execution_settings(config)
            ),
        )
        plan = context_budget_backend.compaction_guidance(report)
        plan["enabled_by_config"] = bool(settings["strategic_compaction"])
        plan["invocation_opt_in"] = True
    except (history_backend.HistoryError, OSError, ValueError) as exc:
        print(f"context compact: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True))
    else:
        print("Strategic compaction recommended" if plan["recommended"] else "Strategic compaction not currently indicated")
        for action in plan["actions"]:
            print(f"  - {action}")
    return 0

def verification_guide(args: argparse.Namespace) -> int:
    plan = guidance_backend.verification_plan(Path(args.root))
    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True))
    else:
        print("Verification guidance (planned; no check has been run)")
        for check in plan["checks"]:
            print(f"  {check['stage']:<12} {check['command']}")
    return 0

def herdr_reconcile(args: argparse.Namespace) -> int:
    root = _root_arg(args)
    try:
        descendants = beads_backend.root_descendants(root, args.workflow_root)
        state = _load_herdr_state(_herdr_state_path(args, root))
        sessions = state.get("sessions")
        if not isinstance(sessions, Mapping):
            sessions = {}
        report = reconciliation_backend.reconcile(descendants, sessions)
    except (beads_backend.BeadsError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"herdr reconcile: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("LIFECYCLE CONSISTENT" if report["ok"] else "LIFECYCLE ATTENTION REQUIRED")
        for finding in report["findings"]:
            print(f"  {finding['severity']:<6} {finding['task']}: {finding['message']}")
    return 0 if report["ok"] else 1

def hook(args: argparse.Namespace) -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    event = str(
        payload.get("hook_event_name") or payload.get("hookEventName")
        or payload.get("event") or payload.get("type") or args.event or "unknown"
    )
    raw_cwd = payload.get("cwd")
    hook_cwd = (
        Path(raw_cwd).expanduser().resolve()
        if isinstance(raw_cwd, str) and raw_cwd
        else Path.cwd().resolve()
    )
    # A leased root controller is the workspace authority for its provider
    # session. Editor/plugin cwd can point at the skill that launched the
    # workflow (or another open folder), so prefer a valid protected binding.
    bound_workspace = _validated_bound_workspace(args.provider, payload)
    if bound_workspace is not None:
        hook_cwd = bound_workspace
        payload = dict(payload)
        payload["cwd"] = str(bound_workspace)
    # The event spine is independent from optional recall.  It stores only a
    # normalized metadata envelope and substitutes a synthetic session bucket
    # when a provider omits its session identity.
    event_envelope = None
    try:
        event_payload = dict(payload)
        event_for_spool = event
        event_metadata: dict[str, Any] = {}
        if args.provider == "copilot":
            # Copilot documents sessionStart.timestamp as milliseconds since
            # the Unix epoch. The event spine stores ISO-8601 timestamps.
            native_timestamp = event_payload.get("timestamp")
            if isinstance(native_timestamp, (int, float)) and not isinstance(native_timestamp, bool):
                event_payload["timestamp"] = dt.datetime.fromtimestamp(
                    native_timestamp / 1000, dt.timezone.utc
                ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        elif args.provider == "claude" and event.casefold() == "postmodelswitch":
            # Claude's PostModelSwitch reports the model after a session-level
            # change, fallback, or resume. Its `to_model` is the observed model;
            # the local spool is cooperative evidence, not provider-signed proof.
            event_for_spool = "session.model_change"
            native_data = event_payload.get("data")
            new_model = event_payload.get("to_model")
            if new_model is None and isinstance(native_data, Mapping):
                new_model = native_data.get("to_model")
            if isinstance(new_model, str):
                event_metadata["model"] = new_model
        normalized = events_backend.normalize_event(
            args.provider, event_payload, event=event_for_spool,
            metadata=event_metadata,
        )
        event_envelope = normalized
        spool = events_backend.EventSpool(_state_dir() / "events.jsonl")
        if not events_backend.record_event_safely(spool, normalized):
            events_backend.record_event_safely(spool, normalized)
    except Exception:  # noqa: BLE001 - event capture must be fail-open
        pass
    runtime = None
    runtime_event = None
    plan = None
    runtime_status: dict[str, Any] = {}
    try:
        workflow_workspace = _repository_root(hook_cwd)
        config_path = project_config_backend.config_path(workflow_workspace)
        config = (
            project_config_backend.load(workflow_workspace)
            if config_path.exists() or config_path.is_symlink()
            else project_config_backend.default_data()
        )
        runtime = memory_runtime_backend.MemoryRuntime(
            workflow_workspace, project_config_backend.memory_settings(config)
        )
        runtime_event, plan, runtime_status = runtime.process(
            args.provider, payload, event, record_usage=False,
        )
    except Exception:  # noqa: BLE001 - provider hooks must fail open
        runtime = None
        runtime_event = None
        plan = None

    if event.lower() not in {"sessionstart", "session_start"} and plan is None:
        inactive = context_delivery_backend.plan_context(args.provider, event)
        if inactive.get("status") == "unsupported_event":
            reason = inactive.get("reason") or "unsupported_event"
        elif runtime is None or (
            runtime.enabled and (
                runtime_event is None or runtime_status.get("recall_status") == "unavailable"
            )
        ):
            reason = "recall_unavailable"
        elif not runtime.enabled:
            reason = "recall_disabled"
        else:
            reason = "recall_not_requested"
        if runtime is not None:
            try:
                runtime.record_delivery({
                    "provider": inactive.get("provider", args.provider),
                    "event": inactive.get("event", "unknown"),
                    "capability": inactive.get("capability", "unknown"),
                    "client_version": payload.get("client_version"),
                    "event_envelope": runtime_event or event_envelope,
                    "recall_status": (
                        "unavailable" if runtime.enabled and (
                            runtime_event is None or runtime_status.get("recall_status") == "unavailable"
                        ) else
                        "disabled" if not runtime.enabled else "not_requested"
                    ),
                    "selected_item_count": 0,
                    "retained_item_count": 0,
                    "omitted_item_count": 0,
                    "context_characters": 0,
                    "context_bytes": 0,
                    "context_sha256": None,
                    "cap_unit": inactive.get("cap_unit"),
                    "cap_value": inactive.get("cap_value"),
                    "included": [],
                    "omitted": [],
                    "stage": "omitted",
                    "reason": reason,
                })
            except Exception:  # noqa: BLE001 - receipt storage must not break provider hooks
                pass
        return 0
    context_plan: dict[str, Any]
    try:
        prime = beads_backend.prime(_repository_root(hook_cwd), truncate=False)
    except beads_backend.BeadsError:
        prime = ""

    context_plan = context_delivery_backend.plan_context(
        args.provider, event, prime=prime,
        memory_items=plan.items if plan is not None else (),
    )
    recall_status = (
        "unavailable" if runtime is None
        else "disabled" if not runtime.enabled
        else "unavailable" if runtime_event is None
        else runtime_status.get("recall_status", "not_requested") if plan is None
        else "selected" if plan.items
        else "empty"
    )
    envelope = runtime_event or event_envelope
    selected_count = len(plan.items) if plan is not None else 0
    included = context_plan.get("included", [])
    omitted = context_plan.get("omitted", [])
    receipt_base = {
        "provider": context_plan.get("provider", args.provider),
        "event": context_plan.get("event", "unknown"),
        "capability": context_plan.get("capability"),
        "client_version": payload.get("client_version"),
        "event_envelope": envelope,
        "recall_status": recall_status,
        "selected_item_count": selected_count,
        "retained_item_count": sum(item.get("kind") == "memory_record" for item in included),
        "omitted_item_count": sum(item.get("kind") == "memory_record" for item in omitted),
        "context_characters": context_plan.get("context_characters", 0),
        "context_bytes": context_plan.get("context_bytes", 0),
        "context_sha256": context_plan.get("context_sha256"),
        "cap_unit": context_plan.get("cap_unit"),
        "cap_value": context_plan.get("cap_value"),
        "included": included,
        "omitted": omitted,
    }

    def record(stage: str, reason: str = "") -> None:
        if runtime is None:
            return
        try:
            receipt = {**receipt_base, "stage": stage, "reason": reason}
            if stage in {"failed", "omitted"}:
                planned_included = receipt_base.get("included", [])
                failed_memory = [
                    component for component in planned_included
                    if component.get("kind") == "memory_record"
                ]
                receipt["included"] = [
                    component for component in planned_included
                    if component.get("kind") != "memory_record"
                ]
                receipt["omitted"] = [
                    *receipt_base.get("omitted", []),
                    *(
                        {**component, "reason": reason or stage}
                        for component in failed_memory
                    ),
                ]
                receipt["retained_item_count"] = 0
                receipt["omitted_item_count"] = selected_count
            runtime.record_delivery(receipt)
        except Exception:  # noqa: BLE001 - receipt storage must not break provider hooks
            pass

    def finish_delivery(retained_items: Any = ()) -> None:
        if runtime is None:
            return
        try:
            runtime.finish_delivery(runtime_event, plan, tuple(retained_items))
        except Exception:  # noqa: BLE001 - usage accounting must not break provider hooks
            pass

    if context_plan.get("status") != "ready":
        reason = context_plan.get("reason") or "unsupported_event"
        stage = "failed" if reason == "mandatory_context_exceeds_cap" else "omitted"
        finish_delivery()
        record(stage, reason)
        return 0
    output = context_delivery_backend.serialize_context(context_plan)
    if output is None:
        finish_delivery()
        record("omitted", "unsupported_event")
        return 0

    record("prepared")
    try:
        serialized = json.dumps(output)
    except (TypeError, ValueError, UnicodeError):
        finish_delivery()
        record("failed", "serialization_failed")
        return 0
    try:
        wire = serialized + "\n"
        if sys.stdout.write(wire) != len(wire):
            raise OSError("hook response was only partially written")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - provider hooks remain fail-open on a closed pipe
        finish_delivery()
        record("failed", "output_write_failed")
        return 0
    finish_delivery(context_plan.get("retained_memory_items", ()))
    record("emitted")
    return 0
