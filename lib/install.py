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


# --------------------------------------------------------------------------- #
# Small host-agnostic helpers                                                 #
#                                                                             #
# Every path check in this file has to work locally and on the publish host.   #
# Read-only probes run as the calling user (they only need read access) and    #
# everything that modifies the tree goes through run_command(), which applies  #
# the setuid helper or the listener.                                          #
# --------------------------------------------------------------------------- #

def _is_same_host(dest_host):
    return check_same_host(dest_host) == 0


def _probe(dest_host, command):
    """Run a read-only command on dest_host and return (status, stdout)."""
    if _is_same_host(dest_host):
        return run_command_with_output(command, log_stdout=False, log_stderr=False, force_run=True)
    return run_command_with_output("/usr/bin/ssh %s %s" % (dest_host, command),
                                   log_stdout=False, log_stderr=False, force_run=True)


def _apply(dest_host, command):
    """Run a command that changes dest_host through the privileged executor."""
    if _is_same_host(dest_host):
        return run_command(command)
    return run_command("/usr/bin/ssh %s %s" % (dest_host, command))


def _path_exists(dest_host, path):
    status, _ = _probe(dest_host, "/bin/test -e %s" % shlex.quote(path))
    return status == 0


def _is_directory(dest_host, path):
    status, _ = _probe(dest_host, "/bin/test -d %s" % shlex.quote(path))
    return status == 0


def _is_symlink(dest_host, path):
    status, _ = _probe(dest_host, "/bin/test -L %s" % shlex.quote(path))
    return status == 0


def _is_regular_file(dest_host, path):
    status, _ = _probe(dest_host, "/bin/test -f %s && ! /bin/test -L %s"
                       % (shlex.quote(path), shlex.quote(path)))
    return status == 0


def _readlink(dest_host, path):
    status, output = _probe(dest_host, "/usr/bin/readlink %s" % shlex.quote(path))
    if status != 0:
        return ""
    return output.strip()


def _list_dir(dest_host, path, include_hidden=False):
    """Entry names in path, excluding '.' and '..' (and dot names by default)."""
    status, output = _probe(dest_host, "/usr/bin/ls -1a %s" % shlex.quote(path))
    if status != 0:
        return []
    names = []
    for line in output.splitlines():
        name = line.strip()
        if not name or name in ('.', '..'):
            continue
        if not include_hidden and name.startswith('.'):
            continue
        names.append(name)
    return names


def _mtime(dest_host, path):
    status, output = _probe(dest_host, "/usr/bin/stat -c %%Y %s" % shlex.quote(path))
    if status != 0:
        return None
    try:
        return int(output.strip())
    except ValueError:
        return None


def _missing_dirs(dest_host, path):
    """
    The directories under path (and path itself) that do not exist yet.

    Only those have to be given dest_mode and the install ownership; parents
    that already exist keep the ownership and mode their package uses.
    """
    missing = []
    current = path.rstrip('/')
    while current and current != '/' and not _is_directory(dest_host, current):
        missing.insert(0, current)
        current = os.path.dirname(current)
    return missing


def ensure_install_tree(path, dest_host, group):
    """
    mkdir -p path, then give every directory created here dest_mode and
    cadtools:<group> ownership.

    A first install of a vendor/tool (or of a modulefile directory) used to
    leave the new parents with the caller's umask and ownership, which does not
    match the release conventions and can make a later publish fail.
    """
    mode = dest_mode_octal()
    created = _missing_dirs(dest_host, path)

    mkdir_status = _apply(dest_host, "/usr/bin/mkdir -p %s" % shlex.quote(path))
    if mkdir_status != 0:
        logger.error("Failed to create directory: %s on %s" % (path, dest_host))
        return mkdir_status

    if not created:
        return 0

    if lib.my_globals.get_pretend():
        for directory in created:
            logger.info("Pretend mode: would create %s with mode %s and owner %s:%s"
                        % (directory, mode, cadtools_user, group))
        return 0

    owner_group = shell_owner_group(cadtools_user, group)
    for directory in created:
        logger.info("Created %s with mode %s and owner %s" % (directory, mode, owner_group))
        chmod_status = _apply(dest_host, "/usr/bin/chmod %s %s" % (mode, shlex.quote(directory)))
        if chmod_status != 0:
            logger.warning("Could not chmod %s to %s on %s" % (directory, mode, dest_host))
        chown_status = _apply(dest_host, "/usr/bin/chown -h %s %s"
                             % (owner_group, shlex.quote(directory)))
        if chown_status != 0:
            logger.warning("Could not chown %s to %s on %s" % (directory, owner_group, dest_host))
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


