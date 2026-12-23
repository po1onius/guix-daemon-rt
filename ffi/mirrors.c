#include "posix.h"
#include <libguile.h>
#include <pthread.h>
#include <stdio.h>

struct mirror_args {
    const char *script;
    const char *fields;
    size_t size;
    int result;
};

static SCM run_mirrors(void *data)
{
    struct mirror_args *args = data;
    SCM utf8 = scm_from_utf8_string("UTF-8");
    scm_set_port_encoding_x(scm_current_output_port(), utf8);
    scm_set_port_encoding_x(scm_current_error_port(), utf8);
    SCM fields = SCM_EOL;
    size_t pos = 0;
    while (pos < args->size) {
        const char *s = args->fields + pos;
        size_t n = strnlen(s, args->size - pos);
        if (n == args->size - pos)
            return SCM_BOOL_F;
        fields = scm_cons(scm_from_utf8_stringn(s, n), fields);
        pos += n + 1;
    }
    SCM proc = scm_c_eval_string(args->script);
    SCM result = scm_call_1(proc, scm_reverse(fields));
    scm_force_output(scm_current_output_port());
    scm_force_output(scm_current_error_port());
    return result;
}

static SCM report(void *data, SCM key, SCM args)
{
    (void)data;
    dprintf(2, "镜像下载规则执行失败\n");
    scm_print_exception(scm_current_error_port(), SCM_BOOL_F, key, args);
    scm_force_output(scm_current_error_port());
    return SCM_BOOL_F;
}

static void *dispatch(void *data)
{
    struct mirror_args *args = data;
    SCM result = scm_c_catch(SCM_BOOL_T, run_mirrors, args, report, NULL, NULL, NULL);
    args->result = scm_is_true(result) ? 0 : -EIO;
    return NULL;
}

static void *runtime(void *data)
{
    return scm_with_guile(dispatch, data);
}

int guix_mirrors(const char *script, size_t n, const char *fields, size_t size,
                 const char *source, size_t source_size, const char *compiled, size_t compiled_size)
{
    if (memchr(script, 0, n) || memchr(source, 0, source_size) || memchr(compiled, 0, compiled_size))
        return -EINVAL;
    char *code = strndup(script, n);
    char *paths = strndup(source, source_size);
    char *objects = strndup(compiled, compiled_size);
    int rc = -ENOMEM;
    if (!code || !paths || !objects)
        goto done;
    if (setenv("GUILE_AUTO_COMPILE", "0", 1) || setenv("GUILE_LOAD_PATH", paths, 1) ||
        setenv("GUILE_LOAD_COMPILED_PATH", objects, 1) || unsetenv("GUILE_EXTENSIONS_PATH") ||
        unsetenv("GUILE_LOAD_COMPILED_PATH_FALLBACK"))
        goto done;
#ifdef GUIX_CA_DIRECTORY
    if (setenv("SSL_CERT_DIR", GUIX_CA_DIRECTORY, 0))
        goto done;
#endif
    struct mirror_args args = { code, fields, size, -EIO };
    pthread_t thread;
    rc = pthread_create(&thread, NULL, runtime, &args);
    if (rc) {
        rc = -rc;
        goto done;
    }
    if (pthread_join(thread, NULL))
        _exit(126);
    rc = args.result;
done:
    free(objects);
    free(paths);
    free(code);
    return rc;
}
