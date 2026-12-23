# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from lib.utils import *
from lib.tool_defs import *
import lib.my_globals
import getpass
import socket
import os
import re
import shlex
import shutil
import sys
import tempfile
from datetime import datetime


import logging
import stat
logger = logging.getLogger('cadinstall')

# Format used for the "Install started on" / "Install completed on" timestamps
# in the .cadinstall.metadata file. Timestamps are recorded in the local
# timezone of the host running cadinstall; the numeric UTC offset (e.g. -0400)
# makes them unambiguous and the trailing name (e.g. EDT) is for readability.
METADATA_TIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f %z (%Z)"


def _format_metadata_time(dt):
    """Format a timezone-aware datetime for the metadata file."""
    return dt.strftime(METADATA_TIME_FORMAT)


def _parse_metadata_time(value):
    """
    Parse a timestamp string read back from the metadata file into a datetime.

    Handles the timezone-aware format written by cadinstall
    ('YYYY-MM-DD HH:MM:SS.ffffff -0400 (EDT)') as well as legacy naive
    timestamps ('YYYY-MM-DD HH:MM:SS[.ffffff]') written before timezone
    information was recorded. Returns None if the value cannot be parsed.
    """
    if not value:
        return None
    # Strip a trailing human-readable timezone name annotation like "(EDT)";
    # strptime handling of %Z is unreliable, so we parse the numeric offset only.
    cleaned = re.sub(r'\s*\([^)]*\)\s*$', '', value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f %z",
                "%Y-%m-%d %H:%M:%S %z",
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return None

def dest_mode_octal():
    """Octal permission string for dest directories, e.g. '2755'."""
    return format(dest_mode, 'o')


def shell_owner_group(user, group):
    """
    Quote user:group for a shell command.

    --group can replace dest_group with a name that contains spaces
    (e.g. "domain users"); without quoting, chown/rsync split on the space.
    """
    return shlex.quote("%s:%s" % (user, group))


def ensure_dest_directory(path, dest_host):
    """Create path if needed and set dest_mode (setgid + 755), not umask 775."""
    mode = dest_mode_octal()
    if check_same_host(dest_host) == 0:
        mkdir_command = "%s -p %s" % (mkdir, path)
        chmod_command = "/usr/bin/chmod %s %s" % (mode, path)
    else:
        mkdir_command = "/usr/bin/ssh %s %s -p %s" % (dest_host, mkdir, path)
        chmod_command = "/usr/bin/ssh %s /usr/bin/chmod %s %s" % (dest_host, mode, path)

    mkdir_status = run_command(mkdir_command)
    if mkdir_status != 0:
        logger.error("Failed to create directory: %s" % path)
        sys.exit(1)

    chmod_status = run_command(chmod_command)
    if chmod_status != 0:
        logger.warning(
            "Could not chmod %s on %s; rsync --chmod will set destination modes"
            % (mode, path)
        )


def ensure_install_tree(path, root, dest_host, group):
    """
    mkdir -p path, then give every directory this created below root dest_mode
    and cadtools:<group> ownership. Directories that already existed keep their
    mode and ownership.

    Returns:
        0 on success, 1 on failure.
    """
    created = []
    current = path.rstrip("/")
    while current.startswith(root + "/") and not _directory_exists(current, dest_host):
        created.insert(0, current)
        current = os.path.dirname(current)

    if run_command(_on_host(dest_host, "%s -p %s" % (mkdir, shlex.quote(path)))) != 0:
        logger.error("Failed to create directory: %s on %s" % (path, dest_host))
        return 1

    mode = dest_mode_octal()
    owner_group = shell_owner_group(cadtools_user, group)
    for directory in created:
        # chown before chmod: a chown can clear the setgid bit.
        for command in ("/usr/bin/chown -h %s %s" % (owner_group, shlex.quote(directory)),
                        "/usr/bin/chmod %s %s" % (mode, shlex.quote(directory))):
            if run_command(_on_host(dest_host, command)) != 0:
                logger.error("Failed to give %s mode %s and owner %s:%s on %s"
                             % (directory, mode, cadtools_user, group, dest_host))
                return 1
        if lib.my_globals.get_pretend():
            logger.info("Pretend mode: would create %s with mode %s and owner %s:%s on %s"
                        % (directory, mode, cadtools_user, group, dest_host))
        else:
            logger.info("Created %s with mode %s and owner %s:%s on %s"
                        % (directory, mode, cadtools_user, group, dest_host))
    return 0


def apply_install_permissions(dest, dest_host, group):
    """
    Force installed tree to dest_mode directories, non-group-writable files,
    and cadtools:<group> ownership. rsync --chmod is the main control;
    this pass covers mkdir-created dirs and any bits rsync left behind.
    """
    mode = dest_mode_octal()
    owner_group = shell_owner_group(cadtools_user, group)
    if check_same_host(dest_host) == 0:
        chmod_files = "/usr/bin/chmod -R a=rX,u+w %s" % dest
        chmod_dirs = "/usr/bin/find %s -type d -exec /usr/bin/chmod %s {} +" % (dest, mode)
        chown_cmd = "/usr/bin/chown -R %s %s" % (owner_group, dest)
    else:
        chmod_files = "/usr/bin/ssh %s /usr/bin/chmod -R a=rX,u+w %s" % (dest_host, dest)
        chmod_dirs = "/usr/bin/ssh %s /usr/bin/find %s -type d -exec /usr/bin/chmod %s {} +" % (
            dest_host, dest, mode)
        # Quote the remote command so a group with spaces survives ssh's
        # remote-shell parsing after the local shell strips one quote layer.
        remote_chown = "/usr/bin/chown -R %s %s" % (owner_group, dest)
        chown_cmd = "/usr/bin/ssh %s %s" % (dest_host, shlex.quote(remote_chown))

    for command in (chmod_files, chmod_dirs, chown_cmd):
        status = run_command(command)
        if status != 0:
            logger.warning("Could not fully apply install permissions with: %s" % command)


MAX_EXCLUDE_PATTERNS = 32
MAX_EXCLUDE_LEN = 256


def check_exclude_pattern(pattern):
    """
    Why an install --exclude pattern cannot be used, or None when it can.

    These are the setuid helper's rules: rsync still reads "+ " and "- "
    prefixes on --exclude and "!" clears every earlier rule, so a pattern may
    only ever exclude more from the source.
    """
    if not pattern or len(pattern) > MAX_EXCLUDE_LEN:
        return "an exclude pattern must be 1 to %d characters: %r" % (MAX_EXCLUDE_LEN, pattern)
    if pattern.startswith("!"):
        return "an exclude pattern cannot start with '!': %r" % pattern
    if pattern[0] in "+-" and pattern[1:2] in (" ", ","):
        return "an exclude pattern cannot start with an rsync rule prefix ('+ ', '- '): %r" % pattern
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in pattern):
        return "an exclude pattern cannot contain control characters: %r" % pattern
    return None


