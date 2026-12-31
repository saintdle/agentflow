"""Review disposition, fix routing, and launch budget commands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Callable, Iterable, Mapping
from agentflow import beads as beads_backend
from agentflow import execution as execution_backend
from agentflow import launch_budget as launch_budget_backend
from agentflow import project_config as project_config_backend

from agentflow.commands.common import (
    _agentflow_metadata,
    _append_jsonl,
    _issue_labels,
    _now,
    _slug,
    _task_cwd,
)
from agentflow.commands.authority import (
    _accounting_indeterminate,
    _controller_execution_policy,
    _launch_task_metadata,
    _load_herdr_state,
    _workflow_session_records,
)


def review_record(args: argparse.Namespace) -> int:
    if args.status == "accepted" and args.severity in {"high", "medium"} and not args.reproduction:
        print("Accepted high/medium findings require --reproduction.", file=sys.stderr)
        return 2
    record = {
        "timestamp": _now(),
        "task_id": args.task,
        "finding_id": args.finding,
        "severity": args.severity,
        "class": args.finding_class,
        "status": args.status,
        "evidence": args.evidence,
        "reproduction": args.reproduction,
        "expected": args.expected,
        "actual": args.actual,
        "proposed_correction": args.correction,
        "authoritative_gate": args.gate,
        "confidence": args.confidence,
        "owner": args.owner,
        "note": args.note,
    }
    bead_id = getattr(args, "bead", "")
    if bead_id and args.out:
        print("Use either --bead or --out, not both.", file=sys.stderr)
        return 2
    if bead_id:
        task_cwd = _task_cwd(args)
        try:
            issue = beads_backend.get_issue(task_cwd, bead_id)
            metadata = issue.get("metadata")
            agentflow = metadata.get("agentflow") if isinstance(metadata, dict) else None
            reviews = agentflow.get("reviews") if isinstance(agentflow, dict) else None
            durable_reviews = list(reviews) if isinstance(reviews, list) else []
            durable_reviews.append(record)
            beads_backend.update_agentflow_metadata(
                task_cwd, bead_id, {"reviews": durable_reviews}
            )
            beads_backend.add_comment(
                task_cwd,
                bead_id,
                (
                    f"Agentflow review {args.finding}: {args.status} "
                    f"{args.severity} {args.finding_class}; evidence: {args.evidence}"
                ),
            )
        except beads_backend.BeadsError as exc:
            print(f"Cannot record review on bead: {exc}", file=sys.stderr)
            return 2
        print(f"bead:{bead_id}")
    else:
        output = (
            Path(args.out).expanduser()
            if args.out
            else _task_cwd(args)
            / ".agentflow/handoffs"
            / f"{_slug(args.task)}-reviews.jsonl"
        )
        _append_jsonl(output, record)
        print(output.resolve())
    return 0

def _budget_reject(args: argparse.Namespace, message: str) -> int:
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "error": message}, sort_keys=True))
    else:
        print(f"BUDGET REJECTED: {message}", file=sys.stderr)
    return 2

def _budget_consumption(cwd: Path, workflow_root: str) -> tuple[int, int]:
    """Count this root's managed launches exactly as dispatch admission does."""
    state_path = cwd / ".agentflow/herdr/sessions.json"
    if not state_path.exists() and not (cwd / ".agentflow").is_dir():
        raise _accounting_indeterminate(
            f"{cwd} has no Agentflow workspace state, so launches cannot be counted; "
            "pass --cwd with the workspace root that dispatches this workflow"
        )
    try:
        state = _load_herdr_state(state_path)
    except (OSError, ValueError) as exc:
        raise _accounting_indeterminate(
            f"Herdr session history is corrupt; root launch accounting is unavailable: {exc}"
        ) from exc
    records = _workflow_session_records(cwd, cwd, workflow_root, state.get("sessions", {}))
    total, active, _expensive = execution_backend.summarize_attempts(records)
    return total, active

