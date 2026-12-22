# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""A first install of a new vendor or tool: missing directories and no modulefile template."""

import getpass
import grp
import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lib.install
import lib.my_globals
from lib.install import (default_modulefile_template, ensure_install_tree, install_module_files,
                         write_metadata)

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


class FirstInstallTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, 'tools_vendor')
        self.modules = os.path.join(self.root, 'tt', 'Modules', 'modulefiles')
        os.makedirs(self.modules)
        os.chmod(self.root, 0o775)
        self.group = grp.getgrgid(os.getgid()).gr_name

        lib.my_globals.set_pretend(False)
        self.addCleanup(lib.my_globals.set_pretend, False)
        self.run_command = patch.object(lib.install, 'run_command', side_effect=_run).start()
        for item in (
            patch.object(lib.install, 'run_command_with_output', side_effect=_run_with_output),
            patch.object(lib.install, 'check_same_host', return_value=0),
            patch.object(lib.install, 'dest', self.root),
            patch.object(lib.install, 'module_path', self.modules),
            patch.object(lib.install, 'cadtools_user', getpass.getuser()),
        ):
            item.start()
        self.addCleanup(patch.stopall)

    def assert_install_dir(self, path):
        info = os.stat(path)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o2755, path)
        self.assertEqual(grp.getgrgid(info.st_gid).gr_name, self.group, path)


class TestEnsureInstallTree(FirstInstallTestCase):

    def test_creates_vendor_and_tool(self):
        tool = os.path.join(self.root, 'NewVendor', 'newtool')
        self.assertEqual(ensure_install_tree(tool, self.root, 'localhost', self.group), 0)
        self.assert_install_dir(os.path.dirname(tool))
        self.assert_install_dir(tool)

    def test_existing_directories_are_left_alone(self):
        vendor = os.path.join(self.root, 'FOSS')
        os.mkdir(vendor)
        os.chmod(vendor, 0o775)
        tool = os.path.join(vendor, 'newtool')
        self.assertEqual(ensure_install_tree(tool, self.root, 'localhost', self.group), 0)
        self.assertEqual(stat.S_IMODE(os.stat(vendor).st_mode), 0o775)
        self.assert_install_dir(tool)

    def test_nothing_at_or_above_the_root_is_touched(self):
        self.assertEqual(ensure_install_tree(os.path.join(self.root, 'V', 't'), self.root,
                                             'localhost', self.group), 0)
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o775)
        touched = [c[0][0] for c in self.run_command.call_args_list if 'chmod' in c[0][0]]
        self.assertEqual(len(touched), 2)

    def test_failed_chmod_is_an_error(self):
        def fail_chmod(command, pretend=False):
            return 1 if '/usr/bin/chmod' in command else _run(command)
        self.run_command.side_effect = fail_chmod
        self.assertEqual(ensure_install_tree(os.path.join(self.root, 'V', 't'), self.root,
                                             'localhost', self.group), 1)

    def test_pretend_creates_nothing(self):
        lib.my_globals.set_pretend(True)
        self.assertEqual(ensure_install_tree(os.path.join(self.root, 'V', 't'), self.root,
                                             'localhost', self.group), 0)
        self.assertFalse(os.path.exists(os.path.join(self.root, 'V')))


class TestFirstInstall(FirstInstallTestCase):

    def test_metadata_creates_vendor_and_tool(self):
        release = os.path.join(self.root, 'NewVendor', 'newtool', '1.0')
        self.assertEqual(write_metadata(release, 'localhost', datetime.now().astimezone(),
                                        group=self.group), 0)
        self.assertTrue(os.path.isfile(os.path.join(release, '.cadinstall.metadata')))
        self.assert_install_dir(os.path.dirname(release))
        self.assert_install_dir(os.path.dirname(os.path.dirname(release)))

    def test_modulefile_without_a_template(self):
        self.assertEqual(install_module_files('NewVendor', 'newtool', '1.0', 'localhost',
                                              group=self.group), 0)
        module_dir = os.path.join(self.modules, 'NewVendor', 'newtool')
        self.assert_install_dir(module_dir)
        self.assert_install_dir(os.path.dirname(module_dir))

        template = os.path.join(module_dir, '.commonModuleFile')
        self.assertEqual(stat.S_IMODE(os.stat(template).st_mode), 0o644)
        with open(template) as handle:
            self.assertEqual(handle.read(), default_modulefile_template('NewVendor', 'newtool'))
        self.assertEqual(os.readlink(os.path.join(module_dir, '1.0')), '.commonModuleFile')
        self.assertTrue(os.path.isfile(os.path.join(module_dir, '1.0')))

    def test_generated_template_is_kept_for_the_next_version(self):
        install_module_files('NewVendor', 'newtool', '1.0', 'localhost', group=self.group)
        template = os.path.join(self.modules, 'NewVendor', 'newtool', '.commonModuleFile')
        with open(template, 'w') as handle:
            handle.write('#%Module1.0\n# edited\n')
        self.assertEqual(install_module_files('NewVendor', 'newtool', '2.0', 'localhost',
                                              group=self.group), 0)
        with open(template) as handle:
            self.assertIn('# edited', handle.read())

    def test_dangling_link_is_an_error(self):
        with patch.object(lib.install, 'write_modulefile_template', return_value=0):
            self.assertNotEqual(install_module_files('NewVendor', 'newtool', '1.0', 'localhost',
                                                     group=self.group), 0)

    def test_pretend_creates_nothing(self):
        lib.my_globals.set_pretend(True)
        self.assertEqual(install_module_files('NewVendor', 'newtool', '1.0', 'localhost',
                                              group=self.group), 0)
        self.assertFalse(os.path.exists(os.path.join(self.modules, 'NewVendor')))


class TestDefaultTemplate(unittest.TestCase):

    def test_tcl_variables_are_not_escaped(self):
        text = default_modulefile_template('FOSS', 'newtool')
        self.assertTrue(text.startswith('#%Module'))
        self.assertNotIn('\\$', text)
        for placeholder in ('@TOOL@', '@VENDOR@', '@BASEDIR@'):
            self.assertNotIn(placeholder, text)
        self.assertIn('set baseDir     "%s/FOSS/newtool"' % lib.install.dest, text)
        self.assertIn('set installDir  "$baseDir/$version"', text)
        self.assertIn('prepend-path PATH "$installDir/bin"', text)


if __name__ == '__main__':
    unittest.main()