def release_copy_options(excludes=(), default_excludes=True, delete=False):
    """
    The rsync options that copy a release.

    etc/rsync_exclude_list.txt applies unless default_excludes is False, then
    each of excludes is added. delete (install --force) removes entries of an
    existing version directory that are no longer in the source; the setuid
    helper always excludes .cadinstall.metadata, which also keeps it from
    being deleted.
    """
    options = ["-av", "--chmod=%s" % rsync_chmod]
    if default_excludes:
        options.append("--exclude-from=%s" % rsync_exclude_file)
    options.extend("--exclude=%s" % shlex.quote(pattern) for pattern in excludes)
    if delete:
        options.append("--delete")
    return " ".join(options)


def install_tool(vendor, tool, version, src, group, dest_host, dest, excludes=(),
                 default_excludes=True):
    """
    Install a tool to the specified destination.
    
    Args:
        dest_host:        The host with write access to /tools_vendor (from siteHash)
        excludes:         Extra rsync exclude patterns (install --exclude)
        default_excludes: Apply etc/rsync_exclude_list.txt (False with
                          install --no-default-excludes)

    Note:
        The caller (install subcommand) validates that the destination does not
        already exist for every site up front, before any installation begins.
        The destination directory is also pre-created by write_metadata so the
        deletion metadata is in place before anything is copied in, so this
        function intentionally does not re-run check_dest here.

        With --force the destination may already hold an earlier copy of the
        version. rsync then runs with --delete, so the result is the source
        tree and nothing left over from before.
    """
    check_src(src)

    logger.info("Copying %s/%s/%s to %s ..." % (vendor,tool,version,dest_host))

    # Create the destination with dest_mode before rsync so umask 0002 cannot
    # leave the version directory group-writable (775).
    ensure_dest_directory(dest, dest_host)

    # Use local rsync if same host, SSH rsync if different host
    # Since /tools_vendor is only writable on specific hosts (siteHash), we must check the actual host
    # --chown sets owner and group. Do not also pass --groupmap: rsync 3.1.3
    # rejects that combination ("--groupmap conflicts with prior --chown").
    # Quote user:group so --group values like "domain users" stay one argument.
    owner_group = shell_owner_group(cadtools_user, group)
    options = release_copy_options(excludes, default_excludes, delete=lib.my_globals.get_force())
    if check_same_host(dest_host) == 0:
        command = (
            "%s %s --chown=%s %s/ %s/"
            % (rsync, options, owner_group, src, dest)
        )
    else:
        # Different host - use SSH rsync. chmod the dest dir that mkdir creates
        # so it is 2755 rather than umask 775.
        command = (
            "%s %s --chown=%s "
            "--rsync-path=\'%s -p %s && /usr/bin/chmod %s %s && %s\' %s/ %s:%s/"
            % (
                rsync,
                options,
                owner_group,
                mkdir,
                dest,
                dest_mode_octal(),
                dest,
                rsync,
                src,
                dest_host,
                dest,
            )
        )
    
    status = run_command(command)

    if status != 0:
        logger.error("Something failed during the installation. Exiting ...")
        sys.exit(1)

    apply_install_permissions(dest, dest_host, group)

    return(status)

def _comment_metadata_lines(comment):
    """
    Turn a --comment value into metadata lines.

    Each non-blank line is written as its own "Comment:" entry so a multi-line
    note (triggering user, pipeline URL, release notes link, and so on) stays
    readable and cannot be mistaken for another metadata field.
    """
    if comment is None:
        return []
    lines = []
    for line in str(comment).splitlines():
        text = line.strip()
        if text:
            lines.append("Comment: %s\n" % text)
    return lines


def _build_metadata_lines(user, started_on, completed_on=None, comment=None):
    """
    Build the list of text lines that make up a .cadinstall.metadata file.

    "Install started on" is recorded at the very beginning of an installation so
    that even an interrupted install (network drop, ctrl-c, etc.) leaves behind a
    metadata file the delete subcommand can act on. "Install completed on" is only
    added once the installation has finished successfully. An optional comment
    records release details supplied with --comment.
    """
    lines = []
    lines.append("Installed by: %s\n" % user)
    lines.append("Install started on: %s\n" % _format_metadata_time(started_on))
    if completed_on is not None:
        lines.append("Install completed on: %s\n" % _format_metadata_time(completed_on))
    ## get fully qualified hostname
    lines.append("Installed from: %s\n" % socket.getfqdn())
    ## get the logfile location
    log_file = lib.my_globals.get_log_file()
    if log_file:
        lines.append("Logfile: %s\n" % log_file)
    ## get the full command with resolved paths
    full_command = lib.my_globals.get_full_command()
    if full_command:
        lines.append("Command: %s\n" % full_command)
    lines.extend(_comment_metadata_lines(comment))
    return lines


def write_metadata(dest, dest_host, started_on, completed_on=None, comment=None, group=None):
    """
    Write installation metadata to the destination directory.

    This is called twice for each site:
      * Once at the very beginning of the installation, before anything is
        copied in (``completed_on`` is None). This establishes the deletion
        policy up front so that an interrupted install can still be deleted.
      * Once after the installation finishes successfully (``completed_on`` is
        set) to record the completion time.

    Args:
        dest:         The destination directory path
        dest_host:    The host with write access to /tools_vendor (from siteHash)
        started_on:   The datetime the install started. The same value is passed
                      on both calls so the "Install started on" timestamp is
                      preserved across the initial and completion writes.
        completed_on: The datetime the install completed, or None for the
                      initial write.
        comment:      Optional release details from --comment. Written on both
                      the initial and completion metadata files. Blank values
                      are omitted.
        group:        Group that owns the vendor and tool directories when the
                      initial write has to create them (default dest_group).

    Returns:
        The rsync exit status (0 on success).

    On the initial write the version directory is not created up front. The
    metadata file is staged locally inside a directory named after the version
    and that directory is rsynced into the tool directory, so rsync only creates
    the version directory once it has read the local source. A TMPDIR that
    cadtools cannot read therefore leaves nothing behind on the publish host.
    """
    pid = os.getpid()
    user = getpass.getuser()
    metadata = ".cadinstall.metadata"
    dest_metadata = dest + "/" + metadata

    phase = "completion" if completed_on is not None else "initial"
    same_host = (check_same_host(dest_host) == 0)
    remote_prefix = "" if same_host else "%s:" % dest_host

    # The staged file is written by this process but copied by rsync, which may
    # run outside this process's mount namespace (listener mode). Honor TMPDIR so
    # a sandboxed caller with a private /tmp can point it at storage both can see.
    stage = tempfile.mkdtemp(prefix="%s.%s.%d." % (metadata, user, pid), dir=tempfile.gettempdir())
    try:
        os.chmod(stage, 0o755)
        stage_version = os.path.join(stage, os.path.basename(dest.rstrip("/")))
        os.mkdir(stage_version)
        os.chmod(stage_version, 0o755)
        tmp_metadata = os.path.join(stage_version, metadata)
        with open(tmp_metadata, 'w') as f:
            for line in _build_metadata_lines(user, started_on, completed_on, comment=comment):
                f.write(line)
        os.chmod(tmp_metadata, 0o755)

        if completed_on is None:
            # rsync will not create missing parents, so make sure the tool
            # directory exists. The version directory itself is created by rsync.
            parent = os.path.dirname(dest.rstrip("/"))
            if ensure_install_tree(parent, os.path.dirname(os.path.dirname(parent)), dest_host,
                                   group or dest_group) != 0:
                return 1

            # -rpt rather than -a: with --force the version directory may already
            # exist and must keep its owner and group.
            command = "/usr/bin/rsync -rptv %s %s%s/" % (stage_version, remote_prefix, parent)
        else:
            command = "/usr/bin/rsync -avp %s %s%s" % (tmp_metadata, remote_prefix, dest_metadata)

        status = run_command(command)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    if status == 0 and completed_on is None:
        # Apply dest_mode (setgid + 755) to the version directory rsync created.
        ensure_dest_directory(dest, dest_host)

    if status == 0:
        logger.info("Wrote %s metadata file: %s on %s" % (phase, dest_metadata, dest_host))
    else:
        logger.warning("Failed to write %s metadata file: %s on %s" % (phase, dest_metadata, dest_host))

    return status


