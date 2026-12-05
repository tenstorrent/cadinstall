# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import os
import pwd
import sys
import subprocess
import logging
import lib.my_globals
import lib.tool_defs
from lib.executor import get_execution_mode, get_sudo_path, send_command_to_listener

logger = logging.getLogger('cadinstall')

# Files a release may carry in its provenance directory. attach refuses
# anything else, and never touches .cadinstall.metadata or the release tree.
ATTACH_ALLOWED_FILES = (
    "metadata.json",
    "install.log.zst",
    "manifest.jsonl.zst",
    "signature.json",
)
ATTACH_DIR_NAME = ".ttconjurer"


def _allowed_commands():
    """The allow list shared by the setuid helper, the listener and this process."""
    path = os.path.realpath(os.path.dirname(os.path.realpath(__file__)) + '/../etc/allowed_commands')
    commands = []
    with open(path, 'r') as handle:
        for line in handle:
            entry = line.rstrip()
            if not entry or entry.startswith('#'):
                continue
            commands.append(entry)
    return commands

def run_command(command, pretend=False):
    pretend = lib.my_globals.get_pretend()

    # Get the execution mode
    execution_mode = get_execution_mode()

    # Build an array with every line from the allowed_commands file
    allowed_commands = _allowed_commands()

    # If using listener mode, send the command directly to the listener
    if execution_mode == 'listener':
        if pretend:
            if lib.my_globals.get_vv():
                logger.debug("Because the '-p' switch was thrown, not actually running command: %s" % command)
            else:
                logger.debug("Because the '-p' switch was thrown, not actually running command: %s" % command)
            return 0
        else:
            if lib.my_globals.get_vv():
                logger.debug("Running command via listener: %s" % command)
            else:
                logger.debug("Running command: %s" % command)
            
            exit_code, _ = send_command_to_listener(command)
            return exit_code
    
    # Otherwise, use setuid mode (original logic)
    sudo = get_sudo_path()
    sudo_command = command

    # Special handling for remote rsync commands with --rsync-path
    if "--rsync-path=" in command and ":" in command:
        # This is a remote rsync command, handle rsync-path specially
        import re
        # Extract the rsync-path content
        rsync_path_match = re.search(r"--rsync-path='([^']*)'", command)
        if rsync_path_match:
            original_rsync_path = rsync_path_match.group(1)
            # The remote commands in rsync-path don't need .sudo wrapping
            # because rsync runs as cadtools via .sudo locally, and its
            # internal SSH connection authenticates as cadtools on the remote host
            modified_rsync_path = original_rsync_path
            
            # Temporarily replace the rsync-path with a placeholder to avoid double processing
            placeholder = "RSYNC_PATH_PLACEHOLDER"
            command_without_rsync_path = command.replace(f"--rsync-path='{original_rsync_path}'", placeholder)
            
            # Apply normal .sudo replacement to the rest of the command
            for allowed_command in allowed_commands:
                command_without_rsync_path = command_without_rsync_path.replace(allowed_command, sudo + ' ' + allowed_command)
            
            # Put the modified rsync-path back
            sudo_command = command_without_rsync_path.replace(placeholder, f"--rsync-path='{modified_rsync_path}'")
        else:
            # Fallback to normal processing if regex doesn't match
            for allowed_command in allowed_commands:
                sudo_command = sudo_command.replace(allowed_command, sudo + ' ' + allowed_command)
    # Special handling for SSH commands to remote hosts
    elif command.startswith('/usr/bin/ssh '):
        # Only wrap the SSH command itself with .sudo - the remote commands
        # run as cadtools because SSH authenticates as cadtools after setreuid
        sudo_command = sudo_command.replace('/usr/bin/ssh', sudo + ' /usr/bin/ssh')
    else:
        # Normal processing for local commands
        for allowed_command in allowed_commands:
            sudo_command = sudo_command.replace(allowed_command, sudo + ' ' + allowed_command)

    is_setuid = (sudo_command != command)

    if pretend:
        if lib.my_globals.get_vv():
            logger.debug("Because the '-p' switch was thrown, not actually running sudo_command: %s" % sudo_command)
        elif is_setuid:
            logger.debug("Because the '-p' switch was thrown, not actually running command (as %s): %s" % (lib.tool_defs.cadtools_user, command))
        else:
            logger.debug("Because the '-p' switch was thrown, not actually running command: %s" % command)
        return(0)
    else:
        if lib.my_globals.get_vv():
            logger.debug("Running sudo_command: %s" % sudo_command)
        elif is_setuid:
            logger.debug("Running command (as %s): %s" % (lib.tool_defs.cadtools_user, command))
        else:
            logger.debug("Running command: %s" % command)

        from subprocess import PIPE, Popen
        return_code = 0
        with Popen(sudo_command, shell=True, stdout=PIPE, stderr=PIPE, bufsize=1) as process:
            for line in process.stdout:
                logger.info(line.decode('utf-8').rstrip())
            for line in process.stderr:
                logger.error(line.decode('utf-8').rstrip())

        process.wait()
        if process.returncode:
            return_code = process.returncode
            logger.debug("Return code: %s" % return_code)
            
    return(return_code)    


