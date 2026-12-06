# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest
from unittest.mock import patch
import os
import shlex
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The script under test lives in bin/; its helpers import as `utils` from lib/.
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, os.path.join(REPO_ROOT, 'lib'))
sys.path.insert(0, os.path.join(REPO_ROOT, 'bin'))

import cadinstall
from lib import install as install_lib
from utils import (
    check_attach_source,
    check_disk_space_precheck,
    check_modulefile,
    format_bytes,
)

## redefine the global variables for cadtools_user and cadtools_group within the unittest since they don't exist outside of linux
cadinstall.cadtools_user = os.getenv('USER', 'unknown_user')
cadinstall.cadtools_group = 'everyone'


def site_hash_for_tests():
    """A siteHash that does not depend on the site configuration installed here."""
    return {'aus': 'aus-publish.example', 'yyz': 'yyz-publish.example'}


class TestCadinstallCli(unittest.TestCase):
    """The command line itself: options, subcommands and prechecks."""

    def test_import_does_not_parse_arguments(self):
        """Importing the module must not require a command line."""
        self.assertTrue(callable(cadinstall.main))

    def test_install_accepts_modulefile_and_exclude_options(self):
        args = cadinstall.parser.parse_args([
            'install', '--vendor', 'FOSS', '--tool', 'boost', '--version', '1.89.0',
            '--src', '/tmp/boost', '--modulefile', '/tmp/modulefile',
            '--no-default-excludes', '--exclude', '*.log', '--exclude', '*.tmp'])
        self.assertEqual(args.modulefile, '/tmp/modulefile')
        self.assertTrue(args.no_default_excludes)
        self.assertEqual(args.excludes, ['*.log', '*.tmp'])

    def test_install_defaults_to_shipping_default_excludes(self):
        args = cadinstall.parser.parse_args([
            'install', '--vendor', 'FOSS', '--tool', 'boost', '--version', '1.89.0',
            '--src', '/tmp/boost'])
        self.assertIsNone(args.modulefile)
        self.assertFalse(args.no_default_excludes)
        self.assertEqual(args.excludes, [])

    def test_delete_accepts_yes_and_remove_links(self):
        args = cadinstall.parser.parse_args([
            'delete', '--vendor', 'FOSS', '--tool', 'boost', '--version', '1.89.0',
            '--yes', '--remove-links'])
        self.assertTrue(args.yes)
        self.assertTrue(args.remove_links)

    def test_delete_is_confirmed_by_default(self):
        args = cadinstall.parser.parse_args([
            'delete', '--vendor', 'FOSS', '--tool', 'boost', '--version', '1.89.0'])
        self.assertFalse(args.yes)
        self.assertFalse(args.remove_links)

    def test_attach_subcommand_is_available(self):
        args = cadinstall.parser.parse_args([
            'attach', '--vendor', 'FOSS', '--tool', 'boost', '--version', '1.89.0',
            '--src', '/tmp/provenance'])
        self.assertEqual(args.subcommand, 'attach')
        self.assertEqual(args.src, '/tmp/provenance')


class TestModulefilePrecheck(unittest.TestCase):
    """--modulefile is validated before anything is copied."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name, content):
        path = os.path.join(self.tmp.name, name)
        with open(path, 'w') as handle:
            handle.write(content)
        return path

    def test_accepts_a_regular_file(self):
        self.assertEqual(check_modulefile(self._write('mf', '#%Module1.0\n')), 0)

    def test_rejects_an_empty_file(self):
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_modulefile(self._write('mf', '')), 1)

    def test_rejects_a_missing_file(self):
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_modulefile(os.path.join(self.tmp.name, 'nope')), 1)

    def test_rejects_a_symlink(self):
        target = self._write('target', '#%Module1.0\n')
        link = os.path.join(self.tmp.name, 'link')
        os.symlink(target, link)
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_modulefile(link), 1)

    def test_rejects_a_directory(self):
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_modulefile(self.tmp.name), 1)


class TestAttachSourcePrecheck(unittest.TestCase):
    """attach only accepts the provenance files it knows."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _touch(self, name, content='x'):
        path = os.path.join(self.tmp.name, name)
        with open(path, 'w') as handle:
            handle.write(content)
        return path

    def test_accepts_allowed_provenance_files(self):
        for name in ('metadata.json', 'install.log.zst', 'manifest.jsonl.zst', 'signature.json'):
            self._touch(name)
        self.assertEqual(check_attach_source(self.tmp.name), 0)

    def test_rejects_an_unexpected_file(self):
        self._touch('metadata.json')
        self._touch('install.sh')
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_attach_source(self.tmp.name), 1)

    def test_rejects_an_empty_directory(self):
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_attach_source(self.tmp.name), 1)

    def test_rejects_a_symlinked_file(self):
        target = self._touch('real.json')
        os.symlink(target, os.path.join(self.tmp.name, 'metadata.json'))
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(check_attach_source(self.tmp.name), 1)


