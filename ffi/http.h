#ifndef GUIX_RATTLE_HTTP_H
#define GUIX_RATTLE_HTTP_H
#include "posix.h"
#include <curl/curl.h>

int guix_curl_setup(CURL *easy, const char *url, const char *protocols);
#endif