def log_tmpdir_requirements():
    """Explain what TMPDIR must satisfy for the metadata copy to work."""
    logger.error("TMPDIR (%s) must be:" % tempfile.gettempdir())
    logger.error("  * visible to the listener host at the same path "
                 "(a sandbox's private /tmp is not), and")
    logger.error("  * readable by %s, including every parent directory "
                 "(a mode 700 parent such as a private /localdev/<user> blocks it)." % cadtools_user)
    logger.error("Point TMPDIR at shared storage that meets both requirements.")


def check_tmpdir_access():
    """
    Precheck that cadtools can read a file this process writes to TMPDIR.

    The metadata copy is run as cadtools (through the setuid binary, or by the
    listener outside any sandbox), so write a probe file to TMPDIR and have
    cadtools test it through the same execution path. Runs in pretend mode too.

    Returns:
        True if cadtools can read the probe file, False otherwise.
    """
    tmpdir = tempfile.gettempdir()
    logger.info("Checking that %s can read files written to TMPDIR %s ..." % (cadtools_user, tmpdir))

    fd, probe = tempfile.mkstemp(
        prefix=".cadinstall.probe.%s.%d." % (getpass.getuser(), os.getpid()), dir=tmpdir)
    try:
        with os.fdopen(fd, 'w') as f:
            f.write("cadinstall TMPDIR probe\n")
        os.chmod(probe, 0o644)
        status, _ = run_command_with_output("/bin/test -r %s" % probe, log_stderr=False, force_run=True)
    finally:
        os.remove(probe)

    if status != 0:
        logger.error("%s cannot read a file written to TMPDIR: %s" % (cadtools_user, probe))
        log_tmpdir_requirements()
        return False

    logger.info("TMPDIR check passed - %s can read files in %s" % (cadtools_user, tmpdir))
    return True


# Modulefile templates shared by every version of a tool, in order of
# preference: a dot name stays out of `module avail` without a .modulerc hide
# entry. They are never removed or re-pointed by delete.
MODULEFILE_TEMPLATE_NAMES = (".commonModuleFile", "commonModuleFile")


def module_dir_path(vendor, tool):
    """The modulefile directory for vendor/tool, e.g. <module_path>/FOSS/boost."""
    return "%s/%s/%s" % (module_path, vendor, tool)


def _on_host(dest_host, command):
    """command as it has to be run for dest_host: as is locally, through ssh otherwise."""
    if check_same_host(dest_host) == 0:
        return command
    # The remote shell parses the command again, so it travels as one quoted word.
    return "/usr/bin/ssh %s %s" % (dest_host, shlex.quote(command))


def _find_entries(path, dest_host):
    """{name: (type, link_target, mtime)} for the entries of path, or None if it cannot be read."""
    command = "/usr/bin/find %s -mindepth 1 -maxdepth 1 -printf %s" % (
        shlex.quote(path), shlex.quote("%y\\t%f\\t%l\\t%T@\\n"))
    status, output = run_command_with_output(_on_host(dest_host, command),
                                             log_stdout=False, force_run=True)
    if status != 0:
        return None
    entries = {}
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            continue
        entry_type, name, target, mtime = fields
        try:
            entries[name] = (entry_type, target, float(mtime))
        except ValueError:
            continue
    return entries


def list_directory_entries(path, dest_host):
    """
    The entries of path as {name: (type, link_target)}, or None if it cannot be read.

    type is find's %y: 'd' directory, 'l' symlink, 'f' regular file. link_target
    is the raw symlink target ('' for anything else). One find call lists the
    whole directory, so a remote directory costs a single ssh round trip.
    """
    entries = _find_entries(path, dest_host)
    if entries is None:
        return None
    return dict((name, (entry_type, target)) for name, (entry_type, target, _) in entries.items())


def release_install_times(tool_dir, dest_host):
    """
    {version: mtime} for the release directories in tool_dir, or None if it cannot be read.

    The completion metadata is the last thing written into a release, so the
    directory's mtime is when that version finished installing.
    """
    entries = _find_entries(tool_dir, dest_host)
    if entries is None:
        return None
    return dict((name, mtime) for name, (entry_type, _, mtime) in entries.items()
                if entry_type == 'd' and not name.startswith('.'))


def find_modulefile_template(module_dir, dest_host):
    """
    The name of the template a new version modulefile links to, or None.

    .commonModuleFile is preferred over commonModuleFile when both exist.
    """
    for name in MODULEFILE_TEMPLATE_NAMES:
        path = "%s/%s" % (module_dir, name)
        status, _ = run_command_with_output(_on_host(dest_host, "/bin/test -f %s" % shlex.quote(path)),
                                            log_stdout=False, log_stderr=False, force_run=True)
        if status == 0:
            return name
    return None


def _directory_exists(path, dest_host):
    status, _ = run_command_with_output(_on_host(dest_host, "/bin/test -d %s" % shlex.quote(path)),
                                        log_stdout=False, log_stderr=False, force_run=True)
    return status == 0


def symlink_resolves_into(directory, entries, name, target_path):
    """
    True when the symlink name in directory resolves to target_path or into it.

    Links are followed through other symlinks in the same directory, so
    current -> latest -> 1.0 counts as pointing at 1.0. Targets may be relative
    (1.0, ./1.0, 1.0/) or absolute.
    """
    target_path = os.path.normpath(target_path)
    seen = set()
    current = name
    while current in entries and entries[current][0] == 'l' and current not in seen:
        seen.add(current)
        resolved = os.path.normpath(os.path.join(directory, entries[current][1]))
        if resolved == target_path or resolved.startswith(target_path + "/"):
            return True
        if os.path.dirname(resolved) != directory:
            return False
        current = os.path.basename(resolved)
    return False


