#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "posix.h"
#include <stdio.h>
#include <fcntl.h>
#include <grp.h>
#include <pwd.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/mount.h>
#include <sched.h>

int guix_exchange(const char *first, size_t n, const char *second, size_t m)
{
    char a[PATH_MAX], b[PATH_MAX];
    if (!as_string(a, sizeof(a), first, n) || !as_string(b, sizeof(b), second, m))
        return -errno;
    return answer(renameat2(AT_FDCWD, a, AT_FDCWD, b, RENAME_EXCHANGE));
}

int guix_lock(int fd, short type, bool wait)
{
    struct flock lock = { .l_type = type, .l_whence = SEEK_SET };
    int rc;
    do {
        rc = fcntl(fd, wait ? F_SETLKW : F_SETLK, &lock);
    } while (rc < 0 && errno == EINTR);
    return answer(rc);
}

int guix_reserve(int fd, uint64_t size)
{
    int err = posix_fallocate(fd, 0, size);
    return err ? -err : answer(ftruncate(fd, size));
}

int guix_timestamp(const char *path, size_t n, int64_t seconds)
{
    char file[PATH_MAX];
    if (!as_string(file, sizeof(file), path, n))
        return -errno;
    struct timespec ts[2] = { {0, UTIME_OMIT}, {seconds, 0} };
    return answer(utimensat(AT_FDCWD, file, ts, AT_SYMLINK_NOFOLLOW));
}

int guix_user(uint32_t uid, const char *name, size_t n, uint32_t *id, char *out, size_t size)
{
    char login[LOGIN_NAME_MAX+1], buffer[65536];
    struct passwd pw, *user = NULL;
    if (!as_string(login, sizeof(login), name, n))
        return -errno;
    int rc = n ? getpwnam_r(login, &pw, buffer, sizeof(buffer), &user)
               : getpwuid_r(uid, &pw, buffer, sizeof(buffer), &user);
    if (rc || !user)
        return rc ? -rc : -ENOENT;
    size_t len = strlen(pw.pw_name);
    if (len > size)
        return -ERANGE;
    *id = pw.pw_uid;
    memcpy(out, pw.pw_name, len);
    return len;
}

int guix_group(const char *name, size_t n, uint32_t *gid, uint32_t *uids, size_t size)
{
    char group[LOGIN_NAME_MAX+1], buffer[65536];
    struct group gr, *entry = NULL;
    if (!as_string(group, sizeof(group), name, n))
        return -errno;
    int rc = getgrnam_r(group, &gr, buffer, sizeof(buffer), &entry);
    if (rc || !entry)
        return rc ? -rc : -ENOENT;
    *gid = gr.gr_gid;
    size_t i = 0;
    while (gr.gr_mem[i]) {
        if (i >= size)
            return -ERANGE;
        struct passwd *pw = getpwnam(gr.gr_mem[i]);
        if (!pw)
            return -ENOENT;
        uids[i++] = pw->pw_uid;
    }
    return i;
}

int guix_statvfs(const char *path, size_t n, uint64_t *blocks, uint64_t *unit)
{
    char file[PATH_MAX];
    struct statvfs st;
    if (!as_string(file, sizeof(file), path, n) || statvfs(file, &st))
        return -errno;
    *blocks = st.f_bavail;
    *unit = st.f_frsize;
    return !!(st.f_flag & ST_RDONLY);
}
