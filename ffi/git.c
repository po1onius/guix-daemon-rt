#include "posix.h"
#include <git2.h>
#include <stdio.h>
#include <time.h>

static bool supported(const char *url)
{
    return url && (!strncmp(url, "https://", 8) || !strncmp(url, "http://", 7) ||
                   !strncmp(url, "git://", 6)) && !strpbrk(url, "\r\n");
}

static int ready(git_remote *remote, int direction, void *payload)
{
    (void)direction;
    (void)payload;
    return supported(git_remote_url(remote)) ? 0 : -1;
}

static int progress(const git_indexer_progress *stats, void *payload)
{
    time_t *last = payload;
    time_t now = time(NULL);
    if (now != *last) {
        dprintf(1, "Git 已接收 %u/%u 个对象，%zu 字节\n",
                stats->received_objects, stats->total_objects, stats->received_bytes);
        *last = now;
    }
    return 0;
}

static void configure(git_fetch_options *options, time_t *last)
{
    options->callbacks.remote_ready = ready;
    options->callbacks.transfer_progress = progress;
    options->callbacks.payload = last;
    options->proxy_opts.type = GIT_PROXY_AUTO;
}

static int submodule(git_submodule *module, const char *name, void *data)
{
    unsigned depth = *(unsigned *)data;
    if (depth >= 64 || !git_submodule_url(module))
        return -1;
    git_buf url = GIT_BUF_INIT;
    int rc = git_submodule_resolve_url(&url, git_submodule_owner(module), git_submodule_url(module));
    if (!rc && !supported(url.ptr))
        rc = -1;
    git_buf_dispose(&url);
    if (rc)
        return rc;
    git_submodule_update_options options;
    if (git_submodule_update_options_init(&options, GIT_SUBMODULE_UPDATE_OPTIONS_VERSION))
        return -1;
    time_t last = 0;
    configure(&options.fetch_opts, &last);
    dprintf(1, "正在获取第 %u 层 Git 子模块\n", depth + 1);
    (void)name;
    rc = git_submodule_update(module, 1, &options);
    git_repository *child = NULL;
    if (!rc)
        rc = git_submodule_open(&child, module);
    if (!rc) {
        depth++;
        rc = git_submodule_foreach(child, submodule, &depth);
    }
    git_repository_free(child);
    return rc;
}

static int checkout(git_repository *repo, git_remote *remote, const char *revision, bool recursive)
{
    git_fetch_options fetch;
    git_checkout_options options;
    if (git_fetch_options_init(&fetch, GIT_FETCH_OPTIONS_VERSION) ||
        git_checkout_options_init(&options, GIT_CHECKOUT_OPTIONS_VERSION))
        return -EIO;
    time_t last = 0;
    configure(&fetch, &last);
    char spec[PATH_MAX + 64];
    snprintf(spec, sizeof(spec), "+%s:refs/guix/download", revision);
    char *specs[] = {spec};
    git_strarray refspecs = {specs, 1};
    fetch.depth = 1;
    git_object *object = NULL, *commit = NULL;
    int rc = git_remote_fetch(remote, &refspecs, &fetch, NULL);
    if (!rc)
        rc = git_revparse_single(&object, repo, "refs/guix/download");
    if (rc) {
        dprintf(1, "Git 浅获取未命中，重试完整获取\n");
        fetch.depth = 0;
        rc = git_remote_fetch(remote, NULL, &fetch, NULL);
        if (!rc) {
            rc = git_revparse_single(&object, repo, revision);
            if (rc) {
                snprintf(spec, sizeof(spec), "refs/remotes/origin/%s", revision);
                rc = git_revparse_single(&object, repo, spec);
            }
        }
    }
    if (!rc)
        rc = git_object_peel(&commit, object, GIT_OBJECT_COMMIT);
    if (!rc)
        rc = git_repository_set_head_detached(repo, git_object_id(commit));
    options.checkout_strategy = GIT_CHECKOUT_FORCE;
    if (!rc)
        rc = git_checkout_tree(repo, commit, &options);
    if (!rc && recursive) {
        unsigned depth = 0;
        rc = git_submodule_foreach(repo, submodule, &depth);
    }
    git_object_free(commit);
    git_object_free(object);
    return rc;
}

int guix_git_download(const char *url, size_t len, const char *commit, size_t n,
                      const char *output, size_t size, bool recursive)
{
    char path[PATH_MAX], revision[PATH_MAX];
    if (!len || len > 65536 || memchr(url, 0, len) || !n ||
        !as_string(path, sizeof(path), output, size) ||
        !as_string(revision, sizeof(revision), commit, n) || revision[0] == '-' ||
        strpbrk(revision, " \r\n\t:*?[]\\"))
        return -EINVAL;
    char *text = strndup(url, len);
    if (!text)
        return -ENOMEM;
    if (!supported(text)) {
        free(text);
        return -EPROTONOSUPPORT;
    }
    git_repository *repo = NULL;
    git_remote *remote = NULL;
    if (git_libgit2_init() < 0) {
        free(text);
        return -EIO;
    }
    const char *file = getenv("SSL_CERT_FILE"), *dir = getenv("SSL_CERT_DIR");
#ifdef GUIX_CA_DIRECTORY
    if (!file && !dir)
        dir = GUIX_CA_DIRECTORY;
#endif
    git_repository_init_options options;
    int rc = git_repository_init_options_init(&options, GIT_REPOSITORY_INIT_OPTIONS_VERSION);
    options.flags = GIT_REPOSITORY_INIT_NO_REINIT | GIT_REPOSITORY_INIT_MKDIR;
    options.initial_head = "main";
    if (!rc && (file || dir))
        rc = git_libgit2_opts(GIT_OPT_SET_SSL_CERT_LOCATIONS, file, dir);
    if (!rc)
        rc = git_libgit2_opts(GIT_OPT_SET_SEARCH_PATH, GIT_CONFIG_LEVEL_GLOBAL, "");
    if (!rc)
        rc = git_libgit2_opts(GIT_OPT_SET_SEARCH_PATH, GIT_CONFIG_LEVEL_XDG, "");
    if (!rc)
        rc = git_libgit2_opts(GIT_OPT_SET_SEARCH_PATH, GIT_CONFIG_LEVEL_SYSTEM, "");
    if (!rc)
        rc = git_repository_init_ext(&repo, path, &options);
    if (!rc)
        rc = git_remote_create(&remote, repo, "origin", text);
    if (!rc)
        rc = checkout(repo, remote, revision, recursive);
    if (rc) {
        const git_error *error = git_error_last();
        dprintf(2, "Git 检出失败，错误码 %d，错误类别 %d\n", rc, error ? error->klass : 0);
    }
    git_remote_free(remote);
    git_repository_free(repo);
    git_libgit2_shutdown();
    free(text);
    return rc ? -EIO : 0;
}
