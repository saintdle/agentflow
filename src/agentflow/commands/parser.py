"""Top-level argparse CLI parser wiring all agentflow subcommands."""

from __future__ import annotations

import argparse
from agentflow import __version__
from agentflow import assets as assets_backend
from agentflow import config_commands as config_commands_backend
from agentflow import feedback as feedback_backend
from agentflow import herdr as herdr_backend
from agentflow import history as history_backend
from agentflow import session_control as session_control_backend

from agentflow.commands.common import (
    ACCEPTANCE_LANES,
    ACCEPTANCE_SCOPES,
    PROVIDERS,
    REVIEW_DISPOSITIONS,
    TASK_CLASSES,
    WORKFLOW_STAGES,
    _state_dir,
)
from agentflow.commands.workspace import (
    assess_repository,
    assets_install,
    assets_lock,
    assets_verify,
    checkpoint_show,
    checkpoint_write,
    history_apply_summary,
    history_artifact_list,
    history_artifact_register,
    history_artifact_unregister,
    history_pending,
    history_schedule,
    history_status,
    history_sync,
    worktree_provision,
    worktree_retire,
    worktree_status,
)
from agentflow.commands.ci import (
    ci_supersede,
    ci_watch,
    ci_watch_commit,
)
from agentflow.commands.native import (
    native_accept,
    native_approve,
    native_observe,
)
from agentflow.commands.handoff import (
    handoff_create,
    handoff_from_bead,
    handoff_launch,
    handoff_package,
    handoff_preflight,
)
from agentflow.commands.authority import preflight_root
from agentflow.commands.observability import (
    acceptance_create,
    acceptance_set,
    acceptance_validate,
    attention_evaluate,
    audit_record,
    config_hooks_merge,
    context_audit,
    context_compact,
    feedback_disposition,
    feedback_intake,
    feedback_report,
    herdr_reconcile,
    hook,
    memory_maintain,
    memory_status,
    memory_toggle,
    search_index,
    search_query,
    usage_optimize,
    usage_record,
    usage_report,
    usage_yield,
    verification_guide,
)
from agentflow.commands.install import (
    beads_explain,
    beads_init,
    beads_status,
    config_show,
    doctor,
    init_project,
    install,
    policy_audit,
    policy_migrate,
    skills_add,
    skills_doctor,
    skills_list,
    skills_remove,
    skills_sync,
    worker_pull,
)
from agentflow.commands.review import (
    budget_command,
    review_record,
    review_route_fix,
)
from agentflow.commands.herdr import (
    herdr_attention,
    herdr_launch,
    herdr_result,
    herdr_session,
    herdr_submit,
)
from agentflow.commands.controller import (
    controller_approve_waiver,
    controller_progress,
    controller_recover_preidentity,
    controller_repair_abandoned_epoch,
    controller_resume,
    controller_retire_superseded_legacy_preidentity,
    controller_rotate,
    controller_start,
    controller_status,
    controller_stop,
    controller_supervise,
    worker_claim,
)


