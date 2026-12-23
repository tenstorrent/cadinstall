// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
// SPDX-License-Identifier: Apache-2.0

/*
 * cadinstall setuid helper.
 *
 * Usage is unchanged:  .sudo <absolute command> [arguments...]
 *
 * The binary is owned by the cadtools account and has the setuid bit set, so
 * the command runs as cadtools. Checking only the command name is not enough:
 * ssh, rsync, find, chmod, rm and ln can each be turned into "run anything as
 * cadtools" through their arguments (ssh to any host, rsync -e, find -exec,
 * chmod u+s, ...). So every command below has one or two fixed argument
 * shapes, which are the ones cadinstall itself generates, and everything else
 * is refused.
 *
 * The rules are compiled in. The helper no longer reads etc/allowed_commands;
 * cadinstall.py still uses that file to decide which commands to send here.
 *
 * Site policy lives in the three macros below. If lib/tool_defs.py changes
 * (dest, module_path, siteHash), change them to match and rebuild.
 */

#define _GNU_SOURCE

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pwd.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <syslog.h>
#include <unistd.h>

/* The tree cadtools manages. Paths handed to this helper must sit inside it. */
#ifndef MANAGED_ROOT
#define MANAGED_ROOT "/tools_vendor"
#endif

/*
 * The Environment Modules install. It sits where a <vendor>/<tool> would, but
 * holds no releases, so release rules never apply inside it.
 */
#ifndef MODULES_HOME
#define MODULES_HOME MANAGED_ROOT "/tt/Modules"
#endif

/* Where module files are linked (module_path in lib/tool_defs.py). */
#ifndef MODULE_ROOT
#define MODULE_ROOT MODULES_HOME "/modulefiles"
#endif

/* The only user a first install may give vendor, tool and template paths to (cadtools_user). */
#ifndef INSTALL_OWNER
#define INSTALL_OWNER "cadtools"
#endif

/* Hosts ssh and rsync may contact: the values of siteHash, comma separated. */
#ifndef ALLOWED_HOSTS
#define ALLOWED_HOSTS "yyz2-nfspublish.yyz2.tenstorrent.com"
#endif

/*
 * Post-exec needs two extra remote commands: the python path check and
 * "sudo -n chown|chmod|chgrp". Build with -DCADINSTALL_SUDO_NO_POST_EXEC to
 * refuse both.
 */
#ifndef CADINSTALL_SUDO_NO_POST_EXEC
#include "post_exec_check.h"
#endif

#define METADATA_NAME ".cadinstall.metadata"

/* --chmod values cadinstall may send, and the ones rsync is actually given.
 * The F rules strip setuid/setgid from copied files; without them a setuid
 * file in a source tree would be published as a setuid-cadtools file. */
#define RSYNC_CHMOD_LEGACY "a=rX,u+w,Dg+s"
#define RSYNC_CHMOD_TREE "a=rX,u+w,Dg+s,Fu-s,Fg-s"
#define RSYNC_CHMOD_FILE "Fu-s,Fg-s"

#define MAX_ARGC 64          /* arguments accepted on our own command line */
#define MAX_ARG_LEN 100000   /* one argument; the kernel limit is 128K */
#define MAX_WORDS 4096       /* words in one remote command */
#define MAX_REMOTE_LEN 100000
#define MAX_CHAIN 8          /* commands joined with && in one ssh call */
#define MAX_OUT (MAX_WORDS + 16)
#define MAX_METADATA_BYTES (1024 * 1024)
#define MAX_EXCLUDE_PATTERNS 32
#define MAX_EXCLUDE_LEN 256

#define LOCAL 1
#define REMOTE 2

#define streq(a, b) (strcmp((a), (b)) == 0)

struct vec {
    const char *v[MAX_OUT + 1];
    size_t n;
};

static uid_t caller_uid;
static uid_t target_uid;
static char target_home[PATH_MAX];
static char self_exe[PATH_MAX];
static char request[600] = "";

static const char *const allowed_hosts[] = { ALLOWED_HOSTS, NULL };

/* ------------------------------------------------------------------------ */
/* Small helpers                                                             */
/* ------------------------------------------------------------------------ */

/* Copy for logging: anything that is not printable ASCII becomes '?'. */
static void printable_copy(char *dst, size_t cap, const char *src)
{
    size_t i = 0;

    if (cap == 0)
        return;
    for (; src[i] != '\0' && i + 1 < cap; i++) {
        unsigned char c = (unsigned char)src[i];
        dst[i] = (c >= 0x20 && c <= 0x7e) ? (char)c : '?';
    }
    dst[i] = '\0';
}

static void deny(const char *fmt, ...) __attribute__((noreturn, format(printf, 1, 2)));

static void deny(const char *fmt, ...)
{
    char msg[1024];
    char logmsg[1024];
    va_list ap;

    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt, ap);
    va_end(ap);

    fprintf(stderr, "cadinstall .sudo: refused: %s\n", msg);
    printable_copy(logmsg, sizeof(logmsg), msg);
    syslog(LOG_AUTHPRIV | LOG_WARNING, "DENIED uid=%lu request=[%s] reason=%s",
           (unsigned long)caller_uid, request, logmsg);
    exit(1);
}

static void *xmalloc(size_t n)
{
    void *p = malloc(n ? n : 1);

    if (p == NULL)
        deny("out of memory");
    return p;
}

static char *xasprintf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

static char *xasprintf(const char *fmt, ...)
{
    char *s = NULL;
    va_list ap;
    int rc;

    va_start(ap, fmt);
    rc = vasprintf(&s, fmt, ap);
    va_end(ap);
    if (rc < 0 || s == NULL)
        deny("out of memory");
    return s;
}

static void push(struct vec *o, const char *s)
{
    if (o->n >= MAX_OUT)
        deny("too many arguments");
    o->v[o->n++] = s;
    o->v[o->n] = NULL;
}

