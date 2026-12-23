#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "posix.h"
#include <gcrypt.h>
#include <sys/stat.h>

static bool token(gcry_sexp_t expression, int index, const char *name)
{
    size_t size = 0;
    const char *data = expression ? gcry_sexp_nth_data(expression, index, &size) : NULL;
    return data && size == strlen(name) && !memcmp(data, name, size);
}

static bool form(gcry_sexp_t expression, const char *name, int length)
{
    return token(expression, 0, name) && gcry_sexp_length(expression) == length;
}

static bool same(gcry_sexp_t a, gcry_sexp_t b)
{
    if (!a || !b)
        return false;
    size_t n = gcry_sexp_sprint(a, GCRYSEXP_FMT_CANON, NULL, 0);
    if (!n || gcry_sexp_sprint(b, GCRYSEXP_FMT_CANON, NULL, 0) != n)
        return false;
    unsigned char *x = malloc(n), *y = malloc(n);
    size_t first = x ? gcry_sexp_sprint(a, GCRYSEXP_FMT_CANON, x, n) : 0;
    size_t second = y ? gcry_sexp_sprint(b, GCRYSEXP_FMT_CANON, y, n) : 0;
    bool equal = first && first == second && !memcmp(x, y, first);
    free(x);
    free(y);
    return equal;
}

static int render(gcry_sexp_t expression, char *bytes, size_t capacity)
{
    size_t n = gcry_sexp_sprint(expression, GCRYSEXP_FMT_ADVANCED, bytes, capacity);
    return n && n <= capacity && n <= INT_MAX ? (int)n : -E2BIG;
}

static int signed_data(gcry_sexp_t key, const unsigned char *digest, size_t n, gcry_sexp_t *data)
{
    if (n != 32 || !form(key, "public-key", 2))
        return -EINVAL;
    gcry_sexp_t algorithm = gcry_sexp_nth(key, 1);
    const char *flags = NULL;
    if (token(algorithm, 0, "rsa"))
        flags = "pkcs1";
    else if (token(algorithm, 0, "ecc") || token(algorithm, 0, "dsa"))
        flags = "rfc6979";
    gcry_sexp_release(algorithm);
    if (!flags)
        return -ENOTSUP;
    return gcry_sexp_build(data, NULL, "(data (flags %s) (hash sha256 %b))",
                           flags, (int)n, digest) ? -EINVAL : 0;
}

static int private_key(int fd, gcry_sexp_t *key)
{
    struct stat st;
    if (fstat(fd, &st))
        return -errno;
    if (!S_ISREG(st.st_mode) || (st.st_mode & 077))
        return -EACCES;
    if (st.st_size < 1 || st.st_size > 1048576)
        return -EINVAL;
    size_t n = st.st_size;
    char *buf = gcry_malloc_secure(n);
    if (!buf)
        return -ENOMEM;
    int result = 0;
    size_t used = 0;
    while (used < n) {
        ssize_t got = read(fd, buf + used, n - used);
        if (got < 0 && errno == EINTR)
            continue;
        if (got <= 0) {
            result = got < 0 ? -errno : -EIO;
            break;
        }
        used += got;
    }
    if (!result && (gcry_sexp_new(key, buf, n, 1) || !form(*key, "private-key", 2)))
        result = -EINVAL;
    explicit_bzero(buf, n);
    gcry_free(buf);
    return result;
}

int guix_initial_acl(const char *pub, size_t len, char *bytes, size_t capacity)
{
    gcry_sexp_t key = NULL, acl = NULL;
    int rc = -EINVAL;
    if (len && !gcry_sexp_new(&key, pub, len, 1) && form(key, "public-key", 2) &&
        !gcry_sexp_build(&acl, NULL, "(acl (entry %S (tag (guix import))))", key))
        rc = render(acl, bytes, capacity);
    gcry_sexp_release(acl);
    gcry_sexp_release(key);
    return rc;
}

int guix_sign(int fd, const char *pub, size_t len, const unsigned char *digest, size_t n,
              char *bytes, size_t capacity)
{
    gcry_sexp_t key = NULL, secret = NULL, data = NULL, sig = NULL, signature = NULL;
    int rc = -EINVAL;
    if (!len || gcry_sexp_new(&key, pub, len, 1))
        goto done;
    rc = signed_data(key, digest, n, &data);
    if (rc)
        goto done;
    rc = private_key(fd, &secret);
    if (rc)
        goto done;
    if (gcry_pk_sign(&sig, data, secret) || gcry_pk_verify(sig, data, key) ||
        gcry_sexp_build(&signature, NULL, "(signature %S %S %S)", data, sig, key))
        rc = -EKEYREJECTED;
    else
        rc = render(signature, bytes, capacity);
done:
    gcry_sexp_release(signature);
    gcry_sexp_release(sig);
    gcry_sexp_release(secret);
    gcry_sexp_release(data);
    gcry_sexp_release(key);
    return rc;
}

static int authorize(gcry_sexp_t acl, gcry_sexp_t key)
{
    if (!token(acl, 0, "acl"))
        return -EINVAL;
    bool found = false;
    int entries = gcry_sexp_length(acl);
    for (int i = 1; i < entries; ++i) {
        gcry_sexp_t entry = gcry_sexp_nth(acl, i);
        if (!form(entry, "entry", 3)) {
            gcry_sexp_release(entry);
            return -EINVAL;
        }
        gcry_sexp_t subject = gcry_sexp_nth(entry, 1);
        gcry_sexp_t tag = gcry_sexp_nth(entry, 2);
        gcry_sexp_t action = tag ? gcry_sexp_nth(tag, 1) : NULL;
        bool valid = form(subject, "public-key", 2) && form(tag, "tag", 2) &&
                     form(action, "guix", 2) && token(action, 1, "import");
        found = found || (valid && same(subject, key));
        gcry_sexp_release(action);
        gcry_sexp_release(tag);
        gcry_sexp_release(subject);
        gcry_sexp_release(entry);
        if (!valid)
            return -EINVAL;
    }
    return found ? 0 : -EACCES;
}

int guix_verify(const char *access, size_t len, const char *bytes, size_t size,
                const unsigned char *digest, size_t n)
{
    gcry_sexp_t acl = NULL, signature = NULL, data = NULL, sig = NULL, key = NULL, expected = NULL;
    int rc = -EBADMSG;
    if (!size || gcry_sexp_new(&signature, bytes, size, 1) || !form(signature, "signature", 4))
        goto done;
    data = gcry_sexp_nth(signature, 1);
    sig = gcry_sexp_nth(signature, 2);
    key = gcry_sexp_nth(signature, 3);
    if (!data || !form(sig, "sig-val", 2) || !form(key, "public-key", 2))
        goto done;
    rc = -EINVAL;
    if (!len || gcry_sexp_new(&acl, access, len, 1))
        goto done;
    rc = authorize(acl, key);
    if (rc)
        goto done;
    rc = signed_data(key, digest, n, &expected);
    if (rc)
        goto done;
    if (!same(data, expected))
        rc = -EILSEQ;
    else if (gcry_pk_verify(sig, expected, key))
        rc = -EKEYREJECTED;
done:
    gcry_sexp_release(expected);
    gcry_sexp_release(key);
    gcry_sexp_release(sig);
    gcry_sexp_release(data);
    gcry_sexp_release(signature);
    gcry_sexp_release(acl);
    return rc;
}
