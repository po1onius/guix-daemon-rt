#include "posix.h"
#include <bzlib.h>
#include <lzma.h>
#include <zlib.h>
#include <zstd.h>

enum format { CLOSED, PLAIN, GZIP, BZIP, XZ, LZIP, ZSTD };

static _Thread_local struct {
    enum format format;
    bool finished;
    union {
        z_stream gzip;
        bz_stream bzip;
        lzma_stream lzma;
        ZSTD_DStream *zstd;
    };
} stream;

void guix_decode_close(void)
{
    switch (stream.format) {
    case GZIP:
        inflateEnd(&stream.gzip);
        break;
    case BZIP:
        BZ2_bzDecompressEnd(&stream.bzip);
        break;
    case XZ:
    case LZIP:
        lzma_end(&stream.lzma);
        break;
    case ZSTD:
        ZSTD_freeDStream(stream.zstd);
        break;
    default:
        break;
    }
    memset(&stream, 0, sizeof(stream));
}

int guix_decode_open(const char *compression, size_t n)
{
    char name[16];
    if (stream.format != CLOSED)
        return -EBUSY;
    if (!as_string(name, sizeof(name), compression, n))
        return -EINVAL;
    if (!strcmp(name, "none"))
        stream.format = PLAIN;
    else if (!strcmp(name, "gzip")) {
        if (inflateInit2(&stream.gzip, MAX_WBITS + 16) != Z_OK)
            return -ENOMEM;
        stream.format = GZIP;
    } else if (!strcmp(name, "bzip2")) {
        if (BZ2_bzDecompressInit(&stream.bzip, 0, 0) != BZ_OK)
            return -ENOMEM;
        stream.format = BZIP;
    } else if (!strcmp(name, "xz") || !strcmp(name, "lzip")) {
        bool xz = name[0] == 'x';
        uint64_t limit = 256 * 1024 * 1024;
        lzma_ret rc = xz ? lzma_stream_decoder(&stream.lzma, limit, LZMA_CONCATENATED) :
                          lzma_lzip_decoder(&stream.lzma, limit, LZMA_CONCATENATED);
        if (rc != LZMA_OK)
            return -ENOTSUP;
        stream.format = xz ? XZ : LZIP;
    } else if (!strcmp(name, "zstd")) {
        stream.zstd = ZSTD_createDStream();
        if (!stream.zstd)
            return -ENOMEM;
        stream.format = ZSTD;
        if (ZSTD_isError(ZSTD_initDStream(stream.zstd)) ||
            ZSTD_isError(ZSTD_DCtx_setParameter(stream.zstd, ZSTD_d_windowLogMax, 28))) {
            guix_decode_close();
            return -EINVAL;
        }
    } else
        return -ENOTSUP;
    return 0;
}

int guix_decode(const unsigned char *src, size_t n, unsigned char *dst, size_t size,
                size_t *used)
{
    *used = 0;
    if (!size || size > INT_MAX || n > INT_MAX || stream.format == CLOSED)
        return -EINVAL;
    if (stream.finished && !n)
        return 0;
    size_t produced = 0;
    switch (stream.format) {
    case PLAIN:
        produced = *used = n < size ? n : size;
        memcpy(dst, src, produced);
        return (int)produced;
    case GZIP: {
        z_stream *z = &stream.gzip;
        if (stream.finished && inflateReset(z) != Z_OK)
            return -EIO;
        z->next_in = (unsigned char *)src;
        z->avail_in = n;
        z->next_out = dst;
        z->avail_out = size;
        int rc = inflate(z, Z_NO_FLUSH);
        *used = n - z->avail_in;
        produced = size - z->avail_out;
        z->next_in = z->next_out = NULL;
        if (rc != Z_OK && rc != Z_STREAM_END)
            return -EBADMSG;
        stream.finished = rc == Z_STREAM_END;
        break;
    }
    case BZIP: {
        bz_stream *z = &stream.bzip;
        if (stream.finished) {
            BZ2_bzDecompressEnd(z);
            memset(z, 0, sizeof(*z));
            if (BZ2_bzDecompressInit(z, 0, 0) != BZ_OK) {
                stream.format = CLOSED;
                return -ENOMEM;
            }
        }
        z->next_in = (char *)src;
        z->avail_in = n;
        z->next_out = (char *)dst;
        z->avail_out = size;
        int rc = BZ2_bzDecompress(z);
        *used = n - z->avail_in;
        produced = size - z->avail_out;
        z->next_in = z->next_out = NULL;
        if (rc != BZ_OK && rc != BZ_STREAM_END)
            return -EBADMSG;
        stream.finished = rc == BZ_STREAM_END;
        break;
    }
    case XZ:
    case LZIP: {
        lzma_stream *z = &stream.lzma;
        if (stream.finished)
            return -EBADMSG;
        z->next_in = src;
        z->avail_in = n;
        z->next_out = dst;
        z->avail_out = size;
        lzma_ret rc = lzma_code(z, n ? LZMA_RUN : LZMA_FINISH);
        *used = n - z->avail_in;
        produced = size - z->avail_out;
        z->next_in = NULL;
        z->next_out = NULL;
        if (rc != LZMA_OK && rc != LZMA_STREAM_END)
            return -EBADMSG;
        stream.finished = rc == LZMA_STREAM_END;
        break;
    }
    case ZSTD: {
        ZSTD_inBuffer input = { src, n, 0 };
        ZSTD_outBuffer output = { dst, size, 0 };
        size_t more = ZSTD_decompressStream(stream.zstd, &output, &input);
        if (ZSTD_isError(more))
            return -EBADMSG;
        *used = input.pos;
        produced = output.pos;
        stream.finished = !more;
        break;
    }
    default:
        return -EINVAL;
    }
    if (!*used && !produced && (n || !stream.finished))
        return -EBADMSG;
    return (int)produced;
}
