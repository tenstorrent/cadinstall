# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import getpass
import logging
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lib.install
import lib.my_globals
from lib.install import (
    _format_metadata_time,
    _on_host,
    delete_from_sites,
    delete_tool,
    links_to_version,
    other_versions,
    plan_modulefile_changes,
    symlink_resolves_into,
)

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


class TestSymlinkResolution(unittest.TestCase):
    TOOL_DIR = "/tools_vendor/FOSS/boost"

    def test_relative_dot_and_trailing_slash_targets(self):
        entries = {
            "1.0": ("d", ""), "2.0": ("d", ""),
            "latest": ("l", "1.0"), "stable": ("l", "./1.0/"), "current": ("l", "2.0"),
        }
        self.assertEqual(links_to_version(self.TOOL_DIR, entries, "1.0"), ["latest", "stable"])

    def test_absolute_target(self):
        entries = {"1.0": ("d", ""), "latest": ("l", "/tools_vendor/FOSS/boost/1.0")}
        self.assertEqual(links_to_version(self.TOOL_DIR, entries, "1.0"), ["latest"])

    def test_chained_links(self):
        entries = {"1.0": ("d", ""), "latest": ("l", "1.0"), "current": ("l", "latest")}
        self.assertEqual(links_to_version(self.TOOL_DIR, entries, "1.0"), ["current", "latest"])

    def test_link_into_the_version_counts(self):
        entries = {"1.0": ("d", ""), "bin": ("l", "1.0/bin")}
        self.assertEqual(links_to_version(self.TOOL_DIR, entries, "1.0"), ["bin"])

    def test_version_name_prefix_does_not_match(self):
        entries = {"1.0": ("d", ""), "1.0.1": ("d", ""), "latest": ("l", "1.0.1")}
        self.assertEqual(links_to_version(self.TOOL_DIR, entries, "1.0"), [])

    def test_link_cycle_terminates(self):
        entries = {"a": ("l", "b"), "b": ("l", "a")}
        self.assertFalse(symlink_resolves_into(self.TOOL_DIR, entries, "a", self.TOOL_DIR + "/1.0"))

    def test_other_versions_skips_links_files_and_dot_names(self):
        entries = {"1.0": ("d", ""), "2.0": ("d", ""), "latest": ("l", "2.0"),
                   ".ttconjurer": ("d", ""), "README": ("f", "")}
        self.assertEqual(other_versions(entries, "1.0"), ["2.0"])


class TestModulefilePlan(unittest.TestCase):
    MODULE_DIR = "/tools_vendor/tt/Modules/modulefiles/FOSS/boost"

    def test_version_symlinks_to_template_have_no_dependents(self):
        entries = {"commonModuleFile": ("f", ""), "1.0": ("l", "commonModuleFile"),
                   "2.0": ("l", "commonModuleFile")}
        self.assertEqual(plan_modulefile_changes(self.MODULE_DIR, entries, "1.0"), [])

    def test_dependent_of_symlinked_modulefile_takes_its_target(self):
        entries = {"commonModuleFile": ("f", ""), "1.0": ("l", "commonModuleFile"),
                   "2.0": ("l", "1.0")}
        self.assertEqual(plan_modulefile_changes(self.MODULE_DIR, entries, "1.0"),
                         [("2.0", "symlink", "commonModuleFile")])

    def test_dependent_of_regular_modulefile_is_hard_linked(self):
        entries = {"1.0": ("f", ""), "2.0": ("l", "./1.0")}
        self.assertEqual(plan_modulefile_changes(self.MODULE_DIR, entries, "1.0"),
                         [("2.0", "hardlink", None)])

    def test_alias_of_a_removed_release_link_is_removed(self):
        entries = {"1.0": ("f", ""), "latest": ("l", "1.0"), "2.0": ("l", "1.0")}
        self.assertEqual(plan_modulefile_changes(self.MODULE_DIR, entries, "1.0", ["latest"]),
                         [("2.0", "hardlink", None), ("latest", "remove", None)])

    def test_dependents_of_a_missing_modulefile_are_left_alone(self):
        entries = {"2.0": ("l", "1.0")}
        self.assertEqual(plan_modulefile_changes(self.MODULE_DIR, entries, "1.0"), [])


