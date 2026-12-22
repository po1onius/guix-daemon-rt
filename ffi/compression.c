#include "posix.h"
#include <zlib.h>
#ifdef HAVE_BZLIB_H
#include <bzlib.h>
#endif

struct stream {
    gzFile gzip;
#ifdef HAVE_BZLIB_H
    BZFILE *bzip;
#endif
    struct stream *next;
    unsigned id;
};

static _Thread_local struct stream *streams;

int guix_compress_open(int fd, bool gzip)
{
    if (fd < 0)
        return -EBADF;
    struct stream *s = calloc(1, sizeof(*s));
    if (!s) {
        close(fd);
        return -ENOMEM;
    }
    s->id = fd;
    if (gzip) {
        s->gzip = gzdopen(fd, "wb9");
        if (s->gzip)
            gzbuffer(s->gzip, 32768);
    }
#ifdef HAVE_BZLIB_H
    else
        s->bzip = BZ2_bzdopen(fd, "w9");
    if (!s->bzip && !s->gzip)
#else
    if (!s->gzip)
#endif
    {
        free(s);
        close(fd);
        return -EIO;
    }
    s->next = streams;
    streams = s;
    return fd;
}

int guix_compress_write(unsigned id, const unsigned char *data, size_t n)
{
    if (n > INT_MAX)
        return -EOVERFLOW;
    for (struct stream *s = streams; s; s = s->next)
        if (s->id == id) {
            int size = -1;
            if (s->gzip)
                size = gzwrite(s->gzip, data, n);
#ifdef HAVE_BZLIB_H
            else
                size = BZ2_bzwrite(s->bzip, (void *)data, n);
#endif
            return size == (int)n ? 0 : -EIO;
        }
    return -EBADF;
}

int guix_compress_close(unsigned id)
{
    for (struct stream **p = &streams; *p; p = &(*p)->next)
        if ((*p)->id == id) {
            struct stream *s = *p;
            *p = s->next;
            int rc = 0;
            if (s->gzip)
                rc = gzclose(s->gzip);
#ifdef HAVE_BZLIB_H
            else
                BZ2_bzclose(s->bzip);
#endif
            free(s);
            return rc == 0 ? 0 : -EIO;
        }
    return -EBADF;
}
