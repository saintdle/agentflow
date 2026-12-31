from __future__ import annotations

from pathlib import Path
import shlex
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentflow import provider_argv
from agentflow.provider_argv import ProviderArgvError, build_argv


class ProviderArgvTests(unittest.TestCase):
    """Argv shapes captured from each installed provider CLI's real --help."""

    def test_codex_has_no_effort_flag(self) -> None:
        argv = build_argv("codex", "gpt-5.6-luna", "medium")
        self.assertEqual(argv, ["codex", "--model", "gpt-5.6-luna", "-c", "model_reasoning_effort=medium"])
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--json", argv)

    def test_claude_uses_native_effort_flag(self) -> None:
        argv = build_argv("claude", "claude-sonnet-5", "high")
        self.assertEqual(argv, ["claude", "--model", "claude-sonnet-5", "--effort", "high"])

    def test_copilot_uses_native_effort_flag(self) -> None:
        argv = build_argv("copilot", "claude-sonnet-4.6", "medium")
        self.assertEqual(argv, ["copilot", "--model", "claude-sonnet-4.6", "--reasoning-effort", "medium"])

    def test_claude_opus_5_uses_pinned_model_and_medium_effort(self) -> None:
        argv = build_argv("claude", "claude-opus-5", "medium")
        self.assertEqual(argv, ["claude", "--model", "claude-opus-5", "--effort", "medium"])

    def test_copilot_opus_5_uses_pinned_model_and_medium_effort(self) -> None:
        argv = build_argv("copilot", "claude-opus-5", "medium")
        self.assertEqual(argv, ["copilot", "--model", "claude-opus-5", "--reasoning-effort", "medium"])

    def test_command_override_replaces_argv0(self) -> None:
        argv = build_argv("codex", "gpt-5.6-luna", "high", command="/opt/bin/codex")
        self.assertEqual(argv[0], "/opt/bin/codex")

    def test_unsupported_provider_rejected(self) -> None:
        with self.assertRaises(ProviderArgvError):
            build_argv("unknown", "model", "medium")

    def test_missing_model_or_effort_rejected(self) -> None:
        with self.assertRaises(ProviderArgvError):
            build_argv("claude", "", "medium")
        with self.assertRaises(ProviderArgvError):
            build_argv("claude", "claude-sonnet-5", "")

    def test_codex_and_claude_take_a_positional_prompt(self) -> None:
        """AFREL-030: `codex [OPTIONS] [PROMPT]` and Claude Code's `[prompt]`
        argument are both positional, captured from --help."""
        for provider, expected_prefix in (
            ("codex", ["codex", "--model", "gpt-5.6-luna", "-c", "model_reasoning_effort=medium"]),
            ("claude", ["claude", "--model", "claude-sonnet-5", "--effort", "high"]),
        ):
            model, effort = ("gpt-5.6-luna", "medium") if provider == "codex" else ("claude-sonnet-5", "high")
            argv = build_argv(provider, model, effort, prompt="Read and execute /tmp/handoff.md.")
            self.assertEqual(argv, expected_prefix + ["Read and execute /tmp/handoff.md."])

    def test_copilot_prompt_uses_interactive_flag_not_non_interactive_prompt_flag(self) -> None:
        """AFREL-030: copilot's `-p/--prompt` exits after completion (wrong
        for a persistent Herdr pane); `-i/--interactive <prompt>` starts
        interactively and executes it, captured from --help."""
        argv = build_argv("copilot", "claude-sonnet-4.6", "medium", prompt="Read and execute /tmp/handoff.md.")
        self.assertEqual(
            argv,
            ["copilot", "--model", "claude-sonnet-4.6", "--reasoning-effort", "medium",
             "--interactive", "Read and execute /tmp/handoff.md."],
        )
        self.assertNotIn("-p", argv)
        self.assertNotIn("--prompt", argv)

    def test_no_prompt_means_no_prompt_argument(self) -> None:
        for provider, model, effort in (
            ("codex", "gpt-5.6-luna", "medium"),
            ("claude", "claude-sonnet-5", "high"),
            ("copilot", "claude-sonnet-4.6", "medium"),
        ):
            argv = build_argv(provider, model, effort)
            self.assertNotIn("--interactive", argv)

    def test_pane_command_preserves_arguments_through_shell(self) -> None:
        arguments = ["two  spaces", "$HOME", "; echo unwanted", "Bash(git:*)", "it's", ""]
        command = provider_argv.pane_command(["printf", "%s\\n", *arguments])
        self.assertEqual(shlex.split(command), ["printf", "%s\\n", *arguments])
        observed = subprocess.run(
            ["/bin/sh", "-c", command], capture_output=True, text=True, check=True,
        )
        self.assertEqual(observed.stdout.splitlines(), arguments)

    def test_pane_command_rejects_terminal_controls(self) -> None:
        for value in ("line\nbreak", "line\rbreak", "\x1b[31m", "\x00", "\x7f"):
            with self.subTest(value=repr(value)), self.assertRaises(ProviderArgvError):
                provider_argv.pane_command(["echo", value])

    def test_validate_confined_handoff_rejects_symlinked_subdirectory_before_resolve(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            real_dir = root / ".agentflow/tmp/handoffs/real"
            real_dir.mkdir(parents=True)
            handoff = real_dir / "task.md"
            handoff.write_text("# Handoff\n", encoding="utf-8")
            link_dir = root / ".agentflow/tmp/handoffs/alias"
            link_dir.symlink_to(real_dir)
            with self.assertRaises(ProviderArgvError):
                provider_argv.validate_confined_handoff(
                    link_dir / "task.md", root=root, provider="codex"
                )


if __name__ == "__main__":
    unittest.main()
