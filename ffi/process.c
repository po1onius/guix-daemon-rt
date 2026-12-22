#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "posix.h"
#include <fcntl.h>
#include <signal.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <sys/syscall.h>

static int argument_count;
static char **arguments;

__attribute__((constructor))
static void save_arguments(int argc, char **argv, char **envp)
{
    (void)envp;
    argument_count = argc;
    arguments = argv;
}

int guix_set_argument(int index, const char *data, size_t n)
{
    if (index < 0 || index >= argument_count)
        return -EINVAL;
    size_t available = strlen(arguments[index]);
    if (n > available)
        return -E2BIG;
    if (n)
        memcpy(arguments[index], data, n);
    memset(arguments[index] + n, 0, available - n);
    return 0;
}

static char **as_vector(const char *data, size_t n)
{
    size_t count = 0;
    if (n && data[n-1]) {
        errno = EINVAL;
        return NULL;
    }
    for (size_t i = 0; i < n; ++i)
        count += data[i] == 0;
    char **vector = calloc(count + 1, sizeof(char *));
    if (!vector)
        return NULL;
    for (size_t i = 0, j = 0; i < n; ++i)
        if (i == 0 || !data[i-1])
            vector[j++] = (char *)(data + i);
    return vector;
}

int guix_exec(const char *path, size_t size, const char *arguments, size_t argc_bytes,
              const char *environment, size_t env_bytes)
{
    char file[PATH_MAX];
    if (!as_string(file, sizeof(file), path, size))
        return -errno;
    char **argv = as_vector(arguments, argc_bytes);
    char **envp = as_vector(environment, env_bytes);
    if (argv && envp)
        execve(file, argv, envp);
    int err = errno;
    free(argv);
    free(envp);
    return -err;
}

int guix_dup(int fd, int target)
{
    if (fd == target)
        return answer(fcntl(fd, F_SETFD, 0));
    return answer(dup2(fd, target));
}

int guix_cloexec(unsigned first)
{
    if (close_range(first, ~0U, CLOSE_RANGE_CLOEXEC) == 0)
        return 0;
    if (errno != ENOSYS && errno != EINVAL)
        return -errno;
    long max = sysconf(_SC_OPEN_MAX);
    if (max < 0)
        return -EINVAL;
    for (unsigned fd = first; fd < max; fd++)
        if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 && errno != EBADF)
            return -errno;
    return 0;
}

int guix_death_signal(int sig)
{
    return answer(prctl(PR_SET_PDEATHSIG, sig));
}

int guix_default_signals(void)
{
    sigset_t set;
    sigemptyset(&set);
    if (sigprocmask(SIG_SETMASK, &set, NULL) < 0 || signal(SIGPIPE, SIG_DFL) == SIG_ERR
        || signal(SIGCHLD, SIG_DFL) == SIG_ERR)
        return -errno;
    return 0;
}

int guix_wait(int pid, int *status, bool wait)
{
    int rc;
    do {
        rc = waitpid(pid, status, wait ? 0 : WNOHANG);
    } while (rc < 0 && errno == EINTR);
    return answer(rc);
}

int guix_exited(int pid)
{
    siginfo_t info = {0};
    int rc;
    do {
        rc = waitid(P_PID, pid, &info, WEXITED | WNOHANG | WNOWAIT);
    } while (rc < 0 && errno == EINTR);
    return rc < 0 ? -errno : info.si_pid == pid;
}