def links_to_version(tool_dir, entries, version):
    """Names of the symlinks in tool_dir that resolve to version (or into it)."""
    version_path = os.path.join(tool_dir, version)
    return sorted(name for name in entries
                  if symlink_resolves_into(tool_dir, entries, name, version_path))


def other_versions(entries, version):
    """Installed version directories in the tool directory, other than version."""
    return sorted(name for name, (entry_type, _) in entries.items()
                  if entry_type == 'd' and name != version and not name.startswith('.'))


def plan_modulefile_changes(module_dir, entries, version, removed_links=()):
    """
    What has to happen to the other modulefiles before <module_dir>/<version> goes.

    Returns a list of (name, action, argument) for every symlink in module_dir
    that resolves to the version's modulefile:
      * ('remove', None) for an alias named like a symlink that is removed from
        the tool directory (latest, stable, ...), which can no longer load
        anything once the release link is gone;
      * ('symlink', target) when the version modulefile is itself a symlink: the
        dependent is pointed straight at that target;
      * ('hardlink', None) when the version modulefile is a regular file: the
        dependent becomes a hard link to it, so it keeps the content after
        <module_dir>/<version> is removed.
    A dependent of a missing or dangling version modulefile is already broken and
    is left alone.
    """
    version_entry = entries.get(version)
    version_path = os.path.join(module_dir, version)
    changes = []
    for name in sorted(entries):
        if name == version or name in MODULEFILE_TEMPLATE_NAMES:
            continue
        if not symlink_resolves_into(module_dir, entries, name, version_path):
            continue
        if name in removed_links:
            changes.append((name, 'remove', None))
        elif version_entry is None:
            continue
        elif version_entry[0] == 'l':
            changes.append((name, 'symlink', version_entry[1]))
        elif version_entry[0] == 'f':
            changes.append((name, 'hardlink', None))
    return changes


class DeletePlan(object):
    """Everything check_delete() verified for one site and execute_delete() removes."""

    def __init__(self, vendor, tool, version, dest_host, dest, links, module_changes,
                 has_module_file):
        self.vendor = vendor
        self.tool = tool
        self.version = version
        self.dest_host = dest_host
        self.dest = dest
        self.tool_dir = os.path.dirname(dest.rstrip("/"))
        self.links = links
        self.module_dir = module_dir_path(vendor, tool)
        self.module_file = "%s/%s" % (self.module_dir, version)
        self.module_changes = module_changes
        self.has_module_file = has_module_file

    def describe(self):
        """Lines naming everything this plan removes or changes."""
        lines = ["%s on %s" % (self.dest, self.dest_host)]
        lines.extend("  symlink %s/%s" % (self.tool_dir, name) for name in self.links)
        if self.has_module_file:
            lines.append("  modulefile %s" % self.module_file)
        for name, action, argument in self.module_changes:
            lines.append("  modulefile %s/%s: %s%s" % (self.module_dir, name, action,
                                                        " -> %s" % argument if argument else ""))
        return lines


def delete_tool(vendor, tool, version, dest_host, dest, remove_links=False, assume_yes=False):
    """
    Delete vendor/tool/version from one site.

    Returns:
        0 on success, exits the program on any failure.
    """
    return delete_from_sites(vendor, tool, version, [(dest_host, dest_host, dest)],
                             remove_links=remove_links, assume_yes=assume_yes)


def delete_from_sites(vendor, tool, version, targets, remove_links=False, assume_yes=False):
    """
    Delete vendor/tool/version from every (site, dest_host, dest) in targets.

    Every site is checked before anything is removed, and one confirmation
    covers all of them (none with assume_yes), so a check that fails on one
    site cannot leave the version deleted on another.

    Returns:
        0 on success, exits the program on any failure.
    """
    plans = []
    for site, dest_host, dest in targets:
        logger.info("Checking %s on %s ..." % (dest, site))
        plans.append(check_delete(vendor, tool, version, dest_host, dest,
                                  remove_links=remove_links))

    if confirm_delete(plans, assume_yes=assume_yes):
        for (site, _, dest), plan in zip(targets, plans):
            logger.info("Deleting %s from %s ..." % (dest, site))
            execute_delete(plan)
    return 0


