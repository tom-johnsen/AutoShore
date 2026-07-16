"""Tests for the local AutoShore installer entry point.

These tests exercise option parsing and early exits only. They never connect
to a GX device: interactive paths are stopped at the address prompt, while
the SSH-dependent stale-control-socket scenario remains an explicit scaffold
until it can run against an isolated target or a mock SSH client.
"""

from pathlib import Path
import subprocess
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = PROJECT_ROOT / "install.sh"


class InstallerTest(unittest.TestCase):
    """Validate installer behavior that is safe to run on a development host."""

    def test_install_script_exists(self) -> None:
        self.assertTrue(INSTALL_SCRIPT.is_file())

    def test_help_option_exits_before_installer_checks(self) -> None:
        result = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage: ./install.sh [options]", result.stdout)
        self.assertIn("--non-interactive", result.stdout)

    def test_invalid_cli_address_falls_back_to_interactive_input(self) -> None:
        result = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), "--address", "invalid"],
            input="y\npassword\nexit\n",
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Using address from --address: invalid", output)
        self.assertIn("is not a valid IPv4 address", output)
        self.assertIn("Aborted by user.", output)

    def test_cli_key_skips_authentication_and_key_path_prompts(self) -> None:
        result = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), "--key", "/dev/null"],
            input="y\nexit\n",
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("Use a password or SSH key", output)
        self.assertNotIn("Private key path", output)
        self.assertIn("Aborted by user.", output)

    def test_noninteractive_invalid_key_does_not_prompt_for_a_replacement(self) -> None:
        result = subprocess.run(
            [
                "bash",
                str(INSTALL_SCRIPT),
                "--key",
                "/tmp/autoshore-test-missing-key",
                "--non-interactive",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn("--non-interactive prevents retrying --key", output)
        self.assertNotIn("Private key path (leave blank", output)

    def test_noninteractive_without_address_or_key_keeps_remaining_prompts(self) -> None:
        result = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), "--non-interactive"],
            input="password\nexit\n",
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("BEFORE YOU CONTINUE:", output)
        self.assertNotIn("is not a valid IPv4 address", output)
        self.assertIn("Aborted by user.", output)

    def test_install_script_has_valid_bash_syntax(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(INSTALL_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skip("Requires an isolated SSH test target or a mock SSH client.")
    def test_install_script_handles_stale_control_socket(self) -> None:
        # TODO: Run the installer with a mock SSH command and a stale socket.
        pass