static int is_alnum(unsigned char c)
{
    return (c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z');
}

static int in_set(unsigned char c, const char *set)
{
    return c != '\0' && strchr(set, c) != NULL;
}

static int starts_with(const char *s, const char *prefix)
{
    return strncmp(s, prefix, strlen(prefix)) == 0;
}

/* ------------------------------------------------------------------------ */
/* Path, mode and name rules                                                 */
/* ------------------------------------------------------------------------ */

/* One path component: [A-Za-z0-9._+-], not "." or "..", not starting with -. */
static int valid_component(const char *s, size_t len)
{
    size_t i;

    if (len == 0 || len > 255 || s[0] == '-')
        return 0;
    if (s[0] == '.' && (len == 1 || (len == 2 && s[1] == '.')))
        return 0;
    for (i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (!is_alnum(c) && !in_set(c, "._+-"))
            return 0;
    }
    return 1;
}

/*
 * Number of components `path` has below `root`; 0 when it is the root itself.
 * -1 when the path is outside the root or is not in plain form (a trailing or
 * doubled slash, "..", or a character outside the component rule).
 * The check is on the text only: it cannot see symlinks on a remote host.
 */
static int depth_under(const char *root, const char *path)
{
    size_t root_len = strlen(root);
    const char *p;
    int depth = 0;

    if (strlen(path) >= PATH_MAX || strncmp(path, root, root_len) != 0)
        return -1;
    p = path + root_len;
    while (*p != '\0') {
        const char *end;

        if (*p != '/')
            return -1;
        p++;
        end = strchrnul(p, '/');
        if (!valid_component(p, (size_t)(end - p)))
            return -1;
        depth++;
        p = end;
    }
    return depth;
}

static int in_modules_home(const char *p) { return depth_under(MODULES_HOME, p) >= 0; }

/* depth_under(MANAGED_ROOT, p), but -1 inside MODULES_HOME */
static int release_tree_depth(const char *p)
{
    return in_modules_home(p) ? -1 : depth_under(MANAGED_ROOT, p);
}

/* <root>/<vendor>/<tool>/<version>: a release directory or a link beside it. */
static int is_release(const char *p)     { return release_tree_depth(p) == 3; }
/* <root>/<vendor>/<tool> */
static int is_tool_dir(const char *p)    { return release_tree_depth(p) == 2; }
/* the managed root or anything below it */
static int is_managed(const char *p)     { return depth_under(MANAGED_ROOT, p) >= 0; }
/* <module root>/<vendor>/<tool> and <module root>/<vendor>/<tool>/<version> */
static int is_module_dir(const char *p)  { return depth_under(MODULE_ROOT, p) == 2; }
static int is_module_file(const char *p) { return depth_under(MODULE_ROOT, p) == 3; }

static int is_metadata_file(const char *p)
{
    const char *slash = strrchr(p, '/');

    return release_tree_depth(p) == 4 && slash != NULL && streq(slash + 1, METADATA_NAME);
}

/*
 * An install --exclude pattern. rsync still reads "+ " and "- " prefixes on
 * --exclude and "!" clears every earlier rule, so those are refused: a
 * pattern can only ever exclude more from the caller's own source.
 */
static int valid_exclude_pattern(const char *s)
{
    size_t len = strlen(s);

    if (len == 0 || len > MAX_EXCLUDE_LEN)
        return 0;
    if (s[0] == '!')
        return 0;
    if ((s[0] == '+' || s[0] == '-') && (s[1] == ' ' || s[1] == ','))
        return 0;
    return 1;
}

static int valid_octal(const char *s)
{
    size_t len = strlen(s);
    size_t i;

    if (len < 3 || len > 4)
        return 0;
    for (i = 0; i < len; i++) {
        if (s[i] < '0' || s[i] > '7')
            return 0;
    }
    return 1;
}

/* A mode cadtools may set directly: no setuid, no sticky, no group/other write. */
static int valid_dir_mode(const char *s)
{
    if (!valid_octal(s))
        return 0;
    return (strtoul(s, NULL, 8) & (04000 | 01000 | 00022)) == 0;
}

/* Account name as post-exec defines it: [A-Za-z_][A-Za-z0-9_.-]{0,31}. */
static int valid_account(const char *s, size_t len)
{
    size_t i;

    if (len == 0 || len > 32)
        return 0;
    if (!((s[0] >= 'A' && s[0] <= 'Z') || (s[0] >= 'a' && s[0] <= 'z') || s[0] == '_'))
        return 0;
    for (i = 1; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (!is_alnum(c) && !in_set(c, "_.-"))
            return 0;
    }
    return 1;
}

/* Group for the install: like an account name, but may hold spaces
 * ("domain users") and be longer. */
static int valid_install_group(const char *s, size_t len)
{
    size_t i;

    if (len == 0 || len > 64 || s[len - 1] == ' ')
        return 0;
    if (!is_alnum((unsigned char)s[0]) && s[0] != '_')
        return 0;
    for (i = 1; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (!is_alnum(c) && !in_set(c, "_.- "))
            return 0;
    }
    return 1;
}

/* <user>:<group> as cadinstall passes it to chown -R and rsync --chown. */
static int valid_install_owner(const char *s)
{
    const char *colon = strchr(s, ':');

    if (colon == NULL || strchr(colon + 1, ':') != NULL)
        return 0;
    return valid_account(s, (size_t)(colon - s)) &&
           valid_install_group(colon + 1, strlen(colon + 1));
}

static int host_allowed(const char *host)
{
    size_t i;

    for (i = 0; allowed_hosts[i] != NULL; i++) {
        if (streq(host, allowed_hosts[i]))
            return 1;
    }
    return 0;
}

static int path_within(const char *path, const char *dir)
{
    size_t len = strlen(dir);

    if (len == 0)
        return 0;
    if (streq(dir, "/"))
        return 1;
    return strncmp(path, dir, len) == 0 && (path[len] == '\0' || path[len] == '/');
}

/* The mode a first install gives the directories it creates (dest_mode in lib/tool_defs.py). */
#define INSTALL_DIR_MODE "2755"

/* The modulefile template a first install generates. */
#define MODULE_TEMPLATE_NAME ".commonModuleFile"

/*
 * A directory a first install may create above a release: <vendor> or
 * <vendor>/<tool> in the release tree or in the module tree. The directories
 * leading to the module root (<root>/tt, MODULES_HOME) look like vendor and
 * tool directories by depth but are not.
 */
static int is_install_parent(const char *p)
{
    int release_depth = release_tree_depth(p);
    int module_depth = depth_under(MODULE_ROOT, p);

    if (module_depth == 1 || module_depth == 2)
        return 1;
    return (release_depth == 1 || release_depth == 2) && !path_within(MODULE_ROOT, p);
}

/* <module root>/<vendor>/<tool>/.commonModuleFile */
static int is_module_template(const char *p)
{
    const char *slash = strrchr(p, '/');

    return is_module_file(p) && slash != NULL && streq(slash + 1, MODULE_TEMPLATE_NAME);
}

/* <module root>/<vendor>/<tool>/<version>: a module file that is not one of the templates. */
static int is_version_module_file(const char *p)
{
    const char *slash = strrchr(p, '/');

    return is_module_file(p) && slash != NULL && !streq(slash + 1, MODULE_TEMPLATE_NAME) &&
           !streq(slash + 1, "commonModuleFile");
}

/* ------------------------------------------------------------------------ */
/* Remote command lines                                                      */
/*                                                                           */
/* ssh hands the remote shell one string. We split that string ourselves     */
/* with a deliberately small grammar (words, '...' and "..." quoting, the    */
/* && and ! operators), check each command, and then send our own re-quoted  */
/* copy. The remote shell therefore sees exactly the words we checked.       */
/* ------------------------------------------------------------------------ */

enum { T_WORD, T_AND, T_NOT };

struct tok {
    const char *s;
    int kind;
};

/* Characters accepted outside quotes. */
#define UNQUOTED_OK "_@%+=:,./-{}"
/* Characters sent outside quotes. */
#define RAW_OK "_@%+=:,./-"

static size_t shell_split(const char *in, struct tok *toks, size_t max)
{
    size_t len = strlen(in);
    char *buf = xmalloc(2 * len + 2);
    const char *p = in;
    size_t n = 0;

    for (;;) {
        char *start;

        while (*p == ' ')
            p++;
        if (*p == '\0')
            break;
        if (n >= max)
            deny("remote command has too many words");

        if (p[0] == '&' && p[1] == '&' && (p[2] == ' ' || p[2] == '\0')) {
            toks[n].s = NULL;
            toks[n++].kind = T_AND;
            p += 2;
            continue;
        }
        if (p[0] == '!' && (p[1] == ' ' || p[1] == '\0')) {
            toks[n].s = NULL;
            toks[n++].kind = T_NOT;
            p += 1;
            continue;
        }

        start = buf;
        while (*p != '\0' && *p != ' ') {
            unsigned char c = (unsigned char)*p;

            if (c == '\'' || c == '"') {
                p++;
                while (*p != '\0' && (unsigned char)*p != c) {
                    unsigned char q = (unsigned char)*p;

                    if (q < 0x20 || q > 0x7e)
                        deny("remote command contains a character that is not printable ASCII");
                    if (c == '"' && in_set(q, "$`\\!"))
                        deny("character '%c' is not allowed inside double quotes in a remote command", q);
                    *buf++ = *p++;
                }
                if (*p == '\0')
                    deny("unterminated quote in remote command");
                p++;
            } else if (is_alnum(c) || in_set(c, UNQUOTED_OK)) {
                *buf++ = *p++;
            } else if (c >= 0x20 && c <= 0x7e) {
                deny("character '%c' is not allowed in a remote command", c);
            } else {
                deny("remote command contains a character that is not printable ASCII");
            }
        }
        *buf++ = '\0';
        if (*start == '\0')
            deny("empty argument in remote command");
        toks[n].s = start;
        toks[n++].kind = T_WORD;
    }
    return n;
}

struct sbuf {
    char *s;
    size_t len;
    size_t cap;
};

static void sb_add(struct sbuf *b, const char *s, size_t n)
{
    if (b->len + n + 1 > b->cap)
        deny("remote command is too long");
    memcpy(b->s + b->len, s, n);
    b->len += n;
    b->s[b->len] = '\0';
}

static void sb_add_quoted(struct sbuf *b, const char *s)
{
    const char *p;
    int raw = (*s != '\0');

    for (p = s; *p != '\0' && raw; p++) {
        if (!is_alnum((unsigned char)*p) && !in_set((unsigned char)*p, RAW_OK))
            raw = 0;
    }
    if (raw) {
        sb_add(b, s, strlen(s));
        return;
    }
    sb_add(b, "'", 1);
    for (p = s; *p != '\0'; p++) {
        if (*p == '\'')
            sb_add(b, "'\"'\"'", 5);
        else
            sb_add(b, p, 1);
    }
    sb_add(b, "'", 1);
}

/* ------------------------------------------------------------------------ */
/* Per-command argument rules                                                */
/*                                                                           */
/* w[0] is the command, n counts w[0]. Each rule either refuses or pushes    */
/* the argv to run. `where` is LOCAL for our own command line and REMOTE for */
/* a command inside an ssh call.                                             */
/* ------------------------------------------------------------------------ */

static void validate_words(const char **w, size_t n, int where, struct vec *o);

static void push_all(const char **w, size_t n, struct vec *o)
{
    size_t i;

    for (i = 0; i < n; i++)
        push(o, w[i]);
}

/* id, whoami: no arguments. */
static void v_noargs(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 1)
        deny("%s takes no arguments here", w[0]);
    push_all(w, n, o);
}