def check_delete(vendor, tool, version, dest_host, dest, remove_links=False):
    """
    Verify that vendor/tool/version may be deleted from one site, without
    changing anything, and return the DeletePlan for it.

    This function enforces strict safety controls:
      1. vendor, tool, and version must all be fully defined directory names
         (validated by regex — no empty strings, no ".", no "..").
      2. The installation metadata file (.cadinstall.metadata) must exist and
         must contain the installing user's name; only that user may delete.
      3. The deletion must occur within ``delete_time_limit`` minutes of the
         original installation time.
      4. Symlinks in the tool directory that resolve to the version (latest,
         current, stable, ...) must not be left broken. While other versions
         remain the delete is refused until they are re-targeted with addlink,
         unless remove_links is set. When the version is the last one installed
         they are removed with it.

    confirm_delete() then asks for the interactive "DELETE" confirmation (or
    reports the plan in pretend mode) and execute_delete() performs it.

    Args:
        vendor:    The vendor name (e.g. "synopsys").
        tool:      The tool name (e.g. "vcs").
        version:   The version string (e.g. "2023.12").
        dest_host: The host with write access to /tools_vendor (from siteHash).
        dest:      The full destination path
                   (e.g. /tools_vendor/synopsys/vcs/2023.12).
        remove_links: Remove the symlinks that resolve to version even though
                   other versions remain, instead of refusing.

    Returns:
        The DeletePlan; exits the program when any check fails.
    """
    import re

    pretend = lib.my_globals.get_pretend()

    # ------------------------------------------------------------------ #
    # 1. Validate vendor / tool / version with a strict regex            #
    #    Each component must be a non-empty string that does NOT consist  #
    #    solely of dots (blocks ".", "..", and sneaky "..." etc.) and     #
    #    does not contain path separators or whitespace.                  #
    # ------------------------------------------------------------------ #
    path_component_re = re.compile(r'^(?!\.+$)[A-Za-z0-9][A-Za-z0-9._-]*$')

    for label, value in [('vendor', vendor), ('tool', tool), ('version', version)]:
        if not value or not path_component_re.match(value):
            logger.error("Invalid %s value: '%s'. "
                         "Each of --vendor, --tool, and --version must be a "
                         "non-empty, valid directory name (no dots-only, no "
                         "path separators, no whitespace)." % (label, value))
            sys.exit(1)

    logger.info("Delete request for %s/%s/%s on %s" % (vendor, tool, version, dest_host))

    # ------------------------------------------------------------------ #
    # 2. Verify the installation directory actually exists                #
    # ------------------------------------------------------------------ #
    is_local = (check_same_host(dest_host) == 0)

    if not pretend:
        if is_local:
            test_command = "/bin/test -d %s" % dest
        else:
            test_command = "/usr/bin/ssh %s /bin/test -d %s" % (dest_host, dest)

        test_status = run_command(test_command)
        if test_status != 0:
            logger.error("Destination directory does not exist: %s on %s" % (dest, dest_host))
            sys.exit(1)
    else:
        logger.info("Pretend mode: would verify destination directory exists: %s on %s" % (dest, dest_host))

    # ------------------------------------------------------------------ #
    # 3. Read and parse the metadata file                                #
    # ------------------------------------------------------------------ #
    metadata_file = dest + "/.cadinstall.metadata"
    metadata_contents = None

    if not pretend:
        if is_local:
            cat_command = "/bin/cat %s" % metadata_file
        else:
            cat_command = "/usr/bin/ssh %s /bin/cat %s" % (dest_host, metadata_file)

        status, output = run_command_with_output(cat_command, force_run=False)
        if status != 0 or not output.strip():
            logger.error("Cannot read metadata file: %s on %s" % (metadata_file, dest_host))
            logger.error("Without the metadata file the installing user and install time "
                         "cannot be determined. Deletion is not allowed.")
            sys.exit(1)
        metadata_contents = output.strip()
    else:
        # In pretend mode we still try to read the metadata so we can
        # report whether the conditions *would* be met.
        if is_local:
            cat_command = "/bin/cat %s" % metadata_file
        else:
            cat_command = "/usr/bin/ssh %s /bin/cat %s" % (dest_host, metadata_file)

        status, output = run_command_with_output(cat_command, force_run=True)
        if status != 0 or not output.strip():
            logger.error("Cannot read metadata file: %s on %s" % (metadata_file, dest_host))
            logger.error("Without the metadata file the installing user and install time "
                         "cannot be determined. Deletion would not be allowed.")
            sys.exit(1)
        metadata_contents = output.strip()

    # Parse key fields from the metadata file
    installed_by = None
    install_started_on = None
    install_completed_on = None
    legacy_installed_on = None
    for line in metadata_contents.splitlines():
        if line.startswith("Installed by:"):
            installed_by = line.split(":", 1)[1].strip()
        elif line.startswith("Install started on:"):
            install_started_on = line.split(":", 1)[1].strip()
        elif line.startswith("Install completed on:"):
            install_completed_on = line.split(":", 1)[1].strip()
        elif line.startswith("Installed on:"):
            # Legacy metadata format (pre HWINFRA-938) used a single
            # "Installed on" timestamp. Keep reading it as a fallback so that
            # tools installed with the old format can still be deleted.
            legacy_installed_on = line.split(":", 1)[1].strip()

    # Deletion policy timestamp: prefer the completion time (a fully completed
    # install). If only the start time exists the install was interrupted, so
    # base the policy on when it started. Fall back to the legacy timestamp for
    # metadata written before this field was split.
    if install_completed_on:
        installed_on = install_completed_on
        install_time_label = "Install completed on"
    elif install_started_on:
        installed_on = install_started_on
        install_time_label = "Install started on"
    else:
        installed_on = legacy_installed_on
        install_time_label = "Installed on"

    # ------------------------------------------------------------------ #
    # 4. Verify the current user is the one who performed the install    #
    # ------------------------------------------------------------------ #
    current_user = getpass.getuser()

    if not installed_by:
        logger.error("Could not determine the installing user from the metadata file.")
        logger.error("Deletion is not allowed.")
        sys.exit(1)

    if current_user != installed_by:
        logger.error("Deletion is only permitted by the user who performed the installation.")
        logger.error("Current user : %s" % current_user)
        logger.error("Installed by : %s" % installed_by)
        sys.exit(1)

    logger.info("User check passed: current user '%s' matches installing user '%s'" %
                (current_user, installed_by))

    # ------------------------------------------------------------------ #
    # 5. Verify the deletion is within the allowed time window           #
    # ------------------------------------------------------------------ #
    if not installed_on:
        logger.error("Could not determine the installation timestamp from the metadata file.")
        logger.error("Deletion is not allowed.")
        sys.exit(1)

    install_time = _parse_metadata_time(installed_on)
    if install_time is None:
        logger.error("Could not parse installation timestamp: '%s'" % installed_on)
        logger.error("Deletion is not allowed.")
        sys.exit(1)

    from lib.tool_defs import delete_time_limit
    # Compare against "now" in the same awareness as the stored timestamp:
    # timezone-aware for current metadata, naive for legacy metadata.
    if install_time.tzinfo is not None:
        now = datetime.now(install_time.tzinfo)
    else:
        now = datetime.now()
    elapsed = now - install_time
    elapsed_minutes = elapsed.total_seconds() / 60.0

    if elapsed_minutes > delete_time_limit:
        now_display = _format_metadata_time(now) if now.tzinfo is not None else str(now)
        logger.error("Deletion time window has expired.")
        logger.error("%-19s: %s" % (install_time_label, installed_on))
        logger.error("Current time       : %s" % now_display)
        logger.error("Elapsed            : %.1f minutes" % elapsed_minutes)
        logger.error("Allowed time limit : %d minutes" % delete_time_limit)
        sys.exit(1)

    logger.info("Time check passed: %.1f minutes elapsed (limit: %d minutes)" %
                (elapsed_minutes, delete_time_limit))

    # ------------------------------------------------------------------ #
    # 6. Symlinks and modulefiles that depend on this version            #
    # ------------------------------------------------------------------ #
    tool_dir = os.path.dirname(dest.rstrip("/"))
    tool_entries = list_directory_entries(tool_dir, dest_host)
    if tool_entries is None:
        logger.error("Cannot list %s on %s, so symlinks to %s cannot be checked. "
                     "Deletion is not allowed." % (tool_dir, dest_host, version))
        sys.exit(1)

    links = links_to_version(tool_dir, tool_entries, version)
    remaining = other_versions(tool_entries, version)

    if links and remaining and not remove_links:
        logger.error("Cannot delete %s: these symlinks in %s still point at it:" % (version, tool_dir))
        for name in links:
            logger.error("  %s -> %s" % (name, tool_entries[name][1]))
        logger.error("Other installed versions: %s" % ', '.join(remaining))
        logger.error("Re-target each symlink to another version first:")
        for name in links:
            logger.error("  cadinstall.py addlink --vendor %s --tool %s --version <version> --link %s"
                         % (vendor, tool, name))
        logger.error("or rerun with --remove-links to delete them with this version.")
        logger.error("Nothing has been changed.")
        sys.exit(1)

    if links:
        reason = "--remove-links" if remaining else "this is the last installed version"
        logger.info("Symlinks to remove with %s on %s (%s): %s"
                    % (version, dest_host, reason, ', '.join(links)))

    module_dir = module_dir_path(vendor, tool)
    if _directory_exists(module_dir, dest_host):
        module_entries = list_directory_entries(module_dir, dest_host)
        if module_entries is None:
            logger.error("Cannot list %s on %s, so modulefiles that depend on %s cannot be "
                         "checked. Deletion is not allowed." % (module_dir, dest_host, version))
            sys.exit(1)
    else:
        module_entries = {}
    has_module_file = version in module_entries and version not in MODULEFILE_TEMPLATE_NAMES
    module_changes = plan_modulefile_changes(module_dir, module_entries, version, links)

    return DeletePlan(vendor, tool, version, dest_host, dest, links, module_changes,
                      has_module_file)


