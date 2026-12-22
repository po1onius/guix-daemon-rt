#include "posix.h"
#include <gcrypt.h>

bool guix_init(void)
{
    return gcry_check_version(GCRYPT_VERSION) != NULL
        && gcry_control(GCRYCTL_INITIALIZATION_FINISHED, 0) == 0;
}

static _Thread_local gcry_md_hd_t digests[16];

int guix_md_open(int algorithm)
{
    for (unsigned i = 0; i < 16; i++)
        if (!digests[i]) {
            gcry_md_hd_t md;
            if (gcry_md_open(&md, algorithm, 0))
                return -EINVAL;
            digests[i] = md;
            return i;
        }
    return -EMFILE;
}

void guix_md_close(unsigned id)
{
    if (id < 16 && digests[id]) {
        gcry_md_close(digests[id]);
        digests[id] = NULL;
    }
}

void guix_md_write(unsigned id, const unsigned char *data, size_t n)
{
    if (id < 16 && digests[id])
        gcry_md_write(digests[id], data, n);
}

int guix_md_read(unsigned id, unsigned char *bytes, size_t n)
{
    if (id >= 16 || !digests[id])
        return -EINVAL;
    int algo = gcry_md_get_algo(digests[id]);
    unsigned size = gcry_md_get_algo_dlen(algo);
    if (size == 0 || size > n)
        return -EINVAL;
    gcry_md_hd_t copy;
    if (gcry_md_copy(&copy, digests[id]))
        return -ENOMEM;
    unsigned char *hash = gcry_md_read(copy, algo);
    int result = hash ? (int)size : -EIO;
    if (hash)
        memcpy(bytes, hash, size);
    gcry_md_close(copy);
    return result;
}