class TestRemoteCommand(unittest.TestCase):
    def test_remote_command_is_one_ssh_argument(self):
        command = "/usr/bin/find /x -printf '%y\\t%f\\n'"
        with patch.object(lib.install, 'check_same_host', return_value=1):
            remote = _on_host("aus-host", command)
        self.assertEqual(shlex.split(remote), ["/usr/bin/ssh", "aus-host", command])

    def test_local_command_is_unchanged(self):
        with patch.object(lib.install, 'check_same_host', return_value=0):
            self.assertEqual(_on_host("localhost", "/usr/bin/rm -f /x"), "/usr/bin/rm -f /x")


class TestDeleteTool(unittest.TestCase):
    """delete_tool against a real tool directory and modulefile directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.tool_dir = os.path.join(root, "tools_vendor", "FOSS", "boost")
        self.module_root = os.path.join(root, "modulefiles")
        self.module_dir = os.path.join(self.module_root, "FOSS", "boost")
        os.makedirs(self.tool_dir)
        os.makedirs(self.module_dir)
        with open(os.path.join(self.module_dir, "commonModuleFile"), "w") as handle:
            handle.write("#%Module1.0\n")

        lib.my_globals.set_pretend(False)
        patches = [
            patch.object(lib.install, 'run_command', side_effect=_run),
            patch.object(lib.install, 'run_command_with_output', side_effect=_run_with_output),
            patch.object(lib.install, 'check_same_host', return_value=0),
            patch.object(lib.install, 'module_path', self.module_root),
            patch('builtins.input', return_value="DELETE"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lib.my_globals.set_pretend, False)

    def install(self, version):
        """What install leaves behind: a version directory with metadata and a modulefile."""
        release = os.path.join(self.tool_dir, version)
        os.makedirs(release)
        now = _format_metadata_time(datetime.now().astimezone())
        with open(os.path.join(release, ".cadinstall.metadata"), "w") as handle:
            handle.write("Installed by: %s\nInstall started on: %s\nInstall completed on: %s\n"
                         % (getpass.getuser(), now, now))
        os.symlink("commonModuleFile", os.path.join(self.module_dir, version))

    def link(self, name, target, directory=None):
        os.symlink(target, os.path.join(directory or self.tool_dir, name))

    def delete(self, version, **kwargs):
        return delete_tool("FOSS", "boost", version, "localhost",
                           os.path.join(self.tool_dir, version), **kwargs)

    def dangling(self, directory):
        return sorted(name for name in os.listdir(directory)
                      if os.path.islink(os.path.join(directory, name))
                      and not os.path.exists(os.path.join(directory, name)))

    def test_install_v1_v2_delete_v1_leaves_nothing_dangling(self):
        self.install("1.0")
        self.install("2.0")
        self.link("latest", "2.0")

        self.assertEqual(self.delete("1.0"), 0)

        self.assertFalse(os.path.exists(os.path.join(self.tool_dir, "1.0")))
        self.assertFalse(os.path.lexists(os.path.join(self.module_dir, "1.0")))
        self.assertTrue(os.path.isfile(os.path.join(self.module_dir, "2.0")))
        self.assertTrue(os.path.isfile(os.path.join(self.module_dir, "commonModuleFile")))
        self.assertEqual(self.dangling(self.tool_dir), [])
        self.assertEqual(self.dangling(self.module_dir), [])

    def test_refuses_while_a_link_points_at_the_version(self):
        self.install("1.0")
        self.install("2.0")
        self.link("stable", "./1.0")

        with self.assertRaises(SystemExit) as raised:
            self.delete("1.0")

        self.assertEqual(raised.exception.code, 1)
        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))
        self.assertTrue(os.path.islink(os.path.join(self.tool_dir, "stable")))
        self.assertTrue(os.path.lexists(os.path.join(self.module_dir, "1.0")))

    def test_refusal_names_the_links_and_the_addlink_command(self):
        self.install("1.0")
        self.install("2.0")
        self.link("stable", "1.0")
        self.link("current", "stable")

        with self.assertLogs('cadinstall', level='ERROR') as logs:
            with self.assertRaises(SystemExit):
                self.delete("1.0")

        output = "\n".join(logs.output)
        self.assertIn("stable -> 1.0", output)
        self.assertIn("current -> stable", output)
        self.assertIn("addlink --vendor FOSS --tool boost --version <version> --link stable", output)
        self.assertIn("Other installed versions: 2.0", output)

    def test_remove_links_deletes_them_with_the_version(self):
        self.install("1.0")
        self.install("2.0")
        self.link("stable", "1.0")
        self.link("latest", "2.0")

        self.assertEqual(self.delete("1.0", remove_links=True), 0)

        self.assertFalse(os.path.lexists(os.path.join(self.tool_dir, "stable")))
        self.assertEqual(os.readlink(os.path.join(self.tool_dir, "latest")), "2.0")
        self.assertEqual(self.dangling(self.tool_dir), [])

    def test_last_version_removes_its_links(self):
        self.install("1.0")
        self.link("latest", "1.0")
        self.link("stable", "latest")
        self.link("stable", "1.0", directory=self.module_dir)

        self.assertEqual(self.delete("1.0"), 0)

        self.assertEqual(os.listdir(self.tool_dir), [])
        self.assertEqual(sorted(os.listdir(self.module_dir)), ["commonModuleFile"])

    def test_modulefile_symlinked_to_the_deleted_version_is_repointed(self):
        self.install("1.0")
        self.install("2.0")
        os.remove(os.path.join(self.module_dir, "2.0"))
        self.link("2.0", "1.0", directory=self.module_dir)

        self.assertEqual(self.delete("1.0"), 0)

        self.assertEqual(os.readlink(os.path.join(self.module_dir, "2.0")), "commonModuleFile")

    def test_dependent_of_a_regular_modulefile_keeps_its_content(self):
        self.install("1.0")
        self.install("2.0")
        os.remove(os.path.join(self.module_dir, "1.0"))
        with open(os.path.join(self.module_dir, "1.0"), "w") as handle:
            handle.write("own modulefile for 1.0\n")
        os.remove(os.path.join(self.module_dir, "2.0"))
        self.link("2.0", "1.0", directory=self.module_dir)

        self.assertEqual(self.delete("1.0"), 0)

        second = os.path.join(self.module_dir, "2.0")
        self.assertFalse(os.path.islink(second))
        with open(second) as handle:
            self.assertEqual(handle.read(), "own modulefile for 1.0\n")

    def test_tool_without_a_modulefile_directory(self):
        self.install("1.0")
        os.remove(os.path.join(self.module_dir, "1.0"))
        os.remove(os.path.join(self.module_dir, "commonModuleFile"))
        os.rmdir(self.module_dir)

        self.assertEqual(self.delete("1.0"), 0)
        self.assertFalse(os.path.exists(os.path.join(self.tool_dir, "1.0")))

    def test_failed_repoint_deletes_nothing(self):
        self.install("1.0")
        self.install("2.0")
        os.remove(os.path.join(self.module_dir, "2.0"))
        self.link("2.0", "1.0", directory=self.module_dir)

        def fail_ln(command, pretend=False):
            return 1 if "/usr/bin/ln" in command else _run(command)

        with patch.object(lib.install, 'run_command', side_effect=fail_ln):
            with self.assertRaises(SystemExit):
                self.delete("1.0")

        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))
        self.assertTrue(os.path.lexists(os.path.join(self.module_dir, "1.0")))

    def test_pretend_reports_the_refusal(self):
        self.install("1.0")
        self.install("2.0")
        self.link("stable", "1.0")
        lib.my_globals.set_pretend(True)

        with self.assertRaises(SystemExit):
            self.delete("1.0")

    def second_site(self):
        """A second site's release tree with 1.0 and 2.0 installed; returns its tool dir."""
        tool_dir = os.path.join(self.tmp.name, "site2", "tools_vendor", "FOSS", "boost")
        for version in ("1.0", "2.0"):
            release = os.path.join(tool_dir, version)
            os.makedirs(release)
            now = _format_metadata_time(datetime.now().astimezone())
            with open(os.path.join(release, ".cadinstall.metadata"), "w") as handle:
                handle.write("Installed by: %s\nInstall completed on: %s\n"
                             % (getpass.getuser(), now))
        return tool_dir

    def delete_from(self, tool_dirs, **kwargs):
        targets = [("site%d" % index, "localhost", os.path.join(tool_dir, "1.0"))
                   for index, tool_dir in enumerate(tool_dirs)]
        return delete_from_sites("FOSS", "boost", "1.0", targets, **kwargs)

    def test_failed_check_on_any_site_deletes_nothing_anywhere(self):
        self.install("1.0")
        self.install("2.0")
        other = self.second_site()
        self.link("stable", "1.0", directory=other)

        with self.assertRaises(SystemExit):
            self.delete_from([self.tool_dir, other])

        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))
        self.assertTrue(os.path.lexists(os.path.join(self.module_dir, "1.0")))
        self.assertTrue(os.path.isdir(os.path.join(other, "1.0")))

    def test_every_site_is_deleted_after_one_confirmation(self):
        self.install("1.0")
        self.install("2.0")
        other = self.second_site()

        with patch('builtins.input', return_value="DELETE") as prompt:
            self.assertEqual(self.delete_from([self.tool_dir, other]), 0)

        self.assertEqual(prompt.call_count, 1)
        self.assertFalse(os.path.exists(os.path.join(self.tool_dir, "1.0")))
        self.assertFalse(os.path.exists(os.path.join(other, "1.0")))
        self.assertFalse(os.path.lexists(os.path.join(self.module_dir, "1.0")))

    def test_yes_skips_the_confirmation(self):
        self.install("1.0")
        self.install("2.0")
        with patch('builtins.input', side_effect=AssertionError("prompted")) as prompt:
            self.assertEqual(self.delete("1.0", assume_yes=True), 0)
        prompt.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.tool_dir, "1.0")))
        self.assertFalse(os.path.lexists(os.path.join(self.module_dir, "1.0")))

    def test_yes_keeps_every_other_check(self):
        self.install("1.0")
        self.install("2.0")
        with open(os.path.join(self.tool_dir, "1.0", ".cadinstall.metadata"), "w") as handle:
            handle.write("Installed by: someone-else\nInstall completed on: %s\n"
                         % _format_metadata_time(datetime.now().astimezone()))
        with self.assertRaises(SystemExit):
            self.delete("1.0", assume_yes=True)
        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))

    def test_yes_in_pretend_mode_deletes_nothing(self):
        self.install("1.0")
        lib.my_globals.set_pretend(True)
        self.assertEqual(self.delete("1.0", assume_yes=True), 0)
        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))

    def test_refused_confirmation_deletes_nothing_anywhere(self):
        self.install("1.0")
        self.install("2.0")
        other = self.second_site()

        with patch('builtins.input', return_value="no"):
            with self.assertRaises(SystemExit):
                self.delete_from([self.tool_dir, other])

        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))
        self.assertTrue(os.path.isdir(os.path.join(other, "1.0")))

    def test_pretend_changes_nothing(self):
        self.install("1.0")
        self.link("latest", "1.0")
        lib.my_globals.set_pretend(True)

        self.assertEqual(self.delete("1.0"), 0)

        self.assertTrue(os.path.isdir(os.path.join(self.tool_dir, "1.0")))
        self.assertTrue(os.path.islink(os.path.join(self.tool_dir, "latest")))
        self.assertTrue(os.path.lexists(os.path.join(self.module_dir, "1.0")))


if __name__ == '__main__':
    unittest.main()