def _budget_write(
    cwd: Path, workflow_root: str, issue: dict[str, Any],
    baseline: launch_budget_backend.LaunchBaseline,
) -> None:
    # Beads has no compare-and-swap, so refuse a changed root before writing and
    # verify the whole Agentflow map afterwards; other root keys must survive.
    current = beads_backend.get_issue(cwd, workflow_root)
    if current.get("metadata") != issue.get("metadata"):
        raise beads_backend.BeadsError(
            "root metadata changed while the budget command ran; rerun the command"
        )
    value = baseline.to_dict()
    beads_backend.update_agentflow_metadata(
        cwd, workflow_root, {launch_budget_backend.METADATA_KEY: value}, snapshot=current,
    )
    expected = {**_agentflow_metadata(current), launch_budget_backend.METADATA_KEY: value}
    if _agentflow_metadata(beads_backend.get_issue(cwd, workflow_root)) != expected:
        raise beads_backend.BeadsError(
            "root metadata read-back does not match the launch baseline write; "
            "another writer may have changed the root"
        )

def _budget_emit(args: argparse.Namespace, payload: Mapping[str, Any], text: str) -> int:
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **payload}, indent=2, sort_keys=True))
    else:
        print(text)
    return 0

def budget_command(args: argparse.Namespace) -> int:
    """Freeze, revise, or report a root's original launch baseline."""
    cwd = _task_cwd(args)
    workflow_root = str(args.workflow_root or "")
    action = str(args.budget_command)
    try:
        issue = beads_backend.get_issue(cwd, workflow_root)
        agentflow = _agentflow_metadata(issue)
        baseline = launch_budget_backend.parse(agentflow.get(launch_budget_backend.METADATA_KEY))
        if action == "freeze":
            if baseline is not None:
                return _budget_reject(
                    args, f"{workflow_root} already has a frozen baseline; use agentflow budget revise"
                )
            planned = getattr(args, "planned_tasks", None)
            if planned is None:
                descendants = beads_backend.root_descendants(cwd, workflow_root)
                planned = sum(bool(_launch_task_metadata(item)) for item in descendants)
                if planned < 1:
                    return _budget_reject(
                        args, "no launchable tasks found; pass --planned-tasks with the approved graph size"
                    )
            policy = _controller_execution_policy(cwd, cwd, workflow_root, root_issue=issue)
            baseline = launch_budget_backend.freeze(
                planned_tasks=planned, multiplier=policy.launch_budget_multiplier, now=_now(),
            )
            _budget_write(cwd, workflow_root, issue, baseline)
            return _budget_emit(args, {"action": "freeze", "baseline": baseline.to_dict()}, (
                f"BUDGET FROZEN {workflow_root}: {baseline.original_tasks} tasks x "
                f"{baseline.launch_budget_multiplier} = original cap {baseline.original_launch_budget}"
            ))
        if baseline is None and action != "status":
            return _budget_reject(
                args, f"{workflow_root} has no frozen baseline; run agentflow budget freeze first"
            )
        if action == "revise":
            consumed, _active = _budget_consumption(cwd, workflow_root)
            previous = baseline.current_cap
            baseline = launch_budget_backend.revise(
                baseline, new_cap=args.new_cap, decision_ref=args.decision_ref,
                reason=args.reason, consumed=consumed, now=_now(),
            )
            _budget_write(cwd, workflow_root, issue, baseline)
            revision = baseline.revisions[-1]
            return _budget_emit(args, {"action": "revise", "revision": revision.to_dict()}, (
                f"BUDGET REVISED {workflow_root}: cap {previous} -> {revision.new_cap} "
                f"(revision {revision.revision}, consumed {consumed}, original cap "
                f"{baseline.original_launch_budget} unchanged)"
            ))
        if action == "approach":
            baseline = launch_budget_backend.record_approach(
                baseline, approach=args.approach, outcome=args.outcome,
                task=args.task or "", reference=args.decision_ref or "", now=_now(),
            )
            _budget_write(cwd, workflow_root, issue, baseline)
            state = baseline.approach_state(args.approach)
            return _budget_emit(args, {"action": "approach", "approach": state.to_dict()}, (
                f"BUDGET APPROACH {workflow_root}: {state.approach!r} "
                f"{state.failures_since_decision} failure(s) since last decision; "
                + ("STOPPED pending an owner decision" if state.blocked else "may continue")
            ))
        consumed, active = _budget_consumption(cwd, workflow_root)
        report = launch_budget_backend.reforecast(
            baseline, root=workflow_root, consumed=consumed, active=active,
            descendants=beads_backend.root_descendants(cwd, workflow_root),
        )
        cap_text = (
            f"cap {report['current_cap']} (original {report['original_launch_budget']}, "
            f"{report['original_threshold']} original threshold)"
            if baseline is not None else "no frozen baseline"
        )
        serial = report["remaining_serial_path"]
        return _budget_emit(args, {"action": "status", "reforecast": report}, (
            f"BUDGET STATUS {workflow_root}: consumed {consumed} launches; {cap_text}; "
            f"active {active}; open tasks {report['remaining_open_tasks']}; serial path "
            f"{serial if serial is not None else 'unavailable'}; external waits "
            f"{report['external_waits']}\n{report['recommendation']}"
        ))
    except launch_budget_backend.LaunchBaselineError as exc:
        return _budget_reject(args, str(exc))
    except execution_backend.AccountingIndeterminate as exc:
        return _budget_reject(args, f"{exc.finding.message} {exc.finding.recommendation}")
    except (beads_backend.BeadsError, project_config_backend.ConfigError,
            execution_backend.ExecutionPolicyError) as exc:
        return _budget_reject(args, str(exc))