/* test -d|-e|-f|-r|-w|-L <absolute path> */
static void v_test(const char **w, size_t n, int where, struct vec *o)
{
    static const char *const ops[] = { "-d", "-e", "-f", "-r", "-w", "-L", NULL };
    size_t i;

    if (n != 3)
        deny("test must be: test -d|-e|-f|-r|-w|-L <path>");
    for (i = 0; ops[i] != NULL && !streq(w[1], ops[i]); i++)
        ;
    if (ops[i] == NULL)
        deny("test operator is not allowed: %s", w[1]);
    if (w[2][0] != '/' || strlen(w[2]) >= PATH_MAX)
        deny("test path must be absolute: %s", w[2]);
    if (where == REMOTE && !is_managed(w[2]))
        deny("remote test path must be under %s: %s", MANAGED_ROOT, w[2]);
    push_all(w, n, o);
}

/* mkdir -p <tool dir | release dir | module dir> */
static void v_mkdir(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 3 || !streq(w[1], "-p"))
        deny("mkdir must be: mkdir -p <path>");
    if (!is_tool_dir(w[2]) && !is_release(w[2]) && !is_module_dir(w[2]))
        deny("mkdir path must be %s/<vendor>/<tool>[/<version>] or %s/<vendor>/<tool>: %s",
             MANAGED_ROOT, MODULE_ROOT, w[2]);
    push_all(w, n, o);
}

/*
 * chmod <mode> <release dir>
 * chmod -R a=rX,u+w <release dir>
 * chmod 2755 <vendor or tool dir, release tree or module tree>    first install
 */