def build_parser() -> argparse.ArgumentParser:
    from agentflow.commands import status as status_cmd

    parser = argparse.ArgumentParser(prog="agentflow", description="Cross-provider coding-agent workflow helper")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    status_cmd.register(sub)

    controller_parser = sub.add_parser(
        "controller", help="Lease, resume, inspect, and stop one persistent workflow root"
    )
    controller_sub = controller_parser.add_subparsers(dest="controller_command", required=True)

    def add_controller_common(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument("--root", required=True)
        command_parser.add_argument("--controller", default="agentflow-controller")
        command_parser.add_argument("--state-path", default="")
        command_parser.add_argument("--checkpoint-path", default="")
        command_parser.add_argument("--stale-after", type=float, default=300.0)
        command_parser.add_argument("--takeover", action="store_true")
        command_parser.add_argument("--workflow-root", default="", help="exact Beads root ID to traverse")
        command_parser.add_argument("--resume-token", default="", help="proof for authenticated reattach to a live lease")
        command_parser.add_argument(
            "--resume-key-file", default="",
            help="external 0600 controller-credential path for protected reattach and "
                 "signing authority; workspace-local paths are rejected",
        )
        command_parser.add_argument(
            "--once", action="store_true",
            help="expose exactly one deterministic claim/dispatch/detect transition, for "
                 "diagnostics; otherwise the controller heartbeats while looping to "
                 "GOAL_COMPLETE, TASK_BLOCKED, USER_ACTION_REQUIRED, ROTATION_REQUIRED, "
                 "or a durable deadline result",
        )
        command_parser.add_argument("--poll-interval", type=float, default=5.0)
        command_parser.add_argument(
            "--deadline", type=float, default=3600.0,
            help="maximum loop seconds; zero is an immediate durable incomplete result",
        )
        command_parser.add_argument(
            "--identity-deadline", type=float, default=300.0,
            help="seconds a task may stay identity_pending before a durable "
                 "USER_ACTION_REQUIRED halt (never a silent relaunch)",
        )
        command_parser.add_argument("--json", action="store_true")

    controller_start_parser = controller_sub.add_parser(
        "start", help="Acquire the root lease and run until completion or an explicit halt"
    )
    add_controller_common(controller_start_parser)
    controller_start_parser.set_defaults(func=controller_start)
    controller_resume_parser = controller_sub.add_parser(
        "resume", help="Reattach to a resumable root and continue its durable workflow"
    )
    add_controller_common(controller_resume_parser)
    controller_resume_parser.add_argument(
        "--acknowledge-no-ready-halt", action="store_true",
        help="explicitly acknowledge a recognized no-ready-work halt after a fresh safe-boundary check",
    )
    controller_resume_parser.add_argument(
        "--continue-after-cancelled-preidentity", metavar="CANCELLED_TASK",
        help="explicitly continue a signed cancelled preidentity halt; requires --continue-task",
    )
    controller_resume_parser.add_argument(
        "--continue-after-expired-task", metavar="EXPIRED_TASK",
        help="explicitly continue a signed expired bound-task halt; requires --continue-task",
    )
    controller_resume_parser.add_argument(
        "--continue-after-rejected-launch", metavar="REJECTED_TASK",
        help="continue a signed before-spawn rejection with a distinct --continue-task; never reset attempts",
    )
    controller_resume_parser.add_argument(
        "--continue-task", metavar="READY_TASK",
        help="exact distinct ready descendant to claim after cancelled preidentity recovery",
    )
    controller_resume_parser.set_defaults(func=controller_resume)
    controller_recover_parser = controller_sub.add_parser(
        "recover-preidentity",
        help="Retire one expired identity-pending launch only after Herdr confirms its exact pane is absent",
    )
    controller_recover_parser.add_argument("--root", required=True)
    controller_recover_parser.add_argument("--workflow-root", required=True)
    controller_recover_parser.add_argument("--controller", default="agentflow-controller")
    controller_recover_parser.add_argument("--task", required=True)
    controller_recover_parser.add_argument("--launch-id", required=True)
    controller_recover_parser.add_argument("--pane-id", required=True)
    controller_recover_parser.add_argument("--state-path", default="")
    controller_recover_parser.add_argument("--checkpoint-path", default="")
    controller_recover_parser.add_argument("--stale-after", type=float, default=300.0)
    controller_recover_parser.add_argument("--json", action="store_true")
    controller_recover_parser.set_defaults(func=controller_recover_preidentity)
    controller_legacy_retire_parser = controller_sub.add_parser(
        "retire-superseded-legacy-preidentity",
        help="Retire an unbudgeted legacy identity-pending launch after its owning scope is superseded",
    )
    controller_legacy_retire_parser.add_argument("--root", required=True)
    controller_legacy_retire_parser.add_argument("--workflow-root", required=True)
    controller_legacy_retire_parser.add_argument("--controller", default="agentflow-controller")
    controller_legacy_retire_parser.add_argument("--task", required=True)
    controller_legacy_retire_parser.add_argument("--launch-id", required=True)
    controller_legacy_retire_parser.add_argument("--pane-id", required=True)
    controller_legacy_retire_parser.add_argument("--state-path", default="")
    controller_legacy_retire_parser.add_argument("--checkpoint-path", default="")
    controller_legacy_retire_parser.add_argument("--stale-after", type=float, default=300.0)
    controller_legacy_retire_parser.add_argument("--json", action="store_true")
    controller_legacy_retire_parser.set_defaults(func=controller_retire_superseded_legacy_preidentity)
    controller_epoch_repair_parser = controller_sub.add_parser(
        "repair-abandoned-epoch",
        help=(
            "Repair one explicitly acknowledged unowned epoch gap from exact protected snapshots; "
            "does not dispatch a task"
        ),
    )
    controller_epoch_repair_parser.add_argument("--root", required=True)
    controller_epoch_repair_parser.add_argument("--workflow-root", required=True)
    controller_epoch_repair_parser.add_argument("--controller", default="agentflow-controller")
    controller_epoch_repair_parser.add_argument("--task", required=True)
    controller_epoch_repair_parser.add_argument("--launch-id", required=True)
    controller_epoch_repair_parser.add_argument("--pane-id", required=True)
    controller_epoch_repair_parser.add_argument("--state-path", default="")
    controller_epoch_repair_parser.add_argument("--checkpoint-path", default="")
    controller_epoch_repair_parser.add_argument("--stale-after", type=float, default=300.0)
    controller_epoch_repair_parser.add_argument(
        "--acknowledge-abandoned-epoch", action="store_true", required=True,
        help="owner acknowledgement for this exact single abandoned epoch snapshot",
    )
    controller_epoch_repair_parser.add_argument("--abandoned-epoch", type=int, required=True)
    controller_epoch_repair_parser.add_argument("--expected-state-sha256", required=True)
    controller_epoch_repair_parser.add_argument("--expected-checkpoint-sha256", required=True)
    controller_epoch_repair_parser.add_argument("--expected-contract-sha256", required=True)
    controller_epoch_repair_parser.add_argument("--json", action="store_true")
    controller_epoch_repair_parser.set_defaults(func=controller_repair_abandoned_epoch)
    controller_supervise_parser = controller_sub.add_parser(
        "supervise",
        help="Run one protected root supervisor in a separate terminal; explicitly rerun it after a crash",
    )
    add_controller_common(controller_supervise_parser)
    controller_supervise_parser.set_defaults(func=controller_supervise)
    controller_status_parser = controller_sub.add_parser(
        "status", help="Inspect the root lease, phase, active work, and halt reason"
    )
    add_controller_common(controller_status_parser)
    controller_status_parser.set_defaults(func=controller_status)
    controller_progress_parser = controller_sub.add_parser(
        "progress",
        help="Record task-aware progress or a named approach failure in the durable session budget",
    )
    add_controller_common(controller_progress_parser)
    controller_progress_parser.add_argument("--event", choices=sorted(session_control_backend.EVENTS), required=True)
    controller_progress_parser.add_argument("--task-class", choices=sorted(session_control_backend.TASK_CLASSES), required=True)
    controller_progress_parser.add_argument("--task", default="")
    controller_progress_parser.add_argument("--phase", default="")
    controller_progress_parser.add_argument("--approach", default="")
    controller_progress_parser.add_argument("--evidence", default="")
    controller_progress_parser.add_argument("--rotate-after-tasks", type=int)
    controller_progress_parser.add_argument("--rotate-after-phases", type=int)
    controller_progress_parser.add_argument("--same-approach-limit", type=int)
    controller_progress_parser.set_defaults(func=controller_progress)
    controller_rotate_parser = controller_sub.add_parser(
        "rotate",
        help="Write a transcript-free fresh-chat packet and begin a new context budget generation",
    )
    add_controller_common(controller_rotate_parser)
    controller_rotate_parser.set_defaults(func=controller_rotate)
    controller_stop_parser = controller_sub.add_parser(
        "stop", help="Request a clean stop while preserving resumable controller state"
    )
    add_controller_common(controller_stop_parser)
    controller_stop_parser.set_defaults(func=controller_stop)
    controller_waiver_parser = controller_sub.add_parser(
        "approve-waiver", help="Record an exact waiver through the fenced controller"
    )
    add_controller_common(controller_waiver_parser)
    controller_waiver_parser.add_argument("--task", required=True)
    controller_waiver_parser.add_argument("--acceptance-id", required=True)
    controller_waiver_parser.add_argument("--approval-ref", required=True)
    controller_waiver_parser.add_argument("--approved-by", required=True)
    controller_waiver_parser.add_argument("--approved-at", default="")
    controller_waiver_parser.add_argument("--reason", default="")
    controller_waiver_parser.set_defaults(func=controller_approve_waiver)

    preflight_parser = sub.add_parser("preflight", help="Evaluate one stable root-wide launch snapshot")
    preflight_sub = preflight_parser.add_subparsers(dest="preflight_command", required=True)
    root_preflight_parser = preflight_sub.add_parser("root")
    root_preflight_parser.add_argument("--root", default=".")
    root_preflight_parser.add_argument("--base", default="")
    root_preflight_parser.add_argument("--workspace-kind", choices=("git", "directory"), default="")
    root_preflight_parser.add_argument("--workspace-root", default="")
    root_preflight_parser.add_argument("--context", action="append", default=[])
    root_preflight_parser.add_argument("--boundary", default="")
    root_preflight_parser.add_argument("--matrix", action="append", default=[])
    root_preflight_parser.add_argument("--tool", action="append", default=[])
    root_preflight_parser.add_argument("--provider", choices=PROVIDERS, default="")
    root_preflight_parser.add_argument("--role", default="")
    root_preflight_parser.add_argument("--model", default="")
    root_preflight_parser.add_argument("--effort", default="")
    root_preflight_parser.add_argument(
        "--selective-model", action="store_true",
        help="Explicitly select a policy-approved selective model such as Codex Terra",
    )
    root_preflight_parser.add_argument("--policy", default="")
    root_preflight_parser.add_argument(
        "--policy-version", default="",
        help="exact configured policy id; defaults to the id in the resolved policy",
    )
    root_preflight_parser.add_argument("--workflow-root", default="")
    root_preflight_parser.add_argument("--task", default="")
    root_preflight_parser.add_argument("--actor", default="")
    root_preflight_parser.add_argument("--session-id", default="")
    root_preflight_parser.add_argument("--lease", default="")
    root_preflight_parser.add_argument("--claim", default="")
    root_preflight_parser.add_argument("--handoff", default="")
    root_preflight_parser.add_argument("--herdr-session", default="")
    root_preflight_parser.add_argument("--herdr-protocol", default="")
    root_preflight_parser.add_argument(
        "--transport", choices=("herdr",), default="herdr",
        help="typed provider transport",
    )
    root_preflight_parser.add_argument("--duplicate-session", action="append", default=[])
    root_preflight_parser.add_argument("--external", action="store_true")
    root_preflight_parser.add_argument("--authenticated-confinement", action="store_true")
    root_preflight_parser.add_argument("--json", action="store_true")
    root_preflight_parser.set_defaults(func=preflight_root)

    herdr_parser = sub.add_parser("herdr", help="Persist named Herdr launch and structured result bindings")
    herdr_sub = herdr_parser.add_subparsers(dest="herdr_command", required=True)
    herdr_launch_parser = herdr_sub.add_parser("launch")
    herdr_launch_parser.add_argument("--root", default=".")
    herdr_launch_parser.add_argument("--session-name", "--name", dest="session_name", required=True)
    herdr_launch_parser.add_argument("--agent-name", default="")
    herdr_launch_parser.add_argument("--task", "--task-id", dest="task", required=True)
    herdr_launch_parser.add_argument("--claim", "--claim-id", dest="claim", required=True)
    herdr_launch_parser.add_argument("--lease", "--lease-id", dest="lease", required=True)
    herdr_launch_parser.add_argument("--workflow-root", default="", help="exact Beads root ID; Beads becomes the claim authority")
    herdr_launch_parser.add_argument("--actor", default="", help="expected Beads assignee for the exact task")
    herdr_launch_parser.add_argument("--provider", choices=PROVIDERS, required=True)
    herdr_launch_parser.add_argument(
        "--transport", choices=("herdr",), default="herdr",
        help="typed provider transport",
    )
    herdr_launch_parser.add_argument("--role", required=True)
    herdr_launch_parser.add_argument("--model", required=True)
    herdr_launch_parser.add_argument("--effort", required=True)
    herdr_launch_parser.add_argument("--selective-model", action="store_true")
    herdr_launch_parser.add_argument("--session-id", default="")
    herdr_launch_parser.add_argument(
        "--handoff", default="",
        help="validated confined handoff artifact; required for controller launches",
    )
    herdr_launch_parser.add_argument(
        "--execution-root", default="",
        help="hash-verified sterile package root; authority remains in --root",
    )
    herdr_launch_parser.add_argument("--handoff-content-sha256", default="")
    herdr_launch_parser.add_argument("--handoff-manifest-sha256", default="")
    herdr_launch_parser.add_argument("--handoff-preflight-sha256", default="")
    herdr_launch_parser.add_argument("--root-preflight-sha256", default="")
    herdr_launch_parser.add_argument("--acceptance-id", dest="acceptance_ids", action="append", default=[])
    herdr_launch_parser.add_argument("--policy", default="")
    herdr_launch_parser.add_argument("--state-path", default="")
    herdr_launch_parser.add_argument("--dry-run", action="store_true")
    herdr_launch_parser.add_argument("--json", action="store_true")
    herdr_launch_parser.set_defaults(func=herdr_launch)
    herdr_session_parser = herdr_sub.add_parser("session")
    herdr_session_parser.add_argument("--root", default=".")
    herdr_session_parser.add_argument("--task", "--task-id", dest="task", default="")
    herdr_session_parser.add_argument("--state-path", default="")
    herdr_session_parser.add_argument("--json", action="store_true")
    herdr_session_parser.set_defaults(func=herdr_session)
    herdr_submit_parser = herdr_sub.add_parser(
        "submit", help="Finalize an untrusted provider result for controller ingestion"
    )
    herdr_submit_parser.add_argument("--contract", required=True)
    herdr_submit_parser.add_argument("--file", required=True)
    herdr_submit_parser.add_argument("--json", action="store_true")
    herdr_submit_parser.set_defaults(func=herdr_submit)
    herdr_result_parser = herdr_sub.add_parser("result")
    herdr_result_parser.add_argument("--root", default=".")
    herdr_result_parser.add_argument("--task", "--task-id", dest="task", default="")
    herdr_result_parser.add_argument("--file", default="")
    herdr_result_parser.add_argument("--contract", default="")
    herdr_result_parser.add_argument("--launch-id", default="")
    herdr_result_parser.add_argument("--provider", default="")
    herdr_result_parser.add_argument("--session-id", default="")
    herdr_result_parser.add_argument("--outcome", choices=herdr_backend.HERDR_OUTCOMES, default="")
    herdr_result_parser.add_argument("--state-path", default="")
    herdr_result_parser.add_argument("--json", action="store_true")
    herdr_result_parser.set_defaults(func=herdr_result, _controller_ingest=False)
    herdr_attention_parser = herdr_sub.add_parser("attention")
    herdr_attention_parser.add_argument("--root", default=".")
    herdr_attention_parser.add_argument("--task", "--task-id", dest="task", required=True)
    herdr_attention_parser.add_argument("--state-path", default="")
    herdr_attention_parser.add_argument("--vanished", action="store_true")
    herdr_attention_parser.add_argument("--json", action="store_true")
    herdr_attention_parser.set_defaults(func=herdr_attention)
    herdr_reconcile_parser = herdr_sub.add_parser(
        "reconcile", help="Compare exact-root Beads and Herdr lifecycle state"
    )
    herdr_reconcile_parser.add_argument("--root", default=".")
    herdr_reconcile_parser.add_argument("--workflow-root", required=True)
    herdr_reconcile_parser.add_argument("--state-path", default="")
    herdr_reconcile_parser.add_argument("--json", action="store_true")
    herdr_reconcile_parser.set_defaults(func=herdr_reconcile)

    policy_parser = sub.add_parser("policy", help="Audit and migrate managed provider profiles")
    policy_sub = policy_parser.add_subparsers(dest="policy_command", required=True)
    policy_audit_parser = policy_sub.add_parser("audit")
    policy_audit_parser.add_argument("--root", default=".")
    policy_audit_parser.add_argument("--policy", default="")
    policy_audit_parser.add_argument("--json", action="store_true")
    policy_audit_parser.set_defaults(func=policy_audit)
    policy_migrate_parser = policy_sub.add_parser("migrate")
    policy_migrate_parser.add_argument("--root", default=".")
    policy_migrate_parser.add_argument("--policy", default="")
    policy_migrate_parser.add_argument("--dry-run", action="store_true")
    policy_migrate_parser.add_argument("--json", action="store_true")
    policy_migrate_parser.set_defaults(func=policy_migrate)

    history_parser = sub.add_parser(
        "history", help="Index local provider sessions without copying transcript content"
    )
    history_sub = history_parser.add_subparsers(dest="history_command", required=True)
    history_status_parser = history_sub.add_parser("status")
    history_status_parser.add_argument("--json", action="store_true")
    history_status_parser.set_defaults(func=history_status)
    history_sync_parser = history_sub.add_parser("sync")
    history_sync_parser.add_argument("--dry-run", action="store_true")
    history_sync_parser.add_argument(
        "--provider", choices=history_backend.PROVIDERS, action="append", default=[]
    )
    history_sync_parser.add_argument("--json", action="store_true")
    history_sync_parser.set_defaults(func=history_sync)
    history_artifact_parser = history_sub.add_parser("artifact", help="Register curated metadata-only local artifacts")
    history_artifact_sub = history_artifact_parser.add_subparsers(dest="artifact_command", required=True)
    history_artifact_register_parser = history_artifact_sub.add_parser("register")
    history_artifact_register_parser.add_argument("name")
    history_artifact_register_parser.add_argument("path")
    history_artifact_register_parser.add_argument("--title", required=True)
    history_artifact_register_parser.add_argument("--kind", required=True)
    history_artifact_register_parser.add_argument("--description", required=True)
    history_artifact_register_parser.add_argument("--include", action="append", default=[])
    history_artifact_register_parser.add_argument("--watch", action="append", default=[])
    history_artifact_register_parser.add_argument("--replace", action="store_true")
    history_artifact_register_parser.add_argument("--json", action="store_true")
    history_artifact_register_parser.set_defaults(func=history_artifact_register)
    history_artifact_list_parser = history_artifact_sub.add_parser("list")
    history_artifact_list_parser.add_argument("--json", action="store_true")
    history_artifact_list_parser.set_defaults(func=history_artifact_list)
    history_artifact_unregister_parser = history_artifact_sub.add_parser("unregister")
    history_artifact_unregister_parser.add_argument("name")
    history_artifact_unregister_parser.add_argument("--json", action="store_true")
    history_artifact_unregister_parser.set_defaults(func=history_artifact_unregister)
    history_pending_parser = history_sub.add_parser("pending")
    history_pending_parser.add_argument("--limit", type=int, default=20)
    history_pending_parser.add_argument("--provider", choices=history_backend.PROVIDERS, default="")
    history_pending_parser.add_argument("--workspace", default="")
    history_pending_parser.add_argument("--json", action="store_true")
    history_pending_parser.set_defaults(func=history_pending)
    history_summary_parser = history_sub.add_parser("apply-summary")
    history_summary_parser.add_argument(
        "file", nargs="?", default="-", help="Structured summary JSON file, or - for stdin"
    )
    history_summary_parser.add_argument("--json", action="store_true")
    history_summary_parser.set_defaults(func=history_apply_summary)
    history_schedule_parser = history_sub.add_parser("schedule")
    history_schedule_parser.add_argument("action", choices=("install", "status", "uninstall"))
    history_schedule_parser.add_argument("--json", action="store_true")
    history_schedule_parser.set_defaults(func=history_schedule)

    attention_parser = sub.add_parser("attention", help="Derive explicit bead/session attention states")
    attention_sub = attention_parser.add_subparsers(dest="attention_command", required=True)
    attention_evaluate_parser = attention_sub.add_parser("evaluate")
    attention_evaluate_parser.add_argument("--beads", required=True, help="JSON list of explicit bead metadata")
    attention_evaluate_parser.add_argument("--bindings", required=True, help="JSON list of explicit bead-session bindings")
    attention_evaluate_parser.add_argument("--stale-after", type=float, default=300.0)
    attention_evaluate_parser.add_argument("--notify", action="store_true", help="Opt into notifications")
    attention_evaluate_parser.add_argument("--herdr-pilot", action="store_true", help="Open the Herdr pilot notification gate")
    attention_evaluate_parser.add_argument("--json", action="store_true")
    attention_evaluate_parser.set_defaults(func=attention_evaluate)

    audit_parser = sub.add_parser("audit", help="Record explicitly attributed metadata-only events")
    audit_sub = audit_parser.add_subparsers(dest="audit_command", required=True)
    audit_record_parser = audit_sub.add_parser("record")
    audit_record_parser.add_argument("--event", required=True)
    audit_record_parser.add_argument("--actor", default="")
    audit_record_parser.add_argument("--provider", default="")
    audit_record_parser.add_argument("--model", default="")
    audit_record_parser.add_argument("--role", default="")
    audit_record_parser.add_argument("--session", default="")
    audit_record_parser.add_argument("--evidence", default="", help="JSON list of metadata references")
    audit_record_parser.add_argument("--out", default=str(_state_dir() / "audit.jsonl"))
    audit_record_parser.add_argument("--json", action="store_true")
    audit_record_parser.set_defaults(func=audit_record)

    search_parser = sub.add_parser("search", help="Search the local deterministic provenance index")
    search_sub = search_parser.add_subparsers(dest="search_command", required=True)
    search_index_parser = search_sub.add_parser("index")
    search_index_parser.add_argument("--database", default=str(_state_dir() / "knowledge.sqlite3"))
    search_index_parser.add_argument("--id", required=True)
    search_index_parser.add_argument("--title", required=True)
    search_index_parser.add_argument("--summary", required=True)
    search_index_parser.add_argument("--source", required=True)
    search_index_parser.add_argument("--source-kind", default="curated")
    search_index_parser.add_argument("--freshness", default="")
    search_index_parser.add_argument("--authority", type=int, default=0)
    search_index_parser.add_argument("--provenance", default="", help="JSON metadata object")
    search_index_parser.set_defaults(func=search_index)
    search_query_parser = search_sub.add_parser("query")
    search_query_parser.add_argument("query")
    search_query_parser.add_argument("--database", default=str(_state_dir() / "knowledge.sqlite3"))
    search_query_parser.add_argument("--limit", type=int, default=20)
    search_query_parser.add_argument("--min-authority", type=int, default=0)
    search_query_parser.add_argument("--max-age-days", type=float)
    search_query_parser.add_argument("--source-kind", default="")
    search_query_parser.add_argument("--json", action="store_true")
    search_query_parser.set_defaults(func=search_query)

    doctor_parser = sub.add_parser("doctor", help="Inspect prerequisites and project configuration without revealing credentials")
    doctor_parser.add_argument("path", nargs="?", default=".")
    doctor_parser.set_defaults(func=doctor)

    install_parser = sub.add_parser("install", help="Compatibility alias for `skills sync`")
    install_parser.add_argument("path", nargs="?", default=".")
    install_parser.add_argument("--force", action="store_true", help="Replace conflicting files or symlinks, never directories")
    install_parser.add_argument("--dry-run", action="store_true")
    install_parser.add_argument(
        "--refresh-bundled", action="store_true",
        help=(
            "Refresh only assets matching ownership records; keep private backups "
            "and preserve user edits"
        ),
    )
    install_parser.set_defaults(func=install)

    config_commands_backend.register_parser(
        sub,
        providers=PROVIDERS,
        config_show_handler=config_show,
        memory_status_handler=memory_status,
        memory_maintain_handler=memory_maintain,
        memory_toggle_handler=memory_toggle,
        hooks_merge_handler=config_hooks_merge,
    )

    skills_parser = sub.add_parser("skills", help="Manage project-registered local skills")
    skills_sub = skills_parser.add_subparsers(dest="skills_command", required=True)
    skills_add_parser = skills_sub.add_parser("add", help="Register a local skill in project config")
    skills_add_parser.add_argument("source")
    skills_add_parser.add_argument("--name", default="")
    skills_add_parser.add_argument("--provider", choices=PROVIDERS, action="append", default=[])
    skills_add_parser.add_argument("--path", default=".", help="Project containing .agentflow/config.json")
    add_layer = skills_add_parser.add_mutually_exclusive_group()
    add_layer.add_argument("--local", action="store_true", help="Write machine-local ignored configuration")
    add_layer.add_argument("--shared", action="store_true", help="Write repository-shared configuration")
    skills_add_parser.set_defaults(func=skills_add)
    skills_list_parser = skills_sub.add_parser("list", help="List validated custom skills")
    skills_list_parser.add_argument("path", nargs="?", default=".")
    skills_list_parser.set_defaults(func=skills_list)
    skills_sync_parser = skills_sub.add_parser("sync", help="Link registered skills into selected providers")
    skills_sync_parser.add_argument("path", nargs="?", default=".")
    skills_sync_parser.add_argument("--force", action="store_true")
    skills_sync_parser.add_argument("--dry-run", action="store_true")
    skills_sync_parser.set_defaults(func=skills_sync)
    skills_doctor_parser = skills_sub.add_parser("doctor", help="Validate registered skill provider links")
    skills_doctor_parser.add_argument("path", nargs="?", default=".")
    skills_doctor_parser.set_defaults(func=skills_doctor)
    skills_remove_parser = skills_sub.add_parser("remove", help="Remove a registered skill and owned provider links")
    skills_remove_parser.add_argument("name")
    skills_remove_parser.add_argument("--path", default=".")
    remove_layer = skills_remove_parser.add_mutually_exclusive_group()
    remove_layer.add_argument("--local", action="store_true")
    remove_layer.add_argument("--shared", action="store_true")
    skills_remove_parser.add_argument(
        "--keep-links", action="store_true", help="Leave matching Agentflow-managed provider symlinks in place"
    )
    skills_remove_parser.set_defaults(func=skills_remove)

    init_parser = sub.add_parser("init", help="Add non-overwriting workflow adapters to a project")
    init_parser.add_argument("path", nargs="?", default=".")
    init_parser.add_argument("--beads", action="store_true", help="Also initialize local durable coordination")
    init_parser.add_argument(
        "--no-memory", action="store_true",
        help="Create a new project config with metadata-only memory disabled (default: enabled)",
    )
    init_parser.add_argument(
        "--beads-mode",
        choices=("embedded", "shared-server"),
        default="embedded",
        help="Use shared-server when concurrent writers will update the graph",
    )
    init_parser.add_argument(
        "--beads-tracked",
        action="store_true",
        help="Track Beads workspace files instead of using local stealth mode",
    )
    init_parser.set_defaults(func=init_project)

    beads_parser = sub.add_parser("beads", help="Initialize or inspect the optional Beads state backend")
    beads_sub = beads_parser.add_subparsers(dest="beads_command", required=True)
    beads_init_parser = beads_sub.add_parser("init")
    beads_init_parser.add_argument("path", nargs="?", default=".")
    beads_init_parser.add_argument(
        "--mode", choices=("embedded", "shared-server"), default="embedded"
    )
    beads_init_parser.add_argument("--tracked", action="store_true")
    beads_init_parser.add_argument("--prefix", default="")
    beads_init_parser.add_argument("--refresh-formulas", action="store_true")
    beads_init_parser.add_argument("--refresh-context", action="store_true")
    beads_init_parser.set_defaults(func=beads_init)
    beads_status_parser = beads_sub.add_parser("status")
    beads_status_parser.add_argument("path", nargs="?", default=".")
    beads_status_parser.set_defaults(func=beads_status)
    beads_explain_parser = beads_sub.add_parser(
        "explain", help="Translate bead IDs into human workflow state and next requests"
    )
    beads_explain_parser.add_argument("bead", nargs="+")
    beads_explain_parser.add_argument("--cwd", default="")
    beads_explain_parser.set_defaults(func=beads_explain)

    worker_parser = sub.add_parser(
        "worker", help="Pull one bounded ready assignment from a Beads workflow"
    )
    worker_sub = worker_parser.add_subparsers(dest="worker_command", required=True)
    worker_pull_parser = worker_sub.add_parser(
        "pull", help="Atomically claim assigned work first, then shared unassigned work"
    )
    worker_pull_parser.add_argument("--root", required=True)
    worker_pull_parser.add_argument("--stage", choices=WORKFLOW_STAGES, required=True)
    worker_pull_parser.add_argument("--actor", required=True)
    worker_pull_parser.add_argument("--capability", action="append", default=[])
    worker_pull_parser.add_argument("--cwd", default="")
    worker_pull_parser.add_argument(
        "--once",
        action="store_true",
        help="Compatibility flag; pulls are always one-shot and never poll in a model session",
    )
    worker_pull_parser.add_argument("--json", action="store_true")
    worker_pull_parser.set_defaults(func=worker_pull)
    worker_claim_parser = worker_sub.add_parser(
        "claim", help="Atomically claim exactly the named descendant"
    )
    worker_claim_parser.add_argument("--root", required=True)
    worker_claim_parser.add_argument("--task", "--task-id", dest="task", required=True)
    worker_claim_parser.add_argument("--actor", required=True)
    worker_claim_parser.add_argument("--claim-id", default="")
    worker_claim_parser.add_argument("--label", action="append", default=[])
    worker_claim_parser.add_argument("--cwd", default="")
    worker_claim_parser.add_argument("--json", action="store_true")
    worker_claim_parser.set_defaults(func=worker_claim)

    ci_parser = sub.add_parser(
        "ci", help="Observe GitHub checks without consuming an LLM session"
    )
    ci_sub = ci_parser.add_subparsers(dest="ci_command", required=True)
    ci_watch_parser = ci_sub.add_parser(
        "watch", help="Poll PR checks, close a passing CI bead, or route a failure fix"
    )
    ci_watch_parser.add_argument("--bead", required=True)
    ci_watch_parser.add_argument("--pr", required=True)
    ci_watch_parser.add_argument("--repo", default="")
    ci_watch_parser.add_argument("--writer", default="")
    ci_watch_parser.add_argument("--assignee", default="")
    ci_watch_parser.add_argument("--required", action="store_true")
    ci_watch_parser.add_argument("--once", action="store_true")
    ci_watch_parser.add_argument("--interval-seconds", type=int, default=30)
    ci_watch_parser.add_argument("--timeout-seconds", type=int, default=3600)
    ci_watch_parser.add_argument("--cwd", default="")
    ci_watch_parser.set_defaults(func=ci_watch)
    ci_commit_parser = ci_sub.add_parser(
        "watch-commit",
        help="Observe expected workflow runs for one exact commit without rerunning them",
    )
    ci_commit_parser.add_argument("--repo", required=True)
    ci_commit_parser.add_argument("--sha", required=True)
    ci_commit_parser.add_argument(
        "--workflow-id", dest="workflow_ids", type=int, action="append", required=True,
    )
    ci_commit_parser.add_argument("--once", action="store_true")
    ci_commit_parser.add_argument("--interval-seconds", type=int, default=30)
    ci_commit_parser.add_argument("--timeout-seconds", type=int, default=3600)
    ci_commit_parser.add_argument("--cwd", default="")
    ci_commit_parser.set_defaults(func=ci_watch_commit)
    ci_supersede_parser = ci_sub.add_parser(
        "supersede",
        help="Record that a passing CI result on a newer commit supersedes a failed CI gate",
    )
    ci_supersede_parser.add_argument("--bead", required=True, help="failed or unavailable CI gate")
    ci_supersede_parser.add_argument("--successor", required=True, help="closed CI gate that passed on a newer commit")
    ci_supersede_parser.add_argument("--workflow-root", required=True)
    ci_supersede_parser.add_argument("--reason", required=True)
    ci_supersede_parser.add_argument("--decision-ref", required=True)
    ci_supersede_parser.add_argument("--actor", default="")
    ci_supersede_parser.add_argument("--cwd", default="")
    ci_supersede_parser.add_argument("--json", action="store_true")
    ci_supersede_parser.set_defaults(func=ci_supersede)

    native_parser = sub.add_parser(
        "native", help="Record controller-observed native returns on approved distinct tasks"
    )
    native_sub = native_parser.add_subparsers(dest="native_command", required=True)
    native_approve_parser = native_sub.add_parser(
        "approve", help="Record owner approval for a controller-observed native return"
    )
    native_approve_parser.add_argument("--workflow-root", required=True)
    native_approve_parser.add_argument("--task", required=True)
    native_approve_parser.add_argument("--provider", required=True)
    native_approve_parser.add_argument("--base", required=True)
    native_approve_parser.add_argument("--approval-ref", required=True)
    native_approve_parser.add_argument("--approved-by", required=True)
    native_approve_parser.add_argument("--actor", default="")
    native_approve_parser.add_argument("--cwd", default="")
    native_approve_parser.add_argument("--json", action="store_true")
    native_approve_parser.set_defaults(func=native_approve)

    native_observe_parser = native_sub.add_parser(
        "observe", help="Record an exact native-session query for a current claim"
    )
    native_observe_parser.add_argument("--workflow-root", required=True)
    native_observe_parser.add_argument("--task", required=True)
    native_observe_parser.add_argument("--provider", required=True)
    native_observe_parser.add_argument("--session-id", default="")
    native_observe_parser.add_argument("--state", required=True)
    native_observe_parser.add_argument("--observer", required=True)
    native_observe_parser.add_argument("--actor", default="")
    native_observe_parser.add_argument("--cwd", default="")
    native_observe_parser.add_argument("--json", action="store_true")
    native_observe_parser.set_defaults(func=native_observe)

    native_accept_parser = native_sub.add_parser(
        "accept", help="Validate and accept a native return on an approved task"
    )
    native_accept_parser.add_argument("--workflow-root", required=True)
    native_accept_parser.add_argument("--task", required=True)
    native_accept_parser.add_argument("--result", required=True)
    native_accept_parser.add_argument("--actor", default="")
    native_accept_parser.add_argument("--cwd", default="")
    native_accept_parser.add_argument("--json", action="store_true")
    native_accept_parser.set_defaults(func=native_accept)

    budget_parser = sub.add_parser(
        "budget", help="Freeze, revise, and report a root's original launch baseline"
    )
    budget_sub = budget_parser.add_subparsers(dest="budget_command", required=True)
    budget_freeze_parser = budget_sub.add_parser(
        "freeze", help="Freeze the approved graph size and launch cap at execution approval"
    )
    budget_freeze_parser.add_argument("--workflow-root", required=True)
    budget_freeze_parser.add_argument(
        "--planned-tasks", type=int, default=None,
        help="approved launchable task count; defaults to the root's current launchable tasks",
    )
    budget_revise_parser = budget_sub.add_parser(
        "revise", help="Append an approved cap increase; the original baseline never changes"
    )
    budget_revise_parser.add_argument("--workflow-root", required=True)
    budget_revise_parser.add_argument("--new-cap", type=int, required=True)
    budget_revise_parser.add_argument("--decision-ref", required=True)
    budget_revise_parser.add_argument("--reason", required=True)
    budget_approach_parser = budget_sub.add_parser(
        "approach", help="Record a failed attempt or the owner decision for a named approach"
    )
    budget_approach_parser.add_argument("--workflow-root", required=True)
    budget_approach_parser.add_argument("--approach", required=True)
    budget_approach_parser.add_argument("--outcome", choices=("failure", "decision"), required=True)
    budget_approach_parser.add_argument("--task", default="", help="failed task; required for failures")
    budget_approach_parser.add_argument(
        "--decision-ref", default="", help="owner decision reference; required for decisions"
    )
    budget_status_parser = budget_sub.add_parser(
        "status", help="Report cumulative launches against the original and current caps"
    )
    budget_status_parser.add_argument("--workflow-root", required=True)
    for budget_child in (
        budget_freeze_parser, budget_revise_parser, budget_approach_parser, budget_status_parser,
    ):
        budget_child.add_argument("--cwd", default="")
        budget_child.add_argument("--json", action="store_true")
        budget_child.set_defaults(func=budget_command)

    usage_parser = sub.add_parser("usage", help="Show authoritative checks and locally saved quota snapshots")
    usage_sub = usage_parser.add_subparsers(dest="usage_command")
    usage_parser.add_argument("--days", type=int, default=7)
    usage_parser.set_defaults(func=usage_report)
    record_parser = usage_sub.add_parser("record", help="Save a manual snapshot from a provider usage view")
    record_parser.add_argument("provider", choices=PROVIDERS)
    record_parser.add_argument("--auth-mode", default="")
    record_parser.add_argument("--plan", default="")
    record_parser.add_argument("--model", default="")
    record_parser.add_argument("--effort", default="")
    record_parser.add_argument("--fast-mode", choices=("on", "off", "unknown"), default="unknown")
    record_parser.add_argument("--project", default="")
    record_parser.add_argument("--task", default="")
    record_parser.add_argument("--role", default="")
    record_parser.add_argument("--task-class", choices=TASK_CLASSES, default="")
    record_parser.add_argument("--evaluation-id", default="", help="Shared ID for a paired evaluation run")
    record_parser.add_argument("--variant", choices=("baseline", "treatment"), default="")
    record_parser.add_argument("--case-id", default="", help="Stable task case identifier used to pair variants")
    record_parser.add_argument("--remaining", type=float)
    record_parser.add_argument("--remaining-before", type=float)
    record_parser.add_argument("--remaining-after", type=float)
    record_parser.add_argument("--credits-used", type=float)
    record_parser.add_argument("--allowance-credits", type=float, help="Configured allowance or soft cap for this run")
    record_parser.add_argument("--actual-credits", type=float, help="Provider-reported usage; requires a provider-authoritative --source")
    record_parser.add_argument("--estimated-credits", type=float, help="Local estimate; never treated as actual usage")
    record_parser.add_argument("--window", default="")
    record_parser.add_argument("--reset-at", default="")
    record_parser.add_argument("--elapsed-seconds", type=float)
    record_parser.add_argument("--retries", type=int, help="Observed retry count; omitted evaluation values remain unknown")
    record_parser.add_argument("--check", action="append", default=[])
    record_parser.add_argument("--files", type=int)
    record_parser.add_argument("--bytes", type=int)
    record_parser.add_argument("--findings", type=int)
    record_parser.add_argument("--accepted-findings", type=int)
    record_parser.add_argument("--accepted-result", choices=("accepted", "rejected"), default="", help="Observed acceptance of this task result; omitted values remain unknown")
    record_parser.add_argument("--rework-rounds", type=int, help="Observed correction or rework rounds")
    record_parser.add_argument("--unrequested-changes", type=int, help="Observed changes outside the requested scope")
    record_parser.add_argument("--human-interventions", type=int, help="Observed human interventions during the run")
    record_parser.add_argument("--outcome", default="")
    record_parser.add_argument("--source", default="manual")
    record_parser.add_argument("--note", default="")
    record_parser.set_defaults(func=usage_record)
    yield_parser = usage_sub.add_parser("yield", help="Compare accepted-result yield within identical task classes")
    yield_parser.add_argument("--file", default="", help="JSON list, or omit to use local usage records")
    yield_parser.add_argument("--evaluation", action="store_true", help="Report paired cohorts within matching evaluation identities")
    yield_parser.add_argument("--json", action="store_true")
    yield_parser.set_defaults(func=usage_yield)
    optimize_parser = usage_sub.add_parser(
        "optimize", help="Reconcile CodeBurn optimize JSON with Agentflow delivery evidence"
    )
    optimize_parser.add_argument("--codeburn", required=True, help="CodeBurn JSON path, or - for stdin")
    optimize_parser.add_argument("--project", default="", help="exact Agentflow usage project label")
    optimize_parser.add_argument("--root", default=".", help="workspace root for optional Beads/Herdr evidence")
    optimize_parser.add_argument("--workflow-root", default="", help="exact Beads root to reconcile")
    optimize_parser.add_argument("--json", action="store_true")
    optimize_parser.set_defaults(func=usage_optimize)

    context_parser = sub.add_parser(
        "context", help="Audit metadata-only session lineage and context pressure"
    )
    context_sub = context_parser.add_subparsers(dest="context_command", required=True)
    context_audit_parser = context_sub.add_parser("audit")
    context_audit_parser.add_argument("--archive", default="")
    context_audit_parser.add_argument("--root", default=".")
    context_audit_parser.add_argument("--days", type=int, default=30)
    context_audit_parser.add_argument("--max-children", type=int)
    context_audit_parser.add_argument("--max-depth", type=int)
    context_audit_parser.add_argument("--context-pressure", type=int)
    context_audit_parser.add_argument("--json", action="store_true")
    context_audit_parser.set_defaults(func=context_audit)
    context_compact_parser = context_sub.add_parser(
        "compact", help="Plan a safe transcript-free controller rotation"
    )
    context_compact_parser.add_argument("--archive", default="")
    context_compact_parser.add_argument("--root", default=".")
    context_compact_parser.add_argument("--days", type=int, default=30)
    context_compact_parser.add_argument("--json", action="store_true")
    context_compact_parser.set_defaults(func=context_compact)

    verify_parser = sub.add_parser(
        "verify", help="Produce deterministic verification guidance without claiming checks passed"
    )
    verify_sub = verify_parser.add_subparsers(dest="verify_command", required=True)
    verify_plan_parser = verify_sub.add_parser("plan")
    verify_plan_parser.add_argument("--root", default=".")
    verify_plan_parser.add_argument("--json", action="store_true")
    verify_plan_parser.set_defaults(func=verification_guide)

    hook_parser = sub.add_parser("hook", help=argparse.SUPPRESS)
    hook_parser.add_argument("--provider", choices=PROVIDERS, required=True)
    hook_parser.add_argument("--event", default="")
    hook_parser.set_defaults(func=hook)

    handoff_parser = sub.add_parser("handoff", help="Create or launch a terse provider-neutral handoff")
    handoff_sub = handoff_parser.add_subparsers(dest="handoff_command", required=True)
    create_parser = handoff_sub.add_parser("create")
    create_parser.add_argument("--to", choices=PROVIDERS, required=True)
    create_parser.add_argument("--title", required=True)
    create_parser.add_argument("--goal", required=True)
    create_parser.add_argument("--task-id", default="")
    create_parser.add_argument("--task-class", choices=TASK_CLASSES, default="focused-review")
    create_parser.add_argument("--role", default="")
    create_parser.add_argument("--artifact-kind", choices=("reader-facing", "internal"), default="")
    create_parser.add_argument("--writer-model", default="")
    create_parser.add_argument("--lane", choices=("native", "external"), default="native")
    create_parser.add_argument(
        "--tool-profile",
        choices=("provider-default", "no-shell", "shell-readonly", "shell-write"),
        default="provider-default",
    )
    create_parser.add_argument("--output-boundary", default="")
    create_parser.add_argument("--require-tool", action="append", default=[])
    create_parser.add_argument("--require-skill", action="append", default=[])
    create_parser.add_argument("--allow-delegation", action="store_true")
    create_parser.add_argument("--return-type", choices=("result", "review"), default="result")
    create_parser.add_argument("--max-ai-credits", type=int)
    create_parser.add_argument("--deadline-seconds", type=int)
    create_parser.add_argument("--max-retries", type=int)
    create_parser.add_argument("--acceptance-matrix", default="")
    create_parser.add_argument("--isolation-profile", choices=("none", "hardened"), default="none")
    create_parser.add_argument("--require-asset", action="append", default=[])
    create_parser.add_argument("--base", default="")
    create_parser.add_argument("--dependency", action="append", default=[])
    create_parser.add_argument("--done-when", action="append", default=[])
    create_parser.add_argument("--context", action="append", default=[])
    create_parser.add_argument("--constraint", action="append", default=[])
    create_parser.add_argument("--check", action="append", default=[])
    create_parser.add_argument("--budget", action="append", default=[])
    create_parser.add_argument("--issue", default="")
    create_parser.add_argument("--branch", default="")
    create_parser.add_argument("--out", default="")
    create_parser.add_argument("--cwd", default="")
    create_parser.set_defaults(func=handoff_create)
    from_bead_parser = handoff_sub.add_parser(
        "from-bead", help="Materialize one ignored provider prompt from durable Beads state"
    )
    from_bead_parser.add_argument("bead")
    from_bead_parser.add_argument("--to", choices=PROVIDERS, required=True)
    from_bead_parser.add_argument("--cwd", default="")
    from_bead_parser.add_argument("--task-class", choices=TASK_CLASSES, default="")
    from_bead_parser.add_argument("--role", default="")
    from_bead_parser.add_argument("--artifact-kind", choices=("reader-facing", "internal"), default="")
    from_bead_parser.add_argument("--writer-model", default="")
    from_bead_parser.add_argument("--lane", choices=("native", "external"), default="")
    from_bead_parser.add_argument(
        "--tool-profile",
        choices=("provider-default", "no-shell", "shell-readonly", "shell-write"),
        default="",
    )
    from_bead_parser.add_argument("--output-boundary", default="")
    from_bead_parser.add_argument("--require-tool", action="append", default=[])
    from_bead_parser.add_argument("--require-skill", action="append", default=[])
    from_bead_parser.add_argument("--allow-delegation", action="store_true")
    from_bead_parser.add_argument("--return-type", choices=("result", "review"), default="")
    from_bead_parser.add_argument("--max-ai-credits", type=int)
    from_bead_parser.add_argument("--deadline-seconds", type=int)
    from_bead_parser.add_argument("--max-retries", type=int)
    from_bead_parser.add_argument("--base", default="")
    from_bead_parser.add_argument("--branch", default="")
    from_bead_parser.add_argument("--context", action="append", default=[])
    from_bead_parser.add_argument("--constraint", action="append", default=[])
    from_bead_parser.add_argument("--check", action="append", default=[])
    from_bead_parser.add_argument("--budget", action="append", default=[])
    from_bead_parser.add_argument("--out", default="")
    from_bead_parser.set_defaults(func=handoff_from_bead)
    preflight_parser = handoff_sub.add_parser("preflight")
    preflight_parser.add_argument("file")
    preflight_parser.add_argument("--cwd", default="")
    preflight_parser.add_argument("--transport", choices=("herdr",), default="herdr")
    preflight_parser.add_argument("--require-matrix", action="store_true")
    preflight_parser.add_argument(
        "--package-exception", default=None, metavar="DIGEST",
        help="approve one over-limit outbound package by its exact digest; requires --decision-ref",
    )
    preflight_parser.add_argument("--decision-ref", default=None, help="owner decision approving the package exception")
    preflight_parser.set_defaults(func=handoff_preflight)
    package_parser = handoff_sub.add_parser(
        "package", help="Build a hash-verified sterile external-launch workspace"
    )
    package_parser.add_argument("file")
    package_parser.add_argument("--out", default="")
    package_parser.add_argument("--json", action="store_true")
    package_parser.set_defaults(func=handoff_package)
    launch_parser = handoff_sub.add_parser(
        "launch", help="Launch a typed handoff through an exact approved model route"
    )
    launch_parser.add_argument("provider", choices=PROVIDERS)
    launch_parser.add_argument("file")
    launch_parser.add_argument("--cwd", default="")
    launch_parser.add_argument("--role", required=True)
    launch_parser.add_argument("--model", required=True)
    launch_parser.add_argument("--effort", required=True)
    launch_parser.add_argument("--selective-model", action="store_true")
    launch_parser.add_argument("--policy", default="")
    launch_parser.add_argument("--print-command", action="store_true")
    launch_parser.set_defaults(func=handoff_launch)

    acceptance_parser = sub.add_parser("acceptance", help="Create or validate acceptance-to-evidence matrices")
    acceptance_sub = acceptance_parser.add_subparsers(dest="acceptance_command", required=True)
    acceptance_create_parser = acceptance_sub.add_parser("create")
    acceptance_create_parser.add_argument("--task", required=True)
    acceptance_create_parser.add_argument(
        "--row",
        action="append",
        required=True,
        help="ID::outcome::owner::lane::planned-evidence",
    )
    acceptance_create_parser.add_argument("--out", default="")
    acceptance_create_parser.add_argument("--bead", default="")
    acceptance_create_parser.add_argument("--cwd", default="")
    acceptance_create_parser.add_argument(
        "--whole-chain",
        action="append",
        default=[],
        metavar="ROW_ID",
        help="Mark a row as whole-chain; it passes only on end-to-end evidence",
    )
    acceptance_create_parser.set_defaults(func=acceptance_create)
    acceptance_validate_parser = acceptance_sub.add_parser("validate")
    acceptance_validate_parser.add_argument("file")
    acceptance_validate_parser.add_argument("--cwd", default="")
    acceptance_validate_parser.set_defaults(func=acceptance_validate)
    acceptance_set_parser = acceptance_sub.add_parser("set")
    acceptance_set_parser.add_argument("file")
    acceptance_set_parser.add_argument("--id", required=True)
    acceptance_set_parser.add_argument("--status", choices=("passed", "failed", "waived"), required=True)
    acceptance_set_parser.add_argument("--evidence", default="")
    acceptance_set_parser.add_argument("--note", default="")
    acceptance_set_parser.add_argument(
        "--evidence-lane",
        choices=ACCEPTANCE_LANES,
        default="",
        help="Lane the evidence was observed in; required to pass hosted-runtime or architecture-specific rows",
    )
    acceptance_set_parser.add_argument(
        "--evidence-scope",
        choices=ACCEPTANCE_SCOPES,
        default="",
        help="Scope of the evidence; whole-chain rows pass only on whole-chain evidence",
    )
    acceptance_set_parser.add_argument("--cwd", default="")
    acceptance_set_parser.set_defaults(func=acceptance_set)

    feedback_parser = sub.add_parser("feedback", help="Track human feedback against Beads tasks and acceptance evidence")
    feedback_sub = feedback_parser.add_subparsers(dest="feedback_command", required=True)
    feedback_intake_parser = feedback_sub.add_parser("intake", help="Import feedback as pending, unapproved items")
    feedback_intake_parser.add_argument("--bead", required=True, help="Task Bead that owns the feedback obligations")
    feedback_intake_parser.add_argument("--source", required=True, help="Human-readable origin of this feedback")
    feedback_input = feedback_intake_parser.add_mutually_exclusive_group(required=True)
    feedback_input.add_argument("--text", default="", help="One distilled feedback item")
    feedback_input.add_argument("--input", default="", help="JSON array or {\"items\": [...]} of distilled feedback items")
    feedback_intake_parser.add_argument("--source-ref", default="")
    feedback_intake_parser.add_argument("--key", default="", help="Validated stable key for a single --text item")
    feedback_intake_parser.add_argument("--artifact", action="append", default=[], help="Workspace-relative artifact affected by the feedback")
    feedback_intake_parser.add_argument("--cwd", default="")
    feedback_intake_parser.set_defaults(func=feedback_intake)

    feedback_disposition_parser = feedback_sub.add_parser("disposition", help="Record an explicit controller disposition")
    feedback_disposition_parser.add_argument("--bead", required=True)
    feedback_disposition_parser.add_argument("--id", required=True)
    feedback_disposition_parser.add_argument("--status", choices=feedback_backend.DISPOSITIONS, required=True)
    feedback_disposition_parser.add_argument("--by", required=True, help="Controller or human making this disposition")
    feedback_disposition_parser.add_argument("--note", default="")
    feedback_disposition_parser.add_argument("--acceptance-id", default="")
    feedback_disposition_parser.add_argument("--related", default="", help="Existing feedback ID for duplicate/superseded relations")
    feedback_disposition_parser.add_argument("--cwd", default="")
    feedback_disposition_parser.set_defaults(func=feedback_disposition)

    feedback_report_parser = feedback_sub.add_parser("report", help="Report unresolved feedback and verify current linked evidence")
    feedback_target = feedback_report_parser.add_mutually_exclusive_group(required=True)
    feedback_target.add_argument("--bead", help="Report one task Bead")
    feedback_target.add_argument("--root", help="Report the workflow root and its exact Beads descendants")
    feedback_report_parser.add_argument("--cwd", default="")
    feedback_report_parser.add_argument("--json", action="store_true")
    feedback_report_parser.set_defaults(func=feedback_report)

    review_parser = sub.add_parser("review", help="Record structured review finding dispositions")
    review_sub = review_parser.add_subparsers(dest="review_command", required=True)
    review_record_parser = review_sub.add_parser("record")
    review_record_parser.add_argument("--task", required=True)
    review_record_parser.add_argument("--finding", required=True)
    review_record_parser.add_argument("--severity", choices=("critical", "high", "medium", "low", "info"), required=True)
    review_record_parser.add_argument("--class", dest="finding_class", required=True)
    review_record_parser.add_argument("--status", choices=REVIEW_DISPOSITIONS, required=True)
    review_record_parser.add_argument("--evidence", required=True)
    review_record_parser.add_argument("--reproduction", default="")
    review_record_parser.add_argument("--expected", default="")
    review_record_parser.add_argument("--actual", default="")
    review_record_parser.add_argument("--correction", default="")
    review_record_parser.add_argument("--gate", default="")
    review_record_parser.add_argument("--confidence", choices=("high", "medium", "low"), default="medium")
    review_record_parser.add_argument("--owner", default="")
    review_record_parser.add_argument("--note", default="")
    review_record_parser.add_argument("--out", default="")
    review_record_parser.add_argument("--bead", default="")
    review_record_parser.add_argument("--cwd", default="")
    review_record_parser.set_defaults(func=review_record)
    review_route_parser = review_sub.add_parser(
        "route-fix", help="Return a review finding to the original writer through Beads"
    )
    review_route_parser.add_argument("--review", required=True)
    review_route_parser.add_argument("--writer", required=True)
    review_route_parser.add_argument("--finding", required=True)
    review_route_parser.add_argument("--title", default="")
    review_route_parser.add_argument("--description", required=True)
    review_route_parser.add_argument("--acceptance", required=True)
    review_route_parser.add_argument("--assignee", default="")
    review_route_parser.add_argument("--cwd", default="")
    review_route_parser.set_defaults(func=review_route_fix)

    assets_parser = sub.add_parser(
        "assets", help="Verify provenance and trust for imported skills/plugins/MCP packages"
    )
    assets_sub = assets_parser.add_subparsers(dest="assets_command", required=True)
    assets_lock_parser = assets_sub.add_parser(
        "lock", help="Record an immutable, reviewer-approved lock entry for an imported asset"
    )
    assets_lock_parser.add_argument("--lock-file", required=True)
    assets_lock_parser.add_argument("--name", required=True)
    assets_lock_parser.add_argument("--kind", required=True, choices=assets_backend.ASSET_KINDS)
    assets_lock_parser.add_argument("--path", required=True)
    assets_lock_parser.add_argument("--source", required=True)
    assets_lock_parser.add_argument("--revision", required=True)
    assets_lock_parser.add_argument("--entrypoint", required=True)
    assets_lock_parser.add_argument("--reviewer", required=True)
    assets_lock_parser.add_argument("--capability", action="append", default=[])
    assets_lock_parser.set_defaults(func=assets_lock)
    assets_verify_parser = assets_sub.add_parser(
        "verify", help="Verify every locked asset; quarantine tamper or capability drift"
    )
    assets_verify_parser.add_argument("--lock-file", required=True)
    assets_verify_parser.add_argument("--assets-root", required=True)
    assets_verify_parser.add_argument("--quarantine-root", default="")
    assets_verify_parser.add_argument("--no-quarantine", action="store_true")
    assets_verify_parser.set_defaults(func=assets_verify)
    assets_install_parser = assets_sub.add_parser(
        "install", help="Install a locked, verified asset; rejects unlocked/tampered/unapproved state"
    )
    assets_install_parser.add_argument("name")
    assets_install_parser.add_argument("--lock-file", required=True)
    assets_install_parser.add_argument("--assets-root", required=True)
    assets_install_parser.add_argument("--install-root", required=True)
    assets_install_parser.add_argument("--dry-run", action="store_true")
    assets_install_parser.set_defaults(func=assets_install)

    checkpoint_parser = sub.add_parser(
        "checkpoint", help="Persist compact resumable working state (rejects secrets/oversize)"
    )
    checkpoint_sub = checkpoint_parser.add_subparsers(dest="checkpoint_command", required=True)
    checkpoint_write_parser = checkpoint_sub.add_parser("write")
    checkpoint_write_parser.add_argument("--task", required=True)
    checkpoint_write_parser.add_argument("--phase", required=True)
    checkpoint_write_parser.add_argument("--next-action", dest="next_action", required=True)
    checkpoint_write_parser.add_argument("--completed-evidence", dest="completed_evidence", default="")
    checkpoint_write_parser.add_argument("--blocker", default="")
    checkpoint_write_parser.add_argument("--changed-file", dest="changed_file", action="append", default=[])
    checkpoint_write_parser.add_argument("--last-check", dest="last_check", default="")
    checkpoint_write_parser.add_argument("--remaining-risk", dest="remaining_risk", default="")
    checkpoint_write_parser.add_argument("--session-hash", dest="session_hash", default="")
    checkpoint_write_parser.add_argument("--output", required=True)
    checkpoint_write_parser.set_defaults(func=checkpoint_write)
    checkpoint_show_parser = checkpoint_sub.add_parser("show")
    checkpoint_show_parser.add_argument("--input", required=True)
    checkpoint_show_parser.add_argument("--json", action="store_true")
    checkpoint_show_parser.set_defaults(func=checkpoint_show)

    worktree_parser = sub.add_parser(
        "worktree", help="Provision, inspect, and safely retire exact-base worktrees"
    )
    worktree_sub = worktree_parser.add_subparsers(dest="worktree_command", required=True)
    worktree_provision_parser = worktree_sub.add_parser("provision")
    worktree_provision_parser.add_argument("--repo", default="")
    worktree_provision_parser.add_argument("--bead", required=True)
    worktree_provision_parser.add_argument("--actor", required=True)
    worktree_provision_parser.add_argument("--base", required=True)
    worktree_provision_parser.add_argument("--branch", required=True)
    worktree_provision_parser.add_argument("--path", required=True)
    worktree_provision_parser.add_argument("--session-hash", dest="session_hash", default="")
    worktree_provision_parser.set_defaults(func=worktree_provision)
    worktree_status_parser = worktree_sub.add_parser("status")
    worktree_status_parser.add_argument("--repo", default="")
    worktree_status_parser.add_argument("--path", required=True)
    worktree_status_parser.set_defaults(func=worktree_status)
    worktree_retire_parser = worktree_sub.add_parser("retire")
    worktree_retire_parser.add_argument("--repo", default="")
    worktree_retire_parser.add_argument("--path", required=True)
    worktree_retire_parser.add_argument("--merged-into", dest="merged_into", default="")
    worktree_retire_parser.set_defaults(func=worktree_retire)

    assess_parser = sub.add_parser(
        "assess", help="Read-only agent-readiness assessment (writes nothing)"
    )
    assess_parser.add_argument("--cwd", default="")
    assess_parser.add_argument("--json", action="store_true")
    assess_parser.set_defaults(func=assess_repository)

    return parser

def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))
