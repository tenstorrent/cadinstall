# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""--modulefile, and later versions inheriting the modulefile of the last installed version."""

import getpass
import grp
import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lib.install
import lib.my_globals
from lib.install import check_modulefile, inherited_modulefile, install_module_files

logging.getLogger('cadinstall').addHandler(logging.NullHandler())

TEMPLATE = "#%Module1.0\n# template\n"
OWN = "#%Module1.0\n# own modulefile\n"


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


class TestInheritedModulefile(unittest.TestCase):
    """The choice alone, from directory listings."""

    def test_newest_version_wins(self):
        entries = {'1.0': ('f', ''), '2.0': ('l', '.commonModuleFile'),
                   '.commonModuleFile': ('f', '')}
        self.assertEqual(inherited_modulefile(entries, {'1.0': 200.0, '2.0': 100.0}, '3.0'),
                         ('hardlink', '1.0'))
        self.assertEqual(inherited_modulefile(entries, {'1.0': 100.0, '2.0': 200.0}, '3.0'),
                         ('symlink', '.commonModuleFile'))

    def test_version_being_installed_is_ignored(self):
        entries = {'1.0': ('f', ''), '3.0': ('f', '')}
        self.assertEqual(inherited_modulefile(entries, {'1.0': 1.0, '3.0': 9.0}, '3.0'),
                         ('hardlink', '1.0'))

    def test_symlink_chains_are_followed_to_the_file(self):
        entries = {'1.0': ('f', ''), '2.0': ('l', '1.0'), '3.0': ('l', './2.0')}
        self.assertEqual(inherited_modulefile(entries, {'3.0': 5.0}, '4.0'), ('hardlink', '1.0'))

    def test_unusable_modulefiles_fall_through_to_older_versions(self):
        entries = {
            '1.0': ('l', 'commonModuleFile'), 'commonModuleFile': ('f', ''),
            '2.0': ('l', '/tools_vendor/tt/Modules/modulefiles/FOSS/other/1.0'),   # outside
            '3.0': ('l', 'missing'),                                              # dangling
            '4.0': ('l', '5.0'), '5.0': ('l', '4.0'),                             # loop
        }
        times = {'1.0': 1.0, '2.0': 2.0, '3.0': 3.0, '4.0': 4.0, '6.0': 6.0}   # 6.0: no modulefile
        self.assertEqual(inherited_modulefile(entries, times, '7.0'),
                         ('symlink', 'commonModuleFile'))

    def test_nothing_to_inherit(self):
        self.assertIsNone(inherited_modulefile({'.commonModuleFile': ('f', '')}, {}, '1.0'))
        self.assertIsNone(inherited_modulefile({}, {'1.0': 1.0}, '2.0'))


