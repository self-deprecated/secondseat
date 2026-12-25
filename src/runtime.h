// The VM intentionally shares its socket directory with its operator.
// Desktop builds stay within the caller's own runtime directory.
#pragma once
#include <sys/un.h>
#ifdef USER_RUNTIME
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

static int broker_address(struct sockaddr_un *addr, int priority) {
    char standard[64];
    const char *dir = getenv("XDG_RUNTIME_DIR");
    if (!dir || !*dir) {
        snprintf(standard, sizeof standard, "/run/user/%lu", (unsigned long)getuid());
        dir = standard;
    }
    struct stat st;
    if (*dir != '/' || lstat(dir, &st) || !S_ISDIR(st.st_mode) || st.st_uid != getuid() ||
        (st.st_mode & 0022)) return 0;
    // Keep using the separate control pool for health and revocation.
    // Older installations only expose secondseat.sock for data.
    const char *names[] = {"control.sock", "broker.sock", "secondseat.sock"};
    for (int i = priority ? 0 : 1; i < 3; i++) {
        int n = snprintf(addr->sun_path, sizeof addr->sun_path, "%s/secondseat/%s", dir, names[i]);
        if (n <= 0 || (size_t)n >= sizeof addr->sun_path) return 0;
        if (!stat(addr->sun_path, &st) && S_ISSOCK(st.st_mode) && st.st_uid == getuid()) return 1;
    }
    return -1;  // Valid runtime directory, no broker.
}
#endif
#ifndef PREFIX
#define PREFIX "/opt/secondseat"
#endif