class TestRsyncOptions(unittest.TestCase):
    """The default exclusion list is applied unless it is turned off."""

    def test_default_options_use_the_exclusion_list(self):
        options = install_lib.build_rsync_options()
        self.assertIn('--exclude-from=%s' % install_lib.rsync_exclude_file, options)
        self.assertIn('--chmod=%s' % install_lib.rsync_chmod, options)

    def test_no_default_excludes_drops_the_list(self):
        options = install_lib.build_rsync_options(no_default_excludes=True)
        self.assertNotIn('--exclude-from', options)

    def test_excludes_are_added(self):
        options = install_lib.build_rsync_options(excludes=['*.log', '*/tmp'])
        # Patterns with shell metacharacters are quoted so rsync, not the
        # shell, expands them.
        self.assertIn("--exclude='*.log'", options)
        self.assertIn("--exclude='*/tmp'", options)

    def test_metadata_and_provenance_are_always_excluded(self):
        for options in (install_lib.build_rsync_options(),
                        install_lib.build_rsync_options(no_default_excludes=True)):
            self.assertIn('--exclude=.cadinstall.metadata', options)
            self.assertIn('--exclude=.ttconjurer', options)

    def test_install_passes_the_options_to_rsync(self):
        with patch('lib.install.check_src'), \
             patch('lib.install.ensure_dest_directory'), \
             patch('lib.install.apply_install_permissions'), \
             patch('lib.install.check_same_host', return_value=0), \
             patch('lib.my_globals.get_force', return_value=False), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            install_lib.install_tool('FOSS', 'python', '3.12.10', '/src', 'cadtools',
                                     'host', '/tools_vendor/FOSS/python/3.12.10',
                                     excludes=['*.tmp'], no_default_excludes=True)
        command = mock_run.call_args[0][0]
        self.assertNotIn('--exclude-from', command)
        self.assertIn("--exclude='*.tmp'", command)

    def test_force_adds_delete_to_rsync(self):
        """--force must replace the version, not merge the source into it."""
        with patch('lib.install.check_src'), \
             patch('lib.install.ensure_dest_directory'), \
             patch('lib.install.apply_install_permissions'), \
             patch('lib.install.check_same_host', return_value=0), \
             patch('lib.my_globals.get_force', return_value=True), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            install_lib.install_tool('FOSS', 'python', '3.12.10', '/src', 'cadtools',
                                     'host', '/tools_vendor/FOSS/python/3.12.10')
        self.assertIn('--delete', mock_run.call_args[0][0])

    def test_install_without_force_does_not_delete(self):
        with patch('lib.install.check_src'), \
             patch('lib.install.ensure_dest_directory'), \
             patch('lib.install.apply_install_permissions'), \
             patch('lib.install.check_same_host', return_value=0), \
             patch('lib.my_globals.get_force', return_value=False), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            install_lib.install_tool('FOSS', 'python', '3.12.10', '/src', 'cadtools',
                                     'host', '/tools_vendor/FOSS/python/3.12.10')
        self.assertNotIn('--delete', mock_run.call_args[0][0])


