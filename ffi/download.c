#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "http.h"
#include <fcntl.h>
#include <stdio.h>
#include <time.h>

int guix_builtin_prepare(const char *store, size_t len)
{
    if (!getuid() || !geteuid())
        return -EPERM;
    char path[PATH_MAX];
    if (!as_string(path, sizeof(path), store, len))
        return -errno;
    if (close_range(3, ~0U, 0)) {
        if (errno != ENOSYS && errno != EINVAL)
            return -errno;
        long count = sysconf(_SC_OPEN_MAX);
        if (count <= 0)
            return -EINVAL;
        for (long i = 3; i < count; ++i)
            close(i);
    }
    if (unsetenv("LISTEN_PID") || unsetenv("LISTEN_FDS") || unsetenv("LISTEN_FDNAMES") ||
        setenv("NIX_STORE_DIR", path, 1) || setenv("NIX_STORE", path, 1))
        return -errno;
    return 0;
}

struct download {
    int fd;
    const char *path, *url;
    bool trace;
    curl_off_t bytes;
    time_t last;
    int error;
};

static size_t write_body(char *buf, size_t size, size_t count, void *data)
{
    struct download *d = data;
    size_t n = count * size;
    size_t written = 0;
    while (written < n) {
        ssize_t rc = write(d->fd, buf + written, n - written);
        if (rc < 0 && errno == EINTR)
            continue;
        if (rc <= 0) {
            d->error = rc ? errno : EIO;
            return CURL_WRITEFUNC_ERROR;
        }
        written += rc;
    }
    return written;
}

static int progress(void *data, curl_off_t total, curl_off_t current,
                    curl_off_t upload, curl_off_t sent)
{
    (void)upload;
    (void)sent;
    struct download *d = data;
    time_t now = time(NULL);
    if (d->last != now && current > d->bytes) {
        d->bytes = current;
        d->last = now;
        if (d->trace)
            dprintf(1, "@ download-progress %s %s %" CURL_FORMAT_CURL_OFF_T " %" CURL_FORMAT_CURL_OFF_T "\n",
                    d->path, d->url, total, current);
        else
            dprintf(1, "已下载 %" CURL_FORMAT_CURL_OFF_T " 字节\n", current);
    }
    return 0;
}

int guix_download_url(const char *url, size_t len, const char *output, size_t size, bool trace)
{
    char path[PATH_MAX];
    if (!len || len > 65536 || memchr(url, 0, len) || memchr(url, '\n', len) ||
        memchr(url, '\r', len) || !as_string(path, sizeof(path), output, size))
        return -EINVAL;
    if (curl_global_init(CURL_GLOBAL_DEFAULT))
        return -EIO;
    CURL *easy = curl_easy_init();
    char *text = strndup(url, len);
    struct download d = { .fd = -1, .path = path, .url = text, .trace = trace };
    int rc = -ENOMEM;
    if (!easy || !text)
        goto done;
    rc = guix_curl_setup(easy, text, "http,https,ftp");
    if (rc)
        goto done;
    if (curl_easy_setopt(easy, CURLOPT_WRITEFUNCTION, write_body) ||
        curl_easy_setopt(easy, CURLOPT_WRITEDATA, &d) ||
        curl_easy_setopt(easy, CURLOPT_NOPROGRESS, 0L) ||
        curl_easy_setopt(easy, CURLOPT_XFERINFOFUNCTION, progress) ||
        curl_easy_setopt(easy, CURLOPT_XFERINFODATA, &d)) {
        rc = -EINVAL;
        goto done;
    }
    d.fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (d.fd < 0) {
        rc = -errno;
        goto done;
    }
    if (trace)
        dprintf(1, "@ download-started %s %s -\n", path, text);
    CURLcode result = curl_easy_perform(easy);
    long status = 0;
    curl_easy_getinfo(easy, CURLINFO_RESPONSE_CODE, &status);
    if (close(d.fd))
        rc = -errno;
    if (result || status < 200 || status >= 300) {
        dprintf(2, "上游下载失败，状态码 %ld，%s\n", status, curl_easy_strerror(result));
        rc = d.error ? -d.error : -EIO;
    }
    if (rc)
        unlink(path);
    else if (trace) {
        curl_off_t bytes = 0;
        curl_easy_getinfo(easy, CURLINFO_SIZE_DOWNLOAD_T, &bytes);
        dprintf(1, "@ download-succeeded %s %s %" CURL_FORMAT_CURL_OFF_T "\n", path, text, bytes);
    }
done:
    curl_easy_cleanup(easy);
    curl_global_cleanup();
    free(text);
    return rc;
}
