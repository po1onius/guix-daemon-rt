#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "http.h"
#include <fcntl.h>
#include <stdio.h>
#include <strings.h>
#include <sys/stat.h>

#define BUFFER (128 * 1024)
#define MAX_REQUESTS 256

struct request {
    CURL *easy;
    char *stage;
    unsigned char *data;
    size_t used, head, capacity;
    uint64_t received, limit, consumed;
    uint32_t ttl;
    int fd, state;
    long code;
    bool reading, paused;
};

static _Thread_local CURLM *multi;
static _Thread_local struct request *requests[MAX_REQUESTS];
static _Thread_local bool pending;
static _Thread_local unsigned active;

int guix_curl_setup(CURL *easy, const char *url, const char *protocols)
{
    const char *cert = getenv("SSL_CERT_FILE");
    if (!cert || !*cert)
        cert = getenv("CURL_CA_BUNDLE");
    const char *directory = getenv("SSL_CERT_DIR");
#ifdef GUIX_CA_DIRECTORY
    if ((!cert || !*cert) && (!directory || !*directory))
        directory = GUIX_CA_DIRECTORY;
#endif
    if (curl_easy_setopt(easy, CURLOPT_PROTOCOLS_STR, protocols) ||
        curl_easy_setopt(easy, CURLOPT_REDIR_PROTOCOLS_STR, "http,https") ||
        curl_easy_setopt(easy, CURLOPT_URL, url) ||
        curl_easy_setopt(easy, CURLOPT_FOLLOWLOCATION, 1L) ||
        curl_easy_setopt(easy, CURLOPT_MAXREDIRS, 10L) ||
        curl_easy_setopt(easy, CURLOPT_NOSIGNAL, 1L) ||
        curl_easy_setopt(easy, CURLOPT_CONNECTTIMEOUT, 10L) ||
        curl_easy_setopt(easy, CURLOPT_FAILONERROR, 1L) ||
        curl_easy_setopt(easy, CURLOPT_USERAGENT, "GNU Guix/guix-daemon") ||
        (cert && *cert && curl_easy_setopt(easy, CURLOPT_CAINFO, cert)) ||
        (directory && *directory && curl_easy_setopt(easy, CURLOPT_CAPATH, directory)))
        return -EINVAL;
    return 0;
}

