"""Deterministic CI watch and supersession commands."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping
from agentflow import beads as beads_backend
from agentflow import reconciliation as reconciliation_backend

from agentflow.commands.common import (
    _agentflow_metadata,
    _issue_stage,
    _json_or_status,
    _now,
    _task_cwd,
)


def _ci_repository(value: str) -> str:
    value = value.strip().lower().removeprefix("https://").rstrip("/")
    value = value.removesuffix(".git").removeprefix("github.com/")
    if not re.fullmatch(r"(?:[a-z0-9.-]+/)?[a-z0-9_.-]+/[a-z0-9_.-]+", value):
        raise ValueError("CI repository must be [HOST/]OWNER/REPO")
    if any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("Invalid CI repository")
    return value

def _ci_pr_url(value: str) -> tuple[str, int]:
    match = re.fullmatch(r"https://([^/]+/[^/]+/[^/]+)/pull/([1-9][0-9]*)/?", value)
    if not match:
        raise ValueError("GitHub returned an invalid pull request URL")
    return _ci_repository(match[1]), int(match[2])

def _ci_github_value(arguments: list[str], *, cwd: Path | None = None) -> Any:
    gh = shutil.which("gh")
    if not gh:
        raise ValueError("GitHub CLI is unavailable")
    try:
        result = subprocess.run(
            [gh, *arguments],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "GH_PAGER": "cat"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"GitHub query failed: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise ValueError(f"GitHub query failed: {detail or result.returncode}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("GitHub query returned invalid JSON") from exc
    if isinstance(value, dict) and value.get("errors"):
        raise ValueError("GitHub query returned incomplete or unexpected JSON")
    return value

def _ci_github_json(arguments: list[str], *, cwd: Path | None = None) -> Any:
    value = _ci_github_value(arguments, cwd=cwd)
    if not isinstance(value, dict):
        raise ValueError("GitHub query returned incomplete or unexpected JSON")
    return value

def _ci_github_pages(arguments: list[str], *, cwd: Path | None = None) -> list[Any]:
    value = _ci_github_value(arguments, cwd=cwd)
    if not isinstance(value, list):
        raise ValueError("GitHub query returned incomplete or unexpected JSON")
    return value

def _github_pr_identity(*, pr: str, repo: str, cwd: Path) -> dict[str, Any]:
    requested_repo = _ci_repository(repo) if repo else ""
    if re.fullmatch(r"[1-9][0-9]*", pr):
        number = int(pr)
    else:
        url_repo, number = _ci_pr_url(pr)
        if requested_repo and requested_repo != url_repo:
            raise ValueError("Pull request and requested repository do not match")
        requested_repo = url_repo
    command = ["pr", "view", str(number), "--json", "number,url,headRefOid"]
    if requested_repo:
        command.extend(["--repo", requested_repo])
    value = _ci_github_json(command, cwd=cwd)
    actual_repo, actual_number = _ci_pr_url(str(value.get("url") or ""))
    head = value.get("headRefOid")
    if (
        type(value.get("number")) is not int or value["number"] != number
        or actual_number != number
        or (requested_repo and actual_repo != requested_repo)
        or not isinstance(head, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", head)
    ):
        raise ValueError("GitHub pull request identity mismatch")
    return {"repo": actual_repo, "pr": number, "head": head.lower()}

def _github_pr_checks(
    *, pr: str, repo: str, required: bool, head: str,
    evidence: list[dict[str, Any]] | None = None, cwd: Path | None = None,
) -> tuple[str, dict[str, int], list[str], str]:
    # Query the immutable commit, not a moving PR rollup. Required-check
    # selection is evaluated by GitHub for this PR on that same evidence.
    query = """query($owner:String!,$name:String!,$head:GitObjectID!,$pr:Int!){
      repository(owner:$owner,name:$name){nameWithOwner object(oid:$head){
        ... on Commit {oid statusCheckRollup {contexts(first:100){
          totalCount pageInfo{hasNextPage endCursor} nodes{
            __typename
            ... on CheckRun {id name status conclusion detailsUrl
              isRequired(pullRequestNumber:$pr)}
            ... on StatusContext {id context state targetUrl
              isRequired(pullRequestNumber:$pr)}
          }
        }}}
      }}
    }"""
    try:
        parts = _ci_repository(repo).split("/")
        owner, name = parts[-2:]
        command = [
            "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}",
            "-f", f"name={name}", "-f", f"head={head}", "-F", f"pr={pr}",
        ]
        if len(parts) == 3:
            command.extend(["--hostname", parts[0]])
        value = _ci_github_json(command, cwd=cwd)
        repository = value["data"]["repository"]
        commit = repository["object"]
        if (
            str(repository["nameWithOwner"]).lower() != f"{owner}/{name}"
            or commit["oid"] != head
        ):
            raise ValueError("GitHub check evidence head/repository mismatch")
        rollup = commit["statusCheckRollup"]
        nodes = []
        if rollup is not None:
            contexts = rollup["contexts"]
            nodes = contexts["nodes"]
            if (
                not isinstance(nodes, list)
                or type(contexts["totalCount"]) is not int
                or contexts["totalCount"] != len(nodes)
                or contexts["pageInfo"]["hasNextPage"] is not False
            ):
                raise ValueError("GitHub check evidence is truncated or malformed")
        checks = []
        seen = set()
        for node in nodes:
            if (
                not isinstance(node, dict)
                or not isinstance(node.get("id"), str) or not node["id"]
                or node["id"] in seen or type(node.get("isRequired")) is not bool
            ):
                raise ValueError("GitHub returned malformed check identity")
            seen.add(node["id"])
            kind = node.get("__typename")
            if kind == "CheckRun":
                name = node.get("name")
                link = node.get("detailsUrl")
                run_status = node.get("status")
                conclusion = node.get("conclusion")
                if run_status == "COMPLETED":
                    state = conclusion
                    bucket = {
                        "SUCCESS": "pass", "NEUTRAL": "skipping", "SKIPPED": "skipping",
                        "FAILURE": "fail", "TIMED_OUT": "fail", "ACTION_REQUIRED": "fail",
                        "STARTUP_FAILURE": "fail", "STALE": "fail", "CANCELLED": "cancel",
                    }.get(state)
                elif run_status in {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"} and conclusion is None:
                    state, bucket = run_status, "pending"
                else:
                    state, bucket = run_status, None
            elif kind == "StatusContext":
                name, link, state = node.get("context"), node.get("targetUrl"), node.get("state")
                bucket = {
                    "SUCCESS": "pass", "ERROR": "fail", "FAILURE": "fail",
                    "EXPECTED": "pending", "PENDING": "pending",
                }.get(state)
            else:
                raise ValueError("GitHub returned an unknown check type")
            if (
                not bucket or not isinstance(name, str) or not name.strip()
                or (link is not None and not isinstance(link, str))
            ):
                raise ValueError("GitHub returned an unknown or malformed check state")
            if not required or node["isRequired"]:
                checks.append({
                    "id": node["id"], "type": kind, "name": name, "state": state,
                    "bucket": bucket, "link": link or "", "required": node["isRequired"],
                })
        checks.sort(key=lambda check: check["id"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return "unavailable", {}, [], f"GitHub check evidence unavailable: {exc}"
    if evidence is not None:
        evidence.extend(checks)
    buckets = [check["bucket"] for check in checks]
    counts = {bucket: buckets.count(bucket) for bucket in sorted(set(buckets))}
    failed_names = [check["name"] for check in checks if check["bucket"] in {"fail", "cancel"}]
    if any(bucket in {"fail", "cancel"} for bucket in buckets):
        return "failed", counts, failed_names, ""
    if not checks or "pending" in buckets:
        return "pending", counts, [], "No checks reported yet" if not checks else ""
    return "passed", counts, [], ""

def _ci_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

def _ci_store(task_cwd: Path, issue: dict[str, Any], record: dict[str, Any]) -> None:
    beads_backend.update_agentflow_metadata(
        task_cwd, str(issue["id"]), {"ci": record}, snapshot=issue,
    )
    metadata = issue.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    metadata["agentflow"] = {**_agentflow_metadata(issue), "ci": json.loads(json.dumps(record))}
    issue["metadata"] = metadata

def _ci_finish(record: dict[str, Any], code: int, error: str = "") -> int:
    print(
        f"CI {record['status'].upper()} — disposition={record['disposition']} "
        f"obligation={record['obligation']}"
    )
    print("CI_STATE " + json.dumps(record, sort_keys=True))
    if error:
        print(error, file=sys.stderr)
    if code == 0:
        print("Next request: Continue the workflow stages unblocked by this CI gate.")
    elif code == 1:
        print("Next request: Complete the existing CI triage, then observe checks again.")
    else:
        print("Next request: Resolve the reported CI obligation before continuing.")
    return code

def _ci_unavailable(
    disposition: str, error: str, observation: dict[str, Any] | None = None,
) -> int:
    record: dict[str, Any] = {
        "status": "unavailable", "observed_result": "unavailable",
        "disposition": disposition, "obligation": "blocked", "error": error,
    }
    if observation:
        record["last_valid_observation"] = {
            key: value for key, value in observation.items()
            if key not in {"last_valid_observation", "triage_receipts"}
        }
    return _ci_finish(record, 2, error)

def _github_commit_workflow_runs(
    *, repo: str, head: str, cwd: Path,
) -> tuple[list[dict[str, Any]], int]:
    parts = repo.split("/")
    owner, name = parts[-2:]
    command = [
        "api", "--paginate", "--slurp", "--method", "GET",
        f"repos/{owner}/{name}/actions/runs",
        "-f", f"head_sha={head}", "-F", "per_page=100",
    ]
    if len(parts) == 3:
        command.extend(["--hostname", parts[0]])
    pages = _ci_github_pages(command, cwd=cwd)
    if not pages:
        raise ValueError("GitHub query returned no pagination pages")

    total_count: int | None = None
    runs: list[dict[str, Any]] = []
    seen_run_ids: set[int] = set()
    for page in pages:
        if not isinstance(page, dict):
            raise ValueError("GitHub query returned a malformed pagination page")
        page_total = page.get("total_count")
        page_runs = page.get("workflow_runs")
        if (
            type(page_total) is not int or page_total < 0
            or not isinstance(page_runs, list)
            or (total_count is not None and total_count != page_total)
        ):
            raise ValueError("GitHub query returned incomplete or inconsistent pages")
        total_count = page_total
        for run in page_runs:
            if not isinstance(run, dict):
                raise ValueError("GitHub query returned a malformed workflow run")
            run_id = run.get("id")
            workflow_id = run.get("workflow_id")
            head_sha = run.get("head_sha")
            status = run.get("status")
            conclusion = run.get("conclusion")
            if (
                type(run_id) is not int or run_id < 1
                or type(workflow_id) is not int or workflow_id < 1
                or not isinstance(head_sha, str)
                or not re.fullmatch(r"[0-9a-fA-F]{40}", head_sha)
                or not isinstance(status, str)
                or status not in {
                    "queued", "in_progress", "waiting", "requested", "pending",
                    "completed",
                }
                or (
                    status == "completed"
                    and (not isinstance(conclusion, str) or not conclusion)
                )
                or (status != "completed" and conclusion is not None)
            ):
                raise ValueError("GitHub query returned a malformed workflow run")
            if run_id in seen_run_ids:
                raise ValueError("GitHub pagination returned a duplicate run ID")
            seen_run_ids.add(run_id)
            runs.append({
                "run_id": run_id,
                "workflow_id": workflow_id,
                "name": run.get("name") if isinstance(run.get("name"), str) else "",
                "head_sha": head_sha.lower(),
                "status": status,
                "conclusion": conclusion,
                "url": run.get("html_url") if isinstance(run.get("html_url"), str) else "",
            })
    if total_count is None or len(runs) != total_count:
        raise ValueError("GitHub query returned truncated workflow-run evidence")
    return sorted(runs, key=lambda run: run["run_id"]), total_count

def _ci_commit_observation(
    *, repo: str, head: str, expected_workflow_ids: list[int],
    runs: list[dict[str, Any]], total_count: int,
) -> dict[str, Any]:
    workflows: list[dict[str, Any]] = []
    for workflow_id in expected_workflow_ids:
        matching = [run for run in runs if run["workflow_id"] == workflow_id]
        if not matching:
            status = "missing"
        elif len(matching) > 1:
            status = "duplicate"
        else:
            run_status = matching[0]["status"]
            conclusion = matching[0]["conclusion"]
            if any(run["head_sha"] != head for run in matching):
                status = "drift"
            elif run_status in {
                "queued", "in_progress", "waiting", "requested", "pending",
            }:
                status = "pending"
            elif run_status == "completed" and isinstance(conclusion, str):
                status = "passed" if conclusion == "success" else "failed"
            else:
                status = "unavailable"
        workflows.append({
            "workflow_id": workflow_id,
            "status": status,
            "runs": matching,
        })

    statuses = {workflow["status"] for workflow in workflows}
    if any(run["head_sha"] != head for run in runs):
        statuses.add("drift")
    overall = next(
        (status for status in (
            "drift", "unavailable", "duplicate", "failed", "missing", "pending",
        ) if status in statuses),
        "passed",
    )
    return {
        "status": overall,
        "observed_result": overall,
        "disposition": "observed",
        "obligation": "record_result",
        "rerun_authorized": False,
        "repo": repo,
        "head": head,
        "expected_workflow_ids": expected_workflow_ids,
        "total_count": total_count,
        "observed_run_count": len(runs),
        "runs": runs,
        "workflows": workflows,
        "observed_at": _now(),
    }

def _ci_commit_finish(record: dict[str, Any], code: int, error: str = "") -> int:
    result = record.get("disposition")
    label = "DEADLINE" if result == "deadline" else record["status"].upper()
    print(f"CI COMMIT {label} result={record['status'].upper()} {record['repo']}@{record['head']}")
    print("CI_COMMIT_STATE " + json.dumps(record, sort_keys=True))
    if error:
        print(error, file=sys.stderr)
    return code

def ci_watch_commit(args: argparse.Namespace) -> int:
    if args.interval_seconds < 5 or args.interval_seconds > 300:
        print("--interval-seconds must be between 5 and 300.", file=sys.stderr)
        return 2
    if args.timeout_seconds < 0:
        print("--timeout-seconds cannot be negative.", file=sys.stderr)
        return 2
    try:
        repo = _ci_repository(args.repo)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    head = args.sha.lower()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        print("--sha must be a full 40-character commit SHA.", file=sys.stderr)
        return 2
    workflow_ids = args.workflow_ids
    if (
        not workflow_ids
        or any(type(workflow_id) is not int or workflow_id < 1 for workflow_id in workflow_ids)
        or len(set(workflow_ids)) != len(workflow_ids)
    ):
        print("--workflow-id values must be unique positive integers.", file=sys.stderr)
        return 2
    workflow_ids = sorted(workflow_ids)
    parts = repo.split("/")
    if len(parts) not in (2, 3):
        print("--repo must be [HOST/]OWNER/REPO.", file=sys.stderr)
        return 2

    cwd = _task_cwd(args)
    deadline = time.monotonic() + args.timeout_seconds
    while True:
        try:
            runs, total_count = _github_commit_workflow_runs(
                repo=repo, head=head, cwd=cwd,
            )
            record = _ci_commit_observation(
                repo=repo, head=head, expected_workflow_ids=workflow_ids,
                runs=runs, total_count=total_count,
            )
        except ValueError as exc:
            record = {
                "status": "unavailable",
                "observed_result": "unavailable",
                "disposition": "observed",
                "obligation": "record_result",
                "rerun_authorized": False,
                "repo": repo,
                "head": head,
                "expected_workflow_ids": workflow_ids,
                "error": str(exc),
                "observed_at": _now(),
            }
            return _ci_commit_finish(record, 2, str(exc))

        if record["status"] in {
            "passed", "failed", "drift", "duplicate", "unavailable",
        }:
            return _ci_commit_finish(
                record, 0 if record["status"] == "passed" else
                1 if record["status"] == "failed" else 2,
            )
        if args.once:
            return _ci_commit_finish(record, 2)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            record["last_status"] = record["status"]
            record["disposition"] = "deadline"
            return _ci_commit_finish(record, 2)
        time.sleep(min(args.interval_seconds, remaining))

def _ci_receipt_matches(issue: dict[str, Any], record: dict[str, Any]) -> bool:
    stored = _agentflow_metadata(issue).get("ci")
    return (
        issue.get("id") == record["identity"]["gate"]
        and issue.get("parent") == record["identity"]["parent"]
        and isinstance(stored, dict)
        and _ci_digest(stored.get("identity")) == _ci_digest(record["identity"])
        and _ci_digest(stored.get("checks")) == _ci_digest(record["checks"])
        and stored.get("status") == stored.get("observed_result") == "passed"
    )

def _ci_failure_identity(record: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: value for key, value in record["identity"].items() if key != "required_only"},
        "check_set_sha256": _ci_digest([
            {key: value for key, value in check.items() if key != "required"}
            for check in record["checks"] if check["bucket"] in {"fail", "cancel"}
        ]),
    }

def _ci_failure_bead(
    *,
    task_cwd: Path,
    ci_issue: dict[str, Any],
    pr: str,
    repo: str,
    writer_id: str,
    assignee_override: str,
    failed_names: list[str],
    ci_record: dict[str, Any],
) -> dict[str, Any]:
    parent = str(ci_record["identity"]["parent"])
    failure_identity = _ci_failure_identity(ci_record)
    key = _ci_digest(failure_identity)
    receipts = ci_record.setdefault("triage_receipts", {})
    triage_id = receipts.get(key)

    def verify(issue: dict[str, Any]) -> dict[str, Any]:
        metadata = _agentflow_metadata(issue)
        if (
            issue.get("id") != triage_id or issue.get("parent") != parent
            or metadata.get("ci_bead") != ci_issue["id"]
            or _ci_digest(metadata.get("failure_identity")) != _ci_digest(failure_identity)
            or issue.get("status") not in ("open", "in_progress", "blocked", "closed")
        ):
            raise beads_backend.BeadsError("CI triage identity mismatch")
        return issue

    if triage_id:
        ci_record["triage_bead"] = triage_id
        return verify(beads_backend.get_issue(task_cwd, triage_id, timeout=10))
    if writer_id:
        writer = beads_backend.get_issue(task_cwd, writer_id)
        if writer.get("id") != writer_id or writer.get("parent") != parent:
            raise beads_backend.BeadsError("Original CI writer identity mismatch")
    # Persist the intent before creation. Even if either acknowledgement is lost,
    # the next observation can only read this exact ID, never allocate another.
    prefix = ci_issue["id"].split(".", 1)[0].rsplit("-", 1)[0]
    triage_id = f"{prefix}-ci{key[:24]}"
    receipts[key] = triage_id
    ci_record["triage_bead"] = triage_id
    _ci_store(task_cwd, ci_issue, ci_record)
    failure_summary = ", ".join(failed_names[:8]) or "unknown failing check"
    title = f"Triage failing CI for PR #{pr}"
    try:
        beads_backend.create_issue(
            task_cwd, issue_id=triage_id, title=title,
            description=(
                f"Diagnose the failing checks for PR #{pr} in {repo} at "
                f"{ci_record['identity']['head']}. Failing checks: {failure_summary}. "
                "Do not edit product code or wait in a model session for reruns. Return "
                "the exact failure and evidence. Route any required code correction "
                "back to the original writer with `agentflow review route-fix`."
            ),
            acceptance=(
                "The failure is reproduced or authoritatively explained and classified as "
                "transient, infrastructure, configuration, or code. A required code correction "
                "is routed to the original writer as a separate fix bead. Pushes and hosted "
                "reruns still require existing authorization."
            ),
            parent=parent,
            labels=["agentflow", "af:stage:ci-triage", "af:cap:ci", "af:role:ci"],
            assignee=assignee_override,
            dependencies=[f"blocks:{ci_issue['id']}"],
            metadata={"agentflow": {
                "stage": "ci-triage", "capability": "ci", "ci_bead": ci_issue["id"],
                "original_writer": writer_id, "pr": pr, "repo": repo,
                "ci_identity": ci_record["identity"], "failure_identity": failure_identity,
            }},
        )
    except beads_backend.BeadsError:
        pass
    # Creation echoes may omit ancestry; only the persisted record is authoritative.
    return verify(beads_backend.get_issue(task_cwd, triage_id, timeout=10))

def ci_watch(args: argparse.Namespace) -> int:
    task_cwd = _task_cwd(args)
    if args.interval_seconds < 5 or args.interval_seconds > 300:
        print("--interval-seconds must be between 5 and 300.", file=sys.stderr)
        return 2
    if args.timeout_seconds < 0:
        print("--timeout-seconds cannot be negative.", file=sys.stderr)
        return 2
    try:
        ci_issue = beads_backend.get_issue(task_cwd, args.bead, timeout=10)
    except beads_backend.BeadsError as exc:
        return _ci_unavailable("closure_unresolved", f"Cannot watch CI: {exc}")
    if ci_issue.get("id") != args.bead:
        return _ci_unavailable("closure_unresolved", "CI gate identity mismatch")
    closed = ci_issue.get("status") == "closed"
    disposition = "closed" if closed else "open"
    previous = _agentflow_metadata(ci_issue).get("ci")
    previous = previous if isinstance(previous, dict) else {}
    stage = _issue_stage(ci_issue)
    if (
        stage not in {"ci", "unlabelled"}
        or not isinstance(ci_issue.get("parent"), str) or not ci_issue["parent"]
        or ci_issue.get("status") not in ("open", "in_progress", "blocked", "closed")
    ):
        return _ci_unavailable(disposition, "CI gate parent, stage or state is unavailable", previous)
    previous_identity = previous.get("identity")
    if closed and not isinstance(previous_identity, dict):
        return _ci_unavailable("closed", "Closed CI gate has no bound receipt", previous)
    try:
        pinned = _github_pr_identity(pr=args.pr, repo=args.repo, cwd=task_cwd)
    except ValueError as exc:
        return _ci_unavailable(disposition, str(exc), previous)
    if previous_identity is not None and (
        not isinstance(previous_identity, dict)
        or previous_identity.get("gate") != args.bead
        or previous_identity.get("parent") != ci_issue["parent"]
        or previous_identity.get("repo") != pinned["repo"]
        or type(previous_identity.get("pr")) is not int
        or previous_identity.get("pr") != pinned["pr"]
        or type(previous_identity.get("required_only")) is not bool
        or not isinstance(previous_identity.get("head"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", previous_identity["head"])
        or not isinstance(previous_identity.get("check_set_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", previous_identity["check_set_sha256"])
    ):
        return _ci_unavailable(disposition, "Persisted CI gate identity mismatch", previous)
    receipts = previous.get("triage_receipts", {})
    if (
        not isinstance(receipts, dict)
        or any(not isinstance(key, str) or not isinstance(value, str) or not value
               for key, value in receipts.items())
        or (previous.get("triage_bead") and not receipts)
    ):
        return _ci_unavailable(disposition, "CI triage receipt is unbound or malformed", previous)

    deadline = time.monotonic() + args.timeout_seconds
    previous_signature = ""
    while True:
        checks: list[dict[str, Any]] = []
        status, counts, failed_names, error = _github_pr_checks(
            pr=str(pinned["pr"]), repo=pinned["repo"], required=args.required,
            head=pinned["head"], evidence=checks, cwd=task_cwd,
        )
        if status not in {"passed", "failed", "pending"} or (status == "passed" and not checks):
            return _ci_unavailable(disposition, error or "CI check evidence unavailable", previous)
        try:
            if _github_pr_identity(pr=str(pinned["pr"]), repo=pinned["repo"], cwd=task_cwd) != pinned:
                raise ValueError("Pull request head drifted during CI observation")
        except ValueError as exc:
            return _ci_unavailable(disposition, str(exc), previous)
        ci_record = {
            "status": status, "observed_result": status,
            "disposition": disposition, "obligation": "required",
            "identity": {
                "gate": args.bead, "parent": ci_issue["parent"], **pinned,
                "required_only": args.required, "check_set_sha256": _ci_digest(checks),
            },
            "checks": checks, "pr": str(pinned["pr"]), "repo": pinned["repo"],
            "required_only": args.required,
            "check_counts": counts,
            "failed_checks": failed_names,
            "observed_at": _now(),
            "triage_receipts": dict(receipts),
        }
        if status == "failed":
            triage_id = receipts.get(_ci_digest(_ci_failure_identity(ci_record)))
            if triage_id:
                ci_record["triage_bead"] = triage_id
        if closed:
            if status == "passed" and _ci_receipt_matches(ci_issue, ci_record):
                ci_record["obligation"] = "accepted"
                return _ci_finish(ci_record, 0)
            return _ci_unavailable("closed", "Closed CI receipt does not match this observation", previous)

        signature = _ci_digest({"identity": ci_record["identity"], "status": status})
        if signature != previous_signature:
            try:
                _ci_store(task_cwd, ci_issue, ci_record)
            except beads_backend.BeadsError as exc:
                ci_record["obligation"] = "blocked"
                return _ci_finish(ci_record, 2, f"Cannot record CI state: {exc}")
            previous_signature = signature
            previous = ci_record

        count_text = ", ".join(f"{key}={value}" for key, value in counts.items())
        if status == "passed":
            try:
                beads_backend.add_comment(
                    task_cwd, args.bead,
                    f"Agentflow CI passed for {pinned['repo']} PR #{pinned['pr']} "
                    f"at {pinned['head']}: {count_text}.",
                )
            except beads_backend.BeadsError as exc:
                ci_record["obligation"] = "blocked"
                return _ci_finish(ci_record, 2, f"Cannot record CI evidence: {exc}")
            try:
                beads_backend.close_issue(
                    task_cwd, args.bead,
                    f"GitHub checks passed for {pinned['repo']} PR #{pinned['pr']} "
                    f"at {pinned['head']}; check set {ci_record['identity']['check_set_sha256']}",
                )
            except beads_backend.BeadsError as exc:
                try:
                    readback = beads_backend.get_issue(task_cwd, args.bead, timeout=10)
                except beads_backend.BeadsError as read_error:
                    ci_record.update(disposition="closure_unresolved", obligation="blocked")
                    return _ci_finish(ci_record, 2, f"CI closure read-back unavailable: {read_error}")
                if not _ci_receipt_matches(readback, ci_record):
                    return _ci_unavailable("closure_unresolved", "CI closure read-back identity mismatch", ci_record)
                if readback.get("status") in ("open", "in_progress", "blocked"):
                    return _ci_finish(ci_record, 2, f"CI gate remains open: {exc}")
                if readback.get("status") != "closed":
                    return _ci_unavailable("closure_unresolved", "CI closure state unavailable", ci_record)
                ci_issue = readback
            ci_record.update(disposition="closed", obligation="accepted")
            try:
                _ci_store(task_cwd, ci_issue, ci_record)
            except beads_backend.BeadsError as exc:
                # The exact passed receipt and native closed state already prove
                # completion. Do not retry closure if its projection cannot refresh.
                print(f"CI closed; disposition metadata refresh unavailable: {exc}", file=sys.stderr)
            return _ci_finish(ci_record, 0)

        if status == "failed":
            try:
                triage = _ci_failure_bead(
                    task_cwd=task_cwd,
                    ci_issue=ci_issue,
                    pr=str(pinned["pr"]),
                    repo=pinned["repo"],
                    writer_id=args.writer,
                    assignee_override=args.assignee,
                    failed_names=failed_names,
                    ci_record=ci_record,
                )
                triage_id = str(triage["id"])
                ci_record["triage_bead"] = triage_id
                if ci_issue.get("status") != "open" or ci_issue.get("assignee"):
                    beads_backend.update_issue(task_cwd, args.bead, status="open", assignee="")
            except beads_backend.BeadsError as exc:
                ci_record["obligation"] = "blocked"
                return _ci_finish(ci_record, 2, f"Cannot route CI failure: {exc}")
            print(f"ROUTED {triage.get('title') or triage_id} ({triage_id})")
            return _ci_finish(ci_record, 1)

        if args.once or time.monotonic() >= deadline:
            return _ci_finish(ci_record, 2, error)
        time.sleep(min(args.interval_seconds, max(0.0, deadline - time.monotonic())))

def ci_supersede(args: argparse.Namespace) -> int:
    """Record that a passing CI result on a newer head supersedes a failed one.

    The original CI record, its triage failure identity and the commit head are
    never rewritten; the decision is stored beside them and both beads close.
    """
    task_cwd = _task_cwd(args)
    as_json = bool(getattr(args, "json", False))

    def _supersession_key(value: Any) -> dict[str, Any] | None:
        # Replays compare the decision, not who repeated it or when.
        if not isinstance(value, dict):
            return None
        return {key: item for key, item in value.items() if key not in {"recorded_at", "actor"}}

    def finish(payload: dict[str, Any], code: int) -> int:
        _json_or_status(
            {"bead": args.bead, "successor": args.successor, **payload},
            as_json=as_json, title="CI SUPERSEDE",
        )
        return code

    def reject(error: str) -> int:
        return finish({"ok": False, "disposition": "rejected", "unresolved": [], "error": error}, 2)

    reason = str(args.reason or "").strip()
    decision_ref = str(args.decision_ref or "").strip()
    if not reason or not decision_ref:
        return reject("--reason and --decision-ref must be non-empty")
    enumeration = beads_backend.audit_root_descendants(task_cwd, args.workflow_root)
    if not enumeration.get("available"):
        return reject(f"Workflow root enumeration is unavailable: {enumeration.get('error')}")
    listed = {str(item.get("id")): item for item in enumeration.get("descendants") or []}
    descendants = set(listed)
    if args.bead not in descendants:
        return reject(f"{args.bead} is not a descendant of {args.workflow_root}")
    if args.successor not in descendants:
        return reject(f"successor {args.successor} is not a descendant of {args.workflow_root}")
    try:
        old = beads_backend.get_issue(task_cwd, args.bead, timeout=10)
        new = beads_backend.get_issue(task_cwd, args.successor, timeout=10)
    except beads_backend.BeadsError as exc:
        return reject(f"Cannot read CI gates: {exc}")
    if any(
        issue.get("id") != issue_id or issue.get("parent") != listed[issue_id].get("parent")
        for issue_id, issue in ((args.bead, old), (args.successor, new))
    ):
        return reject("CI gate identity or parent changed since the root was listed")
    problem = reconciliation_backend.ci_successor_error(old, new)
    if problem:
        return reject(problem)
    old_ci = _agentflow_metadata(old)["ci"]
    new_identity = _agentflow_metadata(new)["ci"]["identity"]
    receipts = old_ci.get("triage_receipts")
    triage_ids = sorted({
        str(value) for value in (receipts.values() if isinstance(receipts, dict) else ())
        if isinstance(value, str) and value
    })
    triage: list[dict[str, Any]] = []
    for triage_id in triage_ids:
        if triage_id not in descendants:
            return reject(f"CI triage {triage_id} is not a descendant of {args.workflow_root}")
        try:
            item = beads_backend.get_issue(task_cwd, triage_id, timeout=10)
        except beads_backend.BeadsError as exc:
            return reject(f"Cannot read CI triage {triage_id}: {exc}")
        metadata = _agentflow_metadata(item)
        if (
            item.get("id") != triage_id or metadata.get("stage") != "ci-triage"
            or metadata.get("ci_bead") != args.bead
            or item.get("parent") != listed[triage_id].get("parent")
        ):
            return reject(f"CI triage {triage_id} does not belong to {args.bead}")
        triage.append(item)
    record = {
        "schema": reconciliation_backend.SUPERSESSION_SCHEMA,
        "successor": args.successor,
        "successor_head": new_identity["head"],
        "successor_identity_sha256": reconciliation_backend.digest(new_identity),
        "reason": reason,
        "decision_ref": decision_ref,
        "actor": str(getattr(args, "actor", "") or os.environ.get("BD_ACTOR") or "agentflow"),
        "recorded_at": _now(),
        "original_ci_sha256": reconciliation_backend.digest(old_ci),
    }
    key = _supersession_key(record)
    existing = _agentflow_metadata(old).get("supersession")
    if existing is not None:
        if _supersession_key(existing) != key:
            return reject(f"{args.bead} already records a different supersession decision")
        record = dict(existing)
    for item in triage:
        current = _agentflow_metadata(item).get("supersession")
        if current is not None and _supersession_key(current) != key:
            return reject(f"CI triage {item['id']} records a different supersession decision")

    unresolved = [str(item["id"]) for item in triage if item.get("status") != "closed"]
    if old.get("status") != "closed":
        unresolved.append(args.bead)
    snapshots = {args.bead: old, **{str(item["id"]): item for item in triage}}
    wrote = False

    def unresolved_result(error: str) -> int:
        return finish({
            "ok": False, "disposition": "closure_unresolved",
            "observed_result": old_ci.get("observed_result"), "obligation": "blocked",
            "unresolved": unresolved, "supersession": record, "error": error,
        }, 2)

    def stop(error: str) -> int:
        return unresolved_result(error) if wrote else reject(error)

    def revalidate(issue_id: str) -> tuple[dict[str, Any] | None, str]:
        # Beads has no compare-and-swap: re-read immediately before each write.
        try:
            fresh = beads_backend.get_issue(task_cwd, issue_id, timeout=10)
        except beads_backend.BeadsError as exc:
            return None, f"Cannot re-read {issue_id} before writing: {exc}"
        snapshot = snapshots[issue_id]
        before, after = _agentflow_metadata(snapshot), _agentflow_metadata(fresh)
        fields = ("ci",) if issue_id == args.bead else ("stage", "ci_bead", "failure_identity")
        current = after.get("supersession")
        if (
            fresh.get("id") != issue_id
            or fresh.get("parent") != listed[issue_id].get("parent")
            or fresh.get("status") != snapshot.get("status")
            or any(
                reconciliation_backend.digest(after.get(field))
                != reconciliation_backend.digest(before.get(field))
                for field in fields
            )
            or (current is not None and _supersession_key(current) != key)
        ):
            return None, f"{issue_id} changed after validation; nothing was overwritten"
        return fresh, ""

    def successor_drift() -> str:
        try:
            successor = beads_backend.get_issue(task_cwd, args.successor, timeout=10)
        except beads_backend.BeadsError as exc:
            return f"Cannot re-read successor {args.successor}: {exc}"
        problem = reconciliation_backend.ci_successor_error(old, successor)
        if problem:
            return f"successor changed after validation: {problem}"
        identity = _agentflow_metadata(successor)["ci"]["identity"]
        if (
            successor.get("parent") != listed[args.successor].get("parent")
            or reconciliation_backend.digest(identity) != record["successor_identity_sha256"]
        ):
            return f"successor {args.successor} changed after validation"
        return ""

    def confirmed(issue_id: str) -> bool:
        try:
            current = beads_backend.get_issue(task_cwd, issue_id, timeout=10)
        except beads_backend.BeadsError:
            return False
        return (
            current.get("id") == issue_id and current.get("status") == "closed"
            and _supersession_key(_agentflow_metadata(current).get("supersession")) == key
            and (
                issue_id != args.bead
                or reconciliation_backend.digest(_agentflow_metadata(current).get("ci"))
                == record["original_ci_sha256"]
            )
        )

    to_record = ([args.bead] if existing is None else []) + [
        str(item["id"]) for item in triage
        if item.get("status") != "closed" and _agentflow_metadata(item).get("supersession") is None
    ]
    to_close = [str(item["id"]) for item in triage if item.get("status") != "closed"]
    if old.get("status") != "closed":
        to_close.append(args.bead)
    if to_record or to_close:
        # Drift seen before the first write is rejected with nothing changed.
        problem = successor_drift()
        for issue_id in dict.fromkeys([*to_record, *to_close]):
            if problem:
                break
            problem = revalidate(issue_id)[1]
        if problem:
            return reject(problem)
    actor = str(getattr(args, "actor", "") or "")
    close_reason = f"Superseded by passing CI on a newer commit ({args.successor}): {reason}"
    for issue_id in to_record:
        fresh, problem = revalidate(issue_id)
        if fresh is None:
            return stop(problem)
        wrote = True
        try:
            beads_backend.update_agentflow_metadata(
                task_cwd, issue_id, {"supersession": record}, snapshot=fresh,
            )
        except beads_backend.BeadsError as exc:
            return unresolved_result(f"Cannot record supersession on {issue_id}: {exc}")
    for issue_id in to_close:
        fresh, problem = revalidate(issue_id)
        if fresh is None:
            return stop(problem)
        wrote = True
        try:
            beads_backend.close_issue(task_cwd, issue_id, close_reason, actor=actor)
        except beads_backend.BeadsError:
            pass
        if not confirmed(issue_id):
            kind = "CI gate" if issue_id == args.bead else "CI triage"
            return unresolved_result(f"Closure of {kind} {issue_id} is not confirmed")
        unresolved.remove(issue_id)
    return finish({
        "ok": True, "disposition": "superseded",
        "observed_result": old_ci.get("observed_result"), "obligation": "accepted",
        "unresolved": [], "supersession": record, "error": "",
    }, 0)
