# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Tests for the setuid helper, src/sudo.c.

Three unprivileged builds are used; none of them is setuid:

  * a dry-run build (-DCADINSTALL_SUDO_DRY_RUN) that prints the command it
    would run. cadinstall's own Python functions are driven through it, so a
    change to a command in lib/ that the helper would refuse fails here.
  * a live build whose managed root is a temporary directory, to check what
    really lands on disk.
  * a build with post-exec support compiled out.
"""

import contextlib
import getpass
import grp
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, 'src'))

import gen_post_exec_check  # noqa: E402
import lib.executor  # noqa: E402
import lib.install  # noqa: E402
import lib.my_globals  # noqa: E402
import lib.post_exec  # noqa: E402
import lib.utils  # noqa: E402

logging.getLogger('cadinstall').addHandler(logging.NullHandler())

SOURCE = os.path.join(REPO, 'src', 'sudo.c')
EXCLUDE_LIST = os.path.realpath(os.path.join(REPO, 'etc', 'rsync_exclude_list.txt'))
CFLAGS = [
    '-O2', '-Wall', '-Wextra', '-Werror', '-D_FORTIFY_SOURCE=2', '-fstack-protector-strong',
    '-fPIE', '-pie', '-Wl,-z,relro,-z,now',
]

HOST = 'yyz2-nfspublish.yyz2.tenstorrent.com'
ROOT = '/tools_vendor'
RELEASE = ROOT + '/FOSS/demo/1.0'
MODULES = ROOT + '/tt/Modules/modulefiles'
SSH = '/usr/bin/ssh'
RSYNC = '/usr/bin/rsync'
TREE_CHMOD = '--chmod=a=rX,u+w,Dg+s,Fu-s,Fg-s'


def _build(tree, *defines):
    """Build the helper as <tree>/bin/.sudo with the exclude list beside it, as installed."""
    os.makedirs(os.path.join(tree, 'bin'))
    os.makedirs(os.path.join(tree, 'etc'))
    os.symlink(EXCLUDE_LIST, os.path.join(tree, 'etc', 'rsync_exclude_list.txt'))
    helper = os.path.join(tree, 'bin', '.sudo')
    subprocess.check_call(['gcc'] + CFLAGS + list(defines) + ['-o', helper, SOURCE])
    return helper


@unittest.skipUnless(shutil.which('gcc'), "gcc is needed to build src/sudo.c")
class HelperTestCase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix='cadinstall-sudo-test.', dir='/tmp'))
        cls.dry = _build(os.path.join(cls.tmp, 'dry'), '-DCADINSTALL_SUDO_DRY_RUN')
        cls.live_root = os.path.join(cls.tmp, 'root')
        os.mkdir(cls.live_root)
        cls.live = _build(os.path.join(cls.tmp, 'live'), '-DMANAGED_ROOT="%s"' % cls.live_root,
                          '-DINSTALL_OWNER="%s"' % getpass.getuser())
        cls.no_post_exec = _build(os.path.join(cls.tmp, 'nopx'), '-DCADINSTALL_SUDO_DRY_RUN',
                                  '-DCADINSTALL_SUDO_NO_POST_EXEC')

        # A small source tree to install.
        cls.src = os.path.join(cls.tmp, 'src')
        os.makedirs(os.path.join(cls.src, 'bin'))
        with open(os.path.join(cls.src, 'bin', 'tool'), 'w') as handle:
            handle.write('#!/bin/sh\n')
        os.chmod(os.path.join(cls.src, 'bin', 'tool'), 0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_helper(self, *args, **kwargs):
        helper = kwargs.pop('helper', None) or self.dry
        return subprocess.run([helper] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, **kwargs)

    def allowed(self, *args, **kwargs):
        """Run the dry-run helper; return (cwd, argv) of the command it would run."""
        result = self.run_helper(*args, **kwargs)
        self.assertEqual(result.returncode, 0, "%r was refused: %s" % (args, result.stderr))
        lines = result.stdout.splitlines()
        self.assertTrue(lines[0].startswith('CWD '))
        return lines[0][4:], [line[4:] for line in lines[1:]]

    def refused(self, *args, **kwargs):
        result = self.run_helper(*args, **kwargs)
        self.assertEqual(result.returncode, 1, "%r was not refused: %s" % (args, result.stdout))
        self.assertIn('refused', result.stderr)
        self.assertEqual(result.stdout, '')
        return result.stderr


class TestCadinstallCommandsAreAccepted(HelperTestCase):
    """Every command cadinstall builds must pass through the helper unchanged in meaning."""

    def setUp(self):
        self._saved = (lib.executor._execution_mode, lib.executor._sudo_path,
                       lib.my_globals.get_pretend(), lib.my_globals.get_force())
        lib.executor._execution_mode = 'setuid'
        lib.executor._sudo_path = self.dry
        lib.my_globals.set_pretend(False)
        lib.my_globals.set_force(False)

    def tearDown(self):
        lib.executor._execution_mode, lib.executor._sudo_path = self._saved[:2]
        lib.my_globals.set_pretend(self._saved[2])
        lib.my_globals.set_force(self._saved[3])

    @contextlib.contextmanager
    def through_helper(self, same_host=False, canned=()):
        """
        Route run_command / run_command_with_output through the dry-run helper.

        Yields the list of (command, exit status). ``canned`` supplies the
        output a real host would have produced, as (substring of the command,
        output) pairs, for callers that parse it.
        """
        calls = []
        real_run = lib.utils.run_command
        real_run_with_output = lib.utils.run_command_with_output

        def run(command, *args, **kwargs):
            status = real_run(command, *args, **kwargs)
            calls.append((command, status))
            return status

        def run_with_output(command, *args, **kwargs):
            status, output = real_run_with_output(command, *args, **kwargs)
            calls.append((command, status))
            for needle, text in canned:
                if needle in command:
                    return status, text
            return status, output

        def check_same_host(host):
            return 0 if same_host else 1

        with contextlib.ExitStack() as stack:
            for module in (lib.install, lib.post_exec, lib.utils):
                stack.enter_context(patch.object(module, 'check_same_host', check_same_host))
                stack.enter_context(patch.object(module, 'run_command_with_output', run_with_output))
            for module in (lib.install, lib.post_exec):
                stack.enter_context(patch.object(module, 'run_command', run))
            yield calls

    def assert_all_accepted(self, calls, at_least):
        self.assertGreaterEqual(len(calls), at_least)
        for command, status in calls:
            self.assertEqual(status, 0, "the helper refused a cadinstall command: %s" % command)

    def _install(self, same_host):
        started = datetime.now().astimezone()
        with self.through_helper(same_host=same_host) as calls:
            self.assertTrue(lib.install.check_tmpdir_access())
            self.assertTrue(lib.install.check_install_permissions(RELEASE, HOST))
            self.assertTrue(lib.install.check_module_permissions('FOSS', 'demo', HOST))
            self.assertEqual(lib.install.write_metadata(RELEASE, HOST, started), 0)
            lib.install.install_tool('FOSS', 'demo', '1.0', self.src, 'domain users', HOST, RELEASE)
            self.assertEqual(lib.install.create_link(ROOT, 'FOSS', 'demo', '1.0', 'latest', HOST), 0)
            self.assertEqual(lib.install.install_module_files('FOSS', 'demo', '1.0', HOST), 0)
            self.assertEqual(
                lib.install.write_metadata(RELEASE, HOST, started, completed_on=datetime.now().astimezone()), 0)
        return calls

    def test_install_to_a_remote_host(self):
        calls = self._install(same_host=False)
        self.assert_all_accepted(calls, at_least=18)
        self.assertTrue(any('--rsync-path=' in command for command, _ in calls))

    def test_install_on_the_publish_host_itself(self):
        calls = self._install(same_host=True)
        self.assert_all_accepted(calls, at_least=18)
        self.assertFalse(any(SSH in command for command, _ in calls))

    def test_modulefile_links_to_the_dot_template(self):
        for same_host in (False, True):
            with self.through_helper(same_host=same_host) as calls:
                self.assertEqual(lib.install.install_module_files('FOSS', 'demo', '1.0', HOST), 0)
            self.assert_all_accepted(calls, at_least=4)
            self.assertTrue(any('/usr/bin/ln -sfn .commonModuleFile' in command
                                for command, _ in calls))

    def test_first_install_commands(self):
        """A brand-new vendor/tool: every directory is missing and there is no template."""
        started = datetime.now().astimezone()
        for same_host in (False, True):
            with patch.object(lib.install, '_directory_exists', return_value=False), \
                    patch.object(lib.install, 'find_modulefile_template', return_value=None):
                with self.through_helper(same_host=same_host) as calls:
                    self.assertEqual(lib.install.write_metadata(RELEASE, HOST, started,
                                                                group='domain users'), 0)
                    self.assertEqual(lib.install.install_module_files(
                        'FOSS', 'demo', '1.0', HOST, group='domain users'), 0)
            self.assert_all_accepted(calls, at_least=14)
            commands = [command for command, _ in calls]
            for directory in (ROOT + '/FOSS', ROOT + '/FOSS/demo',
                              MODULES + '/FOSS', MODULES + '/FOSS/demo'):
                ends_here = re.escape(directory) + r"(?![\w/])"
                for operation in ('/usr/bin/chmod 2755 ', '/usr/bin/chown -h '):
                    self.assertTrue(any(operation in c and re.search(ends_here, c)
                                        for c in commands), operation + directory)
            self.assertTrue(any('/usr/bin/rsync -avp' in c and '.commonModuleFile' in c
                                for c in commands))
            self.assertTrue(any('/bin/test -e ' + MODULES + '/FOSS/demo/1.0' in c for c in commands))

    def test_release_copy_options(self):
        for same_host in (False, True):
            for default_excludes in (True, False):
                lib.my_globals.set_force(True)
                with self.through_helper(same_host=same_host) as calls:
                    lib.install.install_tool('FOSS', 'demo', '1.0', self.src, 'domain users', HOST,
                                             RELEASE, excludes=['*.log', 'tests/data/', 'a b'],
                                             default_excludes=default_excludes)
                self.assert_all_accepted(calls, at_least=3)
                copy = [c for c, _ in calls if c.startswith('/usr/bin/rsync -av ')]
                self.assertEqual(len(copy), 1)
                self.assertIn('--delete', copy[0])
                self.assertIn("--exclude='a b'", copy[0])
                self.assertEqual('--exclude-from=' in copy[0], default_excludes)

    def test_version_modulefile_commands(self):
        modulefile = os.path.join(tempfile.mkdtemp(dir=self.tmp), 'demo.tcl')
        with open(modulefile, 'w') as handle:
            handle.write('#%Module1.0\n')
        canned = (
            ('/usr/bin/find %s/FOSS/demo ' % ROOT, 'd\t1.0\t\t100.0\nd\t2.0\t\t200.0\n'),
            ('/usr/bin/find %s/FOSS/demo ' % MODULES,
             'l\t1.0\t.commonModuleFile\t100.0\nf\t2.0\t\t200.0\nf\t.commonModuleFile\t\t1.0\n'),
        )
        for same_host in (False, True):
            with self.through_helper(same_host=same_host, canned=canned) as calls:
                self.assertEqual(lib.install.install_module_files(
                    'FOSS', 'demo', '2.0', HOST, group='domain users', modulefile=modulefile), 0)
                self.assertEqual(lib.install.install_module_files(
                    'FOSS', 'demo', '3.0', HOST, group='domain users'), 0)
            self.assert_all_accepted(calls, at_least=8)
            commands = [command for command, _ in calls]
            self.assertTrue(any('/usr/bin/rsync -avp' in c and c.endswith(MODULES + '/FOSS/demo/2.0')
                                for c in commands))
            self.assertTrue(any('/usr/bin/ln -f %s/FOSS/demo/2.0 %s/FOSS/demo/3.0' % (MODULES, MODULES)
                                in c for c in commands))

    def test_precheck_queries(self):
        with self.through_helper() as calls:
            lib.utils.get_available_space(ROOT + '/FOSS', HOST)
            lib.utils.check_dest(RELEASE, HOST)
        self.assert_all_accepted(calls, at_least=2)

    def _delete(self, module_listing):
        if not hasattr(lib.install, 'check_delete'):
            self.skipTest("lib/install.py does not have the check-then-delete flow")
        metadata = "Installed by: %s\nInstall started on: %s\n" % (
            getpass.getuser(), lib.install._format_metadata_time(datetime.now().astimezone()))
        canned = (
            ('.cadinstall.metadata', metadata),
            ('modulefiles', module_listing),
            ('-printf', "d\t1.0\t\t1.0\nd\t2.0\t\t2.0\nl\tlatest\t./1.0\t3.0\n"),
        )
        with self.through_helper(canned=canned) as calls:
            plan = lib.install.check_delete('FOSS', 'demo', '1.0', HOST, RELEASE, remove_links=True)
            self.assertEqual(plan.links, ['latest'])
            lib.install.execute_delete(plan)
        return plan, calls

    def test_delete_repoints_symlinked_modulefiles(self):
        plan, calls = self._delete("l\t1.0\tcommonModuleFile\t1.0\nl\tlatest\t1.0\t1.0\n"
                                   "l\tstable\t./1.0\t1.0\n")
        self.assertIn(('stable', 'symlink', 'commonModuleFile'), plan.module_changes)
        self.assertIn(('latest', 'remove', None), plan.module_changes)
        self.assert_all_accepted(calls, at_least=9)
        self.assertTrue(any('/usr/bin/ln -sfn' in command for command, _ in calls))

    def test_delete_hard_links_regular_modulefiles(self):
        plan, calls = self._delete("f\t1.0\t\t1.0\nl\tstable\t1.0\t1.0\n")
        self.assertIn(('stable', 'hardlink', None), plan.module_changes)
        self.assert_all_accepted(calls, at_least=8)
        self.assertTrue(any('/usr/bin/ln -f' in command for command, _ in calls))

    def test_addlink_commands(self):
        link = ROOT + '/FOSS/demo/latest'
        with self.through_helper() as calls:
            lib.install.run_command("/usr/bin/ssh %s /bin/test -d %s" % (HOST, RELEASE))
            lib.install.run_command(
                "/usr/bin/ssh %s '/bin/test -d %s && ! /bin/test -L %s'" % (HOST, link, link))
            lib.install.run_command_with_output("/usr/bin/ssh %s /bin/readlink %s" % (HOST, link))
        self.assert_all_accepted(calls, at_least=3)
        # Locally the shell runs the two tests as separate helper calls.
        self.allowed('/bin/test', '-d', link)
        self.allowed('/bin/test', '-L', link)

    def test_post_exec_on_a_remote_host(self):
        script = os.path.join(self.src, lib.post_exec.POST_EXEC_FILENAME)
        with open(script, 'w') as handle:
            handle.write("sudo /usr/bin/chown -R svc_user:svc_grp ./\n"
                         "sudo /usr/bin/chmod 4750 ./bin/tool\n"
                         "sudo /usr/bin/chgrp svc_grp ./bin/*\n")
        try:
            plan = lib.post_exec.validate_post_exec(self.src)
            with self.through_helper(canned=(('/usr/bin/python3', './bin/tool\n'),)) as calls:
                lib.post_exec.execute_post_exec(plan, RELEASE, HOST)
        finally:
            os.remove(script)
        self.assert_all_accepted(calls, at_least=6)

    def test_executor_self_test(self):
        self.assertEqual(self.allowed('/usr/bin/whoami')[1], ['/usr/bin/whoami'])


class TestWhatTheHelperRuns(HelperTestCase):
    """The command line the helper builds, not just whether it says yes."""

    def test_remote_command_is_requoted(self):
        _, argv = self.allowed(SSH, HOST, "/usr/bin/chown -R 'cadtools:domain users' " + RELEASE)
        self.assertEqual(argv, [SSH, HOST, "/usr/bin/chown -R 'cadtools:domain users' " + RELEASE])

    def test_remote_words_split_by_the_local_shell_are_joined(self):
        _, argv = self.allowed(SSH, HOST, '/usr/bin/find', RELEASE, '-type', 'd', '-exec',
                               '/usr/bin/chmod', '2755', '{}', '+')
        self.assertEqual(
            argv[2], "/usr/bin/find %s -type d -exec /usr/bin/chmod 2755 '{}' +" % RELEASE)

    def test_and_and_not_are_the_only_operators(self):
        link = ROOT + '/FOSS/demo/latest'
        _, argv = self.allowed(SSH, HOST, '/bin/test -d %s && ! /bin/test -L %s' % (link, link))
        self.assertEqual(argv[2], '/bin/test -d %s && ! /bin/test -L %s' % (link, link))

    def test_nested_helper_in_local_find_is_dropped(self):
        _, argv = self.allowed('/usr/bin/find', RELEASE, '-type', 'd', '-exec', self.dry,
                               '/usr/bin/chmod', '2755', '{}', '+')
        self.assertEqual(argv, ['/usr/bin/find', RELEASE, '-type', 'd', '-exec',
                                '/usr/bin/chmod', '2755', '{}', '+'])

    def test_template_copy_never_overwrites(self):
        staged = os.path.join(tempfile.mkdtemp(prefix='stage.', dir=self.tmp), '.commonModuleFile')
        with open(staged, 'w') as handle:
            handle.write('#%Module1.0\n')
        template = MODULES + '/FOSS/demo/.commonModuleFile'
        _, argv = self.allowed(RSYNC, '-avp', staged, '%s:%s' % (HOST, template))
        self.assertEqual(argv[:3], [RSYNC, '-avp', '--ignore-existing'])
        self.assertEqual(argv[-1], '%s:%s' % (HOST, template))

    def test_release_copy_is_rebuilt_with_fixed_options(self):
        cwd, argv = self.allowed(
            RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--exclude-from=' + EXCLUDE_LIST,
            '--chown=cadtools:cadtools', self.src + '/', RELEASE + '/')
        self.assertEqual(cwd, self.src)
        self.assertEqual(argv, [
            RSYNC, '-av', TREE_CHMOD, '--exclude=/.cadinstall.metadata',
            '--exclude-from=' + EXCLUDE_LIST, '--chown=cadtools:cadtools', '--', './',
            RELEASE + '/'])

    def test_metadata_exclude_comes_before_the_callers_rules(self):
        _, argv = self.allowed(
            RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--delete', '--exclude=*.log',
            '--exclude=tests/data/', '--chown=cadtools:cadtools', self.src + '/', RELEASE + '/')
        self.assertEqual(argv, [
            RSYNC, '-av', TREE_CHMOD, '--exclude=/.cadinstall.metadata', '--exclude=*.log',
            '--exclude=tests/data/', '--delete', '--chown=cadtools:cadtools', '--', './',
            RELEASE + '/'])

    def test_remote_release_copy_keeps_the_checked_rsync_path(self):
        rsync_path = '/usr/bin/mkdir -p %s && /usr/bin/chmod 2755 %s && /usr/bin/rsync' % (
            RELEASE, RELEASE)
        _, argv = self.allowed(
            RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--exclude-from=' + EXCLUDE_LIST,
            '--chown=cadtools:cadtools', '--rsync-path=' + rsync_path, self.src + '/',
            '%s:%s/' % (HOST, RELEASE))
        self.assertIn('--rsync-path=' + rsync_path, argv)
        self.assertEqual(argv[-3:], ['--', './', '%s:%s/' % (HOST, RELEASE)])


class TestAbuseIsRefused(HelperTestCase):

    def _rsync_copy(self, *extra, **kwargs):
        src = kwargs.get('src', self.src + '/')
        dest = kwargs.get('dest', RELEASE + '/')
        return (RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--exclude-from=' + EXCLUDE_LIST,
                '--chown=cadtools:cadtools') + extra + (src, dest)

    def test_the_reported_exploit(self):
        self.assertIn('not an allowed destination', self.refused(SSH, 'localhost'))

    def test_ssh(self):
        cases = [
            (SSH, HOST),                                            # interactive login
            (SSH, 'localhost', '/bin/test', '-d', ROOT),
            (SSH, '-o', 'ProxyCommand=/bin/sh', HOST, '/bin/test', '-d', ROOT),
            (SSH, '-F', '/tmp/config', HOST, '/bin/test', '-d', ROOT),
            (SSH, HOST, '-t', '/bin/bash'),
            (SSH, HOST, '/bin/bash'),
            (SSH, HOST, '/bin/sh', '-c', 'id'),
            (SSH, HOST, '/usr/bin/id'),
            (SSH, HOST, '/usr/bin/rsync --server -e.LsfxC . /tmp'),
            (SSH, HOST, '/bin/test', '-d', '/etc/shadow'),
            (SSH, HOST, '/bin/cat', '/home/cadtools/.ssh/id_rsa'),
            (SSH, HOST, '/bin/cat', RELEASE + '/bin/tool'),
            (SSH, HOST, '/usr/bin/mkdir -p %s; /bin/sh' % RELEASE),
            (SSH, HOST, '/usr/bin/mkdir -p %s | /bin/sh' % RELEASE),
            (SSH, HOST, '/usr/bin/mkdir -p %s || /bin/sh' % RELEASE),
            (SSH, HOST, '/usr/bin/mkdir -p %s & /bin/sh' % RELEASE),
            (SSH, HOST, '/usr/bin/mkdir -p %s > /etc/passwd' % RELEASE),
            (SSH, HOST, '/usr/bin/mkdir -p $(id)'),
            (SSH, HOST, '/usr/bin/mkdir -p `id`'),
            (SSH, HOST, '/usr/bin/mkdir -p "%s/$HOME"' % ROOT),
            (SSH, HOST, '/usr/bin/mkdir -p %s\n/bin/sh' % RELEASE),
            (SSH, HOST, "/usr/bin/mkdir -p '%s" % RELEASE),          # unterminated quote
            (SSH, HOST, '/usr/bin/mkdir -p ~cadtools/.ssh'),
            (SSH, HOST, '/usr/bin/mkdir -p %s/*' % ROOT),
            (SSH, HOST, '! !', '/bin/test -d ' + ROOT),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)

    def test_post_exec_commands(self):
        launcher, payload = gen_post_exec_check.capture()
        good = ['/usr/bin/python3', '-c', launcher, payload, RELEASE, './bin/tool', 'chmod', '0']
        quote = lib.post_exec.shlex.quote
        self.allowed(SSH, HOST, ' '.join(quote(word) for word in good))

        other_script = list(good)
        other_script[3] = 'aW1wb3J0IG9zCg=='
        cases = [
            ' '.join(quote(word) for word in other_script),
            "/usr/bin/python3 -c 'import os'",
            '/usr/bin/python3 /tmp/x.py',
            '/usr/bin/sudo /bin/sh',
            '/usr/bin/sudo -n /bin/sh',
            '/usr/bin/sudo -n /usr/bin/chmod 4755 /usr/bin/bash',
            '/usr/bin/sudo -n /usr/bin/chmod u+s %s/bin/tool' % RELEASE,
            '/usr/bin/sudo -n /usr/bin/chmod 755 %s/FOSS/demo' % ROOT,
            '/usr/bin/sudo -n /usr/bin/chmod 755 %s/../../../../etc/passwd' % RELEASE,
            '/usr/bin/sudo -n /usr/bin/chown -R root %s' % RELEASE,          # no -h
            '/usr/bin/sudo -n /usr/bin/chown -h root:root:x %s' % RELEASE,
            '/usr/bin/sudo -n /usr/bin/chown -h --reference=/bin/sh %s' % RELEASE,
            '/usr/bin/sudo -u root -n /usr/bin/chmod 755 %s' % RELEASE,
            ' '.join(quote(word) for word in good[:4] + [MODULES] + good[5:]),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(SSH, HOST, case)

    def test_post_exec_dot_files(self):
        launcher, payload = gen_post_exec_check.capture()
        quote = lib.post_exec.shlex.quote

        def check(relpath):
            return ' '.join(quote(word) for word in
                            ['/usr/bin/python3', '-c', launcher, payload, RELEASE, relpath, 'chmod', '0'])

        for relpath in ('./bin/.sudo', './.hidden', './.config/tool.cfg', './bin/...x'):
            with self.subTest(relpath=relpath):
                self.allowed(SSH, HOST, check(relpath))
        self.allowed(SSH, HOST, '/usr/bin/sudo -n /usr/bin/chmod 4755 %s/bin/.sudo' % RELEASE)
        self.allowed(SSH, HOST, '/usr/bin/sudo -n /usr/bin/chown -h cadtools:vendor_tools %s/bin/.sudo'
                     % RELEASE)

        for relpath in ('./.', './..', './bin/.', './bin/..', './../x', './.*', './bin/.s?do',
                        './.cadinstall.metadata', './.cadinstall.post-exec.sh', './bin/.cadinstallx'):
            with self.subTest(relpath=relpath):
                self.refused(SSH, HOST, check(relpath))
        for target in ('.cadinstall.metadata', 'sub/.cadinstall.post-exec.sh'):
            with self.subTest(target=target):
                self.refused(SSH, HOST, '/usr/bin/sudo -n /usr/bin/chmod 644 %s/%s' % (RELEASE, target))
                self.refused(SSH, HOST, '/usr/bin/sudo -n /usr/bin/chown -h cadtools %s/%s'
                             % (RELEASE, target))

    def test_post_exec_can_be_compiled_out(self):
        self.refused(SSH, HOST, '/usr/bin/sudo -n /usr/bin/chmod 755 ' + RELEASE,
                     helper=self.no_post_exec)
        self.allowed(SSH, HOST, '/usr/bin/mkdir -p ' + RELEASE, helper=self.no_post_exec)

    def test_rsync(self):
        home = os.path.expanduser('~')
        rsync_path = '--rsync-path=/usr/bin/mkdir -p %s && /usr/bin/chmod 2755 %s && /usr/bin/rsync'
        cases = [
            self._rsync_copy('-e', '/bin/sh'),
            self._rsync_copy('--rsh=/bin/sh'),
            self._rsync_copy('--files-from=/etc/passwd'),
            self._rsync_copy('--copy-links'),
            self._rsync_copy('--chmod=u+s'),
            self._rsync_copy('--rsync-path=/bin/sh'),                 # local destination
            self._rsync_copy(rsync_path % (RELEASE, RELEASE) + ' && /bin/sh',
                             dest='%s:%s/' % (HOST, RELEASE)),
            self._rsync_copy(rsync_path % (ROOT + '/FOSS/other/1.0', RELEASE),
                             dest='%s:%s/' % (HOST, RELEASE)),
            self._rsync_copy((rsync_path % (RELEASE, RELEASE)).replace('2755', '4755'),
                             dest='%s:%s/' % (HOST, RELEASE)),
            self._rsync_copy(self.src + '/'),                          # two sources
            self._rsync_copy(src=HOST + ':/etc/'),                     # remote source
            self._rsync_copy(src='/'),
            self._rsync_copy(src=home + '/'),
            self._rsync_copy(src=os.path.dirname(home) + '/'),
            self._rsync_copy(dest='localhost:%s/' % RELEASE),
            self._rsync_copy(dest='%s::module/' % HOST),
            self._rsync_copy(dest='/home/cadtools/.ssh/'),
            self._rsync_copy(dest=ROOT + '/'),
            self._rsync_copy(dest=ROOT + '/FOSS/demo/'),
            self._rsync_copy(dest=RELEASE + '/bin/'),
            self._rsync_copy(dest=RELEASE),                            # no trailing slash
            self._rsync_copy(dest=ROOT + '/FOSS/demo/../../../etc/'),
            (RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--exclude-from=/etc/passwd',
             '--chown=cadtools:cadtools', self.src + '/', RELEASE + '/'),
            (RSYNC, '-avz', self.src + '/', RELEASE + '/'),
            (RSYNC, '-av', self.src + '/', RELEASE + '/'),             # options missing
            (RSYNC, '-rptv', '/etc/ssh', ROOT + '/FOSS/demo/'),        # not the caller's staging
            (RSYNC, '-rptv', self.src, RELEASE + '/'),
            (RSYNC, '-avp', '/etc/passwd', RELEASE + '/.cadinstall.metadata'),
            (RSYNC, '-avp', self.src + '/bin/tool', RELEASE + '/bin/tool'),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)

    def test_local_commands(self):
        cases = [
            ('/bin/sh',), ('/bin/bash', '-c', 'id'), ('/usr/bin/env', 'sh'), ('ssh', 'localhost'),
            ('/usr/bin/../bin/sh',), ('/usr/bin/python3', '-c', 'import os'),
            ('/usr/bin/id', '-a'),
            ('/bin/cat', RELEASE + '/.cadinstall.metadata'),          # remote only
            ('/bin/test', '-x', ROOT), ('/bin/test', '-d', 'relative'),
            ('/usr/bin/mkdir', '-p', '/tmp/x'), ('/usr/bin/mkdir', '-m', '777', RELEASE),
            ('/usr/bin/mkdir', '-p', RELEASE + '/sub'), ('/usr/bin/mkdir', '-p', ROOT + '/FOSS'),
            ('/usr/bin/chmod', '4755', RELEASE), ('/usr/bin/chmod', '2777', RELEASE),
            ('/usr/bin/chmod', '1755', RELEASE), ('/usr/bin/chmod', 'u+s', RELEASE),
            ('/usr/bin/chmod', '2755', RELEASE + '/bin/tool'),
            ('/usr/bin/chmod', '-R', 'a+rwX', RELEASE),
            ('/usr/bin/chown', '-R', 'cadtools:cadtools', '/etc'),
            ('/usr/bin/chown', '-R', '--reference=/bin/sh', RELEASE),
            ('/usr/bin/find', RELEASE, '-type', 'd', '-exec', '/bin/sh', '-c', 'id', '{}', '+'),
            ('/usr/bin/find', RELEASE, '-type', 'd', '-exec', '/tmp/other', '/usr/bin/chmod',
             '2755', '{}', '+'),
            ('/usr/bin/find', RELEASE, '-delete'),
            ('/usr/bin/find', ROOT + '/FOSS/demo', '-mindepth', '1', '-maxdepth', '1', '-printf',
             '%p\\n'),
            ('/usr/bin/find', '/home', '-mindepth', '1', '-maxdepth', '1', '-printf',
             '%y\\t%f\\t%l\\t%T@\\n'),
            ('/usr/bin/ln', '-s', '/bin/sh', RELEASE),
            ('/usr/bin/ln', '-sfT', '/etc/passwd', ROOT + '/FOSS/demo/latest'),
            ('/usr/bin/ln', '-sfT', './../../x', ROOT + '/FOSS/demo/latest'),
            ('/usr/bin/ln', '-sfn', '/home/cadtools/.ssh', MODULES + '/FOSS/demo/latest'),
            ('/usr/bin/ln', '-sfn', '../x', MODULES + '/FOSS/demo/latest'),
            ('/usr/bin/ln', '-f', '/etc/passwd', MODULES + '/FOSS/demo/latest'),
            ('/usr/bin/ln', '-f', MODULES + '/FOSS/other/1.0', MODULES + '/FOSS/demo/latest'),
            ('/usr/bin/rm', '-rf', '/'), ('/usr/bin/rm', '-rf', ROOT),
            ('/usr/bin/rm', '-rf', ROOT + '/FOSS'), ('/usr/bin/rm', '-rf', ROOT + '/FOSS/demo'),
            ('/usr/bin/rm', '-rf', RELEASE + '/'), ('/usr/bin/rm', '-rf', ROOT + '/FOSS/demo/..'),
            ('/usr/bin/rm', '-rf', RELEASE, '/etc'), ('/usr/bin/rm', '-rf', '--', RELEASE),
            ('/usr/bin/rm', '-rf', ROOT + '/FOSS/demo/-rf'),
            ('/usr/bin/df', '-B1', '/home'), ('/usr/bin/ls', '-lR', RELEASE),
            ('/usr/bin/mkdir', '-p', RELEASE + '\x07'),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)

    def test_first_install_rules_are_narrow(self):
        staged = os.path.join(tempfile.mkdtemp(prefix='stage.', dir=self.tmp), '.commonModuleFile')
        with open(staged, 'w') as handle:
            handle.write('#%Module1.0\n')
        template = MODULES + '/FOSS/demo/.commonModuleFile'
        cases = [
            ('/usr/bin/chmod', '755', ROOT + '/FOSS'),                  # only 2755
            ('/usr/bin/chmod', '0700', ROOT + '/FOSS/demo'),
            ('/usr/bin/chmod', '2755', ROOT),
            ('/usr/bin/chmod', '2755', ROOT + '/tt'),                   # leads to the module root
            ('/usr/bin/chmod', '2755', ROOT + '/tt/Modules'),
            ('/usr/bin/chmod', '2755', MODULES + '/FOSS/demo/1.0'),
            ('/usr/bin/chmod', '2755', template),
            ('/usr/bin/chown', 'cadtools:cadtools', ROOT + '/FOSS'),   # no -h
            ('/usr/bin/chown', '-h', 'someone:cadtools', ROOT + '/FOSS'),   # only cadtools
            ('/usr/bin/chown', '-h', 'someone:cadtools', template),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', ROOT),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', ROOT + '/tt'),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', RELEASE),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', MODULES + '/FOSS/demo/1.0/x'),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', '/etc'),
            ('/usr/bin/chown', '-h', '--reference=/bin/sh', ROOT + '/FOSS'),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', ROOT + '/FOSS', ROOT + '/x'),
            (RSYNC, '-avp', staged, MODULES + '/FOSS/demo/commonModuleFile'),
            (RSYNC, '-avp', staged, MODULES + '/FOSS/demo/'),
            (RSYNC, '-avp', '/etc/passwd', template),                   # not the caller's staging
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)

    def test_exclude_and_delete(self):
        cases = [
            self._rsync_copy('--exclude=!'),                 # clears the metadata exclude
            self._rsync_copy('--exclude=!foo'),
            self._rsync_copy('--exclude=+ /.cadinstall.metadata'),
            self._rsync_copy('--exclude=- x'),
            self._rsync_copy('--exclude=+,x'),
            self._rsync_copy('--exclude='),
            self._rsync_copy('--exclude=' + 'x' * 257),
            self._rsync_copy(*['--exclude=p%d' % i for i in range(33)]),
            self._rsync_copy('--delete', '--delete'),
            self._rsync_copy('--delete-excluded'),
            self._rsync_copy('--del'),
            (RSYNC, '-rptv', '--delete', self.src, ROOT + '/FOSS/demo/'),
            (RSYNC, '-avp', '--exclude=x', self.src + '/bin/tool', RELEASE + '/.cadinstall.metadata'),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)
        self.allowed(*self._rsync_copy(*['--exclude=p%d' % i for i in range(32)]))
        self.allowed(RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--chown=cadtools:cadtools',
                     self.src + '/', RELEASE + '/')                # no default exclude list

    def test_version_modulefile_rules_are_narrow(self):
        staged = os.path.join(tempfile.mkdtemp(prefix='stage.', dir=self.tmp), '2.0')
        with open(staged, 'w') as handle:
            handle.write('#%Module1.0\n')
        big = os.path.join(os.path.dirname(staged), '3.0')
        with open(big, 'w') as handle:
            handle.write('#' * (1024 * 1024 + 1))
        listing = ('-mindepth', '1', '-maxdepth', '1', '-printf')
        cases = [
            (RSYNC, '-avp', staged, MODULES + '/FOSS/demo/commonModuleFile'),
            (RSYNC, '-avp', staged, MODULES + '/FOSS/demo'),
            (RSYNC, '-avp', staged, MODULES + '/FOSS/demo/2.0/'),
            (RSYNC, '-avp', staged, MODULES + '/FOSS/demo/2.0/x'),
            (RSYNC, '-avp', big, MODULES + '/FOSS/demo/3.0'),            # over 1 MiB
            ('/usr/bin/chown', '-h', 'someone:cadtools', MODULES + '/FOSS/demo/2.0'),
            ('/usr/bin/find', ROOT + '/FOSS/demo') + listing + ('%y\\t%f\\t%l\\n',),
            ('/usr/bin/find', ROOT + '/FOSS/demo') + listing + ('%y\\t%f\\t%l\\t%T@\\n%p',),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)
        self.allowed(RSYNC, '-avp', staged, MODULES + '/FOSS/demo/2.0')
        self.allowed('/usr/bin/find', MODULES + '/FOSS/demo', *(listing + ('%y\\t%f\\t%l\\t%T@\\n',)))

    def test_the_modules_install_is_not_a_release(self):
        home = ROOT + '/tt/Modules'
        cases = [
            ('/usr/bin/rm', '-rf', MODULES),
            ('/usr/bin/rm', '-rf', home + '/init'),
            ('/usr/bin/chown', '-R', 'cadtools:cadtools', MODULES),
            ('/usr/bin/chmod', '2755', MODULES),
            ('/usr/bin/chmod', '2755', home),
            ('/usr/bin/chown', '-h', 'cadtools:cadtools', home),
            ('/usr/bin/mkdir', '-p', home + '/bin'),
            ('/usr/bin/ln', '-sfT', './modulefiles', home + '/latest'),
            (SSH, HOST, '/usr/bin/rm -rf ' + MODULES),
            self._rsync_copy(dest=MODULES + '/'),
            self._rsync_copy(dest='%s:%s/' % (HOST, home + '/lib')),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.refused(*case)
        for release in (ROOT + '/tt/Modules-old/1.0', ROOT + '/tt/other/1.0'):
            self.allowed('/usr/bin/rm', '-rf', release)
        self.allowed('/usr/bin/chmod', '2755', ROOT + '/tt/Modules-old')

    def test_too_many_arguments_is_refused_not_a_crash(self):
        for count in (64, 501, 2000):
            with self.subTest(count=count):
                result = self.run_helper(*(['/usr/bin/id'] + ['x'] * count))
                self.assertEqual(result.returncode, 1)
                self.assertIn('refused', result.stderr)


class TestOnDisk(HelperTestCase):
    """The live build really runs the command; its managed root is a temporary directory."""

    def setUp(self):
        self.user = getpass.getuser()
        self.group = grp.getgrgid(os.getgid()).gr_name
        self.release = os.path.join(self.live_root, 'FOSS', 'demo', self._testMethodName)
        self.stage = tempfile.mkdtemp(prefix='stage.', dir=self.tmp)
        self.staged_release = os.path.join(self.stage, self._testMethodName)
        os.mkdir(self.staged_release)
        self.staged_metadata = os.path.join(self.staged_release, '.cadinstall.metadata')
        with open(self.staged_metadata, 'w') as handle:
            handle.write("Installed by: someone\n")

    def live_ok(self, *args, **kwargs):
        result = self.run_helper(*args, helper=self.live, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def _copy(self, src, extra=(), **kwargs):
        return self.live_ok(
            RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s', '--exclude-from=' + EXCLUDE_LIST, *extra,
            '--chown=%s:%s' % (self.user, self.group), src + '/', self.release + '/', **kwargs)

    def test_release_copy_strips_setuid_and_keeps_the_real_metadata(self):
        src = os.path.join(self.stage, 'tree')
        shutil.copytree(self.src, src)
        os.chmod(os.path.join(src, 'bin', 'tool'), 0o6755)
        os.symlink('/etc/passwd', os.path.join(src, '.cadinstall.metadata'))

        # Metadata first, exactly as an install does it.
        self.live_ok('/usr/bin/mkdir', '-p', os.path.dirname(self.release))
        self.live_ok(RSYNC, '-rptv', self.staged_release, os.path.dirname(self.release) + '/')
        self.live_ok('/usr/bin/chmod', '2755', self.release)
        self._copy(src)

        tool = os.stat(os.path.join(self.release, 'bin', 'tool'))
        self.assertEqual(stat.S_IMODE(tool.st_mode), 0o755)
        metadata = os.path.join(self.release, '.cadinstall.metadata')
        self.assertFalse(os.path.islink(metadata))
        with open(metadata) as handle:
            self.assertEqual(handle.read(), "Installed by: someone\n")
        self.assertEqual(stat.S_IMODE(os.stat(self.release).st_mode), 0o2755)

        # The completion metadata replaces it.
        with open(self.staged_metadata, 'w') as handle:
            handle.write("Installed by: someone\nInstall completed on: now\n")
        self.live_ok(RSYNC, '-avp', self.staged_metadata, metadata)
        with open(metadata) as handle:
            self.assertIn("Install completed on", handle.read())

    def test_staged_symlinks_are_not_followed(self):
        os.remove(self.staged_metadata)
        os.symlink('/etc/passwd', self.staged_metadata)
        self.live_ok('/usr/bin/mkdir', '-p', self.release)
        metadata = os.path.join(self.release, '.cadinstall.metadata')

        result = self.run_helper(RSYNC, '-avp', self.staged_metadata, metadata, helper=self.live)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(os.path.lexists(metadata))

        self.run_helper(RSYNC, '-rptv', self.staged_release, os.path.dirname(self.release) + '/',
                        helper=self.live)
        self.assertFalse(os.path.lexists(metadata))

    def test_callers_environment_does_not_reach_rsync(self):
        # rsync reads $HOME/.popt; an alias there would add options behind the helper's back.
        home = os.path.join(self.stage, 'home')
        os.mkdir(home)
        with open(os.path.join(home, '.popt'), 'w') as handle:
            handle.write("rsync alias -av --version\n")
        env = dict(os.environ, HOME=home, RSYNC_RSH='/bin/false', PATH=home)
        self.live_ok('/usr/bin/mkdir', '-p', self.release)
        self._copy(self.src, env=env)
        self.assertTrue(os.path.exists(os.path.join(self.release, 'bin', 'tool')))

    def test_new_directories_ignore_the_callers_umask(self):
        self.live_ok('/usr/bin/mkdir', '-p', self.release, preexec_fn=lambda: os.umask(0))
        self.assertEqual(stat.S_IMODE(os.stat(self.release).st_mode) & 0o022, 0)

    def test_link_and_delete(self):
        link = os.path.join(os.path.dirname(self.release), 'latest')
        self.live_ok('/usr/bin/mkdir', '-p', self.release)
        self.live_ok('/usr/bin/ln', '-sfT', './' + os.path.basename(self.release), link)
        self.assertEqual(os.readlink(link), './' + os.path.basename(self.release))
        self.live_ok('/usr/bin/rm', '-f', link)
        self.live_ok('/usr/bin/rm', '-rf', self.release)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(os.path.exists(self.release))

    def test_force_reinstall_replaces_the_release_but_keeps_its_metadata(self):
        src = os.path.join(self.stage, 'tree')
        shutil.copytree(self.src, src)
        for name in ('stale.txt', '.cadinstall.metadata'):
            with open(os.path.join(src, name), 'w') as handle:
                handle.write('from the source\n')
        self.live_ok('/usr/bin/mkdir', '-p', os.path.dirname(self.release))
        self.live_ok(RSYNC, '-rptv', self.staged_release, os.path.dirname(self.release) + '/')
        self._copy(src)
        self.assertTrue(os.path.exists(os.path.join(self.release, 'stale.txt')))

        os.remove(os.path.join(src, 'stale.txt'))
        self._copy(src, extra=('--delete',))
        self.assertFalse(os.path.exists(os.path.join(self.release, 'stale.txt')))
        self.assertTrue(os.path.exists(os.path.join(self.release, 'bin', 'tool')))
        with open(os.path.join(self.release, '.cadinstall.metadata')) as handle:
            self.assertEqual(handle.read(), "Installed by: someone\n")

    def test_exclude_options_on_disk(self):
        src = os.path.join(self.stage, 'tree')
        shutil.copytree(self.src, src)
        os.makedirs(os.path.join(src, '__pycache__'))
        os.makedirs(os.path.join(src, 'tests', 'data'))
        self.live_ok('/usr/bin/mkdir', '-p', self.release)
        self.live_ok(RSYNC, '-av', '--chmod=a=rX,u+w,Dg+s',
                     '--exclude=tests/data/', '--chown=%s:%s' % (self.user, self.group),
                     src + '/', self.release + '/')
        self.assertTrue(os.path.isdir(os.path.join(self.release, '__pycache__')))
        self.assertTrue(os.path.isdir(os.path.join(self.release, 'tests')))
        self.assertFalse(os.path.exists(os.path.join(self.release, 'tests', 'data')))

    def test_first_install_tree_and_template(self):
        vendor = os.path.join(self.live_root, 'V' + self._testMethodName)
        module_vendor = os.path.join(self.live_root, 'tt', 'Modules', 'modulefiles',
                                     os.path.basename(vendor))
        owner = '%s:%s' % (self.user, self.group)
        for directory in (os.path.join(vendor, 'demo'), os.path.join(module_vendor, 'demo')):
            self.live_ok('/usr/bin/mkdir', '-p', directory, preexec_fn=lambda: os.umask(0o002))
            for created in (os.path.dirname(directory), directory):
                self.live_ok('/usr/bin/chown', '-h', owner, created)
                self.live_ok('/usr/bin/chmod', '2755', created)
                self.assertEqual(stat.S_IMODE(os.stat(created).st_mode), 0o2755)

        staged = os.path.join(self.stage, '.commonModuleFile')
        with open(staged, 'w') as handle:
            handle.write("generated\n")
        os.chmod(staged, 0o644)
        template = os.path.join(module_vendor, 'demo', '.commonModuleFile')
        self.live_ok(RSYNC, '-avp', staged, template)
        self.live_ok('/usr/bin/chown', '-h', owner, template)
        self.assertEqual(stat.S_IMODE(os.stat(template).st_mode), 0o644)

        # A second copy never replaces a template that is already there.
        with open(staged, 'w') as handle:
            handle.write("replacement\n")
        self.live_ok(RSYNC, '-avp', staged, template)
        with open(template) as handle:
            self.assertEqual(handle.read(), "generated\n")

    def test_exit_status_of_the_command_is_passed_through(self):
        missing = os.path.join(self.live_root, 'FOSS', 'demo', 'missing')
        result = self.run_helper('/bin/test', '-d', missing, helper=self.live)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, '')


class TestGeneratedHeader(unittest.TestCase):

    def test_header_matches_lib_post_exec(self):
        expected = gen_post_exec_check.render(*gen_post_exec_check.capture())
        with open(gen_post_exec_check.HEADER, encoding='utf-8') as handle:
            self.assertEqual(
                handle.read(), expected,
                "src/post_exec_check.h is stale: run python3 src/gen_post_exec_check.py "
                "and rebuild the helper")


if __name__ == '__main__':
    unittest.main()
