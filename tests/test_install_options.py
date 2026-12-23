# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""install --exclude, --no-default-excludes and --force: the rsync options of the release copy."""

import os
import shlex
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.install import check_exclude_pattern, release_copy_options
from lib.tool_defs import rsync_chmod, rsync_exclude_file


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