def confirm_delete(plans, assume_yes=False):
    """
    Ask once, for every site, for the interactive "DELETE" confirmation.

    In pretend mode the plans are reported instead and False is returned, so
    nothing is removed. Returns True once the user has confirmed, or straight
    away with assume_yes (delete --yes); exits the program when the
    confirmation is refused.
    """
    if lib.my_globals.get_pretend():
        logger.info("Pretend mode: all conditions are met. In a real run the user "
                    "would be prompted to type 'DELETE' to confirm removal of:")
        for plan in plans:
            for line in plan.describe():
                logger.info("  %s" % line)
        logger.info("Pretend mode: no actual removal performed.")
        return False

    logger.info("")
    logger.info("=" * 70)
    logger.info("WARNING: You are about to permanently delete:")
    for plan in plans:
        for line in plan.describe():
            logger.info("  %s" % line)
    logger.info("")
    if assume_yes:
        logger.info("--yes specified: skipping the DELETE confirmation.")
        logger.info("=" * 70)
        return True
    logger.info("Type DELETE (all caps) to confirm: ")
    logger.info("=" * 70)

    try:
        confirmation = input("Confirm deletion by typing DELETE: ")
    except (EOFError, KeyboardInterrupt):
        logger.error("\nDeletion cancelled.")
        sys.exit(1)

    if confirmation != "DELETE":
        logger.error("Confirmation failed. You typed '%s' instead of 'DELETE'." % confirmation)
        logger.error("Deletion cancelled.")
        sys.exit(1)

    logger.info("Confirmation accepted. Proceeding with deletion ...")
    return True


def execute_delete(plan):
    """
    Remove what check_delete() planned for one site.

    Returns:
        0 on success, exits the program on any failure.
    """
    dest_host = plan.dest_host

    # Re-pointing leaves every dependent loading the same content, so it is
    # done before anything is removed and a failure stops the delete here.
    for name, action, argument in plan.module_changes:
        if action == 'remove':
            continue
        dependent = "%s/%s" % (plan.module_dir, name)
        if action == 'symlink':
            command = "/usr/bin/ln -sfn %s %s" % (shlex.quote(argument), shlex.quote(dependent))
        else:
            command = "/usr/bin/ln -f %s %s" % (shlex.quote(plan.module_file), shlex.quote(dependent))
        if run_command(_on_host(dest_host, command)) != 0:
            logger.error("Failed to re-point modulefile %s on %s. Nothing has been deleted on %s."
                         % (dependent, dest_host, dest_host))
            sys.exit(1)
        logger.info("Re-pointed modulefile %s on %s" % (dependent, dest_host))

    for name in plan.links:
        link_path = "%s/%s" % (plan.tool_dir, name)
        if run_command(_on_host(dest_host, "/usr/bin/rm -f %s" % shlex.quote(link_path))) != 0:
            logger.error("Failed to remove symlink %s on %s" % (link_path, dest_host))
            sys.exit(1)
        logger.info("Removed symlink %s on %s" % (link_path, dest_host))

    if run_command(_on_host(dest_host, "/usr/bin/rm -rf %s" % shlex.quote(plan.dest))) != 0:
        logger.error("Something failed during the deletion. Exiting ...")
        sys.exit(1)

    stale_modulefiles = ["%s/%s" % (plan.module_dir, name)
                         for name, action, _ in plan.module_changes if action == 'remove']
    if plan.has_module_file:
        stale_modulefiles.append(plan.module_file)
    for path in stale_modulefiles:
        if run_command(_on_host(dest_host, "/usr/bin/rm -f %s" % shlex.quote(path))) != 0:
            logger.error("%s was deleted but its modulefile %s could not be removed on %s"
                         % (plan.dest, path, dest_host))
            sys.exit(1)
        logger.info("Removed modulefile %s on %s" % (path, dest_host))

    logger.info("Successfully deleted %s/%s/%s on %s"
                % (plan.vendor, plan.tool, plan.version, dest_host))
    return 0


def create_link(dest, vendor, tool, version, link, dest_host):
    """
    Create a symlink in /tools_vendor.
    
    Args:
        dest_host: The host with write access to /tools_vendor (from siteHash)
    """
    logger.info("Creating a symlink called %s/%s/%s/%s that points to ./%s ..." % (dest,vendor,tool,link,version))

    # Use local command if same host, SSH if different host
    if check_same_host(dest_host) == 0:
        # Same host - run command locally
        command = "/usr/bin/ln -sfT ./%s %s/%s/%s/%s" % (version,dest,vendor,tool,link)
    else:
        # Different host - use SSH
        command = "/usr/bin/ssh %s /usr/bin/ln -sfT ./%s %s/%s/%s/%s" % (dest_host, version,dest,vendor,tool,link)
    
    status = run_command(command)

    return(status)

def check_install_permissions(dest, dest_host):
    """
    Check if we have write permissions to create the tool installation directory.
    Walks up from the target path until an existing parent is found, then checks
    that it is writable.

    Args:
        dest: The full destination path (e.g. /tools_vendor/FOSS/verilator/5.046)
        dest_host: The host with write access to /tools_vendor (from siteHash)

    Returns:
        True if permissions are OK, False otherwise.
    """
    logger.info("Checking install directory permissions for %s on %s ..." % (dest, dest_host))

    path_to_check = dest
    while path_to_check != "/" and path_to_check != "":
        if check_same_host(dest_host) == 0:
            exists_command = "/bin/test -d %s" % path_to_check
        else:
            exists_command = "/usr/bin/ssh %s /bin/test -d %s" % (dest_host, path_to_check)

        exists_status, _ = run_command_with_output(exists_command, force_run=True)

        if exists_status == 0:
            if check_same_host(dest_host) == 0:
                write_command = "/bin/test -w %s" % path_to_check
            else:
                write_command = "/usr/bin/ssh %s /bin/test -w %s" % (dest_host, path_to_check)

            write_status, _ = run_command_with_output(write_command, force_run=True)

            if write_status != 0:
                logger.error("No write permission to create install directory. Cannot write to: %s on %s" % (path_to_check, dest_host))
                return False
            else:
                logger.info("Install directory permissions check passed - can write to: %s on %s" % (path_to_check, dest_host))
                return True

        path_to_check = os.path.dirname(path_to_check)

    logger.error("Could not find any existing parent directory for install path: %s on %s" % (dest, dest_host))
    return False