def run_command_with_output(command, pretend=False, log_stderr=True, log_stdout=True, force_run=False):
    """
    Run a command through the setuid binary or listener and return both status and output.
    Similar to run_command() but captures and returns stdout.
    
    Args:
        command: Command to run
        pretend: If True, don't actually run the command (unless force_run is True)
        log_stderr: If True, log stderr output as errors (default True)
        log_stdout: If True, log stdout output as info (default True)
        force_run: If True, run the command even in pretend mode (for read-only operations)
    """
    pretend = lib.my_globals.get_pretend() and not force_run

    # Get the execution mode
    execution_mode = get_execution_mode()

    # Build an array with every line from the allowed_commands file
    allowed_commands = _allowed_commands()

    # If using listener mode, send the command directly to the listener
    if execution_mode == 'listener':
        if pretend:
            if lib.my_globals.get_vv():
                logger.debug("Because the '-p' switch was thrown, not actually running command: %s" % command)
            else:
                logger.debug("Because the '-p' switch was thrown, not actually running command: %s" % command)
            return 0, ""
        else:
            if lib.my_globals.get_vv():
                logger.debug("Running command via listener: %s" % command)
            else:
                logger.debug("Running command: %s" % command)
            
            exit_code, stdout_lines = send_command_to_listener(command)
            return exit_code, '\n'.join(stdout_lines)
    
    # Otherwise, use setuid mode (original logic)
    sudo = get_sudo_path()
    sudo_command = command

    # Apply .sudo replacement to allowed commands
    # For SSH commands, only wrap SSH itself - remote commands run as cadtools
    # because SSH authenticates as cadtools after setreuid
    if command.startswith('/usr/bin/ssh '):
        sudo_command = sudo_command.replace('/usr/bin/ssh', sudo + ' /usr/bin/ssh')
    else:
        for allowed_command in allowed_commands:
            sudo_command = sudo_command.replace(allowed_command, sudo + ' ' + allowed_command)

    is_setuid = (sudo_command != command)

    if pretend:
        if lib.my_globals.get_vv():
            logger.debug("Because the '-p' switch was thrown, not actually running sudo_command: %s" % sudo_command)
        elif is_setuid:
            logger.debug("Because the '-p' switch was thrown, not actually running command (as %s): %s" % (lib.tool_defs.cadtools_user, command))
        else:
            logger.debug("Because the '-p' switch was thrown, not actually running command: %s" % command)
        return(0, "")  # Return success and empty output for pretend mode
    else:
        if lib.my_globals.get_vv():
            logger.debug("Running sudo_command: %s" % sudo_command)
        elif is_setuid:
            logger.debug("Running command (as %s): %s" % (lib.tool_defs.cadtools_user, command))
        else:
            logger.debug("Running command: %s" % command)

        from subprocess import PIPE, Popen
        return_code = 0
        stdout_lines = []
        
        with Popen(sudo_command, shell=True, stdout=PIPE, stderr=PIPE, bufsize=1) as process:
            for line in process.stdout:
                line_str = line.decode('utf-8').rstrip()
                if log_stdout:
                    logger.info(line_str)
                stdout_lines.append(line_str)
            for line in process.stderr:
                if log_stderr:
                    logger.error(line.decode('utf-8').rstrip())

        process.wait()
        if process.returncode:
            return_code = process.returncode
            logger.debug("Return code: %s" % return_code)
            
        return(return_code, '\n'.join(stdout_lines))


def check_src(src):
    logger.info("Verifying source directory exists %s and is readable to %s ..." % (src,lib.tool_defs.cadtools_user))

    if lib.my_globals.get_pretend():
        return(0)

    if not os.path.exists(src):
        logger.error("Source directory does not exist: %s" % src)
        sys.exit(1)
    
    command = "/bin/test -r " + src 
    status = run_command(command)
    if status != 0:
        logger.error("Source directory %s is not readable to %s" % (src,lib.tool_defs.cadtools_user))
        sys.exit(1)

    return(0)


