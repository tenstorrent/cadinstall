# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""install --exclude, --no-default-excludes and --force: the rsync options of the release copy."""

import getpass
import logging
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lib.install
import lib.my_globals
from lib.install import (_format_metadata_time, check_exclude_pattern, check_force_replace,
                         release_copy_options)
from lib.tool_defs import delete_time_limit, rsync_chmod, rsync_exclude_file

logging.getLogger('cadinstall').addHandler(logging.NullHandler())


def _run_with_output(command, pretend=False, log_stderr=True, log_stdout=True, force_run=False):
    if lib.my_globals.get_pretend() and not force_run:
        return 0, ""
    process = subprocess.run(command, shell=True, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True)
    return process.returncode, process.stdout.rstrip("\n")


class TestForceReplace(unittest.TestCase):
    """install --force over an existing release follows the delete rules."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.release = os.path.join(self.tmp.name, 'FOSS', 'demo', '1.0')
        lib.my_globals.set_pretend(False)
        self.addCleanup(lib.my_globals.set_pretend, False)
        for item in (patch.object(lib.install, 'run_command_with_output', side_effect=_run_with_output),
                     patch.object(lib.install, 'check_same_host', return_value=0)):
            item.start()
        self.addCleanup(patch.stopall)

    def installed(self, user=None, minutes_ago=0):
        os.makedirs(self.release)
        when = _format_metadata_time(datetime.now().astimezone() - timedelta(minutes=minutes_ago))
        with open(os.path.join(self.release, '.cadinstall.metadata'), 'w') as handle:
            handle.write("Installed by: %s\nInstall started on: %s\nInstall completed on: %s\n"
                         % (user or getpass.getuser(), when, when))

    def test_a_new_version_needs_no_check(self):
        check_force_replace(self.release, 'localhost')

    def test_installer_within_the_window_may_replace(self):
        self.installed()
        check_force_replace(self.release, 'localhost')

    def test_refused_when_delete_would_be(self):
        cases = {
            'another user': dict(user='someone-else'),
            'window expired': dict(minutes_ago=delete_time_limit + 5),
        }
        for label, kwargs in cases.items():
            with self.subTest(label):
                self.installed(**kwargs)
                with self.assertLogs('cadinstall', level='ERROR') as logs:
                    with self.assertRaises(SystemExit):
                        check_force_replace(self.release, 'localhost')
                self.assertIn('Replacing an existing version with --force', "\n".join(logs.output))
                subprocess.check_call(['rm', '-rf', self.release])

    def test_refused_without_metadata(self):
        os.makedirs(self.release)
        with self.assertRaises(SystemExit):
            check_force_replace(self.release, 'localhost')

    def test_pretend_mode_still_checks(self):
        self.installed(user='someone-else')
        lib.my_globals.set_pretend(True)
        with self.assertRaises(SystemExit):
            check_force_replace(self.release, 'localhost')


class TestReleaseCopyOptions(unittest.TestCase):

    def test_default(self):
        self.assertEqual(shlex.split(release_copy_options()),
                         ['-av', '--chmod=' + rsync_chmod, '--exclude-from=' + rsync_exclude_file])

    def test_no_default_excludes(self):
        self.assertEqual(shlex.split(release_copy_options(default_excludes=False)),
                         ['-av', '--chmod=' + rsync_chmod])

    def test_extra_patterns_stay_one_argument_each(self):
        words = shlex.split(release_copy_options(excludes=['*.log', 'docs/old notes/', "it's"]))
        self.assertEqual(words[-3:], ['--exclude=*.log', '--exclude=docs/old notes/',
                                      "--exclude=it's"])

    def test_force_deletes(self):
        self.assertEqual(shlex.split(release_copy_options(delete=True))[-1], '--delete')
        self.assertNotIn('--delete', release_copy_options())


class TestExcludePattern(unittest.TestCase):

    def test_accepted(self):
        for pattern in ('__pycache__', '*.pyc', 'tests/data/', '/build', '-x', '+x', 'a b'):
            with self.subTest(pattern=pattern):
                self.assertIsNone(check_exclude_pattern(pattern))

    def test_refused(self):
        for pattern in ('', '!', '!x', '+ x', '- x', '+,x', 'x' * 257, 'a\nb'):
            with self.subTest(pattern=pattern):
                self.assertIsNotNone(check_exclude_pattern(pattern))


if __name__ == '__main__':
    unittest.main()