def build_rsync_options(excludes=None, no_default_excludes=False):
    """
    Build the rsync options for a release copy.

    By default the exclusion list shipped in etc/rsync_exclude_list.txt is
    applied, which keeps editor droppings and NFS/Pure artefacts out of a
    release. --no-default-excludes drops that list and --exclude adds patterns,
    so a release that has to ship something the default list excludes (for
    example precompiled __pycache__ directories) can be published without a
    second copy pass.

    .cadinstall.metadata and the .ttconjurer provenance directory are always
    excluded from the source: cadinstall owns the metadata file and writes it
    itself, and provenance is attached after the copy.
    """
    options = ["-av", "--chmod=%s" % rsync_chmod]
    if not no_default_excludes:
        options.append("--exclude-from=%s" % rsync_exclude_file)
    for pattern in excludes or []:
        options.append("--exclude=%s" % shlex.quote(pattern))
    options.append("--exclude=%s" % shlex.quote(".cadinstall.metadata"))
    options.append("--exclude=%s" % shlex.quote(".ttconjurer"))
    return " ".join(options)


def install_tool(vendor, tool, version, src, group, dest_host, dest,
                 excludes=None, no_default_excludes=False):
    """
    Install a tool to the specified destination.
    
    Args:
        dest_host: The host with write access to /tools_vendor (from siteHash)
        excludes: extra rsync --exclude patterns
        no_default_excludes: skip etc/rsync_exclude_list.txt

    Note:
        The caller (install subcommand) validates that the destination does not
        already exist for every site up front, before any installation begins.
        The destination directory is also pre-created by write_metadata so the
        deletion metadata is in place before anything is copied in, so this
        function intentionally does not re-run check_dest here.

        With --force the destination may already exist. Every file is then
        copied again, but rsync is also run with --delete so entries that are
        no longer in the source tree do not survive as stale files of the new
        release. Without --delete a re-install of the same version can leave
        files behind that were removed upstream.
    """
    check_src(src)

    logger.info("Copying %s/%s/%s to %s ..." % (vendor,tool,version,dest_host))

    # Create the destination with dest_mode before rsync so umask 0002 cannot
    # leave the version directory group-writable (775).
    ensure_dest_directory(dest, dest_host)

    force = lib.my_globals.get_force()
    options = build_rsync_options(excludes, no_default_excludes)
    if force:
        # --delete only makes sense when the version directory already exists;
        # it is still correct for a fresh copy, where nothing is removed.
        options = options + " --delete"

    # Use local rsync if same host, SSH rsync if different host
    # Since /tools_vendor is only writable on specific hosts (siteHash), we must check the actual host
    # --chown sets owner and group. Do not also pass --groupmap: rsync 3.1.3
    # rejects that combination ("--groupmap conflicts with prior --chown").
    # Quote user:group so --group values like "domain users" stay one argument.
    owner_group = shell_owner_group(cadtools_user, group)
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
        group:        Install group for directories created by this call.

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
    install_group = group or dest_group

    phase = "completion" if completed_on is not None else "initial"
    same_host = (check_same_host(dest_host) == 0)
    remote_prefix = "" if same_host else "%s:" % dest_host

    # The staged file is written by this process but copied by rsync, which may
    # run outside this process's mount namespace (listener mode). Honor TMPDIR so
    # a sandboxed caller with a private /tmp can point it at storage both can see.
    #
    # The staging tree is written by this process and read only by the copy that
    # follows, so it stays owner-only: the directories and the metadata file are
    # created 0700/0600 and then given to cadtools, which is the account that
    # reads them. No group or other permission is needed at any point.
    stage = tempfile.mkdtemp(prefix="%s.%s.%d." % (metadata, user, pid), dir=tempfile.gettempdir())
    try:
        stage_version = os.path.join(stage, os.path.basename(dest.rstrip("/")))
        os.mkdir(stage_version)
        tmp_metadata = os.path.join(stage_version, metadata)
        fd = os.open(tmp_metadata, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            for line in _build_metadata_lines(user, started_on, completed_on, comment=comment):
                f.write(line)
        if completed_on is None:
            # The initial write stages a directory tree, so the copy has to
            # traverse it; hand the whole tree to the installer account.
            _give_staged_file_to_installer(stage, tmp_metadata, install_group, [stage_version])
        else:
            # The completion write is one small file inside an existing release
            # directory, so only the file itself is handed over.
            _give_staged_file_to_installer(stage, tmp_metadata, install_group)

        if completed_on is None:
            # rsync will not create missing parents, so make sure the tool
            # directory exists. A brand-new vendor/tool tree is created here, so
            # it gets dest_mode and the install ownership as well. The version
            # directory itself is created by rsync.
            parent = os.path.dirname(dest.rstrip("/"))
            if ensure_install_tree(parent, dest_host, install_group) != 0:
                logger.error("Failed to create directory: %s on %s" % (parent, dest_host))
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
        # mkstemp creates the probe owner-only. It is handed to cadtools instead
        # of being made group/other readable, so the probe tests exactly the
        # access the copy that follows will have (its own directory, never TMPDIR
        # itself, is chowned).
        with os.fdopen(fd, 'w') as f:
            f.write("cadinstall TMPDIR probe\n")
        _hand_file_to_installer(probe, dest_group)
        status, _ = run_command_with_output("/bin/test -r %s" % probe, log_stderr=False, force_run=True)
    finally:
        os.remove(probe)

    if status != 0:
        logger.error("%s cannot read a file written to TMPDIR: %s" % (cadtools_user, probe))
        log_tmpdir_requirements()
        return False

    logger.info("TMPDIR check passed - %s can read files in %s" % (cadtools_user, tmpdir))
    return True

def tool_directory(dest, vendor, tool):
    """The directory that holds every version of a tool."""
    return "%s/%s/%s" % (dest, vendor, tool)


def tool_dir_of(dest):
    """
    The tool directory that holds dest, where dest is a version directory.

    delete_tool() receives the version directory (e.g.
    /tools_vendor/FOSS/boost/1.89.0) rather than the release root, so the
    directory holding the symlinks is its parent.
    """
    return os.path.dirname(dest.rstrip('/'))


def versions_targeting(dest, vendor, tool, version, dest_host):
    """
    Symlinks in the tool directory that resolve to version.

    A link is counted when its target, with any ./ prefix and trailing slash
    removed, is exactly the version being deleted. Links that point elsewhere
    (another version, or a nested path) are left alone.
    """
    tool_dir = tool_dir_of(dest)
    links = []
    for name in _list_dir(dest_host, tool_dir, include_hidden=True):
        path = os.path.join(tool_dir, name)
        if not _is_symlink(dest_host, path):
            continue
        target = _readlink(dest_host, path).lstrip('./').rstrip('/')
        if target == version:
            links.append(name)
    return links


def remaining_versions(dest, vendor, tool, version, dest_host):
    """Installed version directories other than version, in the tool directory."""
    tool_dir = tool_dir_of(dest)
    remaining = []
    for name in _list_dir(dest_host, tool_dir, include_hidden=True):
        if name == version or name.startswith('.'):
            continue
        path = os.path.join(tool_dir, name)
        if _is_directory(dest_host, path) and not _is_symlink(dest_host, path):
            remaining.append(name)
    return remaining


def modulefiles_referencing(dest_host, module_dir, version):
    """Version modulefiles in module_dir that are symlinks to version's modulefile."""
    dependents = []
    for name in _list_dir(dest_host, module_dir, include_hidden=True):
        if name in MODULEFILE_TEMPLATE_NAMES or name == version:
            continue
        path = os.path.join(module_dir, name)
        if not _is_symlink(dest_host, path):
            continue
        if _readlink(dest_host, path).lstrip('./') == version:
            dependents.append(name)
    return dependents


def remove_modulefile(vendor, tool, version, dest_host):
    """
    Remove <module_dir>/<version> and keep the other modulefiles intact.

    A modulefile symlink that points at the version being removed is
    re-targeted first: at the file that version's entry resolves to, so the
    dependent version keeps loading the same content, or at the remaining
    template when the target is being removed as well. Version modulefiles
    installed by cadinstall are hard links, so removing one cannot break
    another one.
    """
    module_dir = module_dir_path(vendor, tool)
    module_file = "%s/%s" % (module_dir, version)

    if not _path_exists(dest_host, module_file) and not _is_symlink(dest_host, module_file):
        logger.info("No modulefile to remove: %s" % module_file)
        return 0

    if _is_symlink(dest_host, module_file):
        target = _readlink(dest_host, module_file).lstrip('./')
        replacement = None
        if target:
            resolved = os.path.join(module_dir, target)
            if _path_exists(dest_host, resolved) and not os.path.basename(resolved) in MODULEFILE_TEMPLATE_NAMES:
                replacement = target
            elif _path_exists(dest_host, resolved):
                replacement = None
            else:
                template = _resolve_modulefile_template(dest_host, module_dir)
                replacement = os.path.basename(template) if template else None
        for name in modulefiles_referencing(dest_host, module_dir, version):
            dependent = os.path.join(module_dir, name)
            if replacement:
                logger.info("Re-pointing %s at %s" % (dependent, replacement))
                status = _apply(dest_host, "/usr/bin/ln -sfn %s %s"
                                % (shlex.quote(replacement), shlex.quote(dependent)))
            else:
                # Nothing left to point at: replace the symlink with a copy of
                # its content so the dependent version keeps a usable modulefile.
                logger.info("Copying %s content into %s before removing it" % (dependent, module_file))
                status = _apply(dest_host, "/usr/bin/cp -L %s %s"
                                % (shlex.quote(module_file), shlex.quote(dependent)))
            if status != 0:
                logger.warning("Could not update dependent modulefile %s" % dependent)

    status = _apply(dest_host, "/usr/bin/rm -f %s" % shlex.quote(module_file))
    if status != 0:
        logger.warning("Failed to remove modulefile: %s on %s" % (module_file, dest_host))
        return status

    logger.info("Removed modulefile: %s on %s" % (module_file, dest_host))
    return 0


def delete_tool(vendor, tool, version, dest_host, dest, yes=False, remove_links=False):
    """
    Delete a previously installed vendor/tool/version from the specified destination.

    This function enforces strict safety controls:
      1. vendor, tool, and version must all be fully defined directory names
         (validated by regex — no empty strings, no ".", no "..").
      2. The installation metadata file (.cadinstall.metadata) must exist and
         must contain the installing user's name; only that user may delete.
      3. The deletion must occur within ``delete_time_limit`` minutes of the
         original installation time.
      4. A version that latest/current/stable (or any other symlink in the tool
         directory) still points at must not be deleted while other versions
         remain: the links would be left broken. Re-target them with
         `cadinstall addlink` first, or pass --remove-links. When the last
         installed version is deleted, those links cannot point anywhere, so
         they are removed with it.
      5. The version's modulefile is removed as well, after any modulefile that
         referenced it is re-pointed, so no version keeps a dangling modulefile.
      6. The caller must interactively type "DELETE" (all caps) to confirm,
         unless --yes was given.
      7. Pretend mode reports whether all conditions are met but does not
         actually remove anything.

    Args:
        vendor:    The vendor name (e.g. "synopsys").
        tool:      The tool name (e.g. "vcs").
        version:   The version string (e.g. "2023.12").
        dest_host: The host with write access to /tools_vendor (from siteHash).
        dest:      The full destination path
                   (e.g. /tools_vendor/synopsys/vcs/2023.12).
        yes:       Skip the interactive confirmation.
        remove_links: Remove symlinks that point at version even when other
                   versions remain, instead of refusing.

    Returns:
        0 on success, exits the program on any failure.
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
    # 5b. Symlinks that point at this version                            #
    #                                                                     #
    # Deleting a version a link still points at leaves that link broken.  #
    # While another version exists the link can be re-targeted, so refuse  #
    # and ask for that. When this is the last version there is nothing to  #
    # point at, so the links are removed together with it (or when         #
    # --remove-links asks for it explicitly).                             #
    # ------------------------------------------------------------------ #
    links = versions_targeting(dest, vendor, tool, version, dest_host) if not pretend \
        else []
    other_versions = remaining_versions(dest, vendor, tool, version, dest_host) if not pretend \
        else []
    remove_link_names = []

    if links:
        if other_versions and not remove_links:
            logger.error("Cannot delete %s/%s/%s: these symlinks in %s still point at it:"
                         % (vendor, tool, version, tool_dir_of(dest)))
            for name in links:
                logger.error("  %s -> %s" % (name, version))
            logger.error("")
            logger.error("Re-target each one first, for example:")
            logger.error("  cadinstall.py addlink --vendor %s --tool %s --version %s --link %s"
                         % (vendor, tool, other_versions[-1], links[0]))
            logger.error("or delete the version and its symlinks with --remove-links.")
            logger.error("Nothing has been changed.")
            sys.exit(1)
        remove_link_names = links
        logger.info("Symlinks that will be removed with this version: %s"
                    % ', '.join(remove_link_names))

    # ------------------------------------------------------------------ #
    # 6. Interactive confirmation — user must type DELETE                 #
    # ------------------------------------------------------------------ #
    if pretend:
        logger.info("Pretend mode: all conditions are met. In a real run the user "
                     "would be prompted to type 'DELETE' to confirm removal of:")
        logger.info("  %s on %s" % (dest, dest_host))
        if remove_link_names:
            logger.info("Pretend mode: would also remove symlinks: %s"
                        % ', '.join(remove_link_names))
        logger.info("Pretend mode: would remove modulefile %s/%s"
                    % (module_dir_path(vendor, tool), version))
        logger.info("Pretend mode: no actual removal performed.")
        return 0

    if yes:
        logger.info("--yes specified: skipping the DELETE confirmation.")
    else:
        logger.info("")
        logger.info("=" * 70)
        logger.info("WARNING: You are about to permanently delete:")
        logger.info("  %s on %s" % (dest, dest_host))
        for name in remove_link_names:
            logger.info("  symlink %s" % os.path.join(tool_dir_of(dest), name))
        logger.info("")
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

    # ------------------------------------------------------------------ #
    # 7. Perform the actual removal                                      #
    # ------------------------------------------------------------------ #
    for name in remove_link_names:
        link_path = os.path.join(tool_dir_of(dest), name)
        link_status = _apply(dest_host, "/usr/bin/rm -f %s" % shlex.quote(link_path))
        if link_status != 0:
            logger.error("Failed to remove symlink: %s on %s" % (link_path, dest_host))
            sys.exit(1)
        logger.info("Removed symlink: %s on %s" % (link_path, dest_host))

    rm_status = _apply(dest_host, "/usr/bin/rm -rf %s" % shlex.quote(dest))
    if rm_status != 0:
        logger.error("Something failed during the deletion. Exiting ...")
        sys.exit(1)

    # The modulefile goes with the version it belongs to. Removing it after the
    # release directory means a failure here leaves a modulefile pointing at a
    # missing release, which is visible, rather than a release missing its
    # modulefile, which is not.
    remove_modulefile(vendor, tool, version, dest_host)

    logger.info("Successfully deleted %s/%s/%s on %s" % (vendor, tool, version, dest_host))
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

MODULEFILE_DEFAULT_NAME = ".commonModuleFile"
MODULEFILE_LEGACY_NAMES = ("commonModuleFile",)
# Names that are templates rather than selectable versions.
MODULEFILE_TEMPLATE_NAMES = (MODULEFILE_DEFAULT_NAME,) + MODULEFILE_LEGACY_NAMES


def module_dir_path(vendor, tool):
    """The modulefile directory for vendor/tool, e.g. .../modulefiles/FOSS/boost."""
    return "%s/%s/%s" % (module_path, vendor, tool)


def default_modulefile_text(vendor, tool):
    """
    The template written for a tool that has none yet.

    It matches what the release conventions expect from a generated modulefile:
    the tool name and version come from the module being loaded, and $baseDir is
    the tool directory that holds every version directory.
    """
    return """#%%Module1.0#####################################################################
##
## modules modulefile
##
proc ModulesHelp { } {
        global version prefix tool

        puts stderr "\\tLoads the environment for \\$tool"
        puts stderr "\\n\\tVersion \\$version\\n"
}

set     tool            "%(tool)s"
set     version         [file tail [module-info name]]
set     baseDir         %(base)s

conflict            "[file dirname [module-info name]]"

module-whatis       "Loads the \\$tool environment for version \\$version"

prepend-path    PATH    \\$baseDir/\\$version/bin

if { [module-info mode load] } {
        puts stderr "Loading:   \\$tool version \\$version"
}
if { [module-info mode remove] } {
        puts stderr "Unloading: \\$tool version \\$version"
}
""" % {"tool": tool, "base": "%s/%s/%s" % (dest, vendor, tool)}


def _copy_file(dest_host, local_path, dest_path, group, mode="644"):
    """Copy a local file to dest_path with ownership cadtools:<group>."""
    owner_group = shell_owner_group(cadtools_user, group)
    remote = "%s:%s" % (dest_host, dest_path) if not _is_same_host(dest_host) else dest_path
    command = "/usr/bin/rsync -avp --chmod=F%s --chown=%s %s %s" % (
        mode.lstrip('0') or '644', owner_group, shlex.quote(local_path), remote)
    status = run_command(command)
    if status != 0:
        logger.error("Failed to copy %s to %s on %s" % (local_path, dest_path, dest_host))
    return status


def _write_default_modulefile_template(dest_host, module_dir, vendor, tool, group):
    """
    Create <module_dir>/.commonModuleFile for a tool that has no template yet.

    The template is staged in TMPDIR because rsync copies it as cadtools. Rather
    than widening it so cadtools can read it, the staged copy is given to
    cadtools outright and left owner-only: nothing outside the install account
    ever has a reason to read the staging copy, and the installed modulefile it
    is copied to carries the permissions a modulefile needs. It is created with
    O_EXCL so an existing file is never adopted.
    """
    template = os.path.join(module_dir, MODULEFILE_DEFAULT_NAME)
    logger.info("No modulefile template for %s/%s; creating %s on %s"
                % (vendor, tool, template, dest_host))

    stage = tempfile.mkdtemp(prefix=".cadinstall.modulefile.%s.%d." % (getpass.getuser(), os.getpid()),
                             dir=tempfile.gettempdir())
    try:
        local = os.path.join(stage, MODULEFILE_DEFAULT_NAME)
        fd = os.open(local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as handle:
            handle.write(default_modulefile_text(vendor, tool))
        _give_staged_file_to_installer(stage, local, group)
        return _copy_file(dest_host, local, template, group)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _hand_file_to_installer(path, group):
    """Give one file to the install account and leave it owner-only."""
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    _chown_to_installer(path, group)


def _chown_to_installer(path, group):
    """chown -h one path to the install account through the local executor."""
    owner_group = shell_owner_group(cadtools_user, group)
    status = run_command("/usr/bin/chown -h %s %s" % (owner_group, shlex.quote(path)))
    if status != 0:
        logger.warning("Could not give %s to %s; the copy may not be able to read it"
                       % (path, owner_group))


def _give_staged_file_to_installer(stage, local_path, group, extra_dirs=()):
    """
    Hand a staged directory tree to the account that copies it, owner-only.

    cadtools has to read the staging directory and the file in it, but not
    because of anyone else: the simplest way to express that is to make
    cadtools the owner, which leaves the mode at 0700/0600 with no group or
    other permission at all.

    Only paths this process created may be passed here: the caller owns stage,
    so chowning it cannot disturb a shared directory.

    The staging directory is always local (this process's TMPDIR), so the chown
    runs through the local executor rather than over the destination host.
    """
    os.chmod(stage, stat.S_IRWXU)
    os.chmod(local_path, stat.S_IRUSR | stat.S_IWUSR)
    for directory in extra_dirs:
        os.chmod(directory, stat.S_IRWXU)
    for path in (stage, local_path, *extra_dirs):
        _chown_to_installer(path, group)


def _resolve_modulefile_template(dest_host, module_dir):
    """
    The template a new version modulefile is linked to, or None.

    .commonModuleFile is preferred: a dot name does not show up in
    `module avail` on its own, so a tool can keep its template out of the
    selectable versions without a module-hide entry.
    """
    for name in MODULEFILE_TEMPLATE_NAMES:
        candidate = os.path.join(module_dir, name)
        if _is_regular_file(dest_host, candidate):
            return candidate
    return None


def _previous_version_modulefile(dest_host, module_dir, tool_dir, version):
    """
    The modulefile of the most recently installed other version, or None.

    The release directory mtime is the install completion time, so the newest
    version directory that also has a modulefile is the one a new version
    inherits its modulefile from.
    """
    candidates = []
    for name in _list_dir(dest_host, module_dir, include_hidden=True):
        if name in MODULEFILE_TEMPLATE_NAMES or name.startswith('.'):
            continue
        if name == version:
            continue
        module_file = os.path.join(module_dir, name)
        if not _path_exists(dest_host, module_file):
            continue
        stamp = _mtime(dest_host, os.path.join(tool_dir, name))
        candidates.append((stamp if stamp is not None else 0, module_file))
    if not candidates:
        return None
    candidates.sort()
    return candidates[-1][1]


def install_module_files(vendor, tool, version, dest_host, group=None, user_modulefile=None):
    """
    Install the modulefile for vendor/tool/version.

    The version modulefile is one of:
      * the file given with --modulefile, installed as a regular file, which
        leaves the tool's template untouched;
      * a hard link to the modulefile of the most recently installed version,
        so a new version keeps using whatever modulefile the previous version
        was published with;
      * a hard link to the tool's template, preferring .commonModuleFile over
        commonModuleFile, or to a template generated here for a tool whose
        first version is being installed.

    Hard links are used so that removing one version's modulefile never changes
    another version's content, and so that deleting a version cannot leave a
    dangling modulefile behind.

    Args:
        dest_host:     The host with write access to /tools_vendor (from siteHash)
        group:         Install group for created directories and files
        user_modulefile: Local path of a modulefile for this version (--modulefile)
    """
    logger.info("Installing module files for %s/%s/%s on %s ..." % (vendor, tool, version, dest_host))
    install_group = group or dest_group

    module_dir = module_dir_path(vendor, tool)
    module_file = "%s/%s" % (module_dir, version)

    if not lib.my_globals.get_pretend():
        if _path_exists(dest_host, os.path.join(dest, vendor, tool)) and \
                not _is_directory(dest_host, os.path.join(dest, vendor, tool)):
            logger.error("Tool path is not a directory: %s/%s/%s" % (dest, vendor, tool))
            return 1

    # Create <module_path>/<vendor>/<tool>, giving any directory created here
    # dest_mode and the install ownership.
    mkdir_status = ensure_install_tree(module_dir, dest_host, install_group)
    if mkdir_status != 0:
        return mkdir_status

    if lib.my_globals.get_pretend():
        logger.info("Pretend mode: would install modulefile %s on %s" % (module_file, dest_host))
        return 0

    # Remove the existing entry first: a reinstall of a version must not
    # modify a file other versions may share an inode with.
    if _path_exists(dest_host, module_file) or _is_symlink(dest_host, module_file):
        rm_status = _apply(dest_host, "/usr/bin/rm -f %s" % shlex.quote(module_file))
        if rm_status != 0:
            logger.warning("Failed to remove existing module file: %s" % module_file)

    if user_modulefile:
        status = _copy_file(dest_host, user_modulefile, module_file, install_group)
        if status != 0:
            return status
        logger.info("Installed modulefile from %s as %s on %s"
                    % (user_modulefile, module_file, dest_host))
    else:
        tool_dir = os.path.join(dest, vendor, tool)
        target = _previous_version_modulefile(dest_host, module_dir, tool_dir, version)
        if target:
            logger.info("Using the modulefile of the previous version: %s" % target)
        else:
            target = _resolve_modulefile_template(dest_host, module_dir)
            if target:
                logger.info("Using the modulefile template: %s" % target)
            else:
                if _write_default_modulefile_template(dest_host, module_dir, vendor, tool,
                                                      install_group) != 0:
                    return 1
                target = os.path.join(module_dir, MODULEFILE_DEFAULT_NAME)
                logger.info("Using the generated modulefile template: %s" % target)

        # ln follows the source, so when the previous modulefile is a legacy
        # symlink this links the template it points at and the new version no
        # longer depends on that other version's entry.
        ln_status = _apply(dest_host, "/usr/bin/ln -f %s %s" % (
            shlex.quote(target), shlex.quote(module_file)))
        if ln_status != 0:
            logger.error("Failed to link modulefile %s -> %s on %s"
                         % (module_file, target, dest_host))
            return ln_status
        logger.info("Linked modulefile %s -> %s on %s" % (module_file, target, dest_host))

    if not _path_exists(dest_host, module_file):
        logger.error("Modulefile installation failed - %s does not exist on %s"
                     % (module_file, dest_host))
        return 1

    return 0


# Files a release may carry in its provenance directory. attach refuses
# anything else, and never touches .cadinstall.metadata or the release tree.
ATTACH_ALLOWED_FILES = (
    "metadata.json",
    "install.log.zst",
    "manifest.jsonl.zst",
    "signature.json",
)
ATTACH_DIR_NAME = ".ttconjurer"


def attach_metadata(vendor, tool, version, dest_host, dest, src, group=None):
    """
    Copy post-install metadata files into an existing release.

    The files are attached under <release>/.ttconjurer/. The directory is only
    ever added to, never replaced: attach refuses a source directory with
    unexpected entries, and it never removes or rewrites anything else in the
    release, so a release that is already published keeps its content hash.

    Args:
        dest:  The release directory (e.g. /tools_vendor/FOSS/boost/1.89.0).
        src:   Local directory holding the files to attach.
        group: Install group for the attached directory and files.

    Returns:
        0 on success, non-zero on failure.
    """
    install_group = group or dest_group
    pretend = lib.my_globals.get_pretend()

    if not os.path.isdir(src):
        logger.error("Attach source is not a directory: %s" % src)
        return 1

    names = sorted(os.listdir(src))
    if not names:
        logger.error("Attach source directory is empty: %s" % src)
        return 1

    for name in names:
        path = os.path.join(src, name)
        if name not in ATTACH_ALLOWED_FILES:
            logger.error("Refusing to attach %s: allowed files are %s"
                         % (name, ', '.join(ATTACH_ALLOWED_FILES)))
            return 1
        if os.path.islink(path) or not os.path.isfile(path):
            logger.error("Refusing to attach %s: it must be a regular file" % path)
            return 1

    attach_dir = "%s/%s" % (dest, ATTACH_DIR_NAME)
    if not pretend and not _is_directory(dest_host, dest):
        logger.error("Release directory does not exist: %s on %s" % (dest, dest_host))
        return 1

    logger.info("Attaching %d file(s) from %s to %s on %s"
                % (len(names), src, attach_dir, dest_host))

    if pretend:
        for name in names:
            logger.info("Pretend mode: would attach %s as %s/%s" % (name, attach_dir, name))
        return 0

    mkdir_status = ensure_install_tree(attach_dir, dest_host, install_group)
    if mkdir_status != 0:
        return mkdir_status

    owner_group = shell_owner_group(cadtools_user, install_group)
    local_dir = src.rstrip('/') + '/'
    remote_dir = attach_dir + '/'
    if not _is_same_host(dest_host):
        remote_dir = "%s:%s" % (dest_host, remote_dir)
    includes = ' '.join("--include=%s" % shlex.quote(n) for n in names)
    command = ("/usr/bin/rsync -rptv --chmod=Fa=rX,u+w --chown=%s "
               "--include='*/' %s --exclude='*' %s %s"
               % (owner_group, includes, shlex.quote(local_dir), remote_dir))
    status = run_command(command)
    if status != 0:
        logger.error("Failed to attach metadata to %s on %s" % (attach_dir, dest_host))
        return status

    for name in names:
        logger.info("Attached %s/%s on %s" % (attach_dir, name, dest_host))
    return 0

