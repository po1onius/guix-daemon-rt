#include "posix.h"
#include <sqlite3.h>

#define STMT_COUNT 128
static _Thread_local sqlite3 *database;
static _Thread_local sqlite3_stmt *statements[STMT_COUNT];

int guix_sql_open(const char *path, size_t n, int flags)
{
    char file[PATH_MAX];
    if (database || !as_string(file, sizeof(file), path, n))
        return SQLITE_CANTOPEN;
    return sqlite3_open_v2(file, &database, flags, NULL);
}

void guix_sql_close(void)
{
    for (unsigned i = 0; i < STMT_COUNT; i++) {
        sqlite3_finalize(statements[i]);
        statements[i] = NULL;
    }
    sqlite3_close(database);
    database = NULL;
}

size_t guix_sql_error(char *out, size_t n)
{
    const char *msg = database ? sqlite3_errmsg(database) : "unable to open database";
    size_t len = strlen(msg);
    if (len > n)
        len = n;
    memcpy(out, msg, len);
    return len;
}

int guix_sql_exec(const char *sql, size_t n)
{
    if (!database || n > INT_MAX || memchr(sql, 0, n))
        return SQLITE_MISUSE;
    char *statement = strndup(sql, n);
    if (!statement)
        return SQLITE_NOMEM;
    int rc = sqlite3_exec(database, statement, NULL, NULL, NULL);
    free(statement);
    return rc;
}

int guix_sql_prepare(unsigned id, const char *sql, size_t n)
{
    if (id >= STMT_COUNT || !database || n > INT_MAX || statements[id])
        return SQLITE_MISUSE;
    return sqlite3_prepare_v2(database, sql, n, &statements[id], NULL);
}

void guix_sql_reset(unsigned id)
{
    if (id < STMT_COUNT && statements[id]) {
        sqlite3_reset(statements[id]);
        sqlite3_clear_bindings(statements[id]);
    }
}

int guix_sql_bind(unsigned id, int index, const char *text, size_t n)
{
    if (id >= STMT_COUNT || !statements[id] || n > INT_MAX)
        return SQLITE_MISUSE;
    return sqlite3_bind_text(statements[id], index, n ? text : "", n, SQLITE_TRANSIENT);
}

int guix_sql_step(unsigned id)
{
    return id < STMT_COUNT && statements[id] ? sqlite3_step(statements[id]) : SQLITE_MISUSE;
}

int guix_sql_column(unsigned id, int column, char *out, size_t n)
{
    if (id >= STMT_COUNT || !statements[id] || column < 0 || column >= sqlite3_data_count(statements[id]))
        return -1;
    const unsigned char *value = sqlite3_column_text(statements[id], column);
    int size = sqlite3_column_bytes(statements[id], column);
    if (size > 0 && (size_t)size <= n) {
        if (!value)
            return -1;
        memcpy(out, value, size);
    }
    return size;
}