def check_modulefile(modulefile):
    """
    Precheck a --modulefile path before anything is copied.

    The file is read by this process and copied by rsync, so it only has to be
    a readable, non-empty regular file here. A bad path must fail before the
    release directory is created, otherwise the install would be left half
    done just because its modulefile was wrong.
    """
    if os.path.islink(modulefile):
        logger.error("--modulefile must be a regular file, not a symlink: %s" % modulefile)
        return 1
    if not os.path.isfile(modulefile):
        logger.error("--modulefile does not exist or is not a regular file: %s" % modulefile)
        return 1
    try:
        with open(modulefile, 'rb') as handle:
            if not handle.read(1):
                logger.error("--modulefile is empty: %s" % modulefile)
                return 1
    except OSError as exc:
        logger.error("Cannot read --modulefile %s: %s" % (modulefile, exc.strerror))
        return 1
    return 0


def check_attach_source(src):
    """Precheck an attach source directory before anything is copied."""
    if not os.path.isdir(src):
        logger.error("attach --src is not a directory: %s" % src)
        return 1
    names = sorted(os.listdir(src))
    if not names:
        logger.error("attach --src is empty: %s" % src)
        return 1
    for name in names:
        path = os.path.join(src, name)
        if name not in ATTACH_ALLOWED_FILES:
            logger.error("attach --src contains %s; allowed files are %s"
                         % (name, ', '.join(ATTACH_ALLOWED_FILES)))
            return 1
        if os.path.islink(path) or not os.path.isfile(path):
            logger.error("attach --src entry is not a regular file: %s" % path)
            return 1
    return 0
    

def check_dest(dest, host=None):
    """
    Check if the destination directory already exists.
    Returns 1 if it exists, 0 if it does not. With --force an existing
    destination is reported as a warning and 0 is returned so the install
    proceeds over it.
    """
    exists = 0
    if host:
        logger.info("Checking %s for %s ..." % (host, dest))
        
        # Use local check if same host, SSH if different host
        if check_same_host(host) == 0:
            # Same host - check locally
            exists = 1 if os.path.exists(dest) else 0
        else:
            # Different host - use SSH through setuid binary
            command = "/usr/bin/ssh %s /usr/bin/ls -ltrd %s" % (host, dest)
            status, output = run_command_with_output(command, log_stderr=False, force_run=True)
            exists = 1 if status == 0 and output.strip() else 0
    else:
        exists = 1 if os.path.exists(dest) else 0

    if exists:
        location = "on %s : %s" % (host, dest) if host else ": %s" % dest
        if lib.my_globals.get_force():
            logger.warning("Destination directory already exists %s (--force specified, installing over it)" % location)
            exists = 0
        else:
            logger.error("Destination directory already exists %s" % location)
            logger.error("Rerun with --force to install over it.")

    return(exists)

def check_same_host(dest_host):
    """
    Check if dest_host is the same as the current host.
    Returns 0 if same host, 1 if different host.
    """
    import socket
    current_host = socket.getfqdn()
    
    # Normalize both hostnames for comparison
    current_host_normalized = current_host.lower()
    dest_host_normalized = dest_host.lower()
    
    if current_host_normalized == dest_host_normalized:
        if lib.my_globals.get_vv():
            logger.info("Current host %s is the same as target host %s" % (current_host, dest_host))
        return 0
    else:
        if lib.my_globals.get_vv():
            logger.info("Current host %s is different from target host %s" % (current_host, dest_host))
        return 1

