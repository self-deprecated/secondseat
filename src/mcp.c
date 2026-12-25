// Line-delimited MCP 2024-11-05 over stdio. Every tool goes through the ordinary broker socket and
// its policy. Reconnect between requests after a restart. Never replay a submitted action.
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/time.h>
#include <unistd.h>

#include "runtime.h"
#define MAX_DEPTH 200

static int allow_grants;
static const char GRANT_CREATE[] = {
#embed "mcp_grant.json"
};
static const char TOOLS[] = {
#embed "mcp_tools.json"
};

struct buf {
    char *p;
    size_t n, cap;
};

static void add(struct buf *b, const char *s, size_t n) {
    if (n > b->cap - b->n) {
        b->cap = (b->cap + n) * 2;
        b->p = realloc(b->p, b->cap);
        if (!b->p) abort();
    }
    if (n) memcpy(b->p + b->n, s, n);
    b->n += n;
}
#define ADD(b, s) add(b, s, sizeof(s) - 1)

static void add_code_point(struct buf *b, uint32_t c) {
    char s[4];
    int n = 0;
    if (c < 0x80) s[n++] = (char)c;
    else {
        if (c < 0x800) s[n++] = (char)(0xc0 | c >> 6);
        else {
            if (c < 0x10000) s[n++] = (char)(0xe0 | c >> 12);
            else s[n++] = (char)(0xf0 | c >> 18), s[n++] = (char)(0x80 | (c >> 12 & 63));
            s[n++] = (char)(0x80 | (c >> 6 & 63));
        }
        s[n++] = (char)(0x80 | (c & 63));
    }
    add(b, s, (size_t)n);
}

// --- JSON: a validating scanner. A value is the slice of input it spans. ------------------------

struct slice {
    const char *p, *end;  // p is NULL when absent
};

static const char *space(const char *p) {
    while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') p++;
    return p;
}

static int hex4(const char *p, uint32_t *value) {
    *value = 0;
    for (int i = 0; i < 4; i++) {
        char c = p[i];
        int d = c >= '0' && c <= '9' ? c - '0' : (c | 32) >= 'a' && (c | 32) <= 'f' ? (c | 32) - 'a' + 10 : -1;
        if (d < 0) return 0;
        *value = *value << 4 | (uint32_t)d;
    }
    return 1;
}

// Returns the end of a valid UTF-8 sequence, or NULL.
static const char *utf8(const char *p) {
    const uint8_t *s = (const uint8_t *)p;
    int n = s[0] >= 0xc2 && s[0] < 0xe0 ? 1 : (s[0] & 0xf0) == 0xe0 ? 2 : s[0] >= 0xf0 && s[0] < 0xf5 ? 3 : 0;
    if (!n || (s[0] == 0xe0 && s[1] < 0xa0) || (s[0] == 0xed && s[1] > 0x9f) ||
        (s[0] == 0xf0 && s[1] < 0x90) || (s[0] == 0xf4 && s[1] > 0x8f)) return NULL;
    for (int i = 1; i <= n; i++)
        if ((s[i] & 0xc0) != 0x80) return NULL;
    return p + n + 1;
}

// Input ends in a NUL, which no rule accepts, so nothing reads past the end.
static const char *string(const char *p, struct buf *out) {
    if (*p++ != '"') return NULL;
    while (*p != '"') {
        const char *next = p + 1;
        if ((uint8_t)*p < 0x20) return NULL;
        if (*p == '\\') {
            static const char names[] = "\"\\/bfnrt", values[] = "\"\\/\b\f\n\r\t";
            const char *k = p[1] ? strchr(names, p[1]) : NULL;
            uint32_t c, low;
            if (k) {
                if (out) add(out, values + (k - names), 1);
                next = p + 2;
            } else {
                if (p[1] != 'u' || !hex4(p + 2, &c)) return NULL;
                next = p + 6;
                if (c >= 0xd800 && c < 0xdc00 && next[0] == '\\' && next[1] == 'u' && hex4(next + 2, &low) &&
                    low >= 0xdc00 && low < 0xe000) {
                    c = 0x10000 + ((c - 0xd800) << 10) + (low - 0xdc00);
                    next += 6;
                }
                if (c >= 0xd800 && c < 0xe000) c = 0xfffd;  // an unpaired surrogate has no UTF-8 form
                if (out) add_code_point(out, c);
            }
        } else {
            if ((uint8_t)*p >= 0x80 && !(next = utf8(p))) return NULL;
            if (out) add(out, p, (size_t)(next - p));
        }
        p = next;
    }
    return p + 1;
}

