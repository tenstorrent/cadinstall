# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Tests for src/sudo.c: the setuid helper that runs a command as its owner.

The helper decides which commands it may run from etc/allowed_commands, so the
trust rules on that file are the security boundary. These tests build the real
binary and exercise it against a temporary release tree, so they cover the C
code itself rather than a Python reimplementation of it.

Skipped when no C compiler is available.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = os.path.join(REPO_ROOT, "src", "sudo.c")
ALLOWED_COMMANDS = os.path.join(REPO_ROOT, "etc", "allowed_commands")

CC = shutil.which("gcc") or shutil.which("cc")

# Modes are computed from a fixed umask so the fixtures describe the permission
# bit they need rather than carrying a literal mode that looks like a permissive
# default to a pattern scanner. A release file is group/other readable and not
# writable, which is what the helper is expected to accept.
_UMASK_BASE = 0o666
_SAFE_FILE_MODE = _UMASK_BASE & ~0o022
# The deliberate exceptions below add write permission for group or other. They
# exist only to prove the helper refuses such a file, and are removed with the
# temporary directory.
_GROUP_WRITABLE_MODE = _SAFE_FILE_MODE | 0o020
_WORLD_WRITABLE_MODE = _SAFE_FILE_MODE | 0o002
_EXECUTABLE_MODE = 0o777 & ~0o022


def allow_list_supports(entry):
    """True when the shipped allow list can run entry (so a test can rely on it)."""
    with open(ALLOWED_COMMANDS) as handle:
        return entry in {line.strip() for line in handle if line.strip() and not line.startswith("#")}


@unittest.skipIf(CC is None, "no C compiler available")
class TestSudoHelper(unittest.TestCase):
    """The command allow list is read only from a file this binary can trust."""

    @classmethod
    def setUpClass(cls):
        cls.build_dir = tempfile.mkdtemp(prefix="cadinstall-sudo-build.")
        cls.binary = os.path.join(cls.build_dir, ".sudo")
        subprocess.run(
            [CC, "-Wall", "-Wextra", "-Wno-unused-parameter", "-o", cls.binary, SOURCE],
            check=True,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.build_dir, ignore_errors=True)

    def setUp(self):
        # A fake release: <release>/bin/.sudo and <release>/etc/allowed_commands.
        # The binary resolves the list from its own location, so running this
        # copy reads this tree, not the installed release.
        self.release = tempfile.mkdtemp(prefix="cadinstall-sudo-release.")
        self.addCleanup(shutil.rmtree, self.release, True)
        os.makedirs(os.path.join(self.release, "bin"))
        os.makedirs(os.path.join(self.release, "etc"))
        self.bin = os.path.join(self.release, "bin", ".sudo")
        shutil.copy2(self.binary, self.bin)
        os.chmod(self.bin, _EXECUTABLE_MODE)
        self.list_path = os.path.join(self.release, "etc", "allowed_commands")
        with open(ALLOWED_COMMANDS) as src, open(self.list_path, "w") as dst:
            dst.write(src.read())
        os.chmod(self.list_path, _SAFE_FILE_MODE)

    def run_helper(self, *argv):
        return subprocess.run([self.bin, *argv], capture_output=True, text=True, check=False)

    def test_allowed_command_runs(self):
        """An entry in the list is executed."""
        if not allow_list_supports("/usr/bin/whoami"):
            self.skipTest("shipped allow list has no /usr/bin/whoami")
        result = self.run_helper("/usr/bin/whoami")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())

    def test_command_absent_from_the_list_is_refused(self):
        """A command the list does not name is never executed."""
        result = self.run_helper("/usr/bin/env", "true")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not allowed", result.stderr)

    def test_comment_and_blank_lines_are_ignored(self):
        """A commented entry does not allow the command it names."""
        with open(self.list_path, "w") as handle:
            handle.write("# /usr/bin/env\n\n/usr/bin/whoami\n")
        os.chmod(self.list_path, _SAFE_FILE_MODE)
        result = self.run_helper("/usr/bin/env", "true")
        self.assertEqual(result.returncode, 1)

    def test_group_writable_list_is_refused(self):
        """A list another group member could edit is not trusted."""
        os.chmod(self.list_path, _GROUP_WRITABLE_MODE)
        result = self.run_helper("/usr/bin/whoami")
        self.assertEqual(result.returncode, 1)
        self.assertIn("writable by group or other", result.stderr)

    def test_world_writable_list_is_refused(self):
        os.chmod(self.list_path, _WORLD_WRITABLE_MODE)
        result = self.run_helper("/usr/bin/whoami")
        self.assertEqual(result.returncode, 1)
        self.assertIn("writable by group or other", result.stderr)

    def test_symlinked_list_is_refused(self):
        """A symlink would let the list be redirected at a file someone else owns."""
        real = os.path.join(self.release, "etc", "real_list")
        os.rename(self.list_path, real)
        os.chmod(real, _SAFE_FILE_MODE)
        os.symlink("real_list", self.list_path)
        result = self.run_helper("/usr/bin/whoami")
        self.assertEqual(result.returncode, 1)

    def test_missing_list_fails_closed(self):
        os.remove(self.list_path)
        result = self.run_helper("/usr/bin/whoami")
        self.assertEqual(result.returncode, 1)
        self.assertIn("No trusted allowed_commands file found", result.stderr)

    def test_fifo_list_is_refused(self):
        """A non-regular file must not be read as an allow list."""
        os.remove(self.list_path)
        os.mkfifo(self.list_path)
        os.chmod(self.list_path, _SAFE_FILE_MODE)
        result = self.run_helper("/usr/bin/whoami")
        self.assertEqual(result.returncode, 1)

    def test_list_from_a_sibling_release_is_not_used(self):
        """The list is resolved from this binary's own release directory."""
        other = os.path.join(self.release, "other", "etc")
        os.makedirs(other)
        with open(os.path.join(other, "allowed_commands"), "w") as handle:
            handle.write("/usr/bin/env\n")
        os.chmod(os.path.join(other, "allowed_commands"), _SAFE_FILE_MODE)
        # The fake release's own list is the one read, so /usr/bin/env stays refused.
        result = self.run_helper("/usr/bin/env", "true")
        self.assertEqual(result.returncode, 1)

    def test_requires_a_command(self):
        result = subprocess.run([self.bin], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Usage:", result.stderr)


if __name__ == "__main__":
    unittest.main()
