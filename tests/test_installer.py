# SPDX-License-Identifier: MIT

"""Tests for the local AutoShore installer and uninstaller entry points.

These tests exercise option parsing and early exits only. They never connect
to a GX device: interactive paths are stopped at the address prompt, while
the SSH-dependent stale-control-socket scenario remains an explicit scaffold
until it can run against an isolated target or a mock SSH client.
"""

from pathlib import Path
import os
import subprocess
import tempfile
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = PROJECT_ROOT / "install.sh"
UNINSTALL_SCRIPT = PROJECT_ROOT / "uninstall.sh"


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

    def test_keep_config_adds_every_missing_shipped_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            remote_root = temp_path / "remote"
            remote_config = remote_root / "autoshore" / "autoshore.conf"
            remote_config.parent.mkdir(parents=True)
            remote_config.write_text("Global_Enable: False\n", encoding="utf-8")
            mock_ssh = temp_path / "ssh"
            mock_ssh.write_text(
                """#!/bin/sh
remote_command=""
for argument in "$@"; do
  remote_command="$argument"
done
case " $* " in
  *" -O check "*) exit 1 ;;
  *" -MNf "*|*" -O exit "*) exit 0 ;;
esac
case "$remote_command" in
  *"grep -Fq 'Victron Energy'"*) exit 0 ;;
  *"if [ -f /data/autoshore/VERSION"*) printf 'present 0.2.5'; exit 0 ;;
  *"CONFIG=/data/autoshore/autoshore.conf"*)
    converted=$(printf '%s' "$remote_command" | sed "s|/data/autoshore|$REMOTE_ROOT/autoshore|g")
    sh -c "$converted"
    exit $? ;;
  *"if [ -f /data/autoshore/autoshore.conf"*) printf 'present'; exit 0 ;;
  *) cat >/dev/null; exit 0 ;;
esac
""",
                encoding="utf-8",
            )
            mock_ssh.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            environment["REMOTE_ROOT"] = str(remote_root)
            result = subprocess.run(
                [
                    "bash",
                    str(INSTALL_SCRIPT),
                    "--address",
                    "192.168.1.50",
                    "--key",
                    "/dev/null",
                    "--non-interactive",
                ],
                input="y\ny\n",
                capture_output=True,
                text=True,
                check=False,
                env=environment,
            )

            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("Added missing configuration settings", output)
            merged = remote_config.read_text(encoding="utf-8")
            self.assertIn("Global_Enable: False", merged)
            self.assertIn("Connection_Logic: Threshold", merged)
            self.assertIn("Best_Of_Mode_Number_Of_Hours: 8", merged)
            self.assertIn("Best_Of_Mode_Late_Behavior: Recalculate", merged)
            self.assertIn("Nord_Pool_Zone: NO3", merged)

    def test_uninstall_script_exists(self) -> None:
        self.assertTrue(UNINSTALL_SCRIPT.is_file())

    def test_uninstall_help_exits_before_connection_checks(self) -> None:
        result = subprocess.run(
            ["bash", str(UNINSTALL_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage: ./uninstall.sh [options]", result.stdout)
        self.assertIn("--dry-run", result.stdout)
        self.assertIn("--keep-data", result.stdout)

    def test_uninstall_noninteractive_requires_force_without_dry_run(self) -> None:
        result = subprocess.run(
            ["bash", str(UNINSTALL_SCRIPT), "--non-interactive"],
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn("--non-interactive requires --force", output)

    def test_uninstall_noninteractive_requires_an_address(self) -> None:
        result = subprocess.run(
            ["bash", str(UNINSTALL_SCRIPT), "--non-interactive", "--force"],
            capture_output=True,
            text=True,
            check=False,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn("--non-interactive requires --address", output)

    def test_uninstall_dry_run_prints_plan_without_remote_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            mock_ssh = Path(temp_dir) / "ssh"
            mock_ssh.write_text(
                """#!/bin/sh
case " $* " in
  *" -O check "*) exit 1 ;;
  *" -MNf "*) exit 0 ;;
  *" -O exit "*) exit 0 ;;
esac
remote_command=""
for argument in "$@"; do
  remote_command="$argument"
done
case "$remote_command" in
  *"grep -Fq 'Victron Energy'"*) exit 0 ;;
  *"INSTALL_DIR=/data/autoshore"*)
    printf '%s\\n' \\
      'installation=owned' \\
      'service=owned' \\
      'rc_local=owned-or-user-file' \\
      'startup_count=1' \\
      'logs=present'
    exit 0
    ;;
  *)
    echo "Unexpected remote command: $remote_command" >&2
    exit 1
    ;;
esac
"""
            )
            mock_ssh.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                [
                    "bash",
                    str(UNINSTALL_SCRIPT),
                    "--address",
                    "192.168.1.50",
                    "--key",
                    "/dev/null",
                    "--non-interactive",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=False,
                env=environment,
            )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Removal plan:", output)
        self.assertIn("Remove /data/autoshore", output)
        self.assertIn("Dry run complete. No changes made.", output)

    def test_uninstall_script_has_valid_bash_syntax(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(UNINSTALL_SCRIPT)],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skip("Requires an isolated SSH test target or a mock SSH client.")
    def test_install_script_handles_stale_control_socket(self) -> None:
        # TODO: Run the installer with a mock SSH command and a stale socket.
        pass
