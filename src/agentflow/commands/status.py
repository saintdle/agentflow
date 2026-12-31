"""Read-only workspace status overview (`agentflow status`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Any

from agentflow import beads, project_config, readiness


def _git_status(root: Path) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "--branch"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {"is_git": False}
    if completed.returncode != 0:
        return {"is_git": False}
    lines = completed.stdout.splitlines()
    branch = ""
    if lines and lines[0].startswith("## "):
        branch = lines[0][3:].strip()
        lines = lines[1:]
    worktrees: list[str] = []
    try:
        wt = subprocess.run(
            ["git", "-C", str(root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if wt.returncode == 0:
            for line in wt.stdout.splitlines():
                if line.startswith("worktree "):
                    worktrees.append(line[len("worktree "):].strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "is_git": True,
        "branch": branch,
        "dirty_files": len(lines),
        "worktrees": worktrees,
    }


def _beads_status(root: Path) -> dict[str, Any]:
    bd_bin = beads.executable()
    if not bd_bin:
        return {"available": False, "initialized": False}
    try:
        where = beads.workspace(root)
    except Exception:
        return {"available": True, "initialized": False}
    if not where:
        return {"available": True, "initialized": False}
    return {
        "available": True,
        "initialized": True,
        "location": str(where.get("path") or where.get("beads_dir") or ""),
        "prefix": str(where.get("prefix") or ""),
        "mode": beads.workspace_mode(where),
    }


def _config_status(root: Path) -> dict[str, Any]:
    shared = root / ".agentflow/config.json"
    local = root / ".agentflow/config.local.json"
    try:
        loaded = project_config.load(root)
        check_cmd = project_config.check_command(loaded)
        routing = loaded.get("modelrouter") if isinstance(loaded.get("modelrouter"), dict) else {}
        execution_cfg = loaded.get("execution") if isinstance(loaded.get("execution"), dict) else {}
        return {
            "shared_present": shared.is_file(),
            "local_present": local.is_file(),
            "routing_mode": routing.get("mode") or "default",
            "max_parallel_workers": execution_cfg.get("max_parallel_workers"),
            "check_command": check_cmd,
        }
    except Exception as exc:
        return {
            "shared_present": shared.is_file(),
            "local_present": local.is_file(),
            "error": str(exc),
        }


def _controller_status(root: Path) -> dict[str, Any]:
    controllers: list[dict[str, Any]] = []
    state_root = root / ".agentflow/controller"
    if state_root.is_dir():
        for state_file in sorted(state_root.glob("*/state.json")):
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                lease = data.get("lease") if isinstance(data.get("lease"), dict) else {}
                dormant = data.get("dormant_lease") if isinstance(data.get("dormant_lease"), dict) else {}
                active_lease = lease or dormant
                state = (
                    data.get("state")
                    or data.get("status")
                    or ("leased" if lease else "dormant" if dormant else "idle")
                )
                controllers.append(
                    {
                        "controller": active_lease.get("controller") or data.get("controller") or state_file.parent.name,
                        "status": state,
                        "workflow_root": data.get("workflow_root") or active_lease.get("workflow_root") or "",
                    }
                )
    return {"count": len(controllers), "controllers": controllers}


def collect_status(root: Path) -> dict[str, Any]:
    canonical = Path(root).resolve()
    ready_report = readiness.assess(canonical)
    return {
        "schema": "agentflow.status@1",
        "root": str(canonical),
        "git": _git_status(canonical),
        "config": _config_status(canonical),
        "beads": _beads_status(canonical),
        "controllers": _controller_status(canonical),
        "readiness": {
            "ready": ready_report["ready"],
            "instructions": ready_report["instructions_entrypoint"],
            "checks": ready_report["has_deterministic_checks"],
            "tests": ready_report["has_tests"],
            "skills": ready_report["has_domain_skills"],
            "findings": len(ready_report["findings"]),
        },
    }


def render_status(report: dict[str, Any]) -> str:
    git = report["git"]
    cfg = report["config"]
    bd = report["beads"]
    ctrl = report["controllers"]
    ready = report["readiness"]
    lines = [f"Agentflow status for {report['root']}"]
    if git.get("is_git"):
        branch = git.get("branch") or "(detached)"
        lines.append(
            f"Git:          {branch} ({git.get('dirty_files', 0)} changed, "
            f"{len(git.get('worktrees', []))} worktree(s))"
        )
    else:
        lines.append("Git:          not a git repository")
    if cfg.get("error"):
        lines.append(f"Config:       error ({cfg['error']})")
    else:
        sources = [
            name
            for name, present in (("shared", cfg.get("shared_present")), ("local", cfg.get("local_present")))
            if present
        ]
        source_label = ", ".join(sources) if sources else "defaults"
        check_label = f" | check: {cfg['check_command']}" if cfg.get("check_command") else ""
        lines.append(f"Config:       {source_label} (routing: {cfg.get('routing_mode') or 'default'}){check_label}")
    if not bd.get("available"):
        lines.append("Beads:        bd not installed")
    elif not bd.get("initialized"):
        lines.append("Beads:        bd installed (workspace not initialized)")
    else:
        details = [
            f"{k}={bd[k]}" for k in ("mode", "prefix") if bd.get(k) and bd[k] != "unknown"
        ]
        suffix = f" ({', '.join(details)})" if details else ""
        lines.append(f"Beads:        initialized{suffix}")
    if ctrl["count"]:
        summary = ", ".join(
            f"{c['controller']}={c['status']}" for c in ctrl["controllers"]
        )
        lines.append(f"Controllers:  {ctrl['count']} ({summary})")
    else:
        lines.append("Controllers:  none active")
    ready_label = "ready" if ready["ready"] else f"{ready['findings']} advisory finding(s)"
    lines.append(
        f"Readiness:    {ready_label} "
        f"(instructions={ready['instructions'] or 'none'}, "
        f"checks={'yes' if ready['checks'] else 'no'}, "
        f"tests={'yes' if ready['tests'] else 'no'}, "
        f"skills={'yes' if ready['skills'] else 'no'})"
    )
    return "\n".join(lines)


def status_command(args: argparse.Namespace) -> int:
    target = args.path or args.root or "."
    report = collect_status(Path(target))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_status(report))
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "status", help="Show a read-only overview of workspace config, Git, Beads, and readiness"
    )
    parser.add_argument("path", nargs="?", default=None, help="Workspace directory (default: current directory)")
    parser.add_argument("--root", "--cwd", dest="root", default=None, help="Workspace directory (default: current directory)")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    parser.set_defaults(func=status_command)