static int spool(struct request *r)
{
    int dir = open(r->stage, O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC | O_RDONLY);
    if (dir < 0)
        return -errno;
    int fd = openat(dir, "pending.nar", O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    int rc = fd < 0 ? -errno : 0;
    if (!rc && unlinkat(dir, "pending.nar", 0)) {
        rc = -errno;
        close(fd);
    }
    close(dir);
    if (!rc)
        r->fd = fd;
    return rc;
}

static int append(int fd, const void *data, size_t n)
{
    const char *p = data;
    while (n) {
        ssize_t count = write(fd, p, n);
        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
            return count ? -errno : -EIO;
        p += count;
        n -= count;
    }
    return 0;
}

static size_t receive(char *bytes, size_t size, size_t count, void *context)
{
    struct request *r = context;
    size_t n = size * count;
    if (n > r->limit - r->received) {
        r->state = -EFBIG;
        return CURL_WRITEFUNC_ERROR;
    }
    if (r->stage && r->fd < 0 && n > BUFFER - r->used) {
        if (r->reading || active == 1) {
            r->paused = true;
            return CURL_WRITEFUNC_PAUSE;
        }
        r->state = spool(r);
        if (!r->state)
            r->state = append(r->fd, r->data, r->used);
        if (r->state)
            return CURL_WRITEFUNC_ERROR;
        r->used = 0;
    }
    if (r->fd >= 0) {
        r->state = append(r->fd, bytes, n);
        if (r->state)
            return CURL_WRITEFUNC_ERROR;
    } else {
        if (r->used + n > r->capacity) {
            size_t capacity = r->stage ? BUFFER : (r->used + n) * 2;
            unsigned char *data = realloc(r->data, capacity);
            if (!data) {
                r->state = -ENOMEM;
                return CURL_WRITEFUNC_ERROR;
            }
            r->data = data;
            r->capacity = capacity;
        }
        if (n)
            memcpy(r->data + r->used, bytes, n);
        r->used += n;
    }
    r->received += n;
    return n;
}

static struct request *lookup(unsigned id)
{
    return id < MAX_REQUESTS ? requests[id] : NULL;
}

static int local_file(struct request *r, const char *text)
{
    CURLU *url = curl_url();
    char *path = NULL;
    int rc = -EINVAL;
    if (!url)
        return -ENOMEM;
    if (curl_url_set(url, CURLUPART_URL, text, 0) ||
        curl_url_get(url, CURLUPART_PATH, &path, CURLU_URLDECODE))
        goto done;
    r->fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
    struct stat st;
    if (r->fd < 0 || fstat(r->fd, &st))
        r->state = -errno;
    else if (!S_ISREG(st.st_mode) || st.st_size < 0)
        r->state = -EINVAL;
    else if ((uint64_t)st.st_size > r->limit)
        r->state = -EFBIG;
    else {
        r->received = st.st_size;
        r->state = 1;
    }
    rc = 0;
done:
    curl_free(path);
    curl_url_cleanup(url);
    return rc;
}

void guix_http_close(unsigned id)
{
    struct request *r = lookup(id);
    if (!r)
        return;
    requests[id] = NULL;
    --active;
    if (r->easy) {
        curl_multi_remove_handle(multi, r->easy);
        curl_easy_cleanup(r->easy);
    }
    if (r->fd >= 0)
        close(r->fd);
    free(r->data);
    free(r->stage);
    free(r);
}

int guix_http_start(const char *url, size_t len, const char *stage, size_t size,
                    uint64_t limit, bool local)
{
    if (!len || len > 65536 || memchr(url, 0, len) ||
        size >= PATH_MAX || (size && memchr(stage, 0, size)))
        return -EINVAL;
    if (!multi) {
        if (curl_global_init(CURL_GLOBAL_DEFAULT))
            return -EIO;
        multi = curl_multi_init();
        if (!multi)
            return -ENOMEM;
        curl_multi_setopt(multi, CURLMOPT_MAXCONNECTS, 32L);
        curl_multi_setopt(multi, CURLMOPT_MAX_HOST_CONNECTIONS, 32L);
    }
    unsigned id = 0;
    while (id < MAX_REQUESTS && requests[id])
        id++;
    if (id == MAX_REQUESTS)
        return -EMFILE;
    struct request *r = calloc(1, sizeof(*r));
    if (!r)
        return -ENOMEM;
    requests[id] = r;
    ++active;
    r->fd = -1;
    r->limit = size ? (limit ? limit : INT64_MAX) : 4 * 1024 * 1024;
    if (r->limit > INT64_MAX)
        r->limit = INT64_MAX;
    r->stage = size ? strndup(stage, size) : NULL;
    char *text = strndup(url, len);
    int rc = -ENOMEM;
    if (!text || (size && !r->stage))
        goto fail;
    if (local && !strncmp(text, "file:///", 8)) {
        rc = local_file(r, text);
        if (rc)
            goto fail;
        pending = true;
        free(text);
        return (int)id;
    }
    r->easy = curl_easy_init();
    if (!r->easy)
        goto fail;
    rc = guix_curl_setup(r->easy, text, "http,https");
    if (rc)
        goto fail;
    rc = -EIO;
    if (curl_easy_setopt(r->easy, CURLOPT_WRITEFUNCTION, receive) ||
        curl_easy_setopt(r->easy, CURLOPT_WRITEDATA, r) ||
        curl_easy_setopt(r->easy, CURLOPT_PRIVATE, r) ||
        curl_easy_setopt(r->easy, CURLOPT_MAXFILESIZE_LARGE, (curl_off_t)r->limit) ||
        (!size && curl_easy_setopt(r->easy, CURLOPT_TIMEOUT, 30L)) ||
        curl_multi_add_handle(multi, r->easy) != CURLM_OK)
        goto fail;
    pending = true;
    free(text);
    return (int)id;
fail:
    guix_http_close(id);
    free(text);
    return rc;
}

static int outcome(CURLcode code, long status)
{
    if (status == 404 || status == 410 || code == CURLE_FILE_COULDNT_READ_FILE)
        return -ENOENT;
    switch (code) {
    case CURLE_OK:
        return status == 200 || status == 0 ? 1 : -EPROTO;
    case CURLE_PARTIAL_FILE:
        return -ENODATA;
    case CURLE_FILESIZE_EXCEEDED:
        return -EFBIG;
    case CURLE_OPERATION_TIMEDOUT:
        return -ETIMEDOUT;
    case CURLE_COULDNT_RESOLVE_HOST:
        return -EHOSTUNREACH;
    case CURLE_COULDNT_CONNECT:
        return -ECONNREFUSED;
    case CURLE_UNSUPPORTED_PROTOCOL:
        return -EPROTONOSUPPORT;
    case CURLE_PEER_FAILED_VERIFICATION:
        return -EKEYREJECTED;
    default:
        return -EIO;
    }
}

static uint32_t cache_control(const char *p, uint32_t ttl)
{
    while (*p && ttl) {
        p += strspn(p, ", \t");
        size_t n = strcspn(p, "=, \t");
        if ((n == 8 && (!strncasecmp(p, "no-cache", n) || !strncasecmp(p, "no-store", n))) ||
            (n == 7 && !strncasecmp(p, "private", n)))
            return 0;
        bool limit = n == 7 && !strncasecmp(p, "max-age", n);
        p += n;
        p += strspn(p, " \t");
        if (*p == '=') {
            p++;
            p += strspn(p, " \t");
            bool quoted = *p == '"';
            if (quoted)
                p++;
            if (limit) {
                if (*p < '0' || *p > '9')
                    return 0;
                char *end;
                unsigned long max = strtoul(p, &end, 10);
                if (max < ttl)
                    ttl = max;
                p = end;
            } else if (quoted) {
                while (*p && *p != '"') {
                    if (*p == '\\' && p[1])
                        p++;
                    p++;
                }
            } else
                p += strcspn(p, ", \t");
            if (quoted && *p++ != '"')
                return 0;
            p += strspn(p, " \t");
        } else if (limit)
            return 0;
        if (*p && *p != ',')
            return 0;
    }
    return ttl;
}

static uint32_t freshness(CURL *easy, long code)
{
    uint32_t ttl = code == 200 ? 36 * 3600 : 120;
    struct curl_header *header;
    for (size_t i = 0; ttl && curl_easy_header(easy, "Cache-Control", i, CURLH_HEADER, -1, &header) == CURLHE_OK; i++)
        ttl = cache_control(header->value, ttl);
    if (curl_easy_header(easy, "Age", 0, CURLH_HEADER, -1, &header) == CURLHE_OK) {
        unsigned long age = strtoul(header->value, NULL, 10);
        ttl = age >= ttl ? 0 : ttl - age;
    }
    return ttl;
}

int guix_http_poll(int client)
{
    if (!multi)
        return -EINVAL;
    struct curl_waitfd peer = { .fd = client, .events = CURL_WAIT_POLLIN };
    int count = 0;
    if (curl_multi_poll(multi, &peer, 1, pending ? 0 : 100, &count) != CURLM_OK)
        return -EIO;
    if (peer.revents)
        return -ECONNRESET;
    pending = false;
    if (curl_multi_perform(multi, &count) != CURLM_OK)
        return -EIO;
    CURLMsg *msg;
    while ((msg = curl_multi_info_read(multi, &count))) {
        if (msg->msg != CURLMSG_DONE)
            continue;
        struct request *r = NULL;
        if (curl_easy_getinfo(msg->easy_handle, CURLINFO_PRIVATE, &r) || !r)
            return -EIO;
        curl_easy_getinfo(r->easy, CURLINFO_RESPONSE_CODE, &r->code);
        if (!r->stage && (r->code == 200 || r->code == 404 || r->code == 410))
            r->ttl = freshness(r->easy, r->code);
        if (!r->state)
            r->state = outcome(msg->data.result, r->code);
        curl_multi_remove_handle(multi, r->easy);
        curl_easy_cleanup(r->easy);
        r->easy = NULL;
    }
    return 0;
}

int guix_http_status(unsigned id, uint64_t *received, int *status, uint32_t *ttl)
{
    struct request *r = lookup(id);
    if (!r)
        return -EINVAL;
    *received = r->received;
    *status = (int)r->code;
    *ttl = r->ttl;
    return r->state;
}

int guix_http_read(unsigned id, char *buf, size_t size)
{
    struct request *r = lookup(id);
    if (!r || !size || size > INT_MAX)
        return -EINVAL;
    r->reading = true;
    if (r->state < 0)
        return r->state;
    if (r->fd >= 0 && r->consumed < r->received) {
        ssize_t n;
        do {
            n = pread(r->fd, buf, size, (off_t)r->consumed);
        } while (n < 0 && errno == EINTR);
        if (n <= 0)
            return n ? -errno : -EIO;
        r->consumed += n;
        if (r->consumed == r->received) {
            close(r->fd);
            r->fd = -1;
        }
        return (int)n;
    }
    if (r->paused && !r->used) {
        r->paused = false;
        pending = true;
        if (!r->easy || curl_easy_pause(r->easy, CURLPAUSE_CONT))
            return -EIO;
    }
    size_t n = r->used - r->head;
    if (!n)
        return r->state ? 0 : -EAGAIN;
    if (n > size)
        n = size;
    memcpy(buf, r->data + r->head, n);
    r->head += n;
    r->consumed += n;
    if (r->head == r->used)
        r->head = r->used = 0;
    return (int)n;
}