static const char *digits(const char *p) {
    if (*p < '0' || *p > '9') return NULL;
    while (*p >= '0' && *p <= '9') p++;
    return p;
}

static const char *value(const char *p, int depth) {
    static const char *const words[] = {"true", "false", "null"};
    if (*p == '"') return string(p, NULL);
    if (*p == '{' || *p == '[') {
        char close = *p == '{' ? '}' : ']';
        if (depth == MAX_DEPTH) return NULL;
        p = space(p + 1);
        if (*p == close) return p + 1;
        for (;;) {
            if (close == '}') {
                if (!(p = string(p, NULL)) || *(p = space(p)) != ':') return NULL;
                p = space(p + 1);
            }
            if (!(p = value(p, depth + 1))) return NULL;
            p = space(p);
            if (*p == close) return p + 1;
            if (*p != ',') return NULL;
            p = space(p + 1);
        }
    }
    for (int i = 0; i < 3; i++)
        if (!strncmp(p, words[i], strlen(words[i]))) return p + strlen(words[i]);
    if (*p == '-') p++;
    if (*p == '0') p++;
    else if (!(p = digits(p))) return NULL;
    if (*p == '.' && !(p = digits(p + 1))) return NULL;
    if (*p == 'e' || *p == 'E') {
        p++;
        if (*p == '+' || *p == '-') p++;
        p = digits(p);
    }
    return p;
}

// Steps through the members of a valid object. Start with *at at its '{'.
static int member(const char **at, struct buf *key, struct slice *v) {
    const char *p = space(*at + 1);  // past '{' or ','
    if (*p == '}') return 0;
    key->n = 0;
    p = space(string(p, key));
    add(key, "", 1);
    v->p = space(p + 1);
    v->end = value(v->p, 0);
    *at = space(v->end);
    return 1;
}

// The last member with that name, as in most parsers.
static struct slice get(struct slice object, const char *name) {
    static struct buf key;
    struct slice v, found = {0};
    const char *at = object.p;
    if (!at || *at != '{') return found;
    while (member(&at, &key, &v)) {
        if (key.n == strlen(name) + 1 && !memcmp(key.p, name, key.n)) found = v;
        if (*at == '}') break;
    }
    return found;
}

static int is_integer(struct slice v) {
    const char *p = v.p + (*v.p == '-');
    return digits(p) == v.end;
}

// --- tools ---------------------------------------------------------------------------------------

enum kind { STRING = 1, WINDOW, MILLIS, MODE, ACTION, FLAG, NUMBER, BOUNDS, ANIMATION, TARGETS, ARGV, SCOPE, TTL };

struct argument {
    const char *name, *flag;
    enum kind kind;
    int required;
};

