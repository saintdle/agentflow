from __future__ import annotations

from pathlib import Path
from typing import Any

from agentflow import project_config


# The assessor is strictly read-only: it inspects the tree and reports, and must
# never create, modify, or delete a file. Owners accept or reject any proposal.

_CHECK_MARKERS = (
    "scripts/validate.py",
    "Makefile",
    "Justfile",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pyproject.toml",
)
_TEST_GLOBS = (
    "test_*.py",
    "*_test.py",
    "*_test.go",
    "*.test.js",
    "*.test.ts",
    "*.test.tsx",
    "*.spec.js",
    "*.spec.ts",
    "*.spec.tsx",
    "*_test.rs",
)


def first_present(root: Path, candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        if (root / candidate).exists():
            return candidate
    return None


def _configured_check(root: Path) -> str | None:
    try:
        loaded = project_config.load(root)
    except Exception:
        return None
    return project_config.check_command(loaded)


def has_deterministic_checks(root: Path) -> bool:
    if _configured_check(root):
        return True
    if first_present(root, _CHECK_MARKERS) is not None:
        return True
    workflows = root / ".github/workflows"
    return workflows.is_dir() and any(workflows.glob("*.y*ml"))


def has_tests(root: Path) -> bool:
    for dirname in ("tests", "test", "spec", "__tests__"):
        directory = root / dirname
        if directory.is_dir():
            for pattern in _TEST_GLOBS:
                if any(directory.rglob(pattern)):
                    return True
            if (root / "Cargo.toml").is_file() and any(directory.rglob("*.rs")):
                return True
    for pattern in _TEST_GLOBS:
        if any(root.glob(pattern)):
            return True
    src_dir = root / "src"
    if src_dir.is_dir():
        for pattern in ("*_test.go", "*.test.ts", "*.test.tsx", "*.test.js", "*.spec.ts", "*.spec.js"):
            if any(src_dir.rglob(pattern)):
                return True
    return False


def has_domain_skills(root: Path) -> bool:
    return (root / ".agents/skills").is_dir() or (root / ".claude/skills").is_dir()


_first_present = first_present
_has_tests = has_tests


def _finding(fid: str, severity: str, area: str, finding: str, recommendation: str) -> dict[str, str]:
    return {
        "id": fid,
        "severity": severity,
        "area": area,
        "finding": finding,
        "recommendation": recommendation,
    }


def assess(root: Path) -> dict[str, Any]:
    """Return a read-only agent-readiness report for ``root``. Performs zero writes."""

    root = root.resolve()
    findings: list[dict[str, str]] = []

    instructions = first_present(
        root, ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md")
    )
    if instructions is None:
        findings.append(
            _finding(
                "instructions",
                "high",
                "instructions",
                "No agent instruction entrypoint (AGENTS.md, CLAUDE.md, or "
                ".github/copilot-instructions.md) was found.",
                "Add an AGENTS.md describing the workflow, checks, and constraints.",
            )
        )

    checks_present = has_deterministic_checks(root)
    if not checks_present:
        findings.append(
            _finding(
                "checks",
                "high",
                "deterministic-checks",
                "No deterministic check runner or project manifest (configured 'check', "
                "Makefile, package.json, pyproject.toml, go.mod, Cargo.toml, or scripts/validate.py) was found.",
                "Configure a single 'check' command in .agentflow/config.json or add a standard project check runner.",
            )
        )

    tests_present = has_tests(root)
    if not tests_present:
        findings.append(
            _finding(
                "tests",
                "high",
                "deterministic-checks",
                "No test files were discovered.",
                "Add a runnable test suite so agents can prove changes.",
            )
        )

    skills_present = has_domain_skills(root)
    if not skills_present:
        findings.append(
            _finding(
                "skills",
                "medium",
                "domain-skills",
                "No domain skills directory (.agents/skills or .claude/skills) was found.",
                "Capture repeatable domain procedures as skills for reuse and routing.",
            )
        )

    if not (root / "docs/WORKFLOW.md").exists() and not (root / "docs").is_dir():
        findings.append(
            _finding(
                "wait-predicates",
                "low",
                "wait-predicates",
                "No docs/ directory documenting readiness or wait predicates was found.",
                "Document environment-specific success/failure predicates for long-running work.",
            )
        )

    if instructions is not None:
        text = (root / instructions).read_text(encoding="utf-8", errors="ignore")
        if "check" not in text.lower():
            findings.append(
                _finding(
                    "evidence",
                    "medium",
                    "evidence-gaps",
                    f"{instructions} does not mention checks or evidence expectations.",
                    "State the exact checks and evidence an agent must produce.",
                )
            )

    return {
        "root": str(root),
        "instructions_entrypoint": instructions,
        "has_deterministic_checks": checks_present,
        "has_tests": tests_present,
        "has_domain_skills": skills_present,
        "findings": findings,
        "ready": not findings,
    }


def render(report: dict[str, Any]) -> str:
    lines = [f"Agent-readiness assessment for {report['root']}", ""]
    entry = report.get("instructions_entrypoint") or "(none)"
    lines.append(f"Instruction entrypoint: {entry}")
    lines.append(f"Deterministic checks:   {'yes' if report['has_deterministic_checks'] else 'no'}")
    lines.append(f"Test suite:             {'yes' if report['has_tests'] else 'no'}")
    lines.append(f"Domain skills:          {'yes' if report['has_domain_skills'] else 'no'}")
    lines.append("")
    findings = report.get("findings", [])
    if not findings:
        lines.append("No readiness gaps detected. This report is advisory; owners decide.")
        return "\n".join(lines)
    lines.append(f"Recommendations ({len(findings)}):")
    for item in findings:
        lines.append(f"  [{item['severity']}] {item['area']}: {item['finding']}")
        lines.append(f"      -> {item['recommendation']}")
    lines.append("")
    lines.append("This report is advisory and writes nothing. Owners accept or reject each change.")
    return "\n".join(lines)
