#!/usr/bin/env python3
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentflow import _fs
from agentflow import assets as assets_backend
from agentflow import model_policy
from agentflow import project_config
from sync_resources import check_resources


ROOT = Path(__file__).resolve().parents[1]
IGNORED_DIRS = frozenset({".git", ".venv", "venv", ".agentflow", ".beads", "dist", "build", "__pycache__", ".mypy_cache"})
ADAPTED_SKILLS = ("code-review", "diagnosing-bugs", "to-tickets", "wayfinder")
MIT_NOTICE_MARKERS = (
    "MIT License",
    "Copyright (c) 2026 Matt Pocock",
    "Permission is hereby granted, free of charge",
    "THE SOFTWARE IS PROVIDED \"AS IS\"",
)
PROVENANCE_MARKERS = (
    "https://github.com/mattpocock/skills",
    "Upstream license: MIT",
    "Relationship: adapted",
    "Apache-2.0",
)


def _looks_like_asset_lock(data: object) -> bool:
    return isinstance(data, dict) and "assets" in data and isinstance(data.get("assets"), list)


def _looks_like_model_policy(data: object) -> bool:
    return isinstance(data, dict) and data.get("schema") == model_policy.SCHEMA


def _tracked_files(root: Path, suffix: str) -> list[Path]:
    """Return git-tracked files matching ``suffix`` (or filtered rglob outside Git)."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", f"*{suffix}"],
            capture_output=True,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout:
            paths = [
                root / rel.decode("utf-8", errors="surrogateescape")
                for rel in completed.stdout.split(b"\0")
                if rel
            ]
            return sorted(path for path in paths if path.is_file())
    except OSError:
        pass
    return sorted(
        path
        for path in root.rglob(f"*{suffix}")
        if path.is_file() and not (set(path.relative_to(root).parts) & IGNORED_DIRS)
    )


def _check_circular_imports(package_dir: Path) -> list[str]:
    """Detect top-level import cycles among ``agentflow`` modules using stdlib AST."""
    graph: dict[str, set[str]] = {}
    for py_file in sorted(package_dir.rglob("*.py")):
        rel = py_file.relative_to(package_dir.parent).with_suffix("")
        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        module = ".".join(parts)
        deps: set[str] = set()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        except (OSError, SyntaxError) as exc:
            return [f"{py_file.relative_to(ROOT)}: {exc}"]
        # Inspect top-level statements only (function-local imports break cycles intentionally).
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "agentflow" or alias.name.startswith("agentflow."):
                        deps.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module and (
                    node.module == "agentflow" or node.module.startswith("agentflow.")
                ):
                    if node.module == "agentflow":
                        for alias in node.names:
                            deps.add(f"agentflow.{alias.name}")
                    else:
                        deps.add(node.module)
                elif node.level > 0:
                    base_parts = parts[: len(parts) - (node.level - (1 if rel.name == "__init__" else 0))]
                    if node.module:
                        deps.add(".".join((*base_parts, node.module)))
                    else:
                        for alias in node.names:
                            deps.add(".".join((*base_parts, alias.name)))
        graph[module] = deps

    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    cycles: list[str] = []

    def dfs(node: str, stack: list[str]) -> None:
        state[node] = 1
        stack.append(node)
        for neighbor in sorted(graph.get(node, ())):
            if neighbor not in graph:
                continue
            status = state.get(neighbor, 0)
            if status == 1:
                idx = stack.index(neighbor)
                cycles.append(" -> ".join((*stack[idx:], neighbor)))
            elif status == 0:
                dfs(neighbor, stack)
        stack.pop()
        state[node] = 2

    for mod in sorted(graph):
        if state.get(mod, 0) == 0:
            dfs(mod, [])
    return [f"circular import: {cycle}" for cycle in cycles]


def main() -> int:
    errors: list[str] = []
    errors.extend(check_resources(ROOT))
    errors.extend(_check_circular_imports(ROOT / "src/agentflow"))

    packaged_skills = ROOT / "src/agentflow/resources/skills"
    for name in ADAPTED_SKILLS:
        skill = packaged_skills / name
        notice = skill / "THIRD_PARTY_NOTICES.md"
        provenance = skill / "PROVENANCE.md"
        for path, markers in (
            (notice, MIT_NOTICE_MARKERS),
            (provenance, PROVENANCE_MARKERS),
        ):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"{path.relative_to(ROOT)}: {exc}")
                continue
            missing = [marker for marker in markers if marker not in text]
            if missing:
                errors.append(
                    f"{path.relative_to(ROOT)}: incomplete attribution; missing "
                    f"{', '.join(repr(marker) for marker in missing)}"
                )

    for path in _tracked_files(ROOT, ".json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            errors.append(f"{path.relative_to(ROOT)}: {exc}")
            continue
        if _looks_like_asset_lock(data):
            for lock_error in assets_backend.validate_lock_data(data):
                errors.append(f"{path.relative_to(ROOT)} (asset lock): {lock_error}")
        if _looks_like_model_policy(data):
            try:
                model_policy.parse_policy(data)
            except model_policy.ModelPolicyError as exc:
                errors.append(f"{path.relative_to(ROOT)} (model policy): {exc}")

    config_template = ROOT / "src/agentflow/resources/templates/project/agentflow.json"
    try:
        config_data = json.loads(config_template.read_text(encoding="utf-8"))
        for config_error in project_config.validate(config_data, ROOT):
            errors.append(f"{config_template.relative_to(ROOT)}: {config_error}")
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"{config_template.relative_to(ROOT)}: {exc}")

    for path in sorted((ROOT / ".codex/agents").glob("*.toml")):
        try:
            _fs.load_toml(path)
        except (ValueError, OSError) as exc:
            errors.append(f"{path.relative_to(ROOT)}: {exc}")

    for path in sorted((ROOT / "templates/beads/formulas").glob("*.toml")):
        try:
            formula = _fs.load_toml(path)
        except (ValueError, OSError) as exc:
            errors.append(f"{path.relative_to(ROOT)}: {exc}")
            continue
        if not formula.get("formula") or not formula.get("steps"):
            errors.append(f"{path.relative_to(ROOT)}: formula and steps are required")
        steps = formula.get("steps", [])
        step_ids = {
            str(step.get("id"))
            for step in steps
            if isinstance(step, dict) and step.get("id")
        }
        for step in steps:
            if "## Acceptance criteria" not in str(step.get("description") or ""):
                errors.append(
                    f"{path.relative_to(ROOT)}: step {step.get('id') or '?'} "
                    "requires embedded acceptance criteria"
                )
            labels = step.get("labels", [])
            stage_labels = [
                label for label in labels if str(label).startswith("af:stage:")
            ]
            role_labels = [
                label for label in labels if str(label).startswith("af:role:")
            ]
            if len(stage_labels) != 1:
                errors.append(
                    f"{path.relative_to(ROOT)}: step {step.get('id') or '?'} "
                    "requires exactly one af:stage label"
                )
            if len(role_labels) != 1:
                errors.append(
                    f"{path.relative_to(ROOT)}: step {step.get('id') or '?'} "
                    "requires exactly one af:role label"
                )
            for dependency in step.get("needs", []):
                if dependency not in step_ids:
                    errors.append(
                        f"{path.relative_to(ROOT)}: step {step.get('id') or '?'} "
                        f"depends on unknown step {dependency}"
                    )

    for skill in sorted((ROOT / ".agents/skills").iterdir()):
        if not skill.is_dir():
            continue
        entrypoint = skill / "SKILL.md"
        if not entrypoint.is_file():
            errors.append(f"{skill.relative_to(ROOT)}: missing SKILL.md")
            continue
        text = entrypoint.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\nname:" not in text or "\ndescription:" not in text:
            errors.append(f"{skill.relative_to(ROOT)}: invalid SKILL.md frontmatter")

    for text_file in _tracked_files(ROOT, ".md"):
        if "TODO" in text_file.read_text(encoding="utf-8"):
            errors.append(f"{text_file.relative_to(ROOT)}: unresolved TODO")

    if errors:
        print("Validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1
    print("Validated resource exports, JSON, TOML, project configuration, and shared skills.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
