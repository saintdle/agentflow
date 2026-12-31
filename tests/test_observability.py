from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import tempfile
import time
import unittest
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentflow import attention, audit, search, usage
from agentflow.privacy import PrivacyError


class AttentionTests(unittest.TestCase):
    NOW = dt.datetime(2026, 7, 24, tzinfo=dt.timezone.utc)

    def test_states_require_explicit_bindings_and_notification_gate(self) -> None:
        beads = [
            {"id": "claimed", "assignee": "writer"},
            {"id": "live"},
            {"id": "stale"},
            {"id": "blocked", "status": "blocked"},
            {"id": "ci", "status": "failed_ci"},
            {"id": "approval", "status": "approval_required"},
            {"id": "ambiguous"},
        ]
        bindings = [
            {"bead_id": "live", "session_id": "s-live", "heartbeat_at": "2026-07-24T00:00:00+00:00", "provider": "codex"},
            {"bead_id": "stale", "session_id": "s-stale", "heartbeat_at": "2026-07-23T00:00:00+00:00"},
            {"bead_id": "ambiguous", "session_id": "one", "heartbeat_at": "2026-07-24T00:00:00+00:00"},
            {"bead_id": "ambiguous", "session_id": "two", "heartbeat_at": "2026-07-24T00:00:00+00:00"},
        ]
        registry = attention.AttentionRegistry(stale_after_seconds=300, notifications_enabled=True, herdr_pilot=False)
        records = registry.evaluate(beads, bindings, now=self.NOW)
        self.assertEqual({record.bead_id: record.state for record in records}, {
            "claimed": "claimed_no_session", "live": "live", "stale": "stale", "blocked": "blocked",
            "ci": "failed_ci", "approval": "approval_required", "ambiguous": "ambiguous",
        })
        self.assertEqual(registry.notifications(records), [])
        registry.herdr_pilot = True
        # Pilot is a deliberate opt-in in this in-memory controller.
        self.assertTrue(registry.notification_gate_open)


class SearchAuditUsageTests(unittest.TestCase):
    def test_search_is_deterministic_and_returns_provenance_filters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with search.KnowledgeIndex(Path(temp) / "knowledge.sqlite3") as index:
                index.add(search.KnowledgeDocument("one", "Recovery guide", "recover a stale worker", "docs/recovery.md", authority=90, provenance={"commit": "abc"}))
                index.add(search.KnowledgeDocument("two", "Low trust", "recover a stale worker", "scratch.txt", authority=10, provenance={"commit": "def"}))
                result = index.search("stale worker", min_authority=50)
                self.assertEqual([item.document_id for item in result], ["one"])
                self.assertEqual(result[0].privacy, "metadata-only")
                self.assertEqual(result[0].provenance["commit"], "abc")
                with self.assertRaises(PrivacyError):
                    index.add(search.KnowledgeDocument("secret", "bad", "api_key: nope", "x"))

    def test_audit_round_trip_marks_missing_fields_unattributed(self) -> None:
        timestamp = "2026-07-24T09:00:00.123456Z"
        event = audit.AuditEvent.create("route", actor="writer", evidence=[{"check": "tests"}], timestamp=timestamp)
        self.assertEqual(event.attribution, audit.UNATTRIBUTED)
        self.assertEqual(audit.AuditEvent.from_dict(event.to_dict()).to_dict(), event.to_dict())
        with self.assertRaises(PrivacyError):
            audit.AuditEvent.create("route", evidence=[{"prompt": "secret"}])
        with self.assertRaises(PrivacyError):
            audit.AuditEvent.create("", timestamp=timestamp)
        with self.assertRaises(PrivacyError):
            audit.AuditEvent.create("route", timestamp="not-a-timestamp")

    def test_usage_compares_only_explicit_task_classes(self) -> None:
        result = usage.report([
            {"provider": "codex", "task_class": "focused-review", "outcome": "completed", "findings": 4, "accepted_findings": 2, "source": "/usage"},
            {"provider": "claude", "task_class": "focused-review", "outcome": "failed", "findings": 2, "accepted_findings": 0, "source": "local"},
            {"provider": "copilot", "task": "looks-like-a-class", "outcome": "completed"},
        ])
        bucket = result["task_classes"][0]
        self.assertEqual(bucket["attempts"], 2)
        self.assertEqual(bucket["success_yield"], 0.5)
        self.assertEqual(bucket["measurement"], "local-estimate")

    def test_privacy_allows_ordinary_engineering_text_while_blocking_secrets_and_transcripts(self) -> None:
        from agentflow import privacy

        self.assertEqual(
            privacy.require_safe_text("Fix HTTP response timeout on retry", "summary"),
            "Fix HTTP response timeout on retry",
        )
        self.assertEqual(
            privacy.require_safe_text("Update CLI prompt wording", "summary"),
            "Update CLI prompt wording",
        )
        for bad in ("raw prompt dump", "assistant: secret", "api_key: nope", "```sh\necho hi\n```"):
            with self.assertRaises(PrivacyError):
                privacy.require_safe_text(bad, "summary", multiline=True)

    def test_shared_fs_atomic_write_and_file_lock_enforce_private_permissions(self) -> None:
        import os
        import stat
        from agentflow import _fs

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "state.json"
            _fs.atomic_write_json(target, {"ok": True}, mode=0o600)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            lock_path = Path(temp) / ".state.lock"
            with _fs.file_lock(lock_path, mode=0o600):
                self.assertTrue(lock_path.exists())
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)