def check_module_permissions(vendor, tool, dest_host):
    """
    Check if we have write permissions to create the vendor/tool module directory.
    This checks the first existing parent directory in the path to ensure we can
    create all necessary subdirectories.
    
    Args:
        dest_host: The host with write access to /tools_vendor (from siteHash)
    
    Returns:
        True if permissions are OK, False otherwise.
    """
    logger.info("Checking module directory permissions for %s/%s on %s ..." % (vendor, tool, dest_host))
    
    # Build the full path that needs to be created
    vendor_tool_path = "%s/%s/%s" % (module_path, vendor, tool)
    
    # Find the first existing parent directory by walking up the path
    path_to_check = vendor_tool_path
    while path_to_check != "/" and path_to_check != "":
        # Check if this directory exists
        if check_same_host(dest_host) == 0:
            exists_command = "/bin/test -d %s" % path_to_check
        else:
            exists_command = "/usr/bin/ssh %s /bin/test -d %s" % (dest_host, path_to_check)
        
        exists_status, _ = run_command_with_output(exists_command, force_run=True)
        
        if exists_status == 0:
            # This directory exists, check if it's writable
            if check_same_host(dest_host) == 0:
                write_command = "/bin/test -w %s" % path_to_check
            else:
                write_command = "/usr/bin/ssh %s /bin/test -w %s" % (dest_host, path_to_check)
            
            write_status, _ = run_command_with_output(write_command, force_run=True)
            
            if write_status != 0:
                logger.error("No write permission to create module directory structure. Cannot write to: %s on %s" % (path_to_check, dest_host))
                return False
            else:
                logger.info("Module directory permissions check passed - can write to: %s" % path_to_check)
                return True
        
        # Move up one directory level
        path_to_check = os.path.dirname(path_to_check)
    
    # If we got here, we couldn't find any existing parent directory
    logger.error("Could not find any existing parent directory for module path: %s on %s" % (vendor_tool_path, dest_host))
    return False

DEFAULT_MODULEFILE_TEMPLATE = """\
#%Module1.0#####################################################################
##
## @TOOL@ module
##
## Generated by cadinstall on the first install of @VENDOR@/@TOOL@. It derives the
## version from the invoking module name, so one file backs every
## <version> -> .commonModuleFile symlink in this directory. Review it for
## tool-specific settings (extra environment variables, non-standard layouts).
##
proc ModulesHelp { } {
    global version tool
    puts stderr "\\tLoads the environment for $tool"
    puts stderr "\\n\\tVersion $version\\n"
}

set tool        "@TOOL@"
set version     [file tail [module-info name]]
set baseDir     "@BASEDIR@"
set installDir  "$baseDir/$version"

conflict "[file dirname [module-info name]]"

module-whatis "Loads the $tool environment for version $version"

if { [file isdirectory "$installDir/bin"] } {
    prepend-path PATH "$installDir/bin"
}

if { [file isdirectory "$installDir/share/man"] } {
    prepend-path MANPATH "$installDir/share/man"
} elseif { [file isdirectory "$installDir/man"] } {
    prepend-path MANPATH "$installDir/man"
}

if { [file isdirectory "$installDir/share/info"] } {
    prepend-path INFOPATH "$installDir/share/info"
}

if { [file isdirectory "$installDir/lib64"] } {
    prepend-path LD_LIBRARY_PATH "$installDir/lib64"
}

if { [file isdirectory "$installDir/lib"] } {
    prepend-path LD_LIBRARY_PATH "$installDir/lib"
}

if { [file isdirectory "$installDir/include"] } {
    prepend-path CPATH "$installDir/include"
}

if { [module-info mode load] } {
    puts stderr "Loading:   $tool version $version"
}
if { [module-info mode remove] } {
    puts stderr "Unloading: $tool version $version"
}
"""


def default_modulefile_template(vendor, tool):
    """The text of the .commonModuleFile generated for a tool that has no template."""
    return (DEFAULT_MODULEFILE_TEMPLATE
            .replace("@VENDOR@", vendor)
            .replace("@TOOL@", tool)
            .replace("@BASEDIR@", "%s/%s/%s" % (dest, vendor, tool)))


def write_modulefile_template(vendor, tool, dest_host, group):
    """
    Create <module_dir>/.commonModuleFile (0644, cadtools:<group>) from the
    default template.

    Like the metadata file, it is staged in TMPDIR and copied by rsync as
    cadtools, so the staging copy has to be readable by cadtools.

    Returns:
        0 on success, non-zero on failure.
    """
    name = MODULEFILE_TEMPLATE_NAMES[0]
    target = "%s/%s" % (module_dir_path(vendor, tool), name)
    remote_prefix = "" if check_same_host(dest_host) == 0 else "%s:" % dest_host

    stage = tempfile.mkdtemp(prefix="%s.%s.%d." % (name, getpass.getuser(), os.getpid()),
                             dir=tempfile.gettempdir())
    try:
        os.chmod(stage, 0o755)
        staged = os.path.join(stage, name)
        with open(staged, "w") as handle:
            handle.write(default_modulefile_template(vendor, tool))
        os.chmod(staged, 0o644)
        status = run_command("/usr/bin/rsync -avp %s %s%s" % (staged, remote_prefix, target))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    if status != 0:
        logger.error("Failed to create modulefile template %s on %s" % (target, dest_host))
        return status

    owner_group = shell_owner_group(cadtools_user, group)
    status = run_command(_on_host(dest_host, "/usr/bin/chown -h %s %s" % (owner_group, shlex.quote(target))))
    if status != 0:
        logger.error("Failed to give %s owner %s:%s on %s" % (target, cadtools_user, group, dest_host))
        return status

    logger.warning("Generated the default modulefile template %s on %s. Review it for "
                   "tool-specific settings." % (target, dest_host))
    return 0


MAX_MODULEFILE_BYTES = 1024 * 1024


def check_modulefile(path):
    """
    Why the --modulefile at path cannot be installed, or None when it can.

    It has to be a readable, non-empty regular file of at most 1 MiB (the
    setuid helper's limit for a staged file) that starts with the #%Module
    cookie, without which module refuses to load it.
    """
    if not os.path.isfile(path):
        return "%s is not a regular file" % path
    if not os.access(path, os.R_OK):
        return "%s is not readable" % path
    size = os.path.getsize(path)
    if size == 0:
        return "%s is empty" % path
    if size > MAX_MODULEFILE_BYTES:
        return "%s is larger than %d bytes" % (path, MAX_MODULEFILE_BYTES)
    with open(path, "rb") as handle:
        if not handle.read(len(b"#%Module")) == b"#%Module":
            return "%s does not start with #%%Module" % path
    return None


def _resolve_module_entry(entries, name):
    """
    The regular file in the module directory that name resolves to, or None.

    Only symlinks to a name in the same directory are followed, since those are
    the only links the setuid helper can recreate.
    """
    seen = set()
    while name in entries and name not in seen:
        seen.add(name)
        entry_type, target = entries[name]
        if entry_type == 'f':
            return name
        if entry_type != 'l':
            return None
        target = os.path.normpath(target)
        if "/" in target or target in (".", ".."):
            return None
        name = target
    return None