static const struct tool {
    const char *name, *command;
    struct argument args[10];
} tools[] = {
    {"session_start", "live-start", {{"goal", "--goal", STRING, 1}, {"apps", "--apps", TARGETS, 1},
                                     {"use_open_windows", "--open-windows", FLAG, 0}}},
    {"session_do", "live-do", {{"session", "--session", STRING, 1}, {"steps", "--steps", TARGETS, 1}}},
    {"session_end", "live-end", {{"session", "--session", STRING, 1}, {"summary", "--summary", STRING, 0}}},
    {"windows", "windows", {{0}}},
    {"status", "status", {{0}}},
    {"grant_create", "grant", {{"ttl", "--ttl", TTL, 1}, {"scope", "--scope", SCOPE, 1}}},
    {"grant_revoke", "grant", {{"grant_id", "--id", STRING, 1}}},
    {"spawn", "spawn", {{"grant_id", "--grant", STRING, 1}, {"workspace", "--workspace", STRING, 0},
                        {"foreground", "--foreground", FLAG, 0}, {"wait_window_ms", "--wait-window-ms", MILLIS, 0},
                        {"argv", "--", ARGV, 1}}},
    {"doctor", "doctor", {{0}}},
    {"record", "record", {{"out", "--out", STRING, 1}, {"window_id", "--window-id", WINDOW, 0},
                          {"output", "--output", STRING, 0}, {"grant_id", "--grant", STRING, 0},
                          {"seconds", "--seconds", NUMBER, 0}, {"frames", "--frames", MILLIS, 0},
                          {"include_overlay", "--include-overlay", FLAG, 0},
                          {"stop_on_takeover", "--stop-on-takeover", FLAG, 0}}},
    {"screenshot", "capture", {{"out", "--out", STRING, 1}, {"window_id", "--window-id", WINDOW, 0},
                               {"grant_id", "--grant", STRING, 0}, {"output", "--output", STRING, 0},
                               {"include_overlay", "--include-overlay", FLAG, 0}, {"frame_hash", "--frame-hash", FLAG, 0},
                               {"since_hash", "--since-hash", STRING, 0}, {"include_image", "--include-image", FLAG, 0},
                               {"max_width", "--max-width", MILLIS, 0}}},
    {"som", "som", {{"window_id", "--window-id", WINDOW, 1}, {"out", "--out", STRING, 1},
                    {"max_width", "--max-width", MILLIS, 0}, {"include_image", "--include-image", FLAG, 0},
                    {"max_marks", "--max-marks", MILLIS, 0}, {"ttl_ms", "--ttl-ms", MILLIS, 0},
                    {"grant_id", "--grant", STRING, 0}}},
    {"confirm", "confirm", {{"window_id", "--window-id", WINDOW, 1}, {"target", "--target", STRING, 1},
                            {"prompt", "--prompt", STRING, 1}, {"timeout_s", "--timeout-s", NUMBER, 0},
                            {"color", "--color", STRING, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"a11y", "a11y", {{"window_id", "--window-id", WINDOW, 1}, {"grant_id", "--grant", STRING, 0},
                       {"fresh", "--fresh", FLAG, 0}}},
    {"act", "act", {{"grant_id", "--grant", STRING, 1}, {"action", "--json", ACTION, 1}}},
    {"wait", "wait", {{"window_id", "--window-id", WINDOW, 1}, {"mode", "--mode", MODE, 1},
                      {"timeout_ms", "--timeout-ms", MILLIS, 0}, {"stable_ms", "--stable-ms", MILLIS, 0},
                      {"grant_id", "--grant", STRING, 0}}},
    {"find_text", "find-text", {{"window_id", "--window-id", WINDOW, 1}, {"text", "--text", STRING, 1},
                                {"grant_id", "--grant", STRING, 0}}},
    {"ocr", "ocr", {{"window_id", "--window-id", WINDOW, 1}, {"grant_id", "--grant", STRING, 0}}},
    {"audit", "audit", {{"grant_id", "--grant", STRING, 1}}},
    {"overlay_spotlight", "overlay", {{"window_id", "--window-id", WINDOW, 1}, {"bounds", "--bounds", BOUNDS, 1},
                                     {"note", "--note", STRING, 0}, {"color", "--color", STRING, 0},
                                     {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"overlay_highlight", "overlay", {{"window_id", "--window-id", WINDOW, 1}, {"bounds", "--bounds", BOUNDS, 1},
                                     {"label", "--label", STRING, 0}, {"color", "--color", STRING, 0},
                                     {"id", "--id", STRING, 0}, {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"overlay_callout", "overlay", {{"window_id", "--window-id", WINDOW, 1}, {"x", "--x", NUMBER, 1},
                                   {"y", "--y", NUMBER, 1}, {"text", "--text", STRING, 1},
                                   {"id", "--id", STRING, 0}, {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"overlay_status", "overlay", {{"window_id", "--window-id", WINDOW, 1}, {"text", "--text", STRING, 1},
                                  {"state", "--state", STRING, 0}, {"color", "--color", STRING, 0},
                                  {"pause_on_takeover", "--pause-on-takeover", FLAG, 0},
                                  {"resume", "--resume", FLAG, 0},
                                  {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"overlay_cursor", "overlay", {{"window_id", "--window-id", WINDOW, 1}, {"x", "--x", NUMBER, 1},
                                  {"y", "--y", NUMBER, 1}, {"label", "--label", STRING, 0},
                                  {"animate_ms", "--animate-ms", ANIMATION, 0}, {"ripple", "--ripple", FLAG, 0},
                                  {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"overlay_clear", "overlay", {{"window_id", "--window-id", WINDOW, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"explain", "explain", {{"window_id", "--window-id", WINDOW, 1}, {"targets", "--targets", TARGETS, 1},
                             {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
    {"point_out", "point-out", {{"window_id", "--window-id", WINDOW, 1}, {"target", "--target", STRING, 1},
                               {"note", "--note", STRING, 0}, {"spotlight", "--spotlight", FLAG, 0}, {"animate_ms", "--animate-ms", ANIMATION, 0},
                               {"ttl_ms", "--ttl-ms", MILLIS, 0}, {"grant_id", "--grant", STRING, 0}}},
};

// Appends one checked argument to the NUL-separated command line.
static int append(struct buf *out, enum kind kind, struct slice v) {
    size_t start = out->n;
    if (kind == ARGV) {
        if (*v.p != '[') return 0;
        const char *p = space(v.p + 1);
        for (;;) {
            if (*p != '"') return 0;
            size_t offset = out->n;
            p = space(string(p, out));
            if (memchr(out->p + offset, 0, out->n - offset)) return 0;
            add(out, "", 1);
            if (*p == ']') return 1;
            if (*p != ',') return 0;
            p = space(p + 1);
        }
    }
    if (kind == SCOPE) {
        struct slice apps = get(v, "app_ids"), allow = get(v, "allow");
        if (!apps.p || *apps.p != '[' || *space(apps.p + 1) == ']' ||
            !allow.p || *allow.p != '[' || *space(allow.p + 1) == ']') return 0;
        static struct buf key;
        struct slice field;
        const char *at = v.p;
        while (member(&at, &key, &field)) {
            if (key.n != strlen(key.p) + 1 || (strcmp(key.p, "app_ids") &&
                strcmp(key.p, "allow") && strcmp(key.p, "paths"))) return 0;
            if (*field.p != '[') return 0;
            const char *item = space(field.p + 1);
            while (*item != ']') {
                if (*item != '"') return 0;
                static struct buf entry;
                entry.n = 0;
                item = space(string(item, &entry));
                add(&entry, "", 1);
                if (entry.n != strlen(entry.p) + 1 ||
                    (!strcmp(key.p, "app_ids") && !*entry.p) ||
                    (!strcmp(key.p, "allow") && strcmp(entry.p, "act") && strcmp(entry.p, "observe"))) return 0;
                if (*item == ',') item = space(item + 1);
            }
            if (*at == '}') break;
        }
        add(out, v.p, (size_t)(v.end - v.p));
    } else if (kind == TARGETS) {
        if (*v.p != '[') return 0;
        add(out, v.p, (size_t)(v.end - v.p));
    } else if (kind == ACTION) {
        if (*v.p != '{' || !get(v, "window_id").p || !get(v, "type").p) return 0;
        add(out, v.p, (size_t)(v.end - v.p));  // valid JSON as it stands
    } else if (kind == NUMBER || kind == BOUNDS) {
        if (kind == NUMBER && !strchr("-0123456789", *v.p)) return 0;
        if (kind == BOUNDS) {
            if (*v.p != '[') return 0;
            const char *p = v.p;
            for (int i = 0; i < 4; i++) {
                p = space(p + 1);
                if (!strchr("-0123456789", *p)) return 0;
                p = space(value(p, 0));
                if (*p != (i == 3 ? ']' : ',')) return 0;
            }
        }
        add(out, v.p, (size_t)(v.end - v.p));
    } else if (kind == WINDOW || kind == MILLIS || kind == TTL || kind == ANIMATION) {
        if (!is_integer(v)) return 0;
        errno = 0;
        unsigned long long n = strtoull(v.p, NULL, 10);
        if (*v.p == '-' || errno || (kind != ANIMATION && !n) ||
            (kind == TTL && n > 600) || (kind == MILLIS && n > 600000) || (kind == ANIMATION && n > 10000)) return 0;
        add(out, v.p, (size_t)(v.end - v.p));
    } else {
        if (*v.p != '"') return 0;
        string(v.p, out);
        if (out->n == start || memchr(out->p + start, 0, out->n - start)) return 0;
    }
    add(out, "", 1);
    return kind != MODE || !strcmp(out->p + start, "stable") || !strcmp(out->p + start, "change");
}

static int build_request(struct buf *out, struct slice params, int *image) {
    static struct buf text;
    struct slice name = get(params, "name"), args = get(params, "arguments"), v;
    if (!name.p || *name.p != '"') return 0;
    text.n = 0;
    string(name.p, &text);
    add(&text, "", 1);
    const struct tool *tool = NULL;
    for (size_t i = 0; i < sizeof tools / sizeof *tools; i++)
        if (text.n == strlen(tools[i].name) + 1 && !strcmp(text.p, tools[i].name)) tool = &tools[i];
    if (!tool || (args.p && *args.p != '{')) return 0;

    if (!strcmp(tool->name, "screenshot") || !strcmp(tool->name, "som")) {
        struct slice option = get(args, "include_image");
        *image = option.p && *option.p == 't';
        if (!*image && get(args, "max_width").p) return 0;
    }
    if (!strcmp(tool->name, "session_do")) *image = 1;  // only when a step asked for one, or failed
    char cwd[4096];
    if (!getcwd(cwd, sizeof cwd)) return 0;
    add(out, cwd, strlen(cwd) + 1);
    add(out, tool->command, strlen(tool->command) + 1);
    if (!allow_grants && !strcmp(tool->name, "grant_create")) return 0;
    if (!strcmp(tool->command, "overlay") || !strcmp(tool->command, "grant")) {
        const char *sub = tool->name + strlen(tool->command) + 1;
        add(out, sub, strlen(sub) + 1);
    }
    for (const struct argument *a = tool->args; a->name; a++) {
        v = get(args, a->name);
        if (!v.p) {
            if (a->required && !(*image && !strcmp(a->name, "out"))) return 0;
            continue;
        }
        if (a->kind == FLAG) {
            if (*v.p == 'f') continue;
            if (*v.p != 't') return 0;
        }
        add(out, a->flag, strlen(a->flag) + 1);
        if (a->kind != FLAG && !append(out, a->kind, v)) return 0;
    }
    const char *at = args.p;
    while (at && member(&at, &text, &v)) {
        const struct argument *a = tool->args;
        while (a->name && (text.n != strlen(a->name) + 1 || strcmp(text.p, a->name))) a++;
        if (!a->name) return 0;
        if (*at == '}') break;
    }
    return 1;
}

static int subscription = -1, unlocked = -1;

// Speculative work must not stall a session behind an unresponsive
// compositor or a saturated broker pool.
static void short_timeout(int fd) {
    struct timeval limit = {.tv_usec = 200000};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof limit);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &limit, sizeof limit);
}

static int exchange(int *connection, const struct buf *request, struct buf *reply) {
#ifdef USER_RUNTIME
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (broker_address(&addr, 0) <= 0) return 0;
#else
    static const struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_path = PREFIX "/run/broker.sock"};
#endif
    int fd = *connection;
    *connection = -1;
    struct pollfd check = {.fd = fd, .events = POLLIN};
    if (fd >= 0 && poll(&check, 1, 0) != 0) {
        close(fd);
        fd = -1;
    }
    if (fd < 0) {
        fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0) return 0;
        if (connection == &subscription) short_timeout(fd);
        if (connect(fd, (const struct sockaddr *)&addr, sizeof addr)) goto failed;
    }
    if (request->n > UINT32_MAX) goto failed;
    uint32_t len = htole32((uint32_t)request->n);
    char header[5] = {0};
    memcpy(header + 1, &len, 4);
    struct iovec vec[] = {{header, sizeof header}, {request->p, request->n}};
    struct msghdr msg = {.msg_iov = vec, .msg_iovlen = 2};
    while (msg.msg_iovlen) {
        ssize_t sent = sendmsg(fd, &msg, MSG_NOSIGNAL);
        if (sent < 0 && errno == EINTR) continue;
        if (sent <= 0) goto failed;
        while (msg.msg_iovlen && (size_t)sent >= msg.msg_iov->iov_len) {
            sent -= msg.msg_iov->iov_len;
            msg.msg_iov++;
            msg.msg_iovlen--;
        }
        if (sent) {
            msg.msg_iov->iov_base = (char *)msg.msg_iov->iov_base + sent;
            msg.msg_iov->iov_len -= (size_t)sent;
        }
    }
    const char *command = request->p + strlen(request->p) + 1;
    int monitor_client = !strcmp(command, "confirm") || !strcmp(command, "record") ||
                         !strncmp(command, "live-", 5);
    do {
        // Withdraw pending prompts and stop recordings if the caller goes
        // away. An EOF on stdin can still be a valid one-shot request.
        if (monitor_client) {
            struct pollfd fds[] = {{fd, POLLIN, 0}, {STDOUT_FILENO, 0, 0}};
            if (poll(fds, 2, -1) < 0) {
                if (errno == EINTR) continue;
                goto failed;
            }
            if (fds[1].revents) goto failed;
        }
        static char chunk[65536];
        ssize_t n = recv(fd, chunk, sizeof chunk, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) goto failed;
        add(reply, chunk, (size_t)n);
    } while (!reply->n || reply->p[reply->n - 1] != '\n');
    *connection = fd;
    return 1;
failed:
    close(fd);
    return 0;
}

// Keep one window list for this MCP session. The broker shuts down
// its subscription on every window event, and Niri independently
// invalidates the session guard synchronously on lock. A disconnect
// from either process immediately retires the snapshot.
static struct buf listing;

static int current(void) {
    struct pollfd guards[2] = {{subscription, POLLIN, 0}, {unlocked, POLLIN, 0}};
    return subscription >= 0 && unlocked >= 0 && !poll(guards, 2, 0);
}

static void forget(void) {
    if (subscription >= 0) close(subscription);
    if (unlocked >= 0) close(unlocked);
    subscription = unlocked = -1;
    if (listing.n) explicit_bzero(listing.p, listing.n);
    listing.n = 0;
}

static int subscribe(void) {
    forget();
    const char *path = getenv("NIRI_SOCKET");
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (!path || *path != '/' || strlen(path) >= sizeof addr.sun_path) return 0;
    strcpy(addr.sun_path, path);
    unlocked = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (unlocked < 0) return 0;
    short_timeout(unlocked);
    static const char ask[] = "\"AgentWatchUnlock\"\n", ok[] = "{\"Ok\":\"Handled\"}\n";
    char answer[sizeof ok - 1];
    if (connect(unlocked, (struct sockaddr *)&addr, sizeof addr) ||
        send(unlocked, ask, sizeof ask - 1, MSG_NOSIGNAL) != sizeof ask - 1) goto failed;
    struct buf request = {0};
    ADD(&request, "/\0subscribe-windows\0");
    add(&request, path, strlen(path) + 1);
    int received = exchange(&subscription, &request, &listing);
    free(request.p);
    static const char success[] = "{\"ok\": true";
    if (received && listing.n >= sizeof success && !memcmp(listing.p, success, sizeof success - 1) &&
        recv(unlocked, answer, sizeof answer, MSG_WAITALL) == sizeof answer &&
        !memcmp(answer, ok, sizeof answer) && current()) return 1;
failed:
    forget();
    return 0;
}

static int ask_broker(const struct buf *request, struct buf *reply) {
    static int fd = -1;
    const char *command = request->p + strlen(request->p) + 1;
    if (!strcmp(command, "doctor")) {
        // Independent of the broker, so diagnostics also work during an outage.
        // No arguments from the request enter this fixed command.
        FILE *doctor = popen(PREFIX "/bin/secondseat-doctor", "re");
        if (!doctor) return 0;
        char *line = NULL;
        size_t size = 0;
        ssize_t n = getline(&line, &size, doctor);
        pclose(doctor);
        if (n > 0) add(reply, line, (size_t)n);
        free(line);
        return n > 0;
    }
    if (!strcmp(command, "windows") && (current() || subscribe())) {
        add(reply, listing.p, listing.n);
        return 1;
    }
    return exchange(&fd, request, reply);
}

static void call_tool(struct buf *out, struct slice params) {
    static struct buf request, reply;
    request.n = reply.n = 0;
    int image = 0;
    if (!build_request(&request, params, &image)) {
        ADD(out, "\"error\":{\"code\":-32602,\"message\":\"Unknown tool or invalid arguments\"}");
        return;
    }
    if (!ask_broker(&request, &reply)) {
        reply.n = 0;
        ADD(&reply, "{\"ok\": false, \"error\": \"broker_unavailable\"}\n");
    }
    ADD(out, "\"result\":{\"content\":[{\"type\":\"text\",\"text\":\"");
    // The broker writes ASCII without control characters.
    const char *p = reply.p, *end = reply.p + reply.n - 1;
    struct slice png = {0};
    if (image) {
        // member() expects validated JSON and the broker normally sends
        // a newline-terminated object. Check it before extracting slices.
        reply.p[reply.n - 1] = 0;
        if (value(p, 0) != end) {
            ADD(out, "Invalid broker reply\"}],\"isError\":true}");
            return;
        }
        struct slice envelope = {p, end};
        struct slice metadata = get(envelope, "metadata");
        if (metadata.p) {
            png = get(envelope, "png");
            p = metadata.p;
            end = metadata.end;
        }
    }
    while (p < end) {
        const char *q = p;
        while (q < end && *q != '"' && *q != '\\') q++;
        add(out, p, (size_t)(q - p));
        if (q < end) ADD(out, "\\"), add(out, q++, 1);
        p = q;
    }
    static const char good[] = "{\"ok\": true";
    ADD(out, "\"}");
    if (png.p) {
        ADD(out, ",{\"type\":\"image\",\"mimeType\":\"image/png\",\"data\":");
        add(out, png.p, (size_t)(png.end - png.p));
        ADD(out, "}");
    }
    if (reply.n > sizeof good && !memcmp(reply.p, good, sizeof good - 1)) ADD(out, "],\"isError\":false}");
    else ADD(out, "],\"isError\":true}");
}

static int initialized;

static void answer(struct buf *out, const char *line, size_t length) {
    static struct buf method;
    struct slice request = {space(line), NULL}, id = {0}, version, name, params;
    request.end = value(request.p, 0);
    ADD(out, "{\"jsonrpc\":\"2.0\",\"id\":");
    if (!request.end || space(request.end) != line + length) {
        ADD(out, "null,\"error\":{\"code\":-32700,\"message\":\"Parse error\"}}\n");
        return;
    }
    id = get(request, "id");
    version = get(request, "jsonrpc");
    name = get(request, "method");
    params = get(request, "params");
    int valid = version.p && version.end - version.p == 5 && !memcmp(version.p, "\"2.0\"", 5) && name.p &&
                *name.p == '"' && (!id.p || *id.p == '"' || *id.p == 'n' || is_integer(id));
    if (!valid) {
        ADD(out, "null,\"error\":{\"code\":-32600,\"message\":\"Invalid request\"}}\n");
        return;
    }
    if (!id.p) {  // a notification, such as notifications/initialized
        out->n = 0;
        return;
    }
    add(out, id.p, (size_t)(id.end - id.p));
    ADD(out, ",");
    method.n = 0;
    string(name.p, &method);
    add(&method, "", 1);
#define IS(s) (method.n == sizeof s && !memcmp(method.p, s, sizeof s))
    if (params.p && *params.p != '{')
        ADD(out, "\"error\":{\"code\":-32602,\"message\":\"Invalid params\"}");
    else if (IS("initialize")) {
        initialized = 1;
        ADD(out, "\"result\":{\"protocolVersion\":\"2024-11-05\",\"capabilities\":{\"tools\":{}},"
                 "\"serverInfo\":{\"name\":\"secondseat\",\"version\":\"1.1\"},\"instructions\":\""
                 "Controls a real Linux desktop that a person is looking at. For any task that opens, clicks or types, "
                 "use session_start, session_do and session_end. Do not look for a grant, a CLI or SSH access. "
                 "session_start shows the person an approval card, so call it right away and wait. "
                 "Put every step you can already predict in one session_do call, across several windows. "
                 "Give each step a short say, in the first person and present tense, because the person reads it live. "
                 "session_do returns the text on screen, so a separate screenshot is rarely needed. "
                 "To teach or explain, use point steps instead of clicking. "
                 "Put an ask step before anything that sends, buys, publishes or deletes, and use hand_over for logins and passwords. "
                 "The person may use the computer at the same time, and other agents too. If a step says the person used the window, "
                 "look before you continue. "
                 "Always finish with session_end and a one-line summary. "
                 "The other tools are for inspection and for callers that already hold a grant.\"}");
    } else if (IS("ping"))
        ADD(out, "\"result\":{}");
    else if (IS("tools/list")) {
        ADD(out, "\"result\":{\"tools\":");
        if (allow_grants) {
            ADD(out, "[");
            for (size_t i = 0; i < sizeof GRANT_CREATE; i++)
                if (GRANT_CREATE[i] != '\n') add(out, GRANT_CREATE + i, 1);
            ADD(out, ",");
        }
        for (size_t i = allow_grants ? 1 : 0; i < sizeof TOOLS; i++)
            if (TOOLS[i] != '\n') add(out, TOOLS + i, 1);  // a message is a single line
        ADD(out, "}");
    } else if (IS("tools/call"))
        call_tool(out, params);
    else
        ADD(out, "\"error\":{\"code\":-32601,\"message\":\"Method not found\"}");
    ADD(out, "}\n");
}

int main(int argc, char **argv) {
    allow_grants = argc == 2 && !strcmp(argv[1], "--allow-grants");
    static struct buf out;
    char *line = NULL;
    size_t cap = 0;
    ssize_t n;
    int first = 1;
    while ((n = getline(&line, &cap, stdin)) > 0) {
        out.n = 0;
        answer(&out, line, (size_t)n);
        for (size_t sent = 0; sent < out.n;) {
            ssize_t k = write(STDOUT_FILENO, out.p + sent, out.n - sent);
            if (k < 0 && errno == EINTR) continue;
            if (k <= 0) return 1;
            sent += (size_t)k;
        }
        if (first && initialized) {
            // Warm the window list while the caller reads the handshake.
            subscribe();
            first = 0;
        }
    }
    return 0;
}
