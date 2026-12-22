# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import logging
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lib.install
import lib.my_globals
from lib.install import find_modulefile_template, install_module_files

logging.getLogger('cadinstall').addHandler(logging.NullHandler())


def _run(command, pretend=False):
    """run_command without the setuid helper: the test owns every path it touches."""
    if lib.my_globals.get_pretend():
        return 0
    return subprocess.call(command, shell=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _run_with_output(command, pretend=False, log_stderr=True, log_stdout=True, force_run=False):
    if lib.my_globals.get_pretend() and not force_run:
        return 0, ""
    process = subprocess.run(command, shell=True, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True)
    return process.returncode, process.stdout.rstrip("\n")


class TestModulefileTemplate(unittest.TestCase):
    """install_module_files against a real modulefile directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.module_root = self.tmp.name
        self.module_dir = os.path.join(self.module_root, "FOSS", "boost")
        os.makedirs(self.module_dir)

        lib.my_globals.set_pretend(False)
        patches = [
            patch.object(lib.install, 'run_command', side_effect=_run),
            patch.object(lib.install, 'run_command_with_output', side_effect=_run_with_output),
            patch.object(lib.install, 'check_same_host', return_value=0),
            patch.object(lib.install, 'module_path', self.module_root),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lib.my_globals.set_pretend, False)

    def template(self, name, text="#%Module1.0\n"):
        with open(os.path.join(self.module_dir, name), "w") as handle:
            handle.write(text)

    def install(self, version="1.0"):
        self.assertEqual(install_module_files("FOSS", "boost", version, "localhost"), 0)
        return os.readlink(os.path.join(self.module_dir, version))

    def test_dot_template_is_preferred_when_both_exist(self):
        self.template("commonModuleFile")
        self.template(".commonModuleFile")
        self.assertEqual(self.install(), ".commonModuleFile")

    def test_dot_template_alone(self):
        self.template(".commonModuleFile")
        self.assertEqual(self.install(), ".commonModuleFile")
        self.assertTrue(os.path.isfile(os.path.join(self.module_dir, "1.0")))

    def test_legacy_template_alone(self):
        self.template("commonModuleFile")
        self.assertEqual(self.install(), "commonModuleFile")

    def test_reinstall_switches_to_a_newly_added_dot_template(self):
        self.template("commonModuleFile")
        self.assertEqual(self.install(), "commonModuleFile")
        self.template(".commonModuleFile")
        self.assertEqual(self.install(), ".commonModuleFile")

    def test_existing_versions_are_left_alone(self):
        self.template("commonModuleFile")
        self.install("1.0")
        self.template(".commonModuleFile")
        self.install("2.0")
        self.assertEqual(os.readlink(os.path.join(self.module_dir, "1.0")), "commonModuleFile")
        self.assertEqual(os.readlink(os.path.join(self.module_dir, "2.0")), ".commonModuleFile")

    def test_symlinked_dot_template_counts(self):
        self.template("shared")
        os.symlink("shared", os.path.join(self.module_dir, ".commonModuleFile"))
        self.template("commonModuleFile")
        self.assertEqual(self.install(), ".commonModuleFile")

    def test_dot_directory_is_not_a_template(self):
        os.mkdir(os.path.join(self.module_dir, ".commonModuleFile"))
        self.template("commonModuleFile")
        self.assertEqual(self.install(), "commonModuleFile")

    def test_no_template_generates_the_dot_template(self):
        self.assertIsNone(find_modulefile_template(self.module_dir, "localhost"))
        with patch.object(lib.install, 'write_modulefile_template',
                          side_effect=lambda *args: self.template(".commonModuleFile") or 0):
            self.assertEqual(self.install(), ".commonModuleFile")

    def test_lookup_runs_in_pretend_mode(self):
        self.template(".commonModuleFile")
        lib.my_globals.set_pretend(True)
        self.assertEqual(find_modulefile_template(self.module_dir, "localhost"), ".commonModuleFile")
        self.assertEqual(install_module_files("FOSS", "boost", "1.0", "localhost"), 0)
        self.assertFalse(os.path.lexists(os.path.join(self.module_dir, "1.0")))


if __name__ == '__main__':
    unittest.main()
