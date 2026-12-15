// Never render argv or environments: stdout is a bounded ownership protocol, stderr only diagnostics.
#include <sys/types.h>
#include <sys/sysctl.h>
#include <sys/proc.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int fail(pid_t pid, int code) {
    fprintf(stderr, "process environment unreadable pid=%d errno=%d\n", pid, code);
    return -1;
}

// KERN_PROCARGS2: argc, executable, NUL padding, argc argv strings, then environment entries.
static int matches(pid_t pid, const char *entry, char *buffer, size_t capacity) {
    int mib[] = { CTL_KERN, KERN_PROCARGS2, pid }, argc;
    size_t size = capacity;
    if (sysctl(mib, 3, buffer, &size, NULL, 0) != 0)
        return errno == ESRCH ? 0 : fail(pid, errno);
    if (size < sizeof(argc)) return fail(pid, EINVAL);
    memcpy(&argc, buffer, sizeof(argc));
    if (argc < 1 || (size_t)argc > size) return fail(pid, EINVAL);
    char *p = buffer + sizeof(argc), *end = buffer + size, *nul = memchr(p, 0, end - p);
    if (!nul) return fail(pid, EINVAL);
    p = nul + 1;
    while (p < end && !*p) ++p;
    for (int i = 0; i < argc; ++i) {
        nul = memchr(p, 0, end - p);
        if (!nul) return fail(pid, EINVAL);
        p = nul + 1;
    }
    int found = 0;
    while (p < end && *p) {
        nul = memchr(p, 0, end - p);
        if (!nul) return fail(pid, EINVAL);
        if (!strcmp(p, entry)) found = 1;
        p = nul + 1;
    }
    // sysctl may end exactly after the last entry's NUL, without an extra empty entry.
    return found;
}

int main(void) {
    char token[128], entry[160], control[160];
    const char *sentinel = getenv("SANTA_OWNER_SCAN");
    if (!fgets(token, sizeof(token), stdin) || !sentinel || strlen(sentinel) > 80) return 2;
    token[strcspn(token, "\n")] = 0;
    if (!*token || strspn(token, "0123456789abcdef-") != strlen(token)) return 2;
    snprintf(entry, sizeof(entry), "SANTA_TASK_OWNER=%s", token);
    snprintf(control, sizeof(control), "SANTA_OWNER_SCAN=%s", sentinel);
    int argmax, mib[] = { CTL_KERN, KERN_ARGMAX };
    size_t size = sizeof(argmax);
    if (sysctl(mib, 2, &argmax, &size, NULL, 0) || argmax < 1 || argmax > 16 * 1024 * 1024) return 3;
    char *buffer = malloc((size_t)argmax);
    if (!buffer) return 3;
    if (matches(getpid(), control, buffer, (size_t)argmax) != 1) { free(buffer); return 4; }
    int table[] = { CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0 };
    size = 0;
    if (sysctl(table, 4, NULL, &size, NULL, 0) || size > 16 * 1024 * 1024) { free(buffer); return 5; }
    size += 128 * sizeof(struct kinfo_proc);
    struct kinfo_proc *rows = malloc(size);
    if (!rows) { free(buffer); return 5; }
    if (sysctl(table, 4, rows, &size, NULL, 0) || size % sizeof(*rows)) {
        free(rows); free(buffer); return 5;
    }
    puts("OWNER_SCAN_V1");
    int result = 0;
    for (size_t i = 0; i < size / sizeof(*rows); ++i) {
        struct kinfo_proc *row = &rows[i];
        pid_t pid = row->kp_proc.p_pid;
        // Filter BOTH real and effective UID before attempting any environment access. Other users'
        // EPERM is neither evidence of ownership nor a reason to block this uid's sweep.
        if (row->kp_eproc.e_pcred.p_ruid != getuid() || row->kp_eproc.e_ucred.cr_uid != geteuid()
            || pid <= 1 || pid == getpid() || row->kp_proc.p_stat == SZOMB) continue;
        int owned = matches(pid, entry, buffer, (size_t)argmax);
        if (owned < 0) { result = 6; break; }
        if (owned) printf("PID %d\n", pid);
    }
    free(rows); free(buffer);
    if (!result) puts("END");
    return result;
}