def check_domain(dest):
    ## check that the 'dest' string contains '.tenstorrent.com'
    if '.tenstorrent.com' not in dest:
        logger.error("The target machine %s is does not contain the tenstorrent.com domain" % dest)
        return(1)

    ## Get the domain of the current machine
    command = "/usr/bin/dnsdomainname"
    process = subprocess.Popen(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    domain = process.stdout.read().decode('utf-8').rstrip().split('.')[0]

    ## Get the domain of the dest machine by parsing the dest string by '.tenstorrent.com'
    ## the domain is the first element of the list
    dest_domain = dest.split('.')[1]
    
    ## Check if the domains are the same
    if domain != dest_domain:
        if lib.my_globals.get_vv():
            logger.info("Current machine is in domain %s and target machine is in domain %s" % (domain, dest_domain))
        return(1)
    
    return(0)

def get_directory_size(path):
    """Get the size of a directory in bytes using du command"""
    if not os.path.exists(path):
        logger.error("Source directory does not exist: %s" % path)
        return 0
    
    try:
        command = "du -sb %s" % path
        
        process = subprocess.Popen(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        output, error = process.communicate()
        
        if process.returncode != 0:
            logger.error("Failed to calculate directory size for %s: %s" % (path, error.decode('utf-8')))
            return 0
        
        # Parse the output - first field is the size in bytes
        size_bytes = int(output.decode('utf-8').split()[0])
        return size_bytes
    except Exception as e:
        logger.error("Error calculating directory size for %s: %s" % (path, str(e)))
        return 0

def get_available_space(path, host=None):
    """Get available disk space at the given path in bytes"""
    try:
        if host and check_same_host(host) != 0:
            # Different host - use SSH to check disk space
            # Check the path itself first, or walk up parent directories until we find one that exists
            current_path = path
            while current_path and current_path != '/':
                command = "/usr/bin/ssh %s /usr/bin/df -B1 %s" % (host, current_path)
                # Don't log stderr as error while probing for existing directories
                # Force run even in pretend mode - disk space check is read-only
                status, output = run_command_with_output(command, log_stderr=False, log_stdout=False, force_run=True)
                
                if status == 0:
                    # Success! Found an existing path
                    if current_path != path:
                        logger.info("Using existing parent directory %s for space calculation" % current_path)
                    
                    # Parse df output - available space is the 4th column (index 3)
                    lines = output.strip().split('\n')
                    if len(lines) >= 2:
                        fields = lines[1].split()
                        if len(fields) >= 4:
                            available_bytes = int(fields[3])
                            return available_bytes
                    break
                else:
                    # Path doesn't exist, try parent directory silently
                    parent_path = os.path.dirname(current_path)
                    if parent_path == current_path:  # Reached root or can't go higher
                        logger.error("Failed to find accessible directory for space check on %s" % host)
                        return 0
                    current_path = parent_path
            
            # If we get here, something went wrong
            return 0
        else:
            # Local host
            parent_path = os.path.dirname(path) if not os.path.exists(path) else path
            if not os.path.exists(parent_path):
                # Find the closest existing parent directory to check space
                parent_path = '/'
                for part in path.split('/'):
                    if part:
                        test_path = os.path.join(parent_path, part)
                        if os.path.exists(test_path):
                            parent_path = test_path
                        else:
                            break
            
            statvfs = os.statvfs(parent_path)
            available_bytes = statvfs.f_bavail * statvfs.f_frsize
            return available_bytes
    except Exception as e:
        logger.error("Error checking available space for %s on %s: %s" % (path, host or "localhost", str(e)))
        return 0
    
    return 0

def format_bytes(bytes_value):
    """Format bytes into human readable format"""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_value < 1024.0:
            return "%.2f %s" % (bytes_value, unit)
        bytes_value /= 1024.0
    return "%.2f PB" % bytes_value

def check_disk_space_precheck(src, sites_list, vendor, tool, version, dest_base):
    """
    Precheck disk space requirements before installation.
    Returns tuple: (success, sites_with_space, sites_without_space)
    """
    from lib.tool_defs import siteHash
    
    logger.info("Performing disk space precheck...")
    
    # Calculate source directory size
    src_size = get_directory_size(src)
    if src_size == 0:
        logger.error("Could not determine source directory size")
        return False, [], []
    
    # Add 20% buffer for safety
    required_space = int(src_size * 1.2)
    
    sites_with_space = []
    sites_without_space = []
    
    for site in sites_list:
        # Use the host with write access to /tools_vendor for this site
        dest_host = siteHash[site]
        # Check vendor path first (not the full tool/version path that doesn't exist yet)
        dest_path = "%s/%s" % (dest_base, vendor)
        
        available_space = get_available_space(dest_path, dest_host)
        
        if available_space >= required_space:
            sites_with_space.append(site)
            logger.info("Site %s: SUFFICIENT SPACE. Needs: %s. Available: %s" % (site, format_bytes(required_space), format_bytes(available_space)))
        else:
            sites_without_space.append(site)
            logger.error("Site %s: INSUFFICIENT SPACE. Needs: %s. Available: %s" % (site, format_bytes(required_space), format_bytes(available_space)))
    
    success = len(sites_without_space) == 0
    return success, sites_with_space, sites_without_space
