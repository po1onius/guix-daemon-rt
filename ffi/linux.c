#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "posix.h"
#include <fcntl.h>
#include <grp.h>
#include <linux/capability.h>
#include <net/if.h>
#include <netinet/in.h>
#include <net/route.h>
#include <linux/ipv6.h>
#include <pwd.h>
#include <sched.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/personality.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/statvfs.h>
#include <sys/syscall.h>
#ifdef HAVE_LIBNFTABLES
#include <nftables/libnftables.h>
#endif

int guix_mount(const char *src, size_t a, const char *dst, size_t b, const char *type, size_t c,
               uint64_t flags, const char *data, size_t d)
{
    char from[PATH_MAX], to[PATH_MAX], fs[128], options[4096];
    if (!as_string(from, sizeof(from), src, a) || !as_string(to, sizeof(to), dst, b)
        || !as_string(fs, sizeof(fs), type, c) || !as_string(options, sizeof(options), data, d))
        return -errno;
    return answer(mount(a ? from : NULL, to, c ? fs : NULL, flags, d ? options : NULL));
}

int64_t guix_mount_flags(const char *path, size_t n)
{
    char dir[PATH_MAX];
    struct statvfs st;
    if (!as_string(dir, sizeof(dir), path, n) || statvfs(dir, &st))
        return -errno;
    return st.f_flag & (ST_RDONLY | ST_NOSUID | ST_NODEV | ST_NOEXEC | ST_NOATIME | ST_NODIRATIME | ST_RELATIME);
}

int guix_unshare(int flags)
{
    return answer(unshare(flags));
}

int guix_pivot(void)
{
    return answer(syscall(SYS_pivot_root, ".", "."));
}

int guix_detach(void)
{
    return answer(umount2(".", MNT_DETACH));
}

int guix_loopback(bool enabled)
{
    int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return -errno;
    struct ifreq request = { .ifr_name = "lo" };
    int result = answer(ioctl(fd, SIOCGIFFLAGS, &request));
    if (result == 0) {
        if (enabled)
            request.ifr_flags |= IFF_UP;
        else
            request.ifr_flags &= ~IFF_UP;
        result = answer(ioctl(fd, SIOCSIFFLAGS, &request));
    }
    close(fd);
    return result;
}

int guix_address4(const char *name, size_t n, const uint8_t *ip)
{
    struct ifreq request = {0};
    struct sockaddr_in address = { .sin_family = AF_INET };
    if (!as_string(request.ifr_name, IFNAMSIZ, name, n))
        return -errno;
    memcpy(&address.sin_addr, ip, sizeof(address.sin_addr));
    memcpy(&request.ifr_addr, &address, sizeof(address));
    int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return -errno;
    int result = answer(ioctl(fd, SIOCSIFADDR, &request));
    close(fd);
    return result;
}

int guix_nft_apply(const char *cmd, size_t n, char *diagnostic, size_t cap)
{
#ifdef HAVE_LIBNFTABLES
    char buffer[4096];
    if (!as_string(buffer, sizeof(buffer), cmd, n))
        return -errno;
    struct nft_ctx *ctx = nft_ctx_new(NFT_CTX_DEFAULT);
    if (!ctx)
        return -ENOMEM;
    if (nft_ctx_buffer_error(ctx) != 0) {
        nft_ctx_free(ctx);
        return -ENOMEM;
    }
    int rc = nft_run_cmd_from_buffer(ctx, buffer);
    if (rc != 0) {
        const char *error = nft_ctx_get_error_buffer(ctx);
        size_t len = error ? strnlen(error, cap > INT_MAX ? INT_MAX : cap) : 0;
        if (len)
            memcpy(diagnostic, error, len);
        rc = len ? (int)len : -EIO;
    }
    nft_ctx_free(ctx);
    return rc;
#else
    (void)cmd;
    (void)n;
    (void)diagnostic;
    (void)cap;
    return -ENOSYS;
#endif
}

int guix_ifindex(const char *name, size_t n)
{
    char device[IFNAMSIZ];
    if (!as_string(device, sizeof(device), name, n))
        return -errno;
    unsigned index = if_nametoindex(device);
    return index && index <= INT_MAX ? (int)index : -ENODEV;
}

static int ioctl6(unsigned long operation, void *request)
{
    int fd = socket(AF_INET6, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return -errno;
    int rc = answer(ioctl(fd, operation, request));
    close(fd);
    return rc;
}

int guix_address6(int iface, const uint8_t *ip, unsigned bits)
{
    struct in6_ifreq request = { .ifr6_ifindex = iface, .ifr6_prefixlen = bits };
    memcpy(&request.ifr6_addr, ip, sizeof(request.ifr6_addr));
    return ioctl6(SIOCSIFADDR, &request);
}

int guix_route6(int iface, const uint8_t *dst, uint16_t bits, const uint8_t *gateway,
                uint32_t metric, uint32_t flags)
{
    struct in6_rtmsg request = { .rtmsg_ifindex = iface, .rtmsg_dst_len = bits,
                                 .rtmsg_metric = metric, .rtmsg_flags = flags };
    memcpy(&request.rtmsg_dst, dst, sizeof(request.rtmsg_dst));
    memcpy(&request.rtmsg_gateway, gateway, sizeof(request.rtmsg_gateway));
    return ioctl6(SIOCADDRT, &request);
}

int guix_personality(unsigned flags)
{
    return answer(personality(flags));
}

int guix_initgroups(uint32_t user, uint32_t group)
{
    struct passwd *entry = getpwuid(user);
    if (!entry)
        return -ENOENT;
    return answer(initgroups(entry->pw_name, group));
}

int guix_no_new_privs(void)
{
    return answer(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
}

int guix_clear_ambient(void)
{
    return answer(prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0));
}

int guix_clear_caps(void)
{
    struct __user_cap_header_struct header = { .version = _LINUX_CAPABILITY_VERSION_3 };
    struct __user_cap_data_struct data[2] = {0};
    return answer(syscall(SYS_capset, &header, data));
}
