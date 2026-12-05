// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
// SPDX-License-Identifier: Apache-2.0

#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <fcntl.h>
#include <limits.h>
#include <libgen.h>
#include <sys/stat.h>
#include <sys/types.h>

#define MAX_COMMAND_LENGTH 4096
#define MAX_OUTPUT_LENGTH 4096
/*
 The allow list is versioned together with this binary, so it is read from the
 release this executable was started from (<release>/bin/.sudo ->
 <release>/etc/allowed_commands) instead of a hardcoded release path. The
 fallback covers an executable reached through a path whose /proc/self/exe is
 not resolvable.

 The list is only reachable through the installed, setuid copy of this binary:
 an unprivileged user can build their own copy of the tree, but their copy is
 not setuid and gains nothing.
*/
#define FALLBACK_ALLOWED_COMMANDS_FILE "/tools_vendor/FOSS/cadinstall/latest/etc/allowed_commands"

/*
 Build the path of etc/allowed_commands for the release holding this executable.

 On success the path is written to out and 0 is returned. -1 is returned when
 the executable path cannot be resolved, is truncated, or does not fit in out.
*/
static int allowed_commands_path(char *out, size_t out_size) {
    char exe[PATH_MAX];
    char resolved[PATH_MAX];
    ssize_t len;
    char *bin_dir;

    /*
     /proc/self/exe is created by the kernel and always names the file this
     process is executing; it is not a path an attacker can substitute. A
     truncated result is treated as an error rather than used, because a
     truncated path would resolve to a different (or nonexistent) file.
    */
    len = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (len <= 0 || len >= (ssize_t) (sizeof(exe) - 1)) {
        return -1;
    }
    exe[len] = '\0';

    if (realpath(exe, resolved) == NULL) {
        return -1;
    }

    // resolved is <release>/bin/.sudo (or .../bin/cadinstall_*.py); the allow
    // list sits next to it in <release>/etc/allowed_commands.
    bin_dir = dirname(resolved);
    if (snprintf(out, out_size, "%s/../etc/allowed_commands", bin_dir) >= (int) out_size) {
        return -1;
    }
    return 0;
}

/*
 Open an allow list and confirm it is safe to trust.

 The file decides which commands this setuid binary will run as its owner, so
 the decision is made on the open file rather than on a path: one open() and
 then fstat() on that descriptor cannot be raced by swapping the file after a
 separate check, which an access()/stat()/fopen() sequence can.

 O_NOFOLLOW refuses a symlink, so the list cannot be redirected at a file
 someone else controls. O_NONBLOCK matters for the same reason: open() on a
 FIFO waits for a writer, so without it a fifo left in place of the list would
 hang every invocation of this setuid binary.

 Trusted means:
   * opened without following a symlink;
   * a regular file (the fstat check below catches a fifo, socket or device);
   * owned by the account this binary runs as, or by root;
   * not writable by group or other.

 Returns the open stream, or NULL when the file is missing or not trusted.
*/
static FILE *open_trusted_allow_list(const char *path, const char *label) {
    FILE *handle;
    struct stat info;
    int fd;
    int flags;

    fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) {
        return NULL;
    }

    if (fstat(fd, &info) != 0) {
        fprintf(stderr, "Cannot inspect %s allow list %s\n", label, path);
        close(fd);
        return NULL;
    }

    if (!S_ISREG(info.st_mode)) {
        fprintf(stderr, "Refusing %s allow list %s: not a regular file\n", label, path);
        close(fd);
        return NULL;
    }

    if (info.st_uid != geteuid() && info.st_uid != 0) {
        fprintf(stderr,
                "Refusing %s allow list %s: owned by uid %ld, expected %ld or 0\n",
                label, path, (long) info.st_uid, (long) geteuid());
        close(fd);
        return NULL;
    }

    if ((info.st_mode & (S_IWGRP | S_IWOTH)) != 0) {
        fprintf(stderr,
                "Refusing %s allow list %s: writable by group or other\n", label, path);
        close(fd);
        return NULL;
    }

    // Clear O_NONBLOCK so the reads behave as ordinary buffered file reads.
    flags = fcntl(fd, F_GETFL);
    if (flags == -1 || fcntl(fd, F_SETFL, flags & ~O_NONBLOCK) == -1) {
        fprintf(stderr, "Cannot prepare %s allow list %s\n", label, path);
        close(fd);
        return NULL;
    }

    handle = fdopen(fd, "r");
    if (handle == NULL) {
        close(fd);
        return NULL;
    }
    return handle;
}

static int command_is_allowed(FILE *handle, const char *command) {
    char allowed_command[MAX_COMMAND_LENGTH];

    while (fgets(allowed_command, MAX_COMMAND_LENGTH, handle) != NULL) {
        // remove the newline character
        allowed_command[strcspn(allowed_command, "\n")] = 0;

        if (allowed_command[0] == '#') {
            continue;
        }
        if (strcmp(allowed_command, command) == 0) {
            return 1;
        }
    }
    return 0;
}

int main(int argc, char *argv[]) {
    char *command;
    char *arguments[500];
    int i = 0;
    int noOfArgs = 0;
    char release_path[PATH_MAX];
    const char *release_label = "release";
    const char *fallback_label = "fallback";
    FILE *allowed_commands_file = NULL;
    int allowed = 0;

    if (argc < 2) {
        fprintf(stderr, "Usage: %s <command>\n", argv[0]);
        exit(1);
    }
 
    command = argv[1];

    for (i=1; i<argc; i++)
    {
        arguments[noOfArgs] = argv[i];
        noOfArgs++;
    }
    arguments[noOfArgs] = NULL;

    // Prefer the allow list of the release this binary belongs to, and fall
    // back to the installed release when that one is missing or untrusted.
    if (allowed_commands_path(release_path, sizeof(release_path)) == 0) {
        allowed_commands_file = open_trusted_allow_list(release_path, release_label);
    }
    if (allowed_commands_file == NULL) {
        allowed_commands_file = open_trusted_allow_list(FALLBACK_ALLOWED_COMMANDS_FILE, fallback_label);
    }
    if (allowed_commands_file == NULL) {
        fprintf(stderr, "No trusted allowed_commands file found (tried the release and %s)\n",
                FALLBACK_ALLOWED_COMMANDS_FILE);
        exit(1);
    }

    allowed = command_is_allowed(allowed_commands_file, command);
    fclose(allowed_commands_file);

    if (!allowed) {
        fprintf(stderr, "Command not allowed to be run via this utility: %s\n",command);
        exit(1);
    }

    /*
     Now that we're done with all the pre-work, let's get to the good stuff
     First get the euid - ie, the owner of the binary that has the setuid bit defined.
     Without this bit of magic, anything that depends on "id" (such as ssh) will not see the correct
     user. Anything that uses euid will, but that's not good enough. we need to actually toggle the uid
     for those commands.
    */
    uid_t euid;
    euid = geteuid();
    setreuid(euid,euid);  // this is the magic to setting the uid
    execvp(command, arguments); // now that the uid is defined properly, actually make the system call

    // execvp only returns on failure
    perror(command);
    return 1;
}


/*
 The program is compiled with the following command ...
 gcc -o ../bin/.sudo sudo.c

 The program should be owned by cadtools and have the setuid bit set ...
 sudo chown cadtools:vendor_tools ../bin/.sudo && sudo chmod 755 ../bin/.sudo && sudo chmod u+s ../bin/.sudo
*/
