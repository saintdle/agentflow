from pathlib import Path
import json
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agentflow import cli_compat


class CliCompatibilityTests(unittest.TestCase):
    def test_provider_uses_actual_required_flags(self):
        for provider, flags in cli_compat.PROVIDER_FLAGS.items():
            with self.subTest(provider=provider):
                def run(argv, **kwargs):
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="v1" if argv[-1] == "--version" else " ".join(flags),
                    )
                with mock.patch.object(cli_compat.subprocess, "run", side_effect=run):
                    self.assertTrue(cli_compat.probe_provider(provider, provider)["compatible"])
                with mock.patch.object(cli_compat.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout="--model --effort-unsupported",
                )):
                    with self.assertRaises(cli_compat.CliCompatibilityError):
                        cli_compat.probe_provider(provider, provider)

    def test_herdr_requires_schema_and_commands(self):
        schema = {
            "protocol": 22, "schemas": {"request": {"$defs": {
                "WorkspaceCreateParams": {"properties": dict.fromkeys(("cwd", "env", "focus", "label"))},
                "PaneSendInputParams": {"properties": dict.fromkeys(("pane_id", "text", "keys"))},
            }}},
        }
        def run(argv, **kwargs):
            output = json.dumps(schema) if argv[-1] == "--json" else (
                "v0.9.5" if argv[-1] == "--version"
                else "--cwd --env --no-focus --label PANE_ID COMMAND target"
            )
            return subprocess.CompletedProcess(argv, 0, stdout=output)
        with mock.patch.object(cli_compat.subprocess, "run", side_effect=run):
            self.assertEqual(cli_compat.probe_herdr("herdr")["protocol"], 22)
            del schema["schemas"]["request"]["$defs"]["PaneSendInputParams"]["properties"]["text"]
            with self.assertRaises(cli_compat.CliCompatibilityError):
                cli_compat.probe_herdr("herdr")

    def test_timeout_and_nonzero_are_explicit_errors(self):
        for result in (subprocess.TimeoutExpired("probe", 10), OSError("missing")):
            with mock.patch.object(cli_compat.subprocess, "run", side_effect=result):
                with self.assertRaises(cli_compat.CliCompatibilityError):
                    cli_compat.probe_provider("claude", "claude")
        with mock.patch.object(cli_compat.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 2, stdout="")):
            with self.assertRaises(cli_compat.CliCompatibilityError):
                cli_compat.probe_provider("codex", "codex")


class StatusCommandTests(unittest.TestCase):
    def test_status_reports_initialized_beads_workspace_and_accepts_positional_or_cwd(self):
        import io
        import tempfile
        from agentflow import beads, cli

        with tempfile.TemporaryDirectory() as temp:
            where_payload = {
                "path": str(Path(temp) / ".beads"),
                "database_path": str(Path(temp) / ".beads/embeddeddolt"),
                "prefix": "demo",
            }
            with (
                mock.patch.object(beads, "executable", return_value="/usr/bin/bd"),
                mock.patch.object(beads, "workspace", return_value=where_payload),
            ):
                for argv in (["status", temp, "--json"], ["status", "--cwd", temp, "--json"]):
                    with self.subTest(argv=argv), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                        rc = cli.main(argv)
                        self.assertEqual(rc, 0)
                        payload = json.loads(out.getvalue())
                        self.assertTrue(payload["beads"]["initialized"])
                        self.assertEqual(payload["beads"]["prefix"], "demo")
                        self.assertEqual(payload["beads"]["mode"], "embedded")
