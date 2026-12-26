# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""When commands for the publish host may skip ssh."""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lib.utils
from lib.tool_defs import cadtools_user

HOST = 'publish.example.com'


class TestCheckSameHost(unittest.TestCase):
    """The setuid helper keeps the caller's groups; only ssh gives a command cadtools' own groups."""

    def check(self, mode, user, dest_host=HOST):
        with patch('socket.getfqdn', return_value=HOST), \
             patch.object(lib.utils, 'get_execution_mode', return_value=mode), \
             patch.object(lib.utils.pwd, 'getpwuid') as getpwuid:
            getpwuid.return_value.pw_name = user
            return lib.utils.check_same_host(dest_host)

    def test_setuid_caller_on_the_publish_host_uses_ssh(self):
        self.assertEqual(self.check('setuid', 'someuser'), 1)

    def test_cadtools_on_the_publish_host_runs_locally(self):
        self.assertEqual(self.check('setuid', cadtools_user), 0)

    def test_listener_on_the_publish_host_runs_locally(self):
        self.assertEqual(self.check('listener', 'someuser'), 0)

    def test_another_host_always_uses_ssh(self):
        for user in ('someuser', cadtools_user):
            self.assertEqual(self.check('setuid', user, 'other.example.com'), 1)


if __name__ == '__main__':
    unittest.main()