static void v_chmod(const char **w, size_t n, int where, struct vec *o)
{
    const char *path;

    (void)where;
    if (n == 3) {
        if (!valid_dir_mode(w[1]))
            deny("chmod mode must be octal without setuid, sticky or group/other write: %s", w[1]);
        path = w[2];
        if (!is_release(path)) {
            if (!is_install_parent(path))
                deny("chmod path must be %s/<vendor>/<tool>/<version>, or a <vendor> or "
                     "<vendor>/<tool> directory under %s or %s: %s",
                     MANAGED_ROOT, MANAGED_ROOT, MODULE_ROOT, path);
            if (!streq(w[1], INSTALL_DIR_MODE))
                deny("chmod mode for a vendor or tool directory must be %s: %s",
                     INSTALL_DIR_MODE, w[1]);
        }
    } else if (n == 4 && streq(w[1], "-R") && streq(w[2], "a=rX,u+w")) {
        path = w[3];
        if (!is_release(path))
            deny("chmod path must be %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT, path);
    } else {
        deny("chmod must be: chmod <octal mode> <path>  or  chmod -R a=rX,u+w <path>");
    }
    push_all(w, n, o);
}

/*
 * chown -R <user>:<group> <release dir>
 * chown -h INSTALL_OWNER:<group> <vendor or tool dir | module file>
 */
static void v_chown(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 4 || (!streq(w[1], "-R") && !streq(w[1], "-h")))
        deny("chown must be: chown -R <user>:<group> <path>  or  chown -h <user>:<group> <path>");
    if (!valid_install_owner(w[2]))
        deny("chown owner must be <user>:<group>: %s", w[2]);
    if (streq(w[1], "-R")) {
        if (!is_release(w[3]))
            deny("chown -R path must be %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT, w[3]);
    } else {
        if (strncmp(w[2], INSTALL_OWNER ":", strlen(INSTALL_OWNER ":")) != 0)
            deny("chown -h owner must be %s:<group>: %s", INSTALL_OWNER, w[2]);
        if (!is_install_parent(w[3]) && !is_module_file(w[3]))
            deny("chown -h path must be a <vendor> or <vendor>/<tool> directory under %s or %s, "
                 "or %s/<vendor>/<tool>/<module file>: %s",
                 MANAGED_ROOT, MODULE_ROOT, MODULE_ROOT, w[3]);
    }
    push_all(w, n, o);
}

/* The one output format cadinstall asks find for: type, name, link target, mtime. */
#define FIND_LIST_FORMAT "%y\\t%f\\t%l\\t%T@\\n"

/*
 * find <release dir> -type d -exec /usr/bin/chmod <mode> {} +
 * find <tool dir | module dir> -mindepth 1 -maxdepth 1 -printf '%y\t%f\t%l\t%T@\n'
 *
 * For a local install cadinstall's text wrapping also puts this helper's own
 * path in front of the inner chmod. That is accepted and dropped: find is
 * already running as cadtools.
 */
static void v_find(const char **w, size_t n, int where, struct vec *o)
{
    size_t i = 5;

    if (n == 8 && streq(w[2], "-mindepth")) {
        if (!streq(w[3], "1") || !streq(w[4], "-maxdepth") || !streq(w[5], "1") ||
            !streq(w[6], "-printf") || !streq(w[7], FIND_LIST_FORMAT))
            deny("find listing must be: find <path> -mindepth 1 -maxdepth 1 -printf '%s'",
                 FIND_LIST_FORMAT);
        if (!is_tool_dir(w[1]) && !is_module_dir(w[1]))
            deny("find listing path must be %s/<vendor>/<tool> or %s/<vendor>/<tool>: %s",
                 MANAGED_ROOT, MODULE_ROOT, w[1]);
        push_all(w, n, o);
        return;
    }

    if (n == 10 && where == LOCAL && streq(w[5], self_exe))
        i = 6;
    else if (n != 9)
        deny("find must be: find <path> -type d -exec /usr/bin/chmod <mode> {} +");

    if (!streq(w[2], "-type") || !streq(w[3], "d") || !streq(w[4], "-exec") ||
        !streq(w[i], "/usr/bin/chmod") || !streq(w[i + 2], "{}") || !streq(w[i + 3], "+"))
        deny("find must be: find <path> -type d -exec /usr/bin/chmod <mode> {} +");
    if (!valid_dir_mode(w[i + 1]))
        deny("chmod mode must be octal without setuid, sticky or group/other write: %s", w[i + 1]);
    if (!is_release(w[1]))
        deny("find path must be %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT, w[1]);

    push(o, w[0]);
    push(o, w[1]);
    push(o, "-type");
    push(o, "d");
    push(o, "-exec");
    push(o, "/usr/bin/chmod");
    push(o, w[i + 1]);
    push(o, "{}");
    push(o, "+");
}

/* True when both paths name entries of the same directory. */
static int same_directory(const char *a, const char *b)
{
    const char *sa = strrchr(a, '/');
    const char *sb = strrchr(b, '/');

    return sa != NULL && sb != NULL && (sa - a) == (sb - b) &&
           strncmp(a, b, (size_t)(sa - a)) == 0;
}

#define LN_USAGE \
    "ln must be one of: ln -sfT ./<version> <link>, ln -sf commonModuleFile <module file>, " \
    "ln -sfn <name> <module file>, ln -f <module file> <module file>"

/*
 * ln -sfT ./<version> <root>/<vendor>/<tool>/<link>          addlink
 * ln -sf commonModuleFile <module file>                      install
 * ln -sfn <name> <module file>                               delete: re-point an alias
 * ln -f <module file> <module file in the same directory>    delete: keep an alias's content
 *
 * A link target is always a single name beside the link, never a path, so no
 * link created here can point outside the directory it lives in.
 */
static void v_ln(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 4)
        deny(LN_USAGE);
    if (streq(w[1], "-sfT")) {
        if (!starts_with(w[2], "./") || !valid_component(w[2] + 2, strlen(w[2] + 2)))
            deny("link target must be ./<version>: %s", w[2]);
        if (!is_release(w[3]))
            deny("link path must be %s/<vendor>/<tool>/<link>: %s", MANAGED_ROOT, w[3]);
    } else if (streq(w[1], "-sf")) {
        if (!streq(w[2], "commonModuleFile"))
            deny("module link target must be commonModuleFile: %s", w[2]);
        if (!is_module_file(w[3]))
            deny("module link path must be %s/<vendor>/<tool>/<version>: %s", MODULE_ROOT, w[3]);
    } else if (streq(w[1], "-sfn")) {
        const char *name = starts_with(w[2], "./") ? w[2] + 2 : w[2];

        if (!valid_component(name, strlen(name)))
            deny("module link target must be a single name in the same directory: %s", w[2]);
        if (!is_module_file(w[3]))
            deny("module link path must be %s/<vendor>/<tool>/<name>: %s", MODULE_ROOT, w[3]);
    } else if (streq(w[1], "-f")) {
        if (!is_module_file(w[2]) || !is_module_file(w[3]) || !same_directory(w[2], w[3]))
            deny("ln -f must link two module files in the same %s/<vendor>/<tool> directory",
                 MODULE_ROOT);
    } else {
        deny(LN_USAGE);
    }
    push_all(w, n, o);
}

/* rm -rf <release dir>   |   rm -f <link beside the releases>   |   rm -f <module file> */
static void v_rm(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 3)
        deny("rm must be: rm -rf <release path>  or  rm -f <link or module file>");
    if (streq(w[1], "-rf")) {
        if (!is_release(w[2]))
            deny("rm -rf path must be %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT, w[2]);
    } else if (streq(w[1], "-f")) {
        if (!is_release(w[2]) && !is_module_file(w[2]))
            deny("rm -f path must be %s/<vendor>/<tool>/<link> or %s/<vendor>/<tool>/<name>: %s",
                 MANAGED_ROOT, MODULE_ROOT, w[2]);
    } else {
        deny("rm must be: rm -rf <release path>  or  rm -f <link or module file>");
    }
    push_all(w, n, o);
}

/* df -B1 <path under the managed root> */
static void v_df(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 3 || !streq(w[1], "-B1"))
        deny("df must be: df -B1 <path>");
    if (!is_managed(w[2]))
        deny("df path must be under %s: %s", MANAGED_ROOT, w[2]);
    push_all(w, n, o);
}

/* ls -ltrd <release dir> */
static void v_ls(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 3 || !streq(w[1], "-ltrd"))
        deny("ls must be: ls -ltrd <path>");
    if (!is_release(w[2]))
        deny("ls path must be %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT, w[2]);
    push_all(w, n, o);
}

/* cat <release dir>/.cadinstall.metadata   (remote only) */
static void v_cat(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 2 || !is_metadata_file(w[1]))
        deny("cat may only read %s/<vendor>/<tool>/<version>/%s", MANAGED_ROOT, METADATA_NAME);
    push_all(w, n, o);
}

/* readlink <root>/<vendor>/<tool>/<link>   (remote only) */
static void v_readlink(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 2 || !is_release(w[1]))
        deny("readlink path must be %s/<vendor>/<tool>/<link>", MANAGED_ROOT);
    push_all(w, n, o);
}

#ifndef CADINSTALL_SUDO_NO_POST_EXEC

/* A release directory or anything inside one. */
static int is_in_release(const char *p)
{
    return release_tree_depth(p) >= 3;
}

/* .cadinstall.metadata and the post-exec script are cadinstall's own files. */
#define POST_EXEC_RESERVED_PREFIX ".cadinstall"

/*
 * ./ or ./a/b with post-exec's component rule: globs allowed; a dot-file name
 * is allowed but holds no glob; '.', '..' and .cadinstall* are refused.
 */