def inherited_modulefile(module_entries, install_times, version):
    """
    How <module_dir>/<version> inherits the modulefile of the most recently
    installed other version, as (action, name), or None when no version has a
    modulefile to inherit.

      * ('symlink', template) when that version uses a template, so later
        edits to the template keep reaching every version;
      * ('hardlink', name) when that version has its own modulefile (from
        --modulefile), so removing one version never changes another.
    """
    newest_first = sorted((v for v in install_times if v != version),
                          key=lambda v: install_times[v], reverse=True)
    for other in newest_first:
        source = _resolve_module_entry(module_entries, other)
        if source is None:
            continue
        if source in MODULEFILE_TEMPLATE_NAMES:
            return ('symlink', source)
        return ('hardlink', source)
    return None


def copy_version_modulefile(path, module_file, dest_host, group):
    """
    Install the --modulefile at path as module_file (0644, cadtools:<group>).

    Staged in TMPDIR and copied by rsync as cadtools, like the metadata file.

    Returns:
        0 on success, non-zero on failure.
    """
    remote_prefix = "" if check_same_host(dest_host) == 0 else "%s:" % dest_host
    stage = tempfile.mkdtemp(prefix=".cadinstall.modulefile.%s.%d." % (getpass.getuser(), os.getpid()),
                             dir=tempfile.gettempdir())
    try:
        os.chmod(stage, 0o755)
        staged = os.path.join(stage, os.path.basename(module_file))
        shutil.copyfile(path, staged)
        os.chmod(staged, 0o644)
        status = run_command("/usr/bin/rsync -avp %s %s%s" % (staged, remote_prefix, module_file))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    if status != 0:
        logger.error("Failed to copy %s to %s on %s" % (path, module_file, dest_host))
        return status

    owner_group = shell_owner_group(cadtools_user, group)
    status = run_command(_on_host(dest_host, "/usr/bin/chown -h %s %s" % (owner_group, shlex.quote(module_file))))
    if status != 0:
        logger.error("Failed to give %s owner %s:%s on %s" % (module_file, cadtools_user, group, dest_host))
    return status


def install_module_files(vendor, tool, version, dest_host, group=None, modulefile=None):
    """
    Install module files for the given vendor/tool/version.

    <module_dir>/<version> becomes, in order of preference:
      * a copy of modulefile (--modulefile), leaving the tool's template alone;
      * the modulefile of the most recently installed other version, inherited
        as described in inherited_modulefile();
      * a symlink to the tool's template: .commonModuleFile when it exists,
        otherwise commonModuleFile. A tool with neither gets a generated
        .commonModuleFile.

    Args:
        dest_host:  The host with write access to /tools_vendor (from siteHash)
        group:      Group that owns created directories, a generated template
                    and a copied modulefile (default dest_group)
        modulefile: Local path of this version's own modulefile, already
                    accepted by check_modulefile()
    """
    logger.info("Installing module files for %s/%s/%s on %s ..." % (vendor, tool, version, dest_host))
    group = group or dest_group

    module_dir = module_dir_path(vendor, tool)
    module_file = "%s/%s" % (module_dir, version)
    
    # Determine if we're working locally or remotely (must check actual host, not just domain)
    is_local = (check_same_host(dest_host) == 0)
    
    mkdir_status = ensure_install_tree(module_dir, module_path, dest_host, group)
    if mkdir_status != 0:
        logger.error("Failed to create module directory: %s" % module_dir)
        return mkdir_status
    
    # Check if existing symlink exists before trying to remove it
    if not lib.my_globals.get_pretend():
        if is_local:
            test_command = "/bin/test -f %s" % module_file
        else:
            test_command = "/usr/bin/ssh %s /bin/test -f %s" % (dest_host, module_file)
        
        test_status = run_command(test_command)
        if test_status == 0:
            # File exists, remove it - use setuid binary through run_command  
            if is_local:
                rm_command = "/usr/bin/rm -f %s" % module_file
            else:
                rm_command = "/usr/bin/ssh %s /usr/bin/rm -f %s" % (dest_host, module_file)
            
            rm_status = run_command(rm_command)
            if rm_status != 0:
                logger.warning("Failed to remove existing module file: %s" % module_file)
            else:
                logger.info("Removed existing module file: %s" % module_file)
    
    if modulefile:
        if lib.my_globals.get_pretend():
            logger.info("Pretend mode: would install %s as %s" % (modulefile, module_file))
        else:
            status = copy_version_modulefile(modulefile, module_file, dest_host, group)
            if status != 0:
                return status
        description = "copy of %s" % modulefile
    else:
        tool_dir = "%s/%s/%s" % (dest, vendor, tool)
        inherited = inherited_modulefile(list_directory_entries(module_dir, dest_host) or {},
                                         release_install_times(tool_dir, dest_host) or {},
                                         version)
        if inherited is not None:
            action, source = inherited
            logger.info("Inheriting the modulefile of the most recently installed version: %s/%s"
                        % (module_dir, source))
        else:
            action, source = 'symlink', find_modulefile_template(module_dir, dest_host)
            if source is not None:
                logger.info("Using modulefile template %s/%s" % (module_dir, source))
            else:
                source = MODULEFILE_TEMPLATE_NAMES[0]
                if lib.my_globals.get_pretend():
                    logger.info("Pretend mode: would generate the default modulefile template %s/%s"
                                % (module_dir, source))
                elif write_modulefile_template(vendor, tool, dest_host, group) != 0:
                    return 1

        # The setuid helper accepts `ln -sfn <name> <module file>` for any single
        # name beside the link, and `ln -f` between two files of one module directory.
        if action == 'symlink':
            command = "/usr/bin/ln -sfn %s %s" % (shlex.quote(source), shlex.quote(module_file))
            description = "symlink to %s" % source
        else:
            command = "/usr/bin/ln -f %s %s" % (shlex.quote("%s/%s" % (module_dir, source)),
                                                shlex.quote(module_file))
            description = "hard link to %s" % source
        ln_status = run_command(_on_host(dest_host, command))
        if ln_status != 0:
            logger.error("Failed to create modulefile %s (%s)" % (module_file, description))
            return ln_status
    
    # test -e follows the symlink, so a link to a missing template fails here
    # (test -L would pass for a dangling link).
    if not lib.my_globals.get_pretend():
        if is_local:
            verify_command = "/bin/test -e %s" % module_file
        else:
            verify_command = "/usr/bin/ssh %s /bin/test -e %s" % (dest_host, module_file)
        
        verify_status = run_command(verify_command)
        if verify_status != 0:
            logger.error("Modulefile %s does not resolve to a file on %s (missing or dangling "
                         "symlink)" % (module_file, dest_host))
            return verify_status
        
        logger.info("Created modulefile %s (%s)" % (module_file, description))
    
    return 0

