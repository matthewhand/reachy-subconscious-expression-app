/* reachy-restart — tiny setuid C wrapper that restarts the two
 * reachy-subconscious services without prompting for a password.
 *
 * This is the option you wanted to `chmod +s` on. C compiles to a
 * real ELF binary that the kernel WILL honor setuid on (unlike
 * shebang scripts).
 *
 * BUILD + INSTALL (one-time, as root):
 *
 *     gcc -Wall -O2 -o bin/reachy-restart bin/reachy-restart.c
 *     sudo chown root:root bin/reachy-restart
 *     sudo chmod 4755 bin/reachy-restart      # setuid + rwx,rx,rx
 *
 * USE (as pollen, no sudo):
 *
 *     bin/reachy-restart
 *
 * SECURITY:
 *   - Argument vector to systemctl is hardcoded — no shell interpolation,
 *     no env-var dependency, no PATH lookup. systemctl is invoked via
 *     its absolute path.
 *   - Only restarts EXACTLY the two named units. No other privilege.
 *   - On failure of one unit, attempts the other and reports.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/wait.h>
#include <sys/types.h>

static const char *const SYSTEMCTL_PATHS[] = {
    "/usr/bin/systemctl",
    "/bin/systemctl",
    NULL
};

static const char *const UNITS[] = {
    "reachy-subconscious-body.service",
    "reachy-subconscious-webui.service",
    NULL
};

static const char *find_systemctl(void) {
    for (int i = 0; SYSTEMCTL_PATHS[i] != NULL; i++) {
        if (access(SYSTEMCTL_PATHS[i], X_OK) == 0) {
            return SYSTEMCTL_PATHS[i];
        }
    }
    return NULL;
}

static int restart_one(const char *systemctl, const char *unit) {
    pid_t pid = fork();
    if (pid < 0) {
        perror("fork");
        return 1;
    }
    if (pid == 0) {
        /* Child — clear most of the env for hygiene */
        char *new_env[] = {"PATH=/usr/sbin:/usr/bin:/sbin:/bin", NULL};
        execle(systemctl, "systemctl", "restart", unit, (char *)NULL, new_env);
        perror("execle");
        _exit(127);
    }
    int status;
    if (waitpid(pid, &status, 0) < 0) {
        perror("waitpid");
        return 1;
    }
    if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        printf("  ok: %s\n", unit);
        return 0;
    }
    printf("  FAILED: %s (status=%d)\n", unit,
           WIFEXITED(status) ? WEXITSTATUS(status) : -1);
    return 1;
}

int main(int argc, char **argv) {
    (void)argc; (void)argv;
    const char *systemctl = find_systemctl();
    if (!systemctl) {
        fprintf(stderr, "no systemctl found in %s or %s\n",
                SYSTEMCTL_PATHS[0], SYSTEMCTL_PATHS[1]);
        return 1;
    }

    /* If setuid, become root for the systemctl calls. If not, we'll
     * try as the invoking user — likely to fail with EACCES, which is
     * fine — the user installs setuid before relying on this. */
    if (geteuid() == 0 && getuid() != 0) {
        /* setuid bit is honored; we're root already. */
    } else if (geteuid() != 0) {
        fprintf(stderr,
                "warning: not running as effective root. "
                "Did you forget `sudo chown root:root + chmod 4755`?\n");
    }

    int failures = 0;
    printf("restarting reachy-subconscious-* services:\n");
    for (int i = 0; UNITS[i] != NULL; i++) {
        failures += restart_one(systemctl, UNITS[i]);
    }
    if (failures > 0) {
        fprintf(stderr, "\n%d unit(s) failed to restart\n", failures);
        return 1;
    }
    printf("\nall units restarted.\n");
    return 0;
}
