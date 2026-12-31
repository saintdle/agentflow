"""Project init, installation, doctor, skills, Beads setup, and policy commands."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from typing import Any, Callable, Iterable, Mapping
from agentflow import beads as beads_backend
from agentflow import config_commands as config_commands_backend
from agentflow import model_policy as model_policy_backend
from agentflow import cli_compat as cli_compat_backend
from agentflow import memory_runtime as memory_runtime_backend
from agentflow import installation as installation_backend
from agentflow import project_config as project_config_backend
from agentflow import resources as packaged_resources

from agentflow.commands.common import (
    PROVIDERS,
    _ensure_git_local_exclude,
    _ensure_gitignore,
    _is_git_repository,
    _issue_stage,
    _json_or_status,
    _provider_command,
    _repository_root,
    _resolve_model_policy,
    _root_arg,
    _safe_cwd,
    _slug,
    _task_cwd,
)
from agentflow.commands.handoff import _skill_package_digest
from agentflow.commands.observability import (
    hook,
    memory_status,
)


def policy_audit(args: argparse.Namespace) -> int:
    try:
        root = _root_arg(args)
        policy = model_policy_backend.load_policy(_resolve_model_policy(args, root))
        violations = model_policy_backend.audit_profiles(root, policy)
        payload = {"operation": "audit", "ok": not violations, "policy": f"{policy.id}@{policy.version}", "violations": [item.to_dict() for item in violations]}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="POLICY AUDIT")
        return 0 if not violations else 2
    except (model_policy_backend.ModelPolicyError, OSError, ValueError, json.JSONDecodeError) as exc:
        payload = {"operation": "audit", "ok": False, "error": str(exc), "violations": []}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="POLICY AUDIT FAILED")
        return 2

def policy_migrate(args: argparse.Namespace) -> int:
    try:
        root = _root_arg(args)
        policy = model_policy_backend.load_policy(_resolve_model_policy(args, root))
        actions = (
            model_policy_backend.plan_migration(root, policy)
            if getattr(args, "dry_run", False)
            else model_policy_backend.apply_migration(root, policy)
        )
        payload = {"operation": "migrate", "ok": True, "applied": not bool(getattr(args, "dry_run", False)), "policy": f"{policy.id}@{policy.version}", "actions": [item.to_dict() for item in actions]}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="POLICY MIGRATE")
        return 0
    except (model_policy_backend.ModelPolicyError, OSError, ValueError, json.JSONDecodeError) as exc:
        payload = {"operation": "migrate", "ok": False, "error": str(exc), "actions": []}
        _json_or_status(payload, as_json=bool(getattr(args, "json", False)), title="POLICY MIGRATE FAILED")
        return 2

model_policy_audit = policy_audit

model_policy_migrate = policy_migrate

def _version(command: str) -> tuple[str, str]:
    path = _provider_command(command)
    if not path:
        return "missing", ""
    probes = {"tmux": ([path, "-V"],)}
    candidates = probes.get(command, ([path, "--version"], [path, "version"]))
    for argv in candidates:
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=8, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        text = (result.stdout or result.stderr).strip().splitlines()
        if text and result.returncode == 0:
            return "ok", text[0][:160]
    return "ok", path

def _beads_formula_path(workspace_data: dict[str, Any]) -> Path:
    return Path(str(workspace_data["path"])) / "formulas" / "agentflow-controlled-rework.formula.toml"

def _asset_status(source: Path, destination: Path) -> str:
    if not destination.is_file():
        return "missing"
    try:
        return "installed" if destination.read_bytes() == source.read_bytes() else "stale"
    except OSError:
        return "unreadable"

def _resource_status(parts: tuple[str, ...], destination: Path) -> str:
    if not destination.is_file():
        return "missing"
    try:
        return "installed" if destination.read_bytes() == packaged_resources.item(*parts).read_bytes() else "stale"
    except OSError:
        return "unreadable"

def _copy_resource(
    parts: tuple[str, ...], destination: Path, *, refresh: bool = False,
    initial_bytes: bytes | None = None,
) -> str:
    existed = destination.exists() or destination.is_symlink()
    if existed:
        if destination.is_file() and _resource_status(parts, destination) == "installed":
            return "unchanged"
        if not refresh:
            return "preserved"
        if not destination.is_file() or destination.is_symlink():
            return "refused"
    destination.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if existed:
        backup = _refresh_backup_path(destination)
        destination.rename(backup)
    try:
        content = (
            initial_bytes
            if not existed and initial_bytes is not None
            else packaged_resources.item(*parts).read_bytes()
        )
        destination.write_bytes(content)
    except Exception:
        if backup is not None:
            if destination.exists():
                destination.rename(_refresh_backup_path(destination))
            backup.rename(destination)
        raise
    return "updated" if existed else "created"

def _tree_contents(root: Any) -> dict[str, bytes]:
    contents: dict[str, bytes] = {}

    def walk(current: Any, prefix: str = "") -> None:
        for child in sorted(current.iterdir(), key=lambda item: item.name):
            relative = f"{prefix}/{child.name}" if prefix else child.name
            if child.is_dir():
                walk(child, relative)
            elif child.is_file():
                contents[relative] = child.read_bytes()
            else:
                raise OSError(f"unsupported resource entry: {relative}")

    walk(root)
    return contents

def _resource_tree_status(parts: tuple[str, ...], destination: Path) -> str:
    if destination.is_symlink() or not destination.is_dir():
        return "missing" if not destination.exists() else "refused"
    try:
        return (
            "installed"
            if _tree_contents(destination) == _tree_contents(packaged_resources.item(*parts))
            else "stale"
        )
    except OSError:
        return "unreadable"

def _refresh_backup_path(destination: Path) -> Path:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    identity = hashlib.sha256(str(destination.absolute()).encode("utf-8")).hexdigest()[:12]
    # Installation backups retain the historical XDG/home location so a
    # process-scoped AGENTFLOW_STATE_HOME used by hooks cannot strand them.
    legacy_home = os.environ.get("XDG_STATE_HOME")
    backup_state = Path(legacy_home).expanduser() / "agentflow" if legacy_home else Path.home() / ".local/state/agentflow"
    backup_root = backup_state / "backups" / stamp / identity
    backup_root.mkdir(parents=True, exist_ok=True)
    try:
        backup_root.chmod(0o700)
    except OSError:
        pass
    candidate = backup_root / destination.name
    suffix = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = backup_root / f"{destination.name}.{suffix}"
        suffix += 1
    return candidate

def _copy_resource_tree(
    parts: tuple[str, ...], destination: Path, *, dry_run: bool = False,
    refresh: bool = False,
) -> str:
    """Install a packaged tree; refresh only with a private recovery backup."""

    existed = destination.exists() or destination.is_symlink()
    if existed:
        status = _resource_tree_status(parts, destination)
        if status == "installed":
            return "unchanged"
        if not refresh:
            return "stale" if status == "stale" else "refused"
        if destination.is_symlink() or not destination.is_dir():
            return "refused"
        if dry_run:
            return "would-refresh"
    if dry_run:
        return "would-install"

    def copy_directory(source: Any, target: Path) -> None:
        target.mkdir(parents=True, exist_ok=False)
        for child in source.iterdir():
            child_target = target / child.name
            if child.is_dir():
                copy_directory(child, child_target)
            elif child.is_file():
                child_target.write_bytes(child.read_bytes())
            else:
                raise OSError(f"unsupported packaged resource: {child.name}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if existed:
        backup = _refresh_backup_path(destination)
        destination.rename(backup)
    try:
        copy_directory(packaged_resources.item(*parts), destination)
    except Exception:
        if backup is not None:
            if destination.exists():
                destination.rename(_refresh_backup_path(destination))
            backup.rename(destination)
        raise
    return "refreshed" if existed else "installed"

MANAGED_INSTALL_SCHEMA = installation_backend.MANAGED_INSTALL_SCHEMA

def _managed_install_manifest_path() -> Path:
    return installation_backend.managed_install_manifest_path()

def _managed_destination_key(destination: Path) -> str:
    return installation_backend.managed_destination_key(destination)

def _load_managed_install_manifest(path: Path | None = None) -> dict[str, Any]:
    return installation_backend.load_managed_install_manifest(path)

def _save_managed_install_manifest(manifest: Mapping[str, Any], path: Path | None = None) -> None:
    installation_backend.save_managed_install_manifest(manifest, path)

def _install_managed_resource(
    parts: tuple[str, ...], destination: Path, manifest: dict[str, Any], *,
    is_tree: bool, dry_run: bool, refresh: bool,
) -> str:
    return installation_backend.install_resource(
        parts, destination, manifest, is_tree=is_tree, dry_run=dry_run, refresh=refresh
    )

def _managed_hook_inventory(document: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return installation_backend._managed_hook_inventory(document)

def _merge_agentflow_hook_config(
    existing: Mapping[str, Any], packaged: Mapping[str, Any], *,
    previously_owned: Mapping[str, list[dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    return installation_backend.merge_agentflow_hook_config(
        existing, packaged, previously_owned=previously_owned
    )

def _install_merged_codex_hooks(
    destination: Path, parts: tuple[str, ...], manifest: dict[str, Any], *,
    dry_run: bool, refresh: bool,
) -> str:
    return installation_backend.install_codex_hooks(
        destination, parts, manifest, dry_run=dry_run, refresh=refresh
    )

def _install_beads_formula(
    workspace_data: dict[str, Any], *, refresh: bool = False
) -> tuple[str, Path]:
    destination = _beads_formula_path(workspace_data)
    status = _copy_resource(
        ("templates", "beads", "formulas", "agentflow-controlled-rework.formula.toml"),
        destination,
        refresh=refresh,
    )
    return status, destination

def _install_beads_prime(
    workspace_data: dict[str, Any], *, refresh: bool = False
) -> tuple[str, Path]:
    destination = Path(str(workspace_data["path"])) / "PRIME.md"
    return _copy_resource(("templates", "beads", "PRIME.md"), destination, refresh=refresh), destination

def beads_status(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    try:
        version = beads_backend.require_supported_version()
    except beads_backend.BeadsError as exc:
        print(f"Beads unavailable: {exc}", file=sys.stderr)
        return 2
    workspace_data = beads_backend.workspace(target)
    print(f"Beads: {version}")
    if workspace_data is None:
        print(f"Workspace: not initialized ({target})")
        return 2
    print(f"Workspace: {workspace_data.get('path')}")
    print(f"Mode: {beads_backend.workspace_mode(workspace_data)}")
    print(f"Prefix: {workspace_data.get('prefix') or '-'}")
    if workspace_data.get("_agentflow_gitless"):
        print(
            "Direct bd commands: "
            f"BEADS_DIR={shlex.quote(str(workspace_data.get('path') or ''))} bd <command>"
        )
    formula = _beads_formula_path(workspace_data)
    print(f"Agentflow formula: {_resource_status(('templates', 'beads', 'formulas', 'agentflow-controlled-rework.formula.toml'), formula)} ({formula})")
    prime = Path(str(workspace_data["path"])) / "PRIME.md"
    print(
        f"Agentflow context: "
        f"{_resource_status(('templates', 'beads', 'PRIME.md'), prime)} ({prime})"
    )
    return 0

def _active_blockers(issue: dict[str, Any]) -> list[dict[str, Any]]:
    dependencies = issue.get("dependencies")
    if not isinstance(dependencies, list):
        return []
    return [
        dependency
        for dependency in dependencies
        if isinstance(dependency, dict)
        and dependency.get("dependency_type") == "blocks"
        and dependency.get("status") != "closed"
    ]

def _human_issue_status(issue: dict[str, Any]) -> str:
    status = str(issue.get("status") or "open")
    if status == "open" and _active_blockers(issue):
        return "blocked by dependencies"
    if status == "open":
        return "ready"
    return status.replace("_", " ")

def beads_explain(args: argparse.Namespace) -> int:
    task_cwd = _task_cwd(args)
    if beads_backend.workspace(task_cwd) is None:
        print(f"No Beads workspace is active at {task_cwd}.", file=sys.stderr)
        return 2

    errors = 0
    for issue_id in args.bead:
        try:
            issue = beads_backend.get_issue(task_cwd, issue_id, brief_dependencies=True)
        except beads_backend.BeadsError as exc:
            print(f"Cannot explain {issue_id}: {exc}", file=sys.stderr)
            errors += 1
            continue

        title = str(issue.get("title") or issue_id)
        status = _human_issue_status(issue)
        assignee = str(issue.get("assignee") or "none")
        print(f"{title} ({issue_id})")
        print(f"  Stage: {_issue_stage(issue)}")
        print(f"  Status: {status}")
        print(f"  Assignee: {assignee}")

        blockers = _active_blockers(issue)
        if blockers:
            print("  Waiting on:")
            for blocker in blockers:
                blocker_id = str(blocker.get("id") or "unknown")
                blocker_title = str(blocker.get("title") or blocker_id)
                blocker_status = str(blocker.get("status") or "open").replace("_", " ")
                print(f"    - {blocker_title} ({blocker_id}) — {blocker_status}")

        stored_status = str(issue.get("status") or "open")
        if status == "ready":
            print(
                f'  Next request: Claim and complete "{title}" ({issue_id}) '
                "against its recorded acceptance criteria."
            )
        elif blockers:
            blocker = blockers[0]
            blocker_id = str(blocker.get("id") or "unknown")
            blocker_title = str(blocker.get("title") or blocker_id)
            print(
                f'  Next request: Continue or resolve "{blocker_title}" '
                f"({blocker_id}); then this stage becomes claimable."
            )
        elif stored_status == "in_progress":
            print(
                f'  Next request: Resume "{title}" ({issue_id}) from its recorded '
                "evidence and blocker state."
            )
        elif stored_status == "closed":
            print("  Next request: None; this work item is complete.")
        else:
            print(f"  Next request: Inspect {issue_id} and resolve its recorded state.")
        if stored_status == "in_progress":
            print("  Session note: claimed does not prove that an agent session is still running.")
        print()
    return 2 if errors else 0

def worker_pull(args: argparse.Namespace) -> int:
    task_cwd = _task_cwd(args)
    try:
        beads_backend.require_supported_version()
    except beads_backend.BeadsError as exc:
        print(f"Cannot claim work: {exc}", file=sys.stderr)
        return 2
    workspace_data = beads_backend.workspace(task_cwd)
    if workspace_data is None:
        print(f"No Beads workspace is active at {task_cwd}.", file=sys.stderr)
        return 2
    try:
        beads_backend.get_issue(task_cwd, args.root)
        capabilities = [f"af:cap:{_slug(value)}" for value in args.capability]
        labels = [f"af:stage:{args.stage}", *capabilities]
        issue = beads_backend.claim_ready(
            task_cwd,
            parent=args.root,
            labels=labels,
            actor=args.actor,
        )
    except beads_backend.BeadsError as exc:
        print(f"Cannot claim work: {exc}", file=sys.stderr)
        return 2

    if issue is None:
        capability_text = (
            f" with capabilities {', '.join(args.capability)}" if args.capability else ""
        )
        print(
            f"No ready {args.stage} work under {args.root}{capability_text}. "
            "No worker was launched."
        )
        return 0

    issue_id = str(issue.get("id") or "")
    try:
        issue = beads_backend.get_issue(task_cwd, issue_id)
    except beads_backend.BeadsError:
        pass
    if args.json:
        print(json.dumps(issue, indent=2, sort_keys=True))
        return 0

    title = str(issue.get("title") or issue_id)
    print(f"CLAIMED {title} ({issue_id})")
    print(f"Stage: {_issue_stage(issue)}")
    print(f"Assignee: {args.actor}")
    print(f"Root workflow: {args.root}")
    print("Why ready: all blocking dependencies are closed.")
    print(
        f'Next request: Work on "{title}" ({issue_id}). Read the bead and required '
        "project skills, stay within its output boundary, and return exact evidence."
    )
    return 0

def beads_init(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    git_repository = _is_git_repository(target)
    prefix = getattr(args, "prefix", "") or _slug(_repository_root(target).name)
    mode = getattr(args, "mode", "embedded")
    if not git_repository and mode == "shared-server":
        print(
            "Gitless folders can run parallel workers, but Beads 1.3.1 shared-server "
            "initialization with BEADS_DIR does not persist workspace metadata. "
            "Using embedded mode with controller-only graph mutations."
        )
        mode = "embedded"
    stealth = not getattr(args, "tracked", False)
    try:
        state, workspace_data = beads_backend.initialize(
            target,
            mode=mode,
            stealth=stealth,
            prefix=prefix,
            gitless=not git_repository,
        )
        installed_mode = beads_backend.workspace_mode(workspace_data)
        if state == "existing" and installed_mode != mode:
            print(
                f"Existing Beads workspace uses {installed_mode}; preserving it instead of "
                f"changing to {mode}.",
                file=sys.stderr,
            )
        formula_state, formula = _install_beads_formula(
            workspace_data, refresh=getattr(args, "refresh_formulas", False)
        )
        prime_state, prime = _install_beads_prime(
            workspace_data, refresh=getattr(args, "refresh_context", False)
        )
        if git_repository:
            ignore_state, ignore_path = _ensure_git_local_exclude(target)
        else:
            ignore_state = _ensure_gitignore(target)
            ignore_path = target / ".gitignore"
        if ignore_state in {"unavailable", "manual-review"}:
            raise beads_backend.BeadsError("cannot safely install the Agentflow ignore block")
    except (beads_backend.BeadsError, OSError) as exc:
        print(f"Beads initialization failed: {exc}", file=sys.stderr)
        return 2
    print(f"{state:<9} {workspace_data.get('path')}")
    print(f"{formula_state:<9} {formula}")
    print(f"{prime_state:<9} {prime}")
    print(f"{ignore_state:<9} {ignore_path}")
    print(f"workspace {'git' if git_repository else 'directory (no Git)'}")
    print(f"mode      {installed_mode}")
    print("Provider context is injected conditionally with `bd prime --stealth`; no MCP was installed.")
    print(
        "Start a controlled graph with: "
        "bd mol pour agentflow-controlled-rework --var work_name='<name>'"
    )
    return 0

def doctor(args: argparse.Namespace) -> int:
    healthy = True
    print("Agent CLIs")
    for command in ("codex", "claude", "copilot", "gh"):
        status, version = _version(command)
        print(f"  {command:<9} {status:<7} {version}")
        executable = _provider_command(command)
        if command in PROVIDERS and executable:
            try:
                cli_compat_backend.probe_provider(command, executable)
                print("    launch interface: compatible")
            except cli_compat_backend.CliCompatibilityError as exc:
                print(f"    launch interface: incompatible ({exc})")
                healthy = False

    path_codex = shutil.which("codex")
    preferred_codex = _provider_command("codex")
    if path_codex and preferred_codex and Path(path_codex).resolve() != Path(preferred_codex).resolve():
        print(f"  note: PATH codex differs; Agentflow prefers {_safe_cwd(preferred_codex)}")

    print("\nOptional session tools")
    for command in ("cmux", "herdr", "tmux"):
        status, version = _version(command)
        print(f"  {command:<9} {status:<7} {version}")

    print("\nOptional Beads dashboards")
    status, version = _version("mg")
    print(f"  {'mardi-gras':<12} {status:<7} {version}")

    herdr = _provider_command("herdr")
    if herdr:
        try:
            compatibility = cli_compat_backend.probe_herdr(herdr)
            print(f"  Herdr launch interface: compatible (protocol {compatibility['protocol']})")
        except cli_compat_backend.CliCompatibilityError as exc:
            print(f"  Herdr launch interface: incompatible ({exc})")
            healthy = False
        try:
            result = subprocess.run(
                [herdr, "integration", "status"], capture_output=True, text=True, timeout=8, check=False
            )
            statuses = {
                line.split(":", 1)[0]: line.split(":", 1)[1].strip()
                for line in result.stdout.splitlines()
                if ":" in line and line.split(":", 1)[0] in PROVIDERS
            }
            print("  Herdr integrations")
            for provider in PROVIDERS:
                status = statuses.get(provider, "unknown")
                if provider == "codex" and status.startswith("not installed"):
                    status = "screen detection active; native restore hook optional"
                print(f"    {provider:<7} {status}")
        except (OSError, subprocess.TimeoutExpired):
            print("  Herdr integrations unavailable")

    gh_status = "unavailable"
    if shutil.which("gh"):
        try:
            result = subprocess.run(
                ["gh", "auth", "status"], capture_output=True, text=True, timeout=10, check=False
            )
            gh_status = "authenticated" if result.returncode == 0 else "not authenticated"
        except (OSError, subprocess.TimeoutExpired):
            gh_status = "unknown"
    print(f"\nGitHub auth: {gh_status} (credential details suppressed)")

    root = Path(getattr(args, "path", ".")).expanduser().resolve()
    print("\nProject configuration")
    config_path = project_config_backend.config_path(root)
    try:
        config = project_config_backend.load(root)
        policy = model_policy_backend.load_policy(
            _resolve_model_policy(argparse.Namespace(policy="", root=str(root)), root)
        )
        configured_skills = project_config_backend.skills(config, root)
        print(f"  {'config':<16} {'ok':<7} {_safe_cwd(str(project_config_backend.config_path(root)))}")
        print(f"  {'model policy':<16} {'ok':<7} {policy.id}@{policy.version}")
        print(f"  {'custom skills':<16} {'ok':<7} {len(configured_skills)} registered")
        missing_links = 0
        for name, source, providers in configured_skills:
            for provider in providers:
                destination = project_config_backend.provider_destination(provider, name)
                if not destination.is_symlink() or destination.resolve(strict=False) != source:
                    missing_links += 1
        print(f"  {'skill sync':<16} {'ok' if not missing_links else 'stale':<7} {missing_links} missing/stale links")
        healthy = healthy and not missing_links
        memory_settings = project_config_backend.memory_settings(config)
        memory_health = memory_runtime_backend.health(root, memory_settings)
        memory_status = str(memory_health.get("status") or "unknown")
        print(f"  {'memory':<16} {'ok' if memory_status in {'disabled', 'ok', 'not-run'} else 'degraded':<7} {memory_status}")
        if memory_status == "degraded":
            healthy = False
    except (project_config_backend.ConfigError, model_policy_backend.ModelPolicyError, OSError) as exc:
        if config_path.exists() or config_path.is_symlink():
            print(f"  {'config':<16} {'invalid':<7} {exc}")
            healthy = False
        else:
            print(f"  {'config':<16} {'inactive':<7} run `agentflow init {root}`")

    parsed, display = beads_backend.version()
    print("\nDurable coordination")
    print(f"  {'beads':<16} {'ok' if parsed and parsed >= beads_backend.MINIMUM_VERSION else 'missing':<7} {display}")
    if not parsed or parsed < beads_backend.MINIMUM_VERSION:
        healthy = False
    workspace_data = beads_backend.workspace(root) if parsed else None
    if workspace_data:
        formula = _beads_formula_path(workspace_data)
        formula_state = _resource_status(
            ("templates", "beads", "formulas", "agentflow-controlled-rework.formula.toml"), formula
        )
        prime = Path(str(workspace_data["path"])) / "PRIME.md"
        prime_state = _resource_status(("templates", "beads", "PRIME.md"), prime)
        print(
            f"  {'workspace':<16} {beads_backend.workspace_mode(workspace_data):<7} "
            f"{_safe_cwd(str(workspace_data.get('path') or ''))}"
        )
        print(f"  {'formula':<16} {formula_state:<7} {_safe_cwd(str(formula))}")
        print(f"  {'context':<16} {prime_state:<7} {_safe_cwd(str(prime))}")
        healthy = healthy and formula_state == "installed" and prime_state == "installed"
    else:
        print(f"  {'workspace':<16} {'inactive':<7} current directory")
    return 0 if healthy else 2

def _link(source: Path, destination: Path, force: bool, dry_run: bool) -> str:
    source = source.resolve()
    if destination.is_symlink() and destination.resolve() == source:
        return "unchanged"
    if destination.exists() or destination.is_symlink():
        if not force:
            return "exists"
        if destination.is_dir() and not destination.is_symlink():
            return "refused-directory"
        if not dry_run:
            destination.unlink()
    if not dry_run:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(source, target_is_directory=source.is_dir())
    return "linked"

def config_show(args: argparse.Namespace) -> int:
    return config_commands_backend.config_show(args, project_config=project_config_backend)

def skills_list(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    try:
        registered = project_config_backend.skills(project_config_backend.load(root), root)
    except project_config_backend.ConfigError as exc:
        print(f"Invalid Agentflow configuration: {exc}", file=sys.stderr)
        return 2
    if not registered:
        print("No custom skills registered.")
    for name, source, providers in registered:
        print(f"{name}\t{source}\t{','.join(providers)}")
    return 0

def skills_add(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    try:
        shared, local = project_config_backend.load_layers(root)
        requested_source = Path(args.source).expanduser()
        if requested_source.is_symlink():
            raise project_config_backend.ConfigError("skill source must not be a symlink")
        source = requested_source.resolve(strict=True)
    except (project_config_backend.ConfigError, OSError) as exc:
        print(f"Cannot register skill: {exc}", file=sys.stderr)
        return 2
    name = args.name or source.name
    providers = args.provider or list(PROVIDERS)
    try:
        relative = source.relative_to(root)
        stored_path = relative.as_posix()
        default_local = False
    except ValueError:
        stored_path = str(source)
        default_local = True
    use_local = bool(getattr(args, "local", False)) or (
        default_local and not bool(getattr(args, "shared", False))
    )
    target = local if use_local else shared
    explicit_layer = bool(getattr(args, "local", False) or getattr(args, "shared", False))
    duplicate_layers = (target,) if explicit_layer else (shared, local)
    if any(entry.get("name") == name for layer in duplicate_layers for entry in layer["skills"]):
        scope = ("local" if use_local else "shared") if explicit_layer else "configured"
        print(f"Cannot register skill: name already exists in {scope} layer: {name}", file=sys.stderr)
        return 2
    target["skills"].append({"name": name, "path": stored_path, "providers": providers})
    try:
        path = project_config_backend.write_layer(root, target, local=use_local)
    except project_config_backend.ConfigError as exc:
        print(f"Cannot register skill: {exc}", file=sys.stderr)
        return 2
    print(f"registered {name} -> {stored_path} ({','.join(providers)}) [{path.name}]")
    return 0

def skills_sync(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    try:
        registered = project_config_backend.skills(project_config_backend.load(root), root)
    except project_config_backend.ConfigError as exc:
        print(f"Invalid Agentflow configuration: {exc}", file=sys.stderr)
        return 2
    failed = False
    for name, source, providers in registered:
        for provider in providers:
            destination = project_config_backend.provider_destination(provider, name)
            result = _link(source, destination, args.force, args.dry_run)
            print(f"{result:<17} {provider:<7} {_safe_cwd(str(destination))} -> {source}")
            failed = failed or result in {"exists", "refused-directory"}
            if result == "linked" and not args.dry_run:
                try:
                    project_config_backend.record_managed_link(
                        root, name=name, provider=provider, source=source, destination=destination
                    )
                except (project_config_backend.ConfigError, OSError) as exc:
                    if destination.is_symlink() and destination.resolve(strict=False) == source:
                        destination.unlink()
                    print(f"Cannot record managed skill link: {exc}", file=sys.stderr)
                    return 2
    if failed:
        print("Existing destinations were preserved; inspect them before using --force.", file=sys.stderr)
        return 2
    return 0

def skills_doctor(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    try:
        registered = project_config_backend.skills(project_config_backend.load(root), root)
    except project_config_backend.ConfigError as exc:
        print(f"Invalid Agentflow configuration: {exc}", file=sys.stderr)
        return 2
    stale = 0
    for name, source, providers in registered:
        try:
            digest, files = _skill_package_digest(source / "SKILL.md")
            print(f"digest  {name} sha256={digest} files={files} source={_safe_cwd(str(source))}")
        except (OSError, ValueError) as exc:
            print(f"invalid {name} {_safe_cwd(str(source))}: {exc}")
            stale += 1
        for provider in providers:
            destination = project_config_backend.provider_destination(provider, name)
            ok = destination.is_symlink() and destination.resolve(strict=False) == source
            print(f"{'ok' if ok else 'stale':<7} {provider:<7} {name} -> {_safe_cwd(str(destination))}")
            stale += not ok
    if not registered:
        print("No custom skills registered.")
    return 2 if stale else 0

def skills_remove(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    try:
        shared, local = project_config_backend.load_layers(root)
        records = project_config_backend.load_managed_links(root)
    except (project_config_backend.ConfigError, OSError) as exc:
        print(f"Cannot remove skill: {exc}", file=sys.stderr)
        return 2

    name = args.name
    requested = "local" if getattr(args, "local", False) else "shared" if getattr(args, "shared", False) else ""
    layers = {"shared": shared, "local": local}
    if requested:
        origin = requested
    elif any(entry["name"] == name for entry in local["skills"]):
        origin = "local"
    elif any(entry["name"] == name for entry in shared["skills"]):
        origin = "shared"
    else:
        print(f"absent {name}")
        return 0

    layer = layers[origin]
    removed_entry = next((entry for entry in layer["skills"] if entry["name"] == name), None)
    before = len(layer["skills"])
    layer["skills"] = [entry for entry in layer["skills"] if entry["name"] != name]
    if len(layer["skills"]) == before:
        print(f"absent {name} [{origin}]")
        return 0
    try:
        project_config_backend.write_layer(root, layer, local=origin == "local")
    except (project_config_backend.ConfigError, OSError) as exc:
        print(f"Cannot remove skill: {exc}", file=sys.stderr)
        return 2

    if removed_entry is None:
        removed_source = None
    else:
        raw_source = Path(str(removed_entry["path"])).expanduser()
        removed_source = (
            raw_source if raw_source.is_absolute() else root / raw_source
        ).resolve(strict=False)
    retained: list[dict[str, str]] = []
    unlinked = 0
    for record in records:
        destination = Path(record["destination"])
        expected_destination = project_config_backend.provider_destination(
            record["provider"], record["name"]
        ).absolute()
        if (
            record["name"] != name
            or removed_source is None
            or Path(record["source"]) != removed_source
            or destination.absolute() != expected_destination
        ):
            retained.append(record)
            continue
        if (
            not getattr(args, "keep_links", False)
            and destination.is_symlink()
            and destination.resolve(strict=False) == removed_source
        ):
            destination.unlink()
            unlinked += 1
        # Drop ownership even when the destination was replaced by a user file.
    try:
        project_config_backend.write_managed_links(root, retained)
    except (project_config_backend.ConfigError, OSError) as exc:
        print(f"Skill configuration was removed but link registry update failed: {exc}", file=sys.stderr)
        return 2
    print(f"removed {name} [{origin}]; unlinked {unlinked} managed provider link(s)")
    return 0

def install(args: argparse.Namespace) -> int:
    """Install bundled workflow skills, profiles, hooks, then configured skills."""
    try:
        manifest = _load_managed_install_manifest()
    except ValueError as exc:
        print(f"Cannot trust managed install ownership: {exc}", file=sys.stderr)
        return 2
    original_manifest = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    mappings: list[tuple[tuple[str, ...], Path, bool]] = []
    skill_homes = (
        Path.home() / ".agents/skills",
        Path.home() / ".claude/skills",
        Path.home() / ".copilot/skills",
    )
    for name in packaged_resources.names("skills"):
        for home in skill_homes:
            mappings.append((("skills", name), home / name, True))
    profile_targets = {
        "codex": Path.home() / ".codex/agents",
        "claude": Path.home() / ".claude/agents",
        "copilot": Path.home() / ".copilot/agents",
    }
    for provider, target in profile_targets.items():
        for name in packaged_resources.names("agents", provider):
            mappings.append((("agents", provider, name), target / name, False))

    failed = False
    for parts, destination, is_tree in mappings:
        result = _install_managed_resource(
            parts, destination, manifest, is_tree=is_tree,
            dry_run=args.dry_run,
            refresh=bool(getattr(args, "refresh_bundled", False)),
        )
        print(f"{result:<17} {_safe_cwd(str(destination))}")
        failed = failed or result in {"stale", "preserved", "refused", "unreadable"}

    hook = Path.home() / ".codex/hooks.json"
    hook_parts = ("templates", "user", "codex-hooks.json")
    hook_result = _install_merged_codex_hooks(
        hook, hook_parts, manifest, dry_run=args.dry_run,
        refresh=bool(getattr(args, "refresh_bundled", False)),
    )
    print(f"{hook_result:<17} {_safe_cwd(str(hook))}")
    failed = failed or hook_result in {"stale", "preserved", "refused", "unreadable"}

    if not args.dry_run and json.dumps(manifest, sort_keys=True, separators=(",", ":")) != original_manifest:
        try:
            _save_managed_install_manifest(manifest)
        except OSError as exc:
            print(f"Cannot save managed install ownership: {exc}", file=sys.stderr)
            failed = True

    root = Path(args.path).expanduser().resolve()
    if project_config_backend.config_path(root).is_file():
        sync_result = skills_sync(args)
        failed = failed or sync_result != 0
    if failed:
        print(
            "Stale or unowned bundled files were preserved. Review conflicts manually; "
            "--refresh-bundled updates only assets matching their ownership records, "
            "and --force applies "
            "only to custom skill links.",
            file=sys.stderr,
        )
        return 2
    return 0

def _copy_missing(source: Path, destination: Path) -> str:
    if destination.exists() or destination.is_symlink():
        return "exists"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return "created"

def init_project(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    gitignore = target / ".gitignore"
    gitignore_status = _ensure_gitignore(target)
    print(f"{gitignore_status:<8} {gitignore}")
    if gitignore_status in {"manual-review", "manual-review-tracked"}:
        message = (
            "managed Agentflow runtime material is already tracked; review it manually."
            if gitignore_status == "manual-review-tracked"
            else ".gitignore has malformed Agentflow markers or is not a file; review it manually."
        )
        print(message, file=sys.stderr)
        return 2

    mappings = (
        (("templates", "project", "AGENTS.md"), target / "AGENTS.md"),
        (("templates", "project", "CLAUDE.md"), target / "CLAUDE.md"),
        (("templates", "project", "claude-settings.json"), target / ".claude/settings.json"),
        (("templates", "project", "copilot-hooks.json"), target / ".github/hooks/agentflow.json"),
        (("templates", "project", "copilot-instructions.md"), target / ".github/copilot-instructions.md"),
    )
    for resource_parts, destination in mappings:
        print(f"{_copy_resource(resource_parts, destination):<8} {destination}")

    config_parts = ("templates", "project", "agentflow.json")
    initial_config_bytes = None
    if getattr(args, "no_memory", False):
        config = json.loads(packaged_resources.item(*config_parts).read_text(encoding="utf-8"))
        memory = config.get("memory") if isinstance(config, dict) else None
        if not isinstance(memory, dict):
            raise ValueError("bundled project config has no memory object")
        memory["enabled"] = False
        initial_config_bytes = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode("utf-8")
    config_destination = target / ".agentflow/config.json"
    print(
        f"{_copy_resource(config_parts, config_destination, initial_bytes=initial_config_bytes):<8} "
        f"{config_destination}"
    )
    existing_config = project_config_backend.load(target)
    if existing_config.get("model_policy") == ".agentflow/models-v2.json":
        policy_destination = target / ".agentflow/models-v2.json"
        policy_parts = ("policies", "models-v2.json")
        print(f"{_copy_resource(policy_parts, policy_destination):<8} {policy_destination}")
    print(
        "Existing workflow files were preserved. Agentflow uses one user-level Codex hook; custom project hooks are untouched."
    )
    if getattr(args, "beads", False):
        return beads_init(
            argparse.Namespace(
                path=str(target),
                mode=getattr(args, "beads_mode", "embedded"),
                tracked=getattr(args, "beads_tracked", False),
                prefix="",
                refresh_formulas=False,
                refresh_context=False,
            )
        )
    return 0