def review_route_fix(args: argparse.Namespace) -> int:
    task_cwd = _task_cwd(args)
    try:
        review = beads_backend.get_issue(task_cwd, args.review)
        writer = beads_backend.get_issue(task_cwd, args.writer)
    except beads_backend.BeadsError as exc:
        print(f"Cannot route review fix: {exc}", file=sys.stderr)
        return 2

    review_metadata = _agentflow_metadata(review)
    routed = review_metadata.get("routed_fixes")
    routed_fixes = dict(routed) if isinstance(routed, dict) else {}
    if args.finding in routed_fixes:
        existing = str(routed_fixes[args.finding])
        print(
            f"Finding {args.finding} is already routed to {existing}; "
            "no duplicate fix bead was created.",
            file=sys.stderr,
        )
        return 2

    parent = str(writer.get("parent") or review.get("parent") or "")
    if not parent:
        print("Cannot route review fix without a shared parent workflow.", file=sys.stderr)
        return 2
    assignee = args.assignee or str(writer.get("assignee") or "")
    capability_labels = [
        label for label in _issue_labels(writer) if label.startswith("af:cap:")
    ]
    title = args.title or f"Fix {args.finding} from {review.get('title') or args.review}"
    metadata = {
        "agentflow": {
            "stage": "fix",
            "finding": args.finding,
            "source_review": args.review,
            "original_writer": args.writer,
        }
    }
    try:
        fix = beads_backend.create_issue(
            task_cwd,
            title=title,
            description=args.description,
            acceptance=args.acceptance,
            parent=parent,
            labels=[
                "agentflow",
                "af:stage:fix",
                "af:role:writer",
                *capability_labels,
            ],
            assignee=assignee,
            dependencies=[f"blocks:{args.review}"],
            metadata=metadata,
        )
        fix_id = str(fix["id"])
        # Re-open the review as assigned-but-waiting. When the correction closes,
        # the same reviewer can atomically reclaim it before shared queue work.
        beads_backend.update_issue(task_cwd, args.review, status="open")
        routed_fixes[args.finding] = fix_id
        beads_backend.update_agentflow_metadata(
            task_cwd, args.review, {"routed_fixes": routed_fixes}
        )
        beads_backend.add_comment(
            task_cwd,
            args.review,
            (
                f"Agentflow routed finding {args.finding} to {title} ({fix_id}); "
                f"original writer: {writer.get('title') or args.writer} ({args.writer})."
            ),
        )
    except beads_backend.BeadsError as exc:
        print(f"Cannot route review fix: {exc}", file=sys.stderr)
        return 2

    writer_title = str(writer.get("title") or args.writer)
    print(f"ROUTED {title} ({fix_id})")
    print(f"Original writer: {writer_title} ({args.writer})")
    print(f"Assignee: {assignee or 'unassigned shared queue'}")
    print(f"Review waiting for fix: {review.get('title') or args.review} ({args.review})")
    print(
        f'Next request: Complete "{title}" ({fix_id}); the review becomes '
        "claimable again when this fix closes."
    )
    return 0