static int valid_post_exec_relpath(const char *s)
{
    const char *p;

    if (streq(s, "./"))
        return 1;
    if (!starts_with(s, "./"))
        return 0;
    p = s + 2;
    for (;;) {
        const char *end = strchrnul(p, '/');
        size_t len = (size_t)(end - p);
        const char *allowed = "._+*?-";
        const char *c;

        if (len == 0)
            return 0;
        if (*p == '.') {
            if (len == 1 || (len == 2 && p[1] == '.') ||
                strncmp(p, POST_EXEC_RESERVED_PREFIX, strlen(POST_EXEC_RESERVED_PREFIX)) == 0)
                return 0;
            allowed = "._+-";
        } else if (!(is_alnum((unsigned char)*p) || in_set((unsigned char)*p, "_*?"))) {
            return 0;
        }
        for (c = p; c < end; c++) {
            if (!is_alnum((unsigned char)*c) && !in_set((unsigned char)*c, allowed))
                return 0;
        }
        if (*end == '\0')
            return 1;
        p = end + 1;
    }
}

static int is_post_exec_kind(const char *s)
{
    return streq(s, "chown") || streq(s, "chmod") || streq(s, "chgrp");
}

/*
 * python3 -c <launcher> <script> <release dir> <relative path> <kind> 0|1
 *
 * Only the path-check script shipped in lib/post_exec.py may run. The
 * launcher and script are compared with the copies in post_exec_check.h.
 */
