"""Optional deterministic workflow guidance.

Guidance describes evidence to collect.  It never runs a check and never marks
one as passed, keeping execution and acceptance authority separate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agentflow import project_config


def _package_json_has_test_script(root: Path) -> bool:
    package_json = root / "package.json"
    if not package_json.is_file():
        return False
    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return isinstance(scripts, dict) and bool(str(scripts.get("test") or "").strip())


def _pyproject_uses_pytest(root: Path) -> bool:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    return "[tool.pytest" in text or "pytest" in text


def verification_plan(root: Path) -> dict[str, Any]:
    root = Path(root).resolve()
    checks: list[dict[str, str]] = []
    try:
        configured = project_config.check_command(project_config.load(root))
    except Exception:
        configured = None
    if configured:
        checks.append({"stage": "configured", "command": configured})
    if (root / "pyproject.toml").is_file() and (root / "tests").is_dir():
        cmd = (
            "pytest"
            if _pyproject_uses_pytest(root)
            else "python3 -m unittest discover -s tests -p 'test_*.py'"
        )
        checks.append({"stage": "tests", "command": cmd})
    if _package_json_has_test_script(root):
        checks.append({"stage": "tests", "command": "npm test"})
    if (root / "go.mod").is_file():
        checks.append({"stage": "tests", "command": "go test ./..."})
    if (root / "Cargo.toml").is_file():
        checks.append({"stage": "tests", "command": "cargo test"})
    if (root / "scripts/validate.py").is_file():
        checks.append({"stage": "validation", "command": "python3 scripts/validate.py"})
    if (root / "Makefile").is_file():
        checks.append({"stage": "project", "command": "make test"})
    if (root / ".git").exists() or (root / ".git").is_file():
        checks.extend(
            [
                {"stage": "diff", "command": "git diff --check"},
                {"stage": "scope", "command": "git status --short"},
            ]
        )
    return {
        "schema": "agentflow.verification-guidance@1",
        "root": str(root),
        "checks": checks,
        "status": "planned",
        "instructions": [
            "Run only checks applicable to the changed boundary.",
            "Record command, exit status, and concise evidence in the owning Bead.",
            "Never convert a planned or skipped check into passed evidence.",
            "Use a deterministic watcher for external CI instead of an LLM wait loop.",
        ],
    }


__all__ = ["verification_plan"]
