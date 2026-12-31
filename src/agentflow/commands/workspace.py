"""Workspace utility commands: history, assets, checkpoint, worktree, and readiness."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from agentflow import assets as assets_backend
from agentflow import checkpoint as checkpoint_backend
from agentflow import history as history_backend
from agentflow import readiness as readiness_backend
from agentflow import worktree as worktree_backend

from agentflow.commands.common import _print_history


def history_status(args: argparse.Namespace) -> int:
    try:
        value = history_backend.status()
    except history_backend.HistoryError as exc:
        print(f"history status: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def history_sync(args: argparse.Namespace) -> int:
    providers = args.provider or history_backend.PROVIDERS
    try:
        value = history_backend.sync(providers=providers, dry_run=args.dry_run)
    except history_backend.HistoryError as exc:
        print(f"history sync: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def history_artifact_register(args: argparse.Namespace) -> int:
    try:
        value = history_backend.register_artifact(
            args.name, args.path, title=args.title, kind=args.kind, description=args.description,
            include=args.include, watch=args.watch, replace=args.replace,
        )
    except history_backend.HistoryError as exc:
        print(f"history artifact register: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def history_artifact_list(args: argparse.Namespace) -> int:
    try:
        value = history_backend.list_artifacts()
    except history_backend.HistoryError as exc:
        print(f"history artifact list: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def history_artifact_unregister(args: argparse.Namespace) -> int:
    try:
        value = history_backend.unregister_artifact(args.name)
    except history_backend.HistoryError as exc:
        print(f"history artifact unregister: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def history_pending(args: argparse.Namespace) -> int:
    try:
        value = history_backend.pending(
            limit=args.limit, provider=args.provider, workspace=args.workspace
        )
    except history_backend.HistoryError as exc:
        print(f"history pending: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def history_apply_summary(args: argparse.Namespace) -> int:
    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        value = json.loads(text)
        result = history_backend.apply_summary(value)
    except (OSError, json.JSONDecodeError, history_backend.HistoryError) as exc:
        print(f"history apply-summary: {exc}", file=sys.stderr)
        return 2
    _print_history(result, as_json=args.json)
    return 0

def history_schedule(args: argparse.Namespace) -> int:
    try:
        value = history_backend.schedule(args.action)
    except history_backend.HistoryError as exc:
        print(f"history schedule: {exc}", file=sys.stderr)
        return 2
    _print_history(value, as_json=args.json)
    return 0

def assets_lock(args: argparse.Namespace) -> int:
    try:
        entry = assets_backend.lock_asset(
            Path(args.lock_file).expanduser().resolve(),
            name=args.name,
            kind=args.kind,
            asset_path=Path(args.path).expanduser().resolve(),
            source=args.source,
            revision=args.revision,
            entrypoint=args.entrypoint,
            reviewer=args.reviewer,
            capabilities=args.capability,
        )
    except assets_backend.AssetError as exc:
        print(f"Cannot lock asset: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(entry, indent=2, sort_keys=True))
    return 0

def assets_verify(args: argparse.Namespace) -> int:
    try:
        ok, report = assets_backend.preflight_assets(
            Path(args.lock_file).expanduser().resolve(),
            Path(args.assets_root).expanduser().resolve(),
            quarantine_root=Path(args.quarantine_root).expanduser().resolve() if args.quarantine_root else None,
            auto_quarantine=not args.no_quarantine,
        )
    except assets_backend.AssetError as exc:
        print(f"Cannot verify assets: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if ok else 2

def assets_install(args: argparse.Namespace) -> int:
    try:
        status = assets_backend.install_asset(
            args.name,
            Path(args.lock_file).expanduser().resolve(),
            Path(args.assets_root).expanduser().resolve(),
            Path(args.install_root).expanduser().resolve(),
            dry_run=args.dry_run,
        )
    except assets_backend.AssetError as exc:
        print(f"Cannot install asset: {exc}", file=sys.stderr)
        return 2
    print(f"{status:<12} {args.name}")
    return 0

def checkpoint_write(args: argparse.Namespace) -> int:
    payload = {
        "task": args.task,
        "phase": args.phase,
        "completed_evidence": args.completed_evidence,
        "next_action": args.next_action,
        "blocker": args.blocker,
        "changed_files": list(args.changed_file or ()),
        "last_check": args.last_check,
        "remaining_risk": args.remaining_risk,
        "session_hash": args.session_hash,
    }
    try:
        document = checkpoint_backend.write_checkpoint(Path(args.output).expanduser(), payload)
    except checkpoint_backend.CheckpointError as exc:
        print(f"Checkpoint rejected: {exc}", file=sys.stderr)
        return 2
    print(checkpoint_backend.render(document))
    return 0

def checkpoint_show(args: argparse.Namespace) -> int:
    try:
        document = checkpoint_backend.load_checkpoint(Path(args.input).expanduser())
    except checkpoint_backend.CheckpointError as exc:
        print(f"Checkpoint rejected: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(checkpoint_backend.render(document))
    return 0

def worktree_provision(args: argparse.Namespace) -> int:
    try:
        record = worktree_backend.provision(
            Path(args.repo or Path.cwd()).expanduser(),
            bead=args.bead,
            actor=args.actor,
            base=args.base,
            branch=args.branch,
            path=Path(args.path).expanduser(),
            session_hash=args.session_hash,
        )
    except worktree_backend.WorktreeError as exc:
        print(f"Worktree provision refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0

def worktree_status(args: argparse.Namespace) -> int:
    try:
        record = worktree_backend.status(
            Path(args.repo or Path.cwd()).expanduser(), Path(args.path).expanduser()
        )
    except worktree_backend.WorktreeError as exc:
        print(f"Worktree status error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0

def worktree_retire(args: argparse.Namespace) -> int:
    try:
        record = worktree_backend.retire(
            Path(args.repo or Path.cwd()).expanduser(),
            Path(args.path).expanduser(),
            merged_into=args.merged_into or None,
        )
    except worktree_backend.WorktreeError as exc:
        print(f"Worktree retire refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0

def assess_repository(args: argparse.Namespace) -> int:
    report = readiness_backend.assess(Path(args.cwd or Path.cwd()).expanduser())
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(readiness_backend.render(report))
    return 0
