#ifndef GUIX_RATTLE_POSIX_H
#define GUIX_RATTLE_POSIX_H

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <limits.h>
#include <unistd.h>

static inline bool as_string(char *dst, size_t room, const char *bytes, size_t n)
{
    if (n >= room || memchr(bytes, 0, n)) {
        errno = n >= room ? ENAMETOOLONG : EINVAL;
        return false;
    }
    memcpy(dst, bytes, n);
    dst[n] = 0;
    return true;
}

static inline int answer(int rc)
{
    return rc < 0 ? -errno : rc;
}

#endif