static void v_post_exec_check(const char **w, size_t n, int where, struct vec *o)
{
    (void)where;
    if (n != 8 || !streq(w[1], "-c") || !streq(w[2], POST_EXEC_LAUNCHER) ||
        !streq(w[3], POST_EXEC_PAYLOAD))
        deny("python3 may only run the post-exec path check built into this helper "
             "(regenerate src/post_exec_check.h and rebuild if lib/post_exec.py changed)");
    if (!is_release(w[4]))
        deny("post-exec release must be %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT, w[4]);
    if (!valid_post_exec_relpath(w[5]) || !is_post_exec_kind(w[6]) ||
        !(streq(w[7], "0") || streq(w[7], "1")))
        deny("post-exec path check arguments are not valid");
    push_all(w, n, o);
}

/*
 * sudo -n /usr/bin/chown [-R] -h <user>[:<group>] <path>...
 * sudo -n /usr/bin/chgrp [-R] -h <group> <path>...
 * sudo -n /usr/bin/chmod [-R] <octal mode> <path>...
 *
 * Every path must be a release directory or something inside one.
 */
static void v_post_exec_sudo(const char **w, size_t n, int where, struct vec *o)
{
    const char *kind;
    const char *operand;
    size_t i = 3;

    (void)where;
    if (n < 5 || !streq(w[1], "-n") || !starts_with(w[2], "/usr/bin/") ||
        !is_post_exec_kind(w[2] + strlen("/usr/bin/")))
        deny("sudo must be: sudo -n /usr/bin/chown|chmod|chgrp ...");
    kind = w[2] + strlen("/usr/bin/");

    if (i < n && streq(w[i], "-R"))
        i++;
    if (!streq(kind, "chmod")) {
        if (i >= n || !streq(w[i], "-h"))
            deny("sudo %s must use -h so symlinks are not followed", kind);
        i++;
    }
    if (i + 1 >= n)
        deny("sudo %s needs an operand and at least one path", kind);
    operand = w[i++];

    if (streq(kind, "chmod")) {
        if (!valid_octal(operand))
            deny("sudo chmod mode must be 3 or 4 octal digits: %s", operand);
    } else if (streq(kind, "chgrp")) {
        if (!valid_account(operand, strlen(operand)))
            deny("sudo chgrp group is not a simple account name: %s", operand);
    } else {
        const char *colon = strchr(operand, ':');
        size_t user_len = colon ? (size_t)(colon - operand) : strlen(operand);

        if (!valid_account(operand, user_len) ||
            (colon != NULL && !valid_account(colon + 1, strlen(colon + 1))))
            deny("sudo chown owner must be <user> or <user>:<group>: %s", operand);
    }
    for (; i < n; i++) {
        if (!is_in_release(w[i]))
            deny("sudo %s path must be inside %s/<vendor>/<tool>/<version>: %s",
                 kind, MANAGED_ROOT, w[i]);
        if (strstr(w[i], "/" POST_EXEC_RESERVED_PREFIX) != NULL)
            deny("sudo %s must not change a file cadinstall manages: %s", kind, w[i]);
    }
    push_all(w, n, o);
}

#endif /* CADINSTALL_SUDO_NO_POST_EXEC */

/* ------------------------------------------------------------------------ */
/* ssh                                                                       */
/* ------------------------------------------------------------------------ */

/*
 * ssh <allowed host> <command> [&& [!] <command>]...
 *
 * No ssh options, no interactive login. Each remote command has to pass the
 * same rules as a local one.
 */
static void v_ssh(const char **w, size_t n, int where, struct vec *o)
{
    static struct tok toks[MAX_WORDS];
    static struct vec cmd;
    static const char *words[MAX_WORDS];
    struct sbuf remote;
    char *joined;
    size_t total = 0;
    size_t ntok;
    size_t i;
    size_t chain = 0;

    (void)where;
    if (n < 2 || w[1][0] == '-')
        deny("ssh options are not allowed; use: ssh <host> <command>");
    if (!host_allowed(w[1]))
        deny("ssh host is not an allowed destination: %s", w[1]);
    if (n < 3)
        deny("ssh needs a command to run; interactive logins are not allowed");

    /* Build the string the remote shell would have received. */
    for (i = 2; i < n; i++)
        total += strlen(w[i]) + 1;
    if (total > MAX_REMOTE_LEN)
        deny("remote command is too long");
    joined = xmalloc(total + 1);
    joined[0] = '\0';
    for (i = 2; i < n; i++) {
        if (i > 2)
            strcat(joined, " ");
        strcat(joined, w[i]);
    }

    ntok = shell_split(joined, toks, MAX_WORDS);

    remote.cap = MAX_REMOTE_LEN + 1;
    remote.s = xmalloc(remote.cap);
    remote.len = 0;
    remote.s[0] = '\0';

    i = 0;
    for (;;) {
        size_t nwords = 0;
        size_t k;

        if (++chain > MAX_CHAIN)
            deny("too many commands in one ssh call");
        if (i < ntok && toks[i].kind == T_NOT) {
            sb_add(&remote, "! ", 2);
            i++;
        }
        while (i < ntok && toks[i].kind == T_WORD)
            words[nwords++] = toks[i++].s;
        if (nwords == 0)
            deny("remote command is empty or malformed");

        cmd.n = 0;
        validate_words(words, nwords, REMOTE, &cmd);
        for (k = 0; k < cmd.n; k++) {
            if (k > 0)
                sb_add(&remote, " ", 1);
            sb_add_quoted(&remote, cmd.v[k]);
        }

        if (i == ntok)
            break;
        if (toks[i].kind != T_AND)
            deny("remote command is malformed");
        sb_add(&remote, " && ", 4);
        i++;
    }

    push(o, w[0]);
    push(o, w[1]);
    push(o, remote.s);
}

/* ------------------------------------------------------------------------ */
/* rsync                                                                     */
/* ------------------------------------------------------------------------ */

struct rsync_dest {
    const char *host;        /* NULL for a local destination */
    char path[PATH_MAX];     /* without the trailing slash */
    int trailing_slash;
};

static void parse_rsync_dest(const char *arg, struct rsync_dest *d)
{
    const char *p = arg;
    size_t len;

    d->host = NULL;
    d->trailing_slash = 0;
    if (arg[0] != '/') {
        const char *colon = strchr(arg, ':');
        char *host;

        if (colon == NULL)
            deny("rsync destination must be <path> or <host>:<path>: %s", arg);
        host = xmalloc((size_t)(colon - arg) + 1);
        memcpy(host, arg, (size_t)(colon - arg));
        host[colon - arg] = '\0';
        if (!host_allowed(host))
            deny("rsync host is not an allowed destination: %s", host);
        d->host = host;
        p = colon + 1;
    }
    len = strlen(p);
    if (p[0] != '/' || len >= PATH_MAX)
        deny("rsync destination path must be absolute: %s", arg);
    memcpy(d->path, p, len + 1);
    if (len > 1 && d->path[len - 1] == '/') {
        d->path[len - 1] = '\0';
        d->trailing_slash = 1;
    }
}

static const char *format_rsync_dest(const struct rsync_dest *d)
{
    return xasprintf("%s%s%s%s", d->host ? d->host : "", d->host ? ":" : "", d->path,
                     d->trailing_slash ? "/" : "");
}

/*
 * The tree to install. rsync reads it as cadtools, so make sure the caller
 * could have read it too and that it is not cadtools's own home (ssh keys).
 * We hold the directory open and chdir into it, so the directory checked here
 * is the one rsync copies even if the path is swapped afterwards.
 */
static void enter_tree_source(const char *src)
{
    char link[64];
    char real[PATH_MAX];
    ssize_t len;
    int fd;

    if (src[0] != '/')
        deny("rsync source must be an absolute path: %s", src);
    fd = open(src, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0)
        deny("cannot open source directory %s: %s", src, strerror(errno));
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    len = readlink(link, real, sizeof(real) - 1);
    if (len <= 0)
        deny("cannot resolve source directory %s", src);
    real[len] = '\0';

    if (streq(real, "/"))
        deny("refusing to copy the root directory");
    if (path_within(real, target_home) || path_within(target_home, real))
        deny("source directory overlaps the home directory of the account this helper runs as: %s",
             real);
    if (access(real, R_OK | X_OK) != 0)   /* access() checks the calling user, not cadtools */
        deny("source directory is not readable by the calling user: %s", real);
    if (fchdir(fd) != 0)
        deny("cannot enter source directory %s: %s", real, strerror(errno));
    close(fd);
}

/*
 * The metadata staging area. cadinstall creates it itself just before the
 * copy, so it must belong to the caller. We chdir into the parent and return
 * "./<name>"; rsync is told not to follow symlinks.
 */
static const char *enter_staged_source(const char *src, int want_dir)
{
    char buf[PATH_MAX];
    struct stat st;
    const char *parent;
    char *slash;
    char *base;
    size_t len = strlen(src);
    int fd;

    if (src[0] != '/' || len >= sizeof(buf))
        deny("rsync source must be an absolute path: %s", src);
    memcpy(buf, src, len + 1);
    while (len > 1 && buf[len - 1] == '/')
        buf[--len] = '\0';
    slash = strrchr(buf, '/');
    base = slash + 1;
    if (slash == buf) {
        parent = "/";
    } else {
        *slash = '\0';
        parent = buf;
    }
    if (!valid_component(base, strlen(base)))
        deny("staged source name is not valid: %s", src);

    fd = open(parent, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0)
        deny("cannot open staging directory %s: %s", parent, strerror(errno));
    if (fstat(fd, &st) != 0 || st.st_uid != caller_uid)
        deny("staging directory must be owned by the calling user: %s", parent);
    if (fchdir(fd) != 0)
        deny("cannot enter staging directory %s: %s", parent, strerror(errno));
    close(fd);

    if (fstatat(AT_FDCWD, base, &st, AT_SYMLINK_NOFOLLOW) != 0)
        deny("cannot inspect staged source %s: %s", src, strerror(errno));
    if (st.st_uid != caller_uid)
        deny("staged source must be owned by the calling user: %s", src);
    if (want_dir) {
        if (!S_ISDIR(st.st_mode))
            deny("staged source must be a directory: %s", src);
    } else {
        if (!S_ISREG(st.st_mode) || st.st_size > MAX_METADATA_BYTES)
            deny("staged file must be a regular file of at most %d bytes: %s",
                 MAX_METADATA_BYTES, src);
    }
    return xasprintf("./%s", base);
}

/* --exclude-from must be the exclude list installed beside this binary. */
static const char *checked_exclude_file(const char *value)
{
    char sibling[PATH_MAX];
    char want[PATH_MAX];
    char got[PATH_MAX];
    char *slash;

    snprintf(sibling, sizeof(sibling), "%s", self_exe);
    slash = strrchr(sibling, '/');
    if (slash == NULL)
        deny("cannot locate this helper's install directory");
    *slash = '\0';
    if (strlen(sibling) + strlen("/../etc/rsync_exclude_list.txt") >= sizeof(sibling))
        deny("install path is too long");
    strcat(sibling, "/../etc/rsync_exclude_list.txt");

    if (realpath(sibling, want) == NULL)
        deny("cannot find etc/rsync_exclude_list.txt beside this helper");
    if (realpath(value, got) == NULL || !streq(want, got))
        deny("--exclude-from must be %s", want);
    return xasprintf("--exclude-from=%s", want);
}

/* --rsync-path='/usr/bin/mkdir -p <dest> && /usr/bin/chmod <mode> <dest> && /usr/bin/rsync' */
static const char *checked_rsync_path(const char *value, const struct rsync_dest *d)
{
    static struct tok t[16];
    size_t n = shell_split(value, t, 16);

    if (n != 9 ||
        t[0].kind != T_WORD || !streq(t[0].s, "/usr/bin/mkdir") ||
        t[1].kind != T_WORD || !streq(t[1].s, "-p") ||
        t[2].kind != T_WORD || !streq(t[2].s, d->path) ||
        t[3].kind != T_AND ||
        t[4].kind != T_WORD || !streq(t[4].s, "/usr/bin/chmod") ||
        t[5].kind != T_WORD || !valid_dir_mode(t[5].s) ||
        t[6].kind != T_WORD || !streq(t[6].s, d->path) ||
        t[7].kind != T_AND ||
        t[8].kind != T_WORD || !streq(t[8].s, "/usr/bin/rsync"))
        deny("--rsync-path must be '/usr/bin/mkdir -p <dest> && /usr/bin/chmod <mode> <dest> "
             "&& /usr/bin/rsync' for the same destination");
    return xasprintf("--rsync-path=/usr/bin/mkdir -p %s && /usr/bin/chmod %s %s && /usr/bin/rsync",
                     d->path, t[5].s, d->path);
}

/*
 * The three rsync calls cadinstall makes:
 *
 *   -av --chmod=... [--exclude-from=...] [--exclude=<pattern>]... [--delete] --chown=u:g
 *       [--rsync-path=...] <src>/ [host:]<release>/
 *        the release itself (--delete for install --force)
 *   -rptv <stage>/<version> [host:]<tool dir>/
 *        the first metadata file, which also creates the release directory
 *   -avp <stage>/<version>/.cadinstall.metadata [host:]<release>/.cadinstall.metadata
 *        the completion metadata file
 *   -avp <stage>/.commonModuleFile [host:]<module root>/<vendor>/<tool>/.commonModuleFile
 *        the template generated on a first install (never overwrites one)
 *   -avp <stage>/<version> [host:]<module root>/<vendor>/<tool>/<version>
 *        a version's own modulefile (--modulefile); never a template
 *
 * Anything else (-e, --files-from, a second source, a remote source, ...) is
 * refused. rsync is always told to strip setuid/setgid from files.
 */
static void v_rsync(const char **w, size_t n, int where, struct vec *o)
{
    struct rsync_dest dest;
    const char *chmod_opt = NULL;
    const char *exclude_opt = NULL;
    const char *chown_opt = NULL;
    const char *rsync_path = NULL;
    const char *patterns[MAX_EXCLUDE_PATTERNS];
    size_t npatterns = 0;
    int delete_opt = 0;
    const char *src;
    size_t i;

    (void)where;
    if (n < 4)
        deny("rsync call is not one cadinstall makes");

    for (i = 2; i < n && starts_with(w[i], "-"); i++) {
        if (starts_with(w[i], "--chmod=") && chmod_opt == NULL) {
            chmod_opt = w[i] + strlen("--chmod=");
            if (!streq(chmod_opt, RSYNC_CHMOD_LEGACY) && !streq(chmod_opt, RSYNC_CHMOD_TREE))
                deny("rsync --chmod must be %s", RSYNC_CHMOD_TREE);
        } else if (starts_with(w[i], "--exclude=")) {
            if (npatterns == MAX_EXCLUDE_PATTERNS)
                deny("at most %d rsync --exclude patterns", MAX_EXCLUDE_PATTERNS);
            if (!valid_exclude_pattern(w[i] + strlen("--exclude=")))
                deny("rsync --exclude pattern is not allowed: %s", w[i]);
            patterns[npatterns++] = w[i];
        } else if (streq(w[i], "--delete") && !delete_opt) {
            delete_opt = 1;
        } else if (starts_with(w[i], "--exclude-from=") && exclude_opt == NULL) {
            exclude_opt = w[i] + strlen("--exclude-from=");
        } else if (starts_with(w[i], "--chown=") && chown_opt == NULL) {
            chown_opt = w[i];
            if (!valid_install_owner(w[i] + strlen("--chown=")))
                deny("rsync --chown must be <user>:<group>: %s", w[i]);
        } else if (starts_with(w[i], "--rsync-path=") && rsync_path == NULL) {
            rsync_path = w[i] + strlen("--rsync-path=");
        } else {
            deny("rsync option is not allowed: %s", w[i]);
        }
    }
    if (n - i != 2)
        deny("rsync needs exactly one source and one destination");
    src = w[i];
    parse_rsync_dest(w[i + 1], &dest);

    push(o, w[0]);

    if (!streq(w[1], "-av") && (npatterns > 0 || delete_opt))
        deny("rsync --exclude and --delete are only allowed with -av");

    if (streq(w[1], "-av")) {
        size_t p;

        if (chmod_opt == NULL || chown_opt == NULL)
            deny("rsync -av needs --chmod and --chown");
        if (!dest.trailing_slash || !is_release(dest.path))
            deny("rsync destination must be %s/<vendor>/<tool>/<version>/: %s", MANAGED_ROOT,
                 w[i + 1]);
        if (rsync_path != NULL && dest.host == NULL)
            deny("--rsync-path is only allowed with a remote destination");

        push(o, "-av");
        push(o, "--chmod=" RSYNC_CHMOD_TREE);
        /*
         * The metadata file is written separately; never take it from the
         * source. As the first rule it wins over any later pattern, and as an
         * excluded file it is also protected from --delete.
         */
        push(o, "--exclude=/" METADATA_NAME);
        if (exclude_opt != NULL)
            push(o, checked_exclude_file(exclude_opt));
        for (p = 0; p < npatterns; p++)
            push(o, patterns[p]);
        if (delete_opt)
            push(o, "--delete");
        push(o, chown_opt);
        if (rsync_path != NULL)
            push(o, checked_rsync_path(rsync_path, &dest));
        enter_tree_source(src);
        push(o, "--");
        push(o, "./");
    } else if (streq(w[1], "-rptv")) {
        if (chmod_opt || exclude_opt || chown_opt || rsync_path)
            deny("rsync -rptv takes no other options");
        if (!dest.trailing_slash || !is_tool_dir(dest.path))
            deny("rsync destination must be %s/<vendor>/<tool>/: %s", MANAGED_ROOT, w[i + 1]);

        push(o, "-rptv");
        push(o, "--chmod=" RSYNC_CHMOD_FILE);
        src = enter_staged_source(src, 1);
        push(o, "--");
        push(o, src);
    } else if (streq(w[1], "-avp")) {
        if (chmod_opt || exclude_opt || chown_opt || rsync_path)
            deny("rsync -avp takes no other options");
        if (dest.trailing_slash || (!is_metadata_file(dest.path) && !is_module_template(dest.path) &&
                                    !is_version_module_file(dest.path)))
            deny("rsync destination must be %s/<vendor>/<tool>/<version>/%s, "
                 "%s/<vendor>/<tool>/%s or %s/<vendor>/<tool>/<version>: %s", MANAGED_ROOT,
                 METADATA_NAME, MODULE_ROOT, MODULE_TEMPLATE_NAME, MODULE_ROOT, w[i + 1]);

        push(o, "-avp");
        /* A generated template only fills a gap; an existing one is never replaced. */
        if (is_module_template(dest.path))
            push(o, "--ignore-existing");
        push(o, "--no-links");
        push(o, "--no-devices");
        push(o, "--no-specials");
        push(o, "--chmod=" RSYNC_CHMOD_FILE);
        src = enter_staged_source(src, 0);
        push(o, "--");
        push(o, src);
    } else {
        deny("rsync flags must be -av, -rptv or -avp: %s", w[1]);
    }
    push(o, format_rsync_dest(&dest));
}

/* ------------------------------------------------------------------------ */
/* Command table                                                             */
/* ------------------------------------------------------------------------ */

struct command {
    const char *path;
    void (*check)(const char **w, size_t n, int where, struct vec *o);
    int where;
};

static const struct command commands[] = {
    { "/usr/bin/id",      v_noargs,   LOCAL },
    { "/usr/bin/whoami",  v_noargs,   LOCAL },
    { "/usr/bin/rsync",   v_rsync,    LOCAL },
    { "/usr/bin/ssh",     v_ssh,      LOCAL },
    { "/bin/test",        v_test,     LOCAL | REMOTE },
    { "/usr/bin/mkdir",   v_mkdir,    LOCAL | REMOTE },
    { "/usr/bin/chmod",   v_chmod,    LOCAL | REMOTE },
    { "/usr/bin/chown",   v_chown,    LOCAL | REMOTE },
    { "/usr/bin/find",    v_find,     LOCAL | REMOTE },
    { "/usr/bin/ln",      v_ln,       LOCAL | REMOTE },
    { "/usr/bin/rm",      v_rm,       LOCAL | REMOTE },
    { "/usr/bin/df",      v_df,       LOCAL | REMOTE },
    { "/usr/bin/ls",      v_ls,       LOCAL | REMOTE },
    { "/bin/cat",         v_cat,      REMOTE },
    { "/bin/readlink",    v_readlink, REMOTE },
#ifndef CADINSTALL_SUDO_NO_POST_EXEC
    { "/usr/bin/python3", v_post_exec_check, REMOTE },
    { "/usr/bin/sudo",    v_post_exec_sudo,  REMOTE },
#endif
};

static void validate_words(const char **w, size_t n, int where, struct vec *o)
{
    size_t i;

    for (i = 0; i < sizeof(commands) / sizeof(commands[0]); i++) {
        if (!streq(w[0], commands[i].path))
            continue;
        if (!(commands[i].where & where))
            deny("%s is not allowed %s", w[0],
                 where == REMOTE ? "as a remote command" : "as a local command");
        commands[i].check(w, n, where, o);
        return;
    }
    deny("command is not allowed: %s", w[0]);
}

/* ------------------------------------------------------------------------ */
/* Process setup                                                             */
/* ------------------------------------------------------------------------ */

/* Make sure 0-2 are open and nothing else is inherited from the caller. */
static void sanitize_fds(void)
{
    DIR *dir;
    int fd;

    for (fd = 0; fd <= 2; fd++) {
        if (fcntl(fd, F_GETFD) == -1 && errno == EBADF) {
            if (open("/dev/null", O_RDWR) != fd)
                _exit(1);
        }
    }

    dir = opendir("/proc/self/fd");
    if (dir != NULL) {
        int fds[256];
        size_t n;
        size_t k;

        /* Collect a batch, close it, and look again until a pass finds none. */
        do {
            struct dirent *entry;

            n = 0;
            rewinddir(dir);
            while (n < sizeof(fds) / sizeof(fds[0]) && (entry = readdir(dir)) != NULL) {
                char *end;
                long value = strtol(entry->d_name, &end, 10);

                if (*end != '\0' || value <= 2 || value == dirfd(dir))
                    continue;
                fds[n++] = (int)value;
            }
            for (k = 0; k < n; k++)
                close(fds[k]);
        } while (n > 0);
        closedir(dir);
    } else {
        for (fd = 3; fd < 65536; fd++)
            close(fd);
    }
}

int main(int argc, char *argv[])
{
    static struct vec out;
    static const char *words[MAX_ARGC];
    static char env_home[PATH_MAX + 8];
    static char env_user[300];
    static char env_logname[300];
    char *envp[8];
    struct passwd *pw;
    uid_t r, e, s;
    ssize_t len;
    size_t used = 0;
    int i;

    sanitize_fds();
    caller_uid = getuid();
    target_uid = geteuid();
    openlog("cadinstall-sudo", LOG_PID, LOG_AUTHPRIV);

    if (argc < 2 || argv[0] == NULL) {
        fprintf(stderr, "Usage: %s <command> [arguments...]\n",
                (argc > 0 && argv[0] != NULL) ? argv[0] : ".sudo");
        exit(1);
    }

    /* What was asked for, for the log. */
    for (i = 1; i < argc && used + 2 < sizeof(request); i++) {
        if (i > 1)
            request[used++] = ' ';
        printable_copy(request + used, sizeof(request) - used, argv[i]);
        used += strlen(request + used);
    }

    if (argc - 1 > MAX_ARGC)
        deny("too many arguments (limit is %d)", MAX_ARGC);
    for (i = 1; i < argc; i++) {
        const unsigned char *p;

        if (strlen(argv[i]) > MAX_ARG_LEN)
            deny("argument %d is too long", i);
        for (p = (const unsigned char *)argv[i]; *p != '\0'; p++) {
            if (*p < 0x20 || *p == 0x7f)
                deny("argument %d contains a control character", i);
        }
        words[i - 1] = argv[i];
    }

    if (target_uid == 0)
        deny("this helper must not be installed setuid root");
#ifdef CADINSTALL_SUDO_DRY_RUN
    if (caller_uid != target_uid)
        deny("a dry-run build must not be installed setuid");
#endif

    pw = getpwuid(target_uid);
    if (pw == NULL || pw->pw_name == NULL || pw->pw_dir == NULL || pw->pw_dir[0] != '/')
        deny("cannot look up the account this helper runs as");
    if (realpath(pw->pw_dir, target_home) == NULL)
        snprintf(target_home, sizeof(target_home), "%s", pw->pw_dir);
    snprintf(env_home, sizeof(env_home), "HOME=%s", pw->pw_dir);
    snprintf(env_user, sizeof(env_user), "USER=%s", pw->pw_name);
    snprintf(env_logname, sizeof(env_logname), "LOGNAME=%s", pw->pw_name);

    len = readlink("/proc/self/exe", self_exe, sizeof(self_exe) - 1);
    if (len <= 0)
        deny("cannot determine this helper's own path");
    self_exe[len] = '\0';

    umask(022);
    if (chdir("/") != 0)
        deny("cannot change directory to /");

    validate_words(words, (size_t)(argc - 1), LOCAL, &out);

    /*
     * Nothing from the caller's environment reaches the command. rsync reads
     * $HOME/.popt and finds ssh through $PATH, so both are fixed here.
     */
    envp[0] = "PATH=/usr/bin:/bin";
    envp[1] = env_home;
    envp[2] = env_user;
    envp[3] = env_logname;
    envp[4] = "SHELL=/bin/sh";
    envp[5] = "LANG=C";
    envp[6] = "LC_ALL=C";
    envp[7] = NULL;

    /*
     * Become the owner of this binary for real, not just as the effective
     * uid. Anything that looks at the real uid (ssh picking its key and
     * known_hosts, "id") would otherwise still see the caller.
     */
    if (setresuid(target_uid, target_uid, target_uid) != 0)
        deny("setresuid failed: %s", strerror(errno));
    if (getresuid(&r, &e, &s) != 0 || r != target_uid || e != target_uid || s != target_uid)
        deny("could not switch to uid %lu", (unsigned long)target_uid);

    syslog(LOG_AUTHPRIV | LOG_NOTICE, "uid=%lu ran [%s]", (unsigned long)caller_uid, request);

#ifdef CADINSTALL_SUDO_DRY_RUN
    {
        char cwd[PATH_MAX];
        size_t k;

        (void)envp;
        printf("CWD %s\n", getcwd(cwd, sizeof(cwd)) ? cwd : "?");
        for (k = 0; k < out.n; k++)
            printf("ARG %s\n", out.v[k]);
        return 0;
    }
#else
    execve(out.v[0], (char *const *)out.v, envp);
    fprintf(stderr, "cadinstall .sudo: cannot run %s: %s\n", out.v[0], strerror(errno));
    return 127;
#endif
}

/*
 Build (from this directory):

   gcc -O2 -Wall -Wextra -Werror -D_FORTIFY_SOURCE=2 -fstack-protector-strong \
       -fPIE -pie -Wl,-z,relro,-z,now -o ../bin/.sudo sudo.c

 post_exec_check.h is generated from lib/post_exec.py. If the remote check in
 that file changes, run `python3 gen_post_exec_check.py` before building.

 The program should be owned by cadtools and have the setuid bit set ...

   sudo chown cadtools:vendor_tools ../bin/.sudo && sudo chmod 755 ../bin/.sudo && sudo chmod u+s ../bin/.sudo

 Use `chmod 750` instead of 755 to limit who can run it to the binary's group.

 tests/test_sudo_helper.py builds this file with -DCADINSTALL_SUDO_DRY_RUN,
 which prints the command that would run instead of running it.
*/
