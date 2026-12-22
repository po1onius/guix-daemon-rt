#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "posix.h"
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sched.h>
#include <signal.h>
#include <sys/socket.h>

struct peer {
    uint32_t uid;
    uint32_t gid;
    int32_t pid;
    bool local;
};

int guix_children(bool reap)
{
    struct sigaction act = { .sa_handler = reap ? SIG_IGN : SIG_DFL };
    sigemptyset(&act.sa_mask);
    return answer(sigaction(SIGCHLD, &act, NULL));
}

int guix_activate(int fd)
{
    int listening;
    socklen_t size = sizeof(listening);
    if (getsockopt(fd, SOL_SOCKET, SO_ACCEPTCONN, &listening, &size) < 0)
        return -errno;
    if (!listening)
        return -EINVAL;
    return answer(fcntl(fd, F_SETFD, FD_CLOEXEC));
}

int guix_accept(int listener, struct peer *peer)
{
    struct sockaddr_storage addr = {0};
    socklen_t size = sizeof(addr);
    int fd = accept4(listener, (struct sockaddr *)&addr, &size, SOCK_CLOEXEC);
    if (fd < 0)
        return -errno;
    peer->local = addr.ss_family == AF_UNIX;
    if (peer->local) {
        struct ucred cred;
        size = sizeof(cred);
        if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &size) < 0 || size != sizeof(cred)) {
            close(fd);
            return -EACCES;
        }
        peer->pid = cred.pid;
        peer->uid = cred.uid;
        peer->gid = cred.gid;
    } else {
        int on = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &on, sizeof(on));
        setsockopt(fd, IPPROTO_TCP, TCP_QUICKACK, &on, sizeof(on));
    }
    return fd;
}

int guix_poll(const int *fds, size_t n, int timeout)
{
    struct pollfd local[16];
    if (n > INT_MAX)
        return -EINVAL;
    struct pollfd *items = n > 16 ? calloc(n, sizeof(*items)) : local;
    if (!items)
        return -ENOMEM;
    for (size_t i = 0; i < n; i++)
        items[i] = (struct pollfd){ .fd = fds[i], .events = POLLIN };
    int result = answer(poll(items, n, timeout));
    if (result > 0)
        for (size_t i = 0; i < n; i++)
            if (items[i].revents) {
                result = (items[i].revents & POLLNVAL) ? -EBADF : fds[i] + 1;
                break;
            }
    if (items != local)
        free(items);
    return result;
}

static _Thread_local cpu_set_t previous;
static _Thread_local bool pinned;

int guix_restore_affinity(void)
{
    return pinned ? answer(sched_setaffinity(0, sizeof(previous), &previous)) : 0;
}

int guix_affinity(uint32_t cpu)
{
    if (cpu >= CPU_SETSIZE)
        return -EINVAL;
    if (sched_getaffinity(0, sizeof(previous), &previous))
        return -errno;
    pinned = true;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    return answer(sched_setaffinity(0, sizeof(set), &set));
}