class TestCheckModulefile(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def file(self, content, name='modulefile'):
        path = os.path.join(self.tmp.name, name)
        with open(path, 'w') as handle:
            handle.write(content)
        return path

    def test_a_modulefile_is_accepted(self):
        self.assertIsNone(check_modulefile(self.file(OWN)))

    def test_problems(self):
        unreadable = self.file(OWN, 'unreadable')
        os.chmod(unreadable, 0)
        cases = {
            os.path.join(self.tmp.name, 'missing'): 'not a regular file',
            self.tmp.name: 'not a regular file',
            self.file('', 'empty'): 'empty',
            self.file('set x 1\n', 'tcl'): '#%Module',
            self.file('#%Module1.0\n' + '#' * (1024 * 1024), 'big'): 'larger than',
        }
        if os.getuid() != 0:
            cases[unreadable] = 'not readable'
        for path, problem in cases.items():
            with self.subTest(path=path):
                self.assertIn(problem, check_modulefile(path))


class TestInstall(unittest.TestCase):
    """install_module_files against a real release tree and modulefile directory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, 'tools_vendor')
        self.tool_dir = os.path.join(self.root, 'FOSS', 'demo')
        modules = os.path.join(self.root, 'tt', 'Modules', 'modulefiles')
        self.module_dir = os.path.join(modules, 'FOSS', 'demo')
        os.makedirs(self.tool_dir)
        os.makedirs(self.module_dir)
        self.write(os.path.join(self.module_dir, '.commonModuleFile'), TEMPLATE)
        self.own = self.write(os.path.join(self.tmp.name, 'own.tcl'), OWN)
        self.clock = 1000000000

        lib.my_globals.set_pretend(False)
        self.addCleanup(lib.my_globals.set_pretend, False)
        for item in (
            patch.object(lib.install, 'run_command', side_effect=_run),
            patch.object(lib.install, 'run_command_with_output', side_effect=_run_with_output),
            patch.object(lib.install, 'check_same_host', return_value=0),
            patch.object(lib.install, 'dest', self.root),
            patch.object(lib.install, 'module_path', modules),
            patch.object(lib.install, 'cadtools_user', getpass.getuser()),
        ):
            item.start()
        self.addCleanup(patch.stopall)
        self.group = grp.getgrgid(os.getgid()).gr_name

    @staticmethod
    def write(path, content):
        with open(path, 'w') as handle:
            handle.write(content)
        return path

    def release(self, version):
        """Create the release directory, installed after every earlier one."""
        path = os.path.join(self.tool_dir, version)
        if not os.path.isdir(path):
            os.mkdir(path)
        self.clock += 60
        os.utime(path, (self.clock, self.clock))

    def install(self, version, modulefile=None):
        self.release(version)
        self.assertEqual(install_module_files('FOSS', 'demo', version, 'localhost',
                                              group=self.group, modulefile=modulefile), 0)
        return os.path.join(self.module_dir, version)

    def read(self, path):
        with open(path) as handle:
            return handle.read()

    def test_modulefile_is_installed_and_inherited(self):
        first = self.install('1.0')
        self.assertEqual(os.readlink(first), '.commonModuleFile')

        own = self.install('2.0', modulefile=self.own)
        self.assertFalse(os.path.islink(own))
        self.assertEqual(self.read(own), OWN)
        self.assertEqual(stat.S_IMODE(os.stat(own).st_mode), 0o644)
        self.assertEqual(grp.getgrgid(os.stat(own).st_gid).gr_name, self.group)
        self.assertEqual(self.read(os.path.join(self.module_dir, '.commonModuleFile')), TEMPLATE)
        self.assertEqual(os.readlink(first), '.commonModuleFile')

        inherited = self.install('3.0')
        self.assertFalse(os.path.islink(inherited))
        self.assertTrue(os.path.samefile(inherited, own))

        # Removing one version's modulefile leaves the other's content alone.
        os.remove(own)
        self.assertEqual(self.read(inherited), OWN)

    def test_template_users_keep_a_symlink(self):
        self.install('1.0')
        self.assertEqual(os.readlink(self.install('2.0')), '.commonModuleFile')

    def test_most_recently_installed_not_highest_version(self):
        self.install('1.0')
        self.install('2.0', modulefile=self.own)
        self.release('1.0')               # 1.0 reinstalled after 2.0
        self.assertEqual(os.readlink(self.install('1.1')), '.commonModuleFile')

    def test_a_reinstall_with_modulefile_replaces_only_that_version(self):
        self.install('1.0', modulefile=self.own)
        inherited = self.install('2.0')
        other = self.write(os.path.join(self.tmp.name, 'other.tcl'), "#%Module1.0\n# other\n")
        replaced = self.install('1.0', modulefile=other)
        self.assertEqual(self.read(replaced), "#%Module1.0\n# other\n")
        self.assertEqual(self.read(inherited), OWN)

    def test_pretend_changes_nothing(self):
        self.install('1.0', modulefile=self.own)
        before = sorted(os.listdir(self.module_dir))
        lib.my_globals.set_pretend(True)
        self.install('2.0')
        self.install('3.0', modulefile=self.own)
        self.assertEqual(sorted(os.listdir(self.module_dir)), before)


if __name__ == '__main__':
    unittest.main()
