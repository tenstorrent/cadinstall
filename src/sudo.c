// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
// SPDX-License-Identifier: Apache-2.0

#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <fcntl.h>
#include <limits.h>
#include <libgen.h>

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
 the executable path cannot be resolved or does not fit in out.
*/
static int allowed_commands_path(char *out, size_t out_size) {
    char exe[PATH_MAX];
    char resolved[PATH_MAX];
    ssize_t len;

    len = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (len <= 0) {
        return -1;
    }
    exe[len] = '\0';

    if (realpath(exe, resolved) == NULL) {
        return -1;
    }

    // resolved is <release>/bin/.sudo (or .../bin/cadinstall_*.py); the allow
    // list sits next to it in <release>/etc/allowed_commands.
    char *bin_dir = dirname(resolved);
    if (snprintf(out, out_size, "%s/../etc/allowed_commands", bin_dir) >= (int) out_size) {
        return -1;
    }
    return 0;
}

int main(int argc, char *argv[]) {
    char *command;
    char *arguments[500];
    int i = 0;
    int noOfArgs = 0;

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

    char allowed_commands_path_buf[PATH_MAX];
    const char *allowed_commands_path_used = FALLBACK_ALLOWED_COMMANDS_FILE;

    if (allowed_commands_path(allowed_commands_path_buf, sizeof(allowed_commands_path_buf)) == 0 &&
        access(allowed_commands_path_buf, R_OK) == 0) {
        allowed_commands_path_used = allowed_commands_path_buf;
    }

    FILE *allowed_commands_file;
    char allowed_command[MAX_COMMAND_LENGTH];
    int allowed = 0;
   
    // Check if the allowed_commands file exists
    if (access(allowed_commands_path_used, F_OK) == -1) {
        fprintf(stderr, "Allowed commands file does not exist: %s\n", allowed_commands_path_used);
        exit(1);
    }
    allowed_commands_file = fopen(allowed_commands_path_used, "r");
    if (allowed_commands_file == NULL) {
        perror("fopen");
        exit(1);
    }

    while (fgets(allowed_command, MAX_COMMAND_LENGTH, allowed_commands_file) != NULL) {  
        // remove the newline character
        allowed_command[strcspn(allowed_command, "\n")] = 0;

        if (allowed_command[0] == '#') {
            continue;
        }
        if (strcmp(allowed_command, command) == 0) {
            allowed = 1;
            break;
        }

    }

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