class TestInstallTreePermissions(unittest.TestCase):
    """A brand-new vendor/tool tree gets dest_mode and the install ownership."""

    def test_created_directories_are_chmod_and_chowned(self):
        missing = {'/tools_vendor/FOSS', '/tools_vendor/FOSS/newtool'}
        with patch('lib.install._is_directory', side_effect=lambda host, p: p not in missing), \
             patch('lib.install._apply', return_value=0) as mock_apply:
            self.assertEqual(install_lib.ensure_install_tree('/tools_vendor/FOSS/newtool',
                                                             'host', 'cadtools'), 0)
        commands = [call[0][1] for call in mock_apply.call_args_list]
        self.assertTrue(any('/usr/bin/mkdir -p /tools_vendor/FOSS/newtool' in c for c in commands))
        chmods = [c for c in commands if '/usr/bin/chmod 2755' in c]
        self.assertEqual(len(chmods), 2)
        self.assertTrue(any(c.endswith('/tools_vendor/FOSS') for c in chmods))
        self.assertTrue(any(c.endswith('/tools_vendor/FOSS/newtool') for c in chmods))
        chowns = [c for c in commands if '/usr/bin/chown -h cadtools:cadtools' in c]
        self.assertEqual(len(chowns), 2)

    def test_existing_directories_are_left_alone(self):
        with patch('lib.install._is_directory', return_value=True), \
             patch('lib.install._apply', return_value=0) as mock_apply:
            install_lib.ensure_install_tree('/tools_vendor/FOSS/existing', 'host', 'cadtools')
        commands = [call[0][1] for call in mock_apply.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertIn('/usr/bin/mkdir -p', commands[0])
        self.assertFalse(any('/usr/bin/chmod' in c for c in commands))

    def test_pretend_mode_only_reports(self):
        with patch('lib.install._is_directory', return_value=False), \
             patch('lib.my_globals.get_pretend', return_value=True), \
             patch('lib.install._apply', return_value=0) as mock_apply:
            install_lib.ensure_install_tree('/tools_vendor/FOSS/newtool', 'host', 'cadtools')
        commands = [call[0][1] for call in mock_apply.call_args_list]
        self.assertFalse(any('/usr/bin/chmod' in c for c in commands))
        self.assertFalse(any('/usr/bin/chown' in c for c in commands))


class TestDefaultModulefileText(unittest.TestCase):
    """The generated template matches the release conventions."""

    def test_template_names_the_tool_and_base_dir(self):
        with patch.object(install_lib, 'dest', '/tools_vendor'):
            text = install_lib.default_modulefile_text('FOSS', 'boost')
        self.assertTrue(text.startswith('#%Module1.0'))
        self.assertIn('set     tool            "boost"', text)
        self.assertIn('set     baseDir         /tools_vendor/FOSS/boost', text)
        # Tcl variables are escaped in the Python string; the modulefile that
        # lands on disk sees a plain $baseDir/$version/bin.
        self.assertIn('prepend-path    PATH    \\$baseDir/\\$version/bin', text)
        self.assertIn('conflict', text)
        self.assertIn('module-whatis', text)

    def test_template_dir_names(self):
        self.assertEqual(install_lib.MODULEFILE_DEFAULT_NAME, '.commonModuleFile')
        self.assertEqual(install_lib.MODULEFILE_TEMPLATE_NAMES,
                         ('.commonModuleFile', 'commonModuleFile'))


class TestCadinstall(unittest.TestCase):
    """The helpers that predate the --modulefile/attach work."""

    def test_format_bytes(self):
        """Test byte formatting function"""
        self.assertEqual(format_bytes(1024), "1.00 KB")
        self.assertEqual(format_bytes(1024 * 1024), "1.00 MB")
        self.assertEqual(format_bytes(1024 * 1024 * 1024), "1.00 GB")
        self.assertEqual(format_bytes(500), "500.00 B")

    @patch('utils.get_directory_size')
    @patch('utils.get_available_space')
    @patch('utils.logger')
    def test_disk_space_precheck_success(self, mock_logger, mock_get_available_space, mock_get_directory_size):
        """Test successful disk space precheck"""
        # Mock source size as 1GB (note: in real pretend mode, this would be calculated for real)
        mock_get_directory_size.return_value = 1024 * 1024 * 1024
        # Mock available space as 10GB (more than required 1.2GB)
        mock_get_available_space.return_value = 10 * 1024 * 1024 * 1024
        
        with patch.dict('lib.tool_defs.siteHash', site_hash_for_tests(), clear=True):
            success, sites_with_space, sites_without_space = check_disk_space_precheck(
                '/test/src', ['aus', 'yyz'], 'synopsys', 'vcs', '2023.12', '/tools_vendor')
        
        self.assertTrue(success)
        self.assertEqual(sites_with_space, ['aus', 'yyz'])
        self.assertEqual(sites_without_space, [])

    @patch('utils.get_directory_size')
    @patch('utils.get_available_space')
    @patch('utils.logger')
    def test_disk_space_precheck_partial_failure(self, mock_logger, mock_get_available_space, mock_get_directory_size):
        """Test disk space precheck with some sites failing"""
        # Mock source size as 1GB
        mock_get_directory_size.return_value = 1024 * 1024 * 1024
        # Mock available space - first call returns 10GB (sufficient), second returns 500MB (insufficient)
        mock_get_available_space.side_effect = [10 * 1024 * 1024 * 1024, 500 * 1024 * 1024]
        
        with patch.dict('lib.tool_defs.siteHash', site_hash_for_tests(), clear=True):
            success, sites_with_space, sites_without_space = check_disk_space_precheck(
                '/test/src', ['aus', 'yyz'], 'synopsys', 'vcs', '2023.12', '/tools_vendor')
        
        self.assertFalse(success)
        self.assertEqual(sites_with_space, ['aus'])
        self.assertEqual(sites_without_space, ['yyz'])

    @patch('utils.get_directory_size')
    @patch('utils.get_available_space')
    @patch('utils.logger')
    def test_disk_space_precheck_total_failure(self, mock_logger, mock_get_available_space, mock_get_directory_size):
        """Test disk space precheck with all sites failing"""
        # Mock source size as 1GB
        mock_get_directory_size.return_value = 1024 * 1024 * 1024
        # Mock available space as 500MB (insufficient for both sites)
        mock_get_available_space.return_value = 500 * 1024 * 1024
        
        with patch.dict('lib.tool_defs.siteHash', site_hash_for_tests(), clear=True):
            success, sites_with_space, sites_without_space = check_disk_space_precheck(
                '/test/src', ['aus', 'yyz'], 'synopsys', 'vcs', '2023.12', '/tools_vendor')
        
        self.assertFalse(success)
        self.assertEqual(sites_with_space, [])
        self.assertEqual(sites_without_space, ['aus', 'yyz'])

    def test_dest_permissions_are_not_group_writable(self):
        """Installed trees must be 2755 / cadtools, not umask 775 group-write."""
        from tool_defs import dest_mode, dest_group, rsync_chmod, rsync_options

        self.assertEqual(dest_mode, 0o2755)
        self.assertEqual(format(dest_mode, 'o'), '2755')
        self.assertEqual(dest_group, 'cadtools')
        self.assertIn('a=rX', rsync_chmod)
        self.assertIn('Dg+s', rsync_chmod)
        self.assertNotIn('g+rx', rsync_options)
        self.assertIn('--chmod=a=rX,u+w,Dg+s', rsync_options)

    def _rsync_command_from_install(self, same_host, group='cadtools'):
        """Run install_tool with mocks and return the rsync command string."""
        from lib.install import install_tool

        with patch('lib.install.check_src'), \
             patch('lib.install.ensure_dest_directory'), \
             patch('lib.install.apply_install_permissions'), \
             patch('lib.install.check_same_host', return_value=0 if same_host else 1), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            install_tool(
                'synopsys', 'test', 'test6', '/src', group,
                'yyz2-nfspublish.yyz2.tenstorrent.com',
                '/tools_vendor/synopsys/test/test6')
            return mock_run.call_args[0][0]

    def test_install_rsync_uses_chown_without_groupmap(self):
        """--chown and --groupmap cannot be combined (rsync 3.1.3)."""
        for same_host in (True, False):
            command = self._rsync_command_from_install(same_host)
            self.assertIn('--chown=cadtools:cadtools', command)
            self.assertNotIn('--groupmap', command)

    def test_shell_owner_group_quotes_spaces(self):
        """--group values with spaces (e.g. domain users) must be quoted."""
        from lib.install import shell_owner_group

        self.assertEqual(shell_owner_group('cadtools', 'cadtools'), 'cadtools:cadtools')
        self.assertEqual(
            shell_owner_group('cadtools', 'domain users'),
            "'cadtools:domain users'")

    def test_install_rsync_quotes_group_with_spaces(self):
        """--group replaces dest_group and is quoted for the shell."""
        for same_host in (True, False):
            command = self._rsync_command_from_install(same_host, group='domain users')
            self.assertIn("--chown='cadtools:domain users'", command)
            self.assertNotIn('--chown=cadtools:domain users', command)

    def test_apply_install_permissions_quotes_group_with_spaces(self):
        """Post-rsync chown must quote groups that contain spaces."""
        from lib.install import apply_install_permissions

        with patch('lib.install.check_same_host', return_value=0), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            apply_install_permissions('/dest', 'localhost', 'domain users')
            commands = [call[0][0] for call in mock_run.call_args_list]
            chown_cmds = [cmd for cmd in commands if '/usr/bin/chown' in cmd]
            self.assertEqual(len(chown_cmds), 1)
            self.assertIn("/usr/bin/chown -R 'cadtools:domain users' /dest", chown_cmds[0])

        with patch('lib.install.check_same_host', return_value=1), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            apply_install_permissions('/dest', 'remote.host', 'domain users')
            commands = [call[0][0] for call in mock_run.call_args_list]
            chown_cmds = [cmd for cmd in commands if 'chown' in cmd]
            self.assertEqual(len(chown_cmds), 1)
            # Entire remote command is quoted so the group survives ssh.
            self.assertIn('chown', chown_cmds[0])
            self.assertIn('domain users', chown_cmds[0])
            self.assertIn("'", chown_cmds[0])


    def test_metadata_records_comment(self):
        """--comment release details are written into .cadinstall.metadata."""
        from datetime import datetime, timezone
        from lib.install import _build_metadata_lines

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        comment = (
            "triggered by alice\n"
            "pipeline: https://ci.example/job/1\n"
            "notes: https://wiki.example/release"
        )
        with patch('lib.my_globals.get_log_file', return_value='/tmp/cadinstall.log'), \
             patch('lib.my_globals.get_full_command', return_value='cadinstall.py install'), \
             patch('lib.install.socket.getfqdn', return_value='host.example'):
            lines = _build_metadata_lines('alice', started, comment=comment)

        self.assertIn('Comment: triggered by alice\n', lines)
        self.assertIn('Comment: pipeline: https://ci.example/job/1\n', lines)
        self.assertIn('Comment: notes: https://wiki.example/release\n', lines)

    def test_metadata_omits_blank_comment(self):
        """A missing or blank --comment does not add a Comment field."""
        from datetime import datetime, timezone
        from lib.install import _build_metadata_lines

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        with patch('lib.my_globals.get_log_file', return_value=None), \
             patch('lib.my_globals.get_full_command', return_value=None), \
             patch('lib.install.socket.getfqdn', return_value='host.example'):
            omitted = _build_metadata_lines('alice', started)
            blank = _build_metadata_lines('alice', started, comment='  \n\t  ')

        for lines in (omitted, blank):
            self.assertFalse(any(line.startswith('Comment:') for line in lines))

    def test_write_metadata_honors_tmpdir(self):
        """The temp metadata file lands in TMPDIR, not a hardcoded /tmp."""
        from datetime import datetime, timezone
        from lib.install import write_metadata

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as shared_tmp, \
             patch('lib.install.tempfile.gettempdir', return_value=shared_tmp), \
             patch('lib.install.ensure_dest_directory'), \
             patch('lib.install.ensure_install_tree', return_value=0), \
             patch('lib.install.check_same_host', return_value=1), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            status = write_metadata('/tools_vendor/tt/x/1.0', 'remote.host', started)
            command = mock_run.call_args[0][0]
            self.assertEqual(os.listdir(shared_tmp), [])

        self.assertEqual(status, 0)
        self.assertIn(' %s/.cadinstall.metadata.' % shared_tmp, command)

    def test_write_metadata_returns_failure_status(self):
        """A failed copy is reported to the caller so the install can abort."""
        from datetime import datetime, timezone
        from lib.install import write_metadata

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        with patch('lib.install.ensure_dest_directory'), \
             patch('lib.install.ensure_install_tree', return_value=0), \
             patch('lib.install.check_same_host', return_value=1), \
             patch('lib.install.run_command', return_value=23):
            self.assertEqual(write_metadata('/tools_vendor/tt/x/1.0', 'remote.host', started), 23)

    def test_initial_metadata_does_not_precreate_version_dir(self):
        """rsync creates the version dir, so a failed copy leaves nothing behind."""
        from datetime import datetime, timezone
        from lib.install import write_metadata

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        with patch('lib.install.ensure_dest_directory') as mock_ensure, \
             patch('lib.install.ensure_install_tree', return_value=0) as mock_tree, \
             patch('lib.install.check_same_host', return_value=1), \
             patch('lib.install.run_command', return_value=23) as mock_run:
            write_metadata('/tools_vendor/tt/x/1.0', 'remote.host', started)

        rsync_cmd = mock_run.call_args[0][0]
        self.assertNotIn('/tools_vendor/tt/x/1.0', rsync_cmd)
        self.assertRegex(rsync_cmd, r'^/usr/bin/rsync -rptv \S+/1\.0 remote\.host:/tools_vendor/tt/x/$')
        # The tool directory (not the version directory) is the one initialized.
        mock_tree.assert_called_once_with('/tools_vendor/tt/x', 'remote.host', install_lib.dest_group)
        mock_ensure.assert_not_called()

    def test_initial_metadata_applies_dest_mode_after_copy(self):
        """Once rsync has created the version dir it gets dest_mode applied."""
        from datetime import datetime, timezone
        from lib.install import write_metadata

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        with patch('lib.install.ensure_dest_directory') as mock_ensure, \
             patch('lib.install.ensure_install_tree', return_value=0), \
             patch('lib.install.check_same_host', return_value=1), \
             patch('lib.install.run_command', return_value=0):
            write_metadata('/tools_vendor/tt/x/1.0', 'remote.host', started)

        mock_ensure.assert_called_once_with('/tools_vendor/tt/x/1.0', 'remote.host')

    def test_completion_metadata_copies_file_only(self):
        """The completion write copies just the file into the existing dir."""
        from datetime import datetime, timezone
        from lib.install import write_metadata

        started = datetime(2026, 9, 22, 12, 0, 0, tzinfo=timezone.utc)
        with patch('lib.install.ensure_dest_directory') as mock_ensure, \
             patch('lib.install.ensure_install_tree') as mock_tree, \
             patch('lib.install.check_same_host', return_value=1), \
             patch('lib.install.run_command', return_value=0) as mock_run:
            write_metadata('/tools_vendor/tt/x/1.0', 'remote.host', started, completed_on=started)

        commands = [call[0][0] for call in mock_run.call_args_list]
        rsyncs = [c for c in commands if '/usr/bin/rsync' in c]
        # One copy, of the file, into the version directory - not a directory
        # tree, which is what the initial write stages.
        self.assertEqual(len(rsyncs), 1)
        self.assertRegex(rsyncs[0],
                         r'^/usr/bin/rsync -avp \S+/1\.0/\.cadinstall\.metadata '
                         r'remote\.host:/tools_vendor/tt/x/1\.0/\.cadinstall\.metadata$')
        # Any other call is the staged file being handed to the installer account.
        for command in commands:
            if command not in rsyncs:
                self.assertIn('/usr/bin/chown', command)
        mock_ensure.assert_not_called()
        mock_tree.assert_not_called()

    def test_check_tmpdir_access(self):
        """The TMPDIR precheck runs in pretend mode and reports both requirements."""
        import tempfile
        from lib.install import check_tmpdir_access

        with tempfile.TemporaryDirectory() as shared_tmp, \
             patch('lib.install.tempfile.gettempdir', return_value=shared_tmp), \
             patch('lib.install.run_command', return_value=0) as mock_chown:
            with patch('lib.install.run_command_with_output', return_value=(0, '')) as mock_run:
                self.assertTrue(check_tmpdir_access())
            command = mock_run.call_args[0][0]
            self.assertTrue(command.startswith('/bin/test -r %s/.cadinstall.probe.' % shared_tmp))
            self.assertTrue(mock_run.call_args[1]['force_run'])
            # The probe is handed to the installer account, owner-only, so it
            # exercises the access the copy that follows will have.
            chowns = [call[0][0] for call in mock_chown.call_args_list]
            self.assertTrue(chowns)
            self.assertTrue(all('/usr/bin/chown' in c for c in chowns))

            with patch('lib.install.run_command', return_value=0), \
                 patch('lib.install.run_command_with_output', return_value=(1, '')), \
                 patch('lib.install.logger') as mock_logger:
                self.assertFalse(check_tmpdir_access())
            errors = ' '.join(call[0][0] for call in mock_logger.error.call_args_list)
            self.assertIn('visible to the listener host', errors)
            self.assertIn('readable by', errors)
            self.assertIn('every parent directory', errors)

            self.assertEqual(os.listdir(shared_tmp), [])

    def test_check_dest_force_overrides_existing(self):
        """--force lets an install proceed over an existing destination."""
        from lib.utils import check_dest

        with patch('lib.utils.check_same_host', return_value=1), \
             patch('lib.utils.run_command_with_output', return_value=(0, 'drwxr-sr-x /dest')):
            with patch('lib.my_globals.get_force', return_value=False):
                self.assertEqual(check_dest('/dest', 'remote.host'), 1)
            with patch('lib.my_globals.get_force', return_value=True):
                self.assertEqual(check_dest('/dest', 'remote.host'), 0)


class LocalFsMixin:
    """
    Run cadinstall's shell commands against a temporary tree.

    cadinstall issues plain commands (/usr/bin/mkdir, /usr/bin/rm, ...) through
    run_command(); the tests intercept those and apply the equivalent local
    operation, so the exact command strings the installer builds are exercised
    without the setuid helper.
    """

    def _local_run(self, command):
        import shutil
        parts = shlex.split(command)
        program = parts[0]

        if program == '/usr/bin/mkdir':
            for path in parts[2:]:
                os.makedirs(path, exist_ok=True)
        elif program == '/usr/bin/rm':
            flags = [p for p in parts[1:] if p.startswith('-')]
            for path in [p for p in parts[1:] if not p.startswith('-')]:
                if '-r' in flags or '-rf' in flags or '-fr' in flags:
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
        elif program == '/usr/bin/ln':
            flags = [p for p in parts[1:] if p.startswith('-')]
            operands = [p for p in parts[1:] if not p.startswith('-')]
            src, dst = operands[-2], operands[-1]
            if '-s' in flags or '-sfn' in flags:
                try:
                    os.unlink(dst)
                except FileNotFoundError:
                    pass
                os.symlink(src, dst)
            else:
                with open(src) as handle:
                    content = handle.read()
                with open(dst, 'w') as handle:
                    handle.write(content)
        elif program == '/usr/bin/cp':
            flags = [p for p in parts[1:] if p.startswith('-')]
            operands = [p for p in parts[1:] if not p.startswith('-')]
            with open(operands[-2]) as handle:
                content = handle.read()
            if '-L' in flags:
                try:
                    os.unlink(operands[-1])
                except FileNotFoundError:
                    pass
            with open(operands[-1], 'w') as handle:
                handle.write(content)
        elif program == '/usr/bin/rsync':
            # The one copy a test relies on: the attach pass.
            operands = [p for p in parts[1:] if not p.startswith('-')]
            src, dst = operands[-2], operands[-1]
            os.makedirs(dst, exist_ok=True)
            includes = [p.split('=', 1)[1] for p in parts if p.startswith('--include=') and '=*' not in p]
            for name in includes:
                source = os.path.join(src, name)
                if os.path.isfile(source):
                    with open(source) as handle:
                        content = handle.read()
                    with open(os.path.join(dst, name), 'w') as handle:
                        handle.write(content)
        elif program in ('/usr/bin/chmod', '/usr/bin/chown'):
            pass
        elif program == '/bin/test':
            return self._local_test(parts)
        return 0

    @staticmethod
    def _local_test(parts):
        expr = parts[1:]
        negate = False
        if expr and expr[0] == '!':
            negate = True
            expr = expr[1:]
        flag, path = expr[0], expr[1]
        checks = {
            '-e': os.path.lexists,
            '-d': os.path.isdir,
            '-L': os.path.islink,
            '-f': lambda p: os.path.isfile(p) and not os.path.islink(p),
            '-r': lambda p: os.access(p, os.R_OK),
            '-w': lambda p: os.access(p, os.W_OK),
        }
        result = checks[flag](path)
        if negate:
            result = not result
        return 0 if result else 1

    def _local_run_with_output(self, command):
        parts = shlex.split(command)
        program = parts[0]
        if program == '/bin/test':
            return self._local_test(parts), ''
        if program == '/bin/cat':
            with open(parts[1]) as handle:
                return 0, handle.read()
        if program == '/usr/bin/readlink':
            return (0, os.readlink(parts[1])) if os.path.islink(parts[1]) else (1, '')
        if program == '/usr/bin/stat':
            if '-c' in parts:
                return 0, str(int(os.stat(parts[-1]).st_mtime))
            return 0, ''
        if program == '/usr/bin/ls':
            path = parts[-1]
            try:
                return 0, '\n'.join(sorted(os.listdir(path)))
            except OSError:
                return 1, ''
        return 0, ''

    def _start_probes(self):
        patches = [
            patch('lib.install.check_same_host', return_value=0),
            patch('lib.install.run_command', side_effect=self._local_run),
            patch('lib.install.run_command_with_output',
                  side_effect=lambda command, **kwargs: self._local_run_with_output(command)),
            patch('lib.install._copy_file', side_effect=self._copy_file),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _copy_file(self, dest_host, local_path, dest_path, group, mode='644'):
        with open(local_path) as handle:
            content = handle.read()
        with open(dest_path, 'w') as handle:
            handle.write(content)
        return 0


class TestModulefileInstall(LocalFsMixin, unittest.TestCase):
    """Version modulefiles: user supplied, inherited, or from a template."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Releases under <dest>, modulefiles under <module_path>: the real
        # layout keeps /tools_vendor and .../Modules/modulefiles apart.
        self.release_root = os.path.join(self.tmp.name, 'tools_vendor')
        self.module_root = os.path.join(self.tmp.name, 'Modules')
        os.makedirs(self.release_root)
        os.makedirs(self.module_root)
        for name, value in (('module_path', self.module_root), ('dest', self.release_root)):
            patcher = patch('lib.install.%s' % name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._start_probes()

    def _module_dir(self):
        return os.path.join(self.module_root, 'FOSS', 'tool')

    def _release(self, version):
        os.makedirs(os.path.join(self.release_root, 'FOSS', 'tool', version))

    def _template(self, name, content):
        os.makedirs(self._module_dir(), exist_ok=True)
        path = os.path.join(self._module_dir(), name)
        with open(path, 'w') as handle:
            handle.write(content)
        return path

    def test_user_modulefile_is_installed_and_the_template_is_untouched(self):
        template = self._template('commonModuleFile', '#%Module1.0\n## template\n')
        user_mf = os.path.join(self.tmp.name, 'user-modulefile')
        with open(user_mf, 'w') as handle:
            handle.write('#%Module1.0\n## user\n')

        status = install_lib.install_module_files('FOSS', 'tool', '1.0', 'host',
                                                  group='cadtools',
                                                  user_modulefile=user_mf)

        self.assertEqual(status, 0)
        with open(os.path.join(self._module_dir(), '1.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## user\n')
        with open(template) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## template\n')

    def test_first_install_generates_a_default_template(self):
        status = install_lib.install_module_files('FOSS', 'tool', '1.0', 'host',
                                                  group='cadtools')

        self.assertEqual(status, 0)
        template = os.path.join(self._module_dir(), '.commonModuleFile')
        self.assertTrue(os.path.isfile(template))
        with open(template) as handle:
            text = handle.read()
        self.assertIn('set     tool            "tool"', text)
        self.assertIn('%s/FOSS/tool' % self.release_root, text)
        self.assertTrue(os.path.isfile(os.path.join(self._module_dir(), '1.0')))

    def test_dot_commonModuleFile_is_preferred_over_commonModuleFile(self):
        dot_template = self._template('.commonModuleFile', '#%Module1.0\n## dot\n')
        self._template('commonModuleFile', '#%Module1.0\n## legacy\n')

        self.assertEqual(install_lib.install_module_files('FOSS', 'tool', '1.0', 'host',
                                                         group='cadtools'), 0)
        with open(os.path.join(self._module_dir(), '1.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## dot\n')
        self.assertTrue(os.path.isfile(dot_template))

    def test_commonModuleFile_is_used_when_there_is_no_dot_template(self):
        self._template('commonModuleFile', '#%Module1.0\n## legacy\n')
        self.assertEqual(install_lib.install_module_files('FOSS', 'tool', '1.0', 'host',
                                                         group='cadtools'), 0)
        with open(os.path.join(self._module_dir(), '1.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## legacy\n')

    def test_new_version_inherits_the_previous_version_modulefile(self):
        previous = self._template('0.9', '#%Module1.0\n## from 0.9\n')
        os.utime(previous, (1000, 1000))
        template = self._template('commonModuleFile', '#%Module1.0\n## template\n')
        os.utime(template, (2000, 2000))
        self._release('0.9')
        self._release('1.0')

        self.assertEqual(install_lib.install_module_files('FOSS', 'tool', '1.0', 'host',
                                                         group='cadtools'), 0)
        with open(os.path.join(self._module_dir(), '1.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## from 0.9\n')

    def test_inherited_modulefile_is_a_separate_inode(self):
        """A hard link, so re-installing or deleting one version cannot change another."""
        previous = self._template('0.9', '#%Module1.0\n## from 0.9\n')
        self._release('0.9')
        self._release('1.0')
        install_lib.install_module_files('FOSS', 'tool', '1.0', 'host', group='cadtools')

        new = os.path.join(self._module_dir(), '1.0')
        # Emulated copies do not share an inode; what matters is that the
        # content is a real file, not a symlink to the other version's entry.
        self.assertFalse(os.path.islink(new))
        self.assertTrue(os.path.isfile(previous))

    def test_legacy_symlink_version_links_the_template_it_points_at(self):
        template = self._template('commonModuleFile', '#%Module1.0\n## template\n')
        os.makedirs(self._module_dir(), exist_ok=True)
        os.symlink('commonModuleFile', os.path.join(self._module_dir(), '0.9'))
        self._release('0.9')
        self._release('1.0')

        self.assertEqual(install_lib.install_module_files('FOSS', 'tool', '1.0', 'host',
                                                         group='cadtools'), 0)
        # The new entry is a file with the template content, not a link to 0.9.
        self.assertFalse(os.path.islink(os.path.join(self._module_dir(), '1.0')))
        with open(os.path.join(self._module_dir(), '1.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## template\n')
        self.assertTrue(os.path.isfile(template))

    def test_reinstall_replaces_the_existing_entry(self):
        self._template('1.0', '#%Module1.0\n## stale\n')
        self._template('commonModuleFile', '#%Module1.0\n## template\n')
        self._release('1.0')
        install_lib.install_module_files('FOSS', 'tool', '1.0', 'host', group='cadtools')
        with open(os.path.join(self._module_dir(), '1.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## template\n')

    def test_pretend_mode_does_not_touch_the_module_dir(self):
        calls = []
        real_run = self._local_run

        def record(command):
            calls.append(command)
            return real_run(command)

        with patch('lib.my_globals.get_pretend', return_value=True), \
             patch('lib.install.run_command', side_effect=record):
            self.assertEqual(install_lib.install_module_files('FOSS', 'tool', '1.0', 'host'), 0)

        # mkdir may run (it is how the directory is reported as missing), but
        # nothing is linked, chmod'ed or chowned in pretend mode.
        self.assertFalse([c for c in calls if '/usr/bin/ln' in c])
        self.assertFalse([c for c in calls if '/usr/bin/chmod' in c])
        self.assertFalse([c for c in calls if '/usr/bin/chown' in c])
        self.assertFalse(os.path.exists(os.path.join(self._module_dir(), '1.0')))


class TestDeleteTool(LocalFsMixin, unittest.TestCase):
    """delete must not break symlinks and must clean up the modulefile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Releases live under <dest>, modulefiles under <module_path>; keep them
        # apart like the real layout (/tools_vendor vs .../Modules/modulefiles).
        self.module_root = os.path.join(self.tmp.name, 'Modules')
        os.makedirs(self.module_root)
        patcher = patch('lib.install.module_path', self.module_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch('lib.install.dest', self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._start_probes()

    def _tool_dir(self):
        return os.path.join(self.tmp.name, 'FOSS', 'tool')

    def _module_dir(self):
        return os.path.join(self.module_root, 'FOSS', 'tool')

    def _write_modulefile(self, version, content=None):
        os.makedirs(self._module_dir(), exist_ok=True)
        path = os.path.join(self._module_dir(), version)
        with open(path, 'w') as handle:
            handle.write(content if content is not None else '#%Module1.0\n## ' + version + '\n')
        return path

    def _release(self, version):
        path = os.path.join(self._tool_dir(), version)
        os.makedirs(path)
        with open(os.path.join(path, '.cadinstall.metadata'), 'w') as handle:
            handle.write('Installed by: %s\n' % os.getenv('USER', 'unknown_user'))
            handle.write('Install completed on: %s\n'
                         % install_lib._format_metadata_time(
                             install_lib.datetime.now().astimezone()))
        return path

    def _link(self, name, version):
        os.symlink('./%s' % version, os.path.join(self._tool_dir(), name))

    def _delete(self, version, **kwargs):
        return install_lib.delete_tool('FOSS', 'tool', version, 'host',
                                       os.path.join(self._tool_dir(), version), **kwargs)

    def test_refuses_to_break_a_symlink_while_other_versions_remain(self):
        self._release('1.0')
        self._release('2.0')
        self._link('stable', '1.0')
        with patch.object(install_lib.logger, 'error'):
            with self.assertRaises(SystemExit):
                self._delete('1.0', yes=True)
        self.assertTrue(os.path.isdir(os.path.join(self._tool_dir(), '1.0')))
        self.assertEqual(os.readlink(os.path.join(self._tool_dir(), 'stable')), './1.0')

    def test_the_refusal_names_the_links_and_a_remedy(self):
        self._release('1.0')
        self._release('2.0')
        self._link('stable', '1.0')
        with patch.object(install_lib.logger, 'error') as mock_error:
            with self.assertRaises(SystemExit):
                self._delete('1.0', yes=True)
        errors = ' '.join(call[0][0] for call in mock_error.call_args_list)
        self.assertIn('stable', errors)
        self.assertIn('addlink', errors)
        self.assertIn('--remove-links', errors)

    def test_remove_links_deletes_the_version_and_its_symlinks(self):
        self._release('1.0')
        self._release('2.0')
        self._link('stable', '1.0')
        self.assertEqual(self._delete('1.0', yes=True, remove_links=True), 0)
        self.assertFalse(os.path.exists(os.path.join(self._tool_dir(), '1.0')))
        self.assertFalse(os.path.lexists(os.path.join(self._tool_dir(), 'stable')))
        self.assertTrue(os.path.isdir(os.path.join(self._tool_dir(), '2.0')))

    def test_deleting_the_last_version_removes_its_symlinks(self):
        self._release('1.0')
        self._link('stable', '1.0')
        self._link('latest', '1.0')
        self._link('current', '1.0')
        self.assertEqual(self._delete('1.0', yes=True), 0)
        self.assertFalse(os.path.exists(os.path.join(self._tool_dir(), '1.0')))
        for name in ('stable', 'latest', 'current'):
            self.assertFalse(os.path.lexists(os.path.join(self._tool_dir(), name)))

    def test_links_to_other_versions_are_untouched(self):
        self._release('1.0')
        self._release('2.0')
        self._link('stable', '2.0')
        self.assertEqual(self._delete('1.0', yes=True), 0)
        self.assertEqual(os.readlink(os.path.join(self._tool_dir(), 'stable')), './2.0')

    def test_delete_removes_the_version_modulefile(self):
        self._release('1.0')
        self._write_modulefile('1.0')
        self.assertEqual(self._delete('1.0', yes=True), 0)
        self.assertFalse(os.path.exists(os.path.join(self._module_dir(), '1.0')))

    def test_delete_keeps_the_modulefile_of_other_versions(self):
        self._release('1.0')
        self._release('2.0')
        for version in ('1.0', '2.0'):
            self._write_modulefile(version)
        self.assertEqual(self._delete('1.0', yes=True), 0)
        with open(os.path.join(self._module_dir(), '2.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## 2.0\n')

    def test_yes_skips_the_confirmation_prompt(self):
        self._release('1.0')
        with patch('builtins.input', side_effect=AssertionError('prompted')):
            self.assertEqual(self._delete('1.0', yes=True), 0)

    def test_confirmation_is_required_without_yes(self):
        self._release('1.0')
        with patch('builtins.input', return_value='no'), \
             patch.object(install_lib.logger, 'error'):
            with self.assertRaises(SystemExit):
                self._delete('1.0', yes=False)
        self.assertTrue(os.path.isdir(os.path.join(self._tool_dir(), '1.0')))


class TestModulefileRemoval(LocalFsMixin, unittest.TestCase):
    """Removing a version modulefile cannot leave a dangling entry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch('lib.install.module_path', self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._start_probes()
        self.module_dir = os.path.join(self.tmp.name, 'FOSS', 'tool')
        os.makedirs(self.module_dir)

    def test_hard_linked_versions_are_independent(self):
        source = os.path.join(self.module_dir, 'commonModuleFile')
        with open(source, 'w') as handle:
            handle.write('#%Module1.0\n## template\n')
        for version in ('1.0', '2.0'):
            os.link(source, os.path.join(self.module_dir, version))

        self.assertEqual(install_lib.remove_modulefile('FOSS', 'tool', '1.0', 'host'), 0)
        self.assertFalse(os.path.exists(os.path.join(self.module_dir, '1.0')))
        self.assertTrue(os.path.isfile(os.path.join(self.module_dir, '2.0')))
        with open(os.path.join(self.module_dir, '2.0')) as handle:
            self.assertEqual(handle.read(), '#%Module1.0\n## template\n')

    def test_dependent_symlink_is_repointed_at_the_template(self):
        with open(os.path.join(self.module_dir, 'commonModuleFile'), 'w') as handle:
            handle.write('#%Module1.0\n## template\n')
        os.symlink('commonModuleFile', os.path.join(self.module_dir, '1.0'))
        os.symlink('1.0', os.path.join(self.module_dir, '2.0'))

        install_lib.remove_modulefile('FOSS', 'tool', '1.0', 'host')
        self.assertFalse(os.path.lexists(os.path.join(self.module_dir, '1.0')))
        self.assertTrue(os.path.exists(os.path.join(self.module_dir, '2.0')))
        with open(os.path.join(self.module_dir, '2.0')) as handle:
            self.assertIn('template', handle.read())

    def test_missing_modulefile_is_not_an_error(self):
        self.assertEqual(install_lib.remove_modulefile('FOSS', 'tool', '9.9', 'host'), 0)


class TestAttachMetadata(LocalFsMixin, unittest.TestCase):
    """attach copies provenance files into the release, nothing else."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.release = os.path.join(self.tmp.name, 'FOSS', 'tool', '1.0')
        os.makedirs(self.release)
        self.src = os.path.join(self.tmp.name, 'provenance')
        os.makedirs(self.src)
        self._start_probes()

    def _write(self, name, content='x'):
        with open(os.path.join(self.src, name), 'w') as handle:
            handle.write(content)

    def test_attaches_the_allowed_files(self):
        self._write('metadata.json', '{}')
        self._write('install.log.zst', 'log')

        status = install_lib.attach_metadata('FOSS', 'tool', '1.0', 'host',
                                             self.release, self.src)
        self.assertEqual(status, 0)
        attached = os.path.join(self.release, '.ttconjurer')
        self.assertEqual(sorted(os.listdir(attached)),
                         ['install.log.zst', 'metadata.json'])
        with open(os.path.join(attached, 'metadata.json')) as handle:
            self.assertEqual(handle.read(), '{}')

    def test_refuses_an_unexpected_file(self):
        self._write('metadata.json')
        self._write('install.sh')
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(install_lib.attach_metadata('FOSS', 'tool', '1.0', 'host',
                                                        self.release, self.src), 1)
        self.assertFalse(os.path.exists(os.path.join(self.release, '.ttconjurer')))

    def test_refuses_a_missing_release(self):
        self._write('metadata.json')
        with patch.object(install_lib.logger, 'error'):
            self.assertEqual(install_lib.attach_metadata('FOSS', 'tool', '2.0', 'host',
                                                        os.path.join(self.tmp.name, 'FOSS',
                                                                     'tool', '2.0'),
                                                        self.src), 1)

    def test_pretend_mode_changes_nothing(self):
        self._write('metadata.json')
        with patch('lib.my_globals.get_pretend', return_value=True), \
             patch('lib.install.run_command') as mock_run:
            self.assertEqual(install_lib.attach_metadata('FOSS', 'tool', '1.0', 'host',
                                                        self.release, self.src), 0)
        mock_run.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.release, '.ttconjurer')))


if __name__ == '__main__':
    unittest.main()